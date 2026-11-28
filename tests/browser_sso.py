"""Optional real HTTPS/browser Authentik flow using a synthetic signed provider."""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server
from service_api import create_admin
from service_oidc import Authentik
from service_store import Database
from test_service import FakePlaid
from browser_service import QuietHandler


def main():
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
        "ADMIN_AUTH_MODE":"authentik", "AUTHENTIK_ISSUER":"",
        "AUTHENTIK_DISCOVERY_URL":"https://auth.example.com/application/o/connector/.well-known/openid-configuration",
        "AUTHENTIK_CLIENT_ID":"synthetic-client", "AUTHENTIK_CLIENT_SECRET":"synthetic-secret",
        "AUTHENTIK_CLIENT_SECRET_FILE":str(Path(directory) / "optional-missing-secret"),
        "AUTHENTIK_ADMIN_GROUPS":"firefly-admin", "AUTHENTIK_ADMIN_SUBJECTS":""}):
        database = Database(Path(directory) / "state.db", Fernet.generate_key().decode())
        provider = Authentik()
        class Discovery:
            status_code = 200
            def json(self):
                return {"issuer":"https://auth.example.com/","authorization_endpoint":"https://auth.example.com/application/o/authorize/",
                    "token_endpoint":"https://auth.example.com/application/o/token/","jwks_uri":"https://auth.example.com/application/o/connector/jwks/"}
        with patch("service_oidc.requests.get",return_value=Discovery()):
            provider.discovery()
        assert provider.issuer == "https://auth.example.com/"
        private = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        jwk.update(kid="synthetic-key",alg="RS256",use="sig")
        def complete(code, redirect_uri, nonce, verifier):
            assert code == "synthetic-code" and len(verifier) >= 43
            token = jwt.encode({"iss":provider.issuer,"aud":provider.client_id,"sub":"synthetic-sso-admin",
                "iat":time.time(),"exp":time.time()+300,"nonce":nonce,"groups":["firefly-admin"]},
                private,algorithm="RS256",headers={"kid":"synthetic-key"})
            return provider.validate(token,nonce,{"keys":[jwk]})
        provider.complete = complete
        server = make_server("127.0.0.1",0,lambda e,s: [],threaded=True,ssl_context="adhoc",request_handler=QuietHandler)
        origin = "https://localhost:" + str(server.server_port)
        server.app = create_admin(database,FakePlaid(),origin,oidc_client=provider)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge",headless=True)
                page = browser.new_page(ignore_https_errors=True)
                page.route("https://cdn.plaid.com/**",lambda route:route.fulfill(content_type="text/javascript",body="window.Plaid={};"))
                def authorize(route):
                    query = parse_qs(urlsplit(route.request.url).query)
                    assert query["code_challenge_method"] == ["S256"]
                    route.fulfill(status=302,headers={"Location":origin+"/auth/oidc/callback?"+urlencode({"state":query["state"][0],"code":"synthetic-code"})})
                page.route("https://auth.example.com/**",authorize)
                page.goto(origin)
                expect(page.locator("#sso-login")).to_be_visible()
                expect(page.locator("#login-form")).to_be_hidden()
                page.locator("#sso-login").click()
                expect(page.locator("#workspace")).to_be_visible()
                assert page.request.get(origin+"/api/state").status == 200
                page.locator("#logout").click()
                expect(page.locator("#login-panel")).to_be_visible()
                assert page.request.get(origin+"/api/state").status == 401
                browser.close()
            print("PASS: HTTPS browser SSO redirect/callback with signed synthetic identity, SSO-only login and logout.")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    main()

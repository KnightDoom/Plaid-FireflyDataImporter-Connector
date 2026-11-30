"""Authentik OIDC authorization code + S256 PKCE, with server-side login state."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from urllib.parse import urlencode, urlsplit

import jwt
import requests

from service_store import setting, token_digest


LOG = logging.getLogger("connector.authentik")


class OIDCError(ValueError):
    pass


def request_provider(operation, request, url, failure, **options):
    try:
        response = request(url, timeout=10, allow_redirects=False, **options)
    except requests.RequestException as error:
        LOG.warning("Authentik %s failed (%s). Check the configured provider and connectivity.", operation, type(error).__name__)
        raise
    if response.status_code != 200:
        LOG.warning("Authentik %s returned HTTP %d.", operation, response.status_code)
        raise OIDCError(failure)
    return response


class Authentik:
    def __init__(self):
        self.issuer = os.getenv("AUTHENTIK_ISSUER", "").strip()
        discovery_url = os.getenv("AUTHENTIK_DISCOVERY_URL", "").strip()
        configured_url = discovery_url or self.issuer
        parsed = urlsplit(configured_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise OIDCError("Configure an HTTPS Authentik well-known URL.")
        self.provider_origin = (parsed.scheme, parsed.netloc)
        self.discovery_url = self.endpoint(discovery_url or self.issuer.rstrip("/") + "/.well-known/openid-configuration")
        if self.issuer:
            self.endpoint(self.issuer)
        self.client_id = setting("AUTHENTIK_CLIENT_ID")
        # An explicit .env value must work even when Compose supplies the default
        # optional secret-file path. Retain file-based configuration as fallback.
        self.client_secret = os.getenv("AUTHENTIK_CLIENT_SECRET", "") or setting("AUTHENTIK_CLIENT_SECRET")
        if not self.client_id or not self.client_secret:
            raise OIDCError("Authentik client credentials are required.")
        self.groups = set(filter(None, (v.strip() for v in os.getenv("AUTHENTIK_ADMIN_GROUPS", "firefly-admin").split(","))))
        self.subjects = set(filter(None, (v.strip() for v in os.getenv("AUTHENTIK_ADMIN_SUBJECTS", "").split(","))))
        self.groups_claim = os.getenv("AUTHENTIK_GROUPS_CLAIM", "groups")
        if not self.groups and not self.subjects:
            raise OIDCError("At least one admin group or subject must be configured.")
        self.metadata = None

    def endpoint(self, value):
        parsed = urlsplit(value)
        if (parsed.scheme, parsed.netloc) != self.provider_origin or parsed.username or parsed.fragment:
            raise OIDCError("Provider endpoint must use the configured HTTPS Authentik host.")
        return value

    def discovery(self):
        if self.metadata is None:
            response = request_provider("discovery", requests.get, self.discovery_url, "Discovery unavailable.")
            metadata = response.json()
            issuer = metadata.get("issuer")
            if not isinstance(issuer, str) or not issuer:
                raise OIDCError("Discovery is missing its issuer.")
            self.endpoint(issuer)
            if urlsplit(issuer).query:
                raise OIDCError("Invalid issuer URL.")
            if self.issuer and issuer != self.issuer:
                raise OIDCError("Issuer mismatch.")
            for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                self.endpoint(metadata[field])
            self.issuer = issuer
            self.metadata = metadata
        return self.metadata

    def authorization(self, redirect_uri, state, nonce, verifier):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return self.discovery()["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri,
            "scope": "openid profile email", "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256"})

    def validate(self, id_token, nonce, jwks, access_token=""):
        if not self.issuer:
            self.discovery()
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise OIDCError("A signed RS256 ID token is required.")
        keys = [key for key in jwks.get("keys", []) if key.get("kid") == header["kid"] and key.get("kty") == "RSA" and key.get("use", "sig") == "sig" and key.get("alg", "RS256") == "RS256"]
        if len(keys) != 1:
            raise OIDCError("Signing key not found.")
        claims = jwt.decode(id_token, jwt.PyJWK.from_dict(keys[0], algorithm="RS256").key,
            algorithms=["RS256"], audience=self.client_id, issuer=self.issuer,
            options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]}, leeway=30)
        if not isinstance(claims["nonce"], str) or not hmac.compare_digest(claims["nonce"], nonce):
            raise OIDCError("Nonce mismatch.")
        if claims.get("azp", self.client_id) != self.client_id or (isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and "azp" not in claims):
            raise OIDCError("Authorized party mismatch.")
        if not isinstance(claims["sub"], str) or not 1 <= len(claims["sub"]) <= 255 or claims["exp"] <= time.time():
            raise OIDCError("Expired or invalid identity.")
        if "at_hash" in claims:
            digest = hashlib.sha256(access_token.encode()).digest()[:16]
            expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if not isinstance(claims["at_hash"], str) or not hmac.compare_digest(expected, claims["at_hash"]):
                raise OIDCError("Access token binding mismatch.")
        groups = claims.get(self.groups_claim, [])
        groups = set(groups) if isinstance(groups, list) and all(isinstance(g, str) for g in groups) else set()
        if claims["sub"] not in self.subjects and not groups.intersection(self.groups):
            raise OIDCError("Identity is not authorized as an administrator.")
        return claims

    def complete(self, code, redirect_uri, nonce, verifier):
        metadata = self.discovery()
        response = request_provider("code exchange", requests.post, metadata["token_endpoint"], "Code exchange failed.", data={"grant_type": "authorization_code",
            "code": code, "redirect_uri": redirect_uri, "code_verifier": verifier},
            auth=(self.client_id, self.client_secret))
        tokens = response.json()
        # Fetch current keys on each login, including signing-key rotation. No
        # access, refresh or ID token is persisted in browser cookies or DB.
        response = request_provider("signing key lookup", requests.get, metadata["jwks_uri"], "Signing keys unavailable.")
        return self.validate(tokens["id_token"], nonce, response.json(), tokens.get("access_token", ""))


def register_sso(app, db, client, origin, issue_session):
    from flask import abort, redirect, request
    callback = origin + "/auth/oidc/callback"

    @app.get("/auth/oidc/login")
    def oidc_login():
        state, nonce, verifier, binding = (secrets.token_urlsafe(32) for _ in range(4))
        location = client.authorization(callback, state, nonce, verifier)
        with db.connect() as conn:
            conn.execute("DELETE FROM oidc_states WHERE expires<?", (time.time(),))
            conn.execute("INSERT INTO oidc_states VALUES (?,?,?,?)", (token_digest(state), token_digest(binding), time.time() + 600, db.encrypt({"nonce": nonce, "verifier": verifier})))
        response = redirect(location)
        response.set_cookie("connector_oidc", binding, max_age=600, secure=True, httponly=True, samesite="Lax")
        return response

    @app.get("/auth/oidc/callback")
    def oidc_callback():
        state = request.args.get("state", "")
        binding = token_digest(request.cookies.get("connector_oidc", ""))
        if not state or len(state) > 200:
            abort(403)
        with db.connect(True) as conn:
            row = conn.execute("SELECT * FROM oidc_states WHERE digest=?", (token_digest(state),)).fetchone()
            if not row or row["expires"] < time.time() or not hmac.compare_digest(binding, row["binding"]):
                abort(403)
            conn.execute("DELETE FROM oidc_states WHERE digest=?", (row["digest"],))
        try:
            if request.args.get("error") or not request.args.get("code") or len(request.args["code"]) > 4096:
                raise OIDCError("Authorization cancelled.")
            payload = db.decrypt(row["payload"])
            claims = client.complete(request.args["code"], callback, payload["nonce"], payload["verifier"])
            response = issue_session(redirect(origin + "/"), "authentik", claims["sub"], min(time.time() + 3600, claims["exp"]))
            response.delete_cookie("connector_oidc", secure=True, httponly=True, samesite="Lax")
            db.audit("sso_login", claims["sub"][:200])
            return response
        except Exception:
            db.audit("sso_denied", "admin")
            abort(403)

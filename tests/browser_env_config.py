"""Optional Edge smoke test for the standalone .env configurator."""
import json
from pathlib import Path

from playwright.sync_api import sync_playwright


PAGE = (Path(__file__).resolve().parents[1] / "tools" / "env-config-generator.html").as_uri()


def value(lines, name):
    return next(line.split("=", 1)[1] for line in lines.splitlines() if line.startswith(name + "="))


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(channel="msedge", headless=True)
    page = browser.new_page()
    page.goto(PAGE)
    assert page.locator(".bank-card").count() == 1
    assert page.locator(":is(input, select, textarea):not([id]):not([name])").count() == 0
    assert page.evaluate("""() => {
        const ids = [...document.querySelectorAll("[id]")].map(element => element.id);
        return new Set(ids).size === ids.length;
    }""")
    page.locator('[data-runtime="PLAID_CLIENT_ID"]').fill("synthetic-client")
    page.locator('[data-runtime="PLAID_WEBHOOK_URL"]').fill("https://hooks.example.test/webhooks/plaid")
    page.locator('[data-runtime="ADMIN_ORIGIN"]').fill("https://private.example.test")
    page.locator('[data-runtime="AUTHENTIK_DISCOVERY_URL"]').fill(
        "https://auth.example.test/application/o/app/.well-known/openid-configuration")
    page.locator('[data-runtime="AUTHENTIK_CLIENT_ID"]').fill("synthetic-oidc-client")
    page.locator('[data-runtime="AUTHENTIK_CLIENT_SECRET"]').fill("synthetic-oidc-secret")
    page.locator('[data-runtime="CONFIG_STORAGE"]').fill("./config/data")
    page.locator('[data-runtime="ADMIN_AUTH_MODE"]').select_option("authentik")
    page.locator("#generate").click()
    output = page.locator("#env-output").input_value()
    assert value(output, "PLAID_WEBHOOK_URL") == "https://hooks.example.test/webhooks/plaid"
    assert value(output, "AUTHENTIK_CLIENT_SECRET") == "synthetic-oidc-secret"
    assert value(output, "CONFIG_STORAGE") == "./config/data"
    assert "AUTHENTIK_ISSUER=" not in output
    assert "PLAID_ITEMS_JSON=" not in output
    assert "FIREFLY_TOKEN=" not in output
    assert "EXPORT_STORAGE=" not in output
    page.locator("#existing-env").fill(output)
    page.locator('[data-runtime="ADMIN_ORIGIN"]').fill("changed")
    page.locator("#load-existing").click()
    assert page.locator('[data-runtime="ADMIN_ORIGIN"]').input_value() == "https://private.example.test"
    assert page.locator('[data-runtime="AUTHENTIK_CLIENT_SECRET"]').input_value() == "synthetic-oidc-secret"
    assert not page.locator("#include-legacy").is_checked()
    page.locator('[data-runtime="AUTHENTIK_ISSUER"]').fill("https://auth.example.test/application/o/app/")
    page.locator("#generate").click()
    assert value(page.locator("#env-output").input_value(), "AUTHENTIK_ISSUER") == "https://auth.example.test/application/o/app/"
    legacy = ('PLAID_ITEMS_JSON={"items":[{"key":"bank-one","access_token":"synthetic-access-token",'
              '"account_aliases":{"checking":"Daily"},'
              '"accounts":{"checking":{"firefly_account_id":12,"currency":"CAD","direct_profile":"everyday"}}}]}')
    legacy += '\nDIRECT_PROFILES_JSON={"everyday":{"fields":{"description":"name"},"tag_templates":["%ACCOUNT_ALIAS%"]}}'
    page.locator("#existing-env").fill(output + "\n" + legacy + "\n")
    page.locator("#load-existing").click()
    assert page.locator("#include-legacy").is_checked()
    page.locator("#generate").click()
    legacy_output = page.locator("#env-output").input_value()
    assert "synthetic-access-token" in value(legacy_output, "PLAID_ITEMS_JSON")
    assert value(legacy_output, "IMPORTER_PROFILES_JSON") == "{}"
    assert json.loads(value(legacy_output, "DIRECT_PROFILES_JSON"))["everyday"]["tag_templates"] == ["%ACCOUNT_ALIAS%"]
    item = json.loads(value(legacy_output, "PLAID_ITEMS_JSON"))["items"][0]
    assert item["accounts"]["checking"]["direct_profile"] == "everyday"
    assert item["account_aliases"]["checking"] == "Daily"
    page.locator("#k8s-namespace").fill("finance")
    page.locator("#generate-k8s").click()
    config = page.locator("#k8s-configmap").input_value()
    runtime_secret = page.locator("#k8s-runtime-secret").input_value()
    admin_secret = page.locator("#k8s-admin-secret").input_value()
    assert "namespace: finance" in config, page.locator("#k8s-status").inner_text()
    assert "PLAID_WEBHOOK_URL: \"https://hooks.example.test/webhooks/plaid\"" in config
    assert "AUTHENTIK_DISCOVERY_URL:" in config
    assert "synthetic-oidc-secret" not in config
    assert "synthetic-access-token" not in config
    assert "plaid_secret:" in runtime_secret
    assert "connector_key: REPLACE_WITH_FERNET_KEY" in runtime_secret
    assert 'authentik_client_secret: "synthetic-oidc-secret"' in admin_secret
    assert "admin_password_hash: REPLACE_WITH_WERKZEUG_PASSWORD_HASH" in admin_secret
    assert "plaid_secret:" not in admin_secret

    importer_config = {"version": 3, "flow": "file", "content_type": "csv", "default_account": 12,
                       "roles": ["date_transaction", "amount", "external-id"], "do_mapping": [False] * 3}
    columns = [{"header": "Date", "field": "date"}, {"header": "Amount", "field": "amount"},
               {"header": "Reference", "field": "external_id"}]
    portable = {"format": "plaid-firefly-link", "version": 1, "environment": "sandbox",
                "items": [{"key": "imported-bank", "access_token": "synthetic-access-token",
                           "accounts_metadata": [{"account_id": "checking", "name": "Checking"}],
                           "accounts": {"checking": {"firefly_account_id": 12, "currency": "CAD",
                                                     "importer_profile": "statement", "direct_profile": "everyday"}}}],
                "importer_profiles": {"statement": {"importer_config": importer_config,
                                                     "csv": {"delimiter": ";", "columns": columns}}},
                "direct_profiles": {"everyday": {"fields": {"description": "name"}}}}
    page.locator("#link-export-input").fill(json.dumps(portable))
    page.locator("#import-link-export").click()
    assert page.locator(".profile-card [data-profile-name]").input_value() == "statement"
    assert page.locator("[data-profile-select]").input_value() == "statement"
    page.locator("#generate").click()
    portable_output = page.locator("#env-output").input_value()
    generated = json.loads(value(portable_output, "IMPORTER_PROFILES_JSON"))["statement"]
    assert generated["importer_config"] == importer_config
    assert generated["csv"]["columns"] == columns
    assert generated["csv"]["delimiter"] == ";"
    assert json.loads(value(portable_output, "DIRECT_PROFILES_JSON")) == portable["direct_profiles"]
    page.locator("#link-export-input").fill(json.dumps({**portable, "items": []}))
    page.locator("#import-link-export").click()
    page.locator("#generate").click()
    profiles_only = page.locator("#env-output").input_value()
    assert json.loads(value(profiles_only, "PLAID_ITEMS_JSON")) == {"items": []}
    assert json.loads(value(profiles_only, "IMPORTER_PROFILES_JSON"))["statement"] == generated
    browser.close()
print("PASS: .env round trip, optional legacy JSON, and separated Kubernetes ConfigMap/Secrets")

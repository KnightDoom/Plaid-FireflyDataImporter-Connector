"""Shared template validation and expansion for scheduled delivery."""
import hashlib
import re
from datetime import datetime, timezone

DEFAULT_FILENAME = "plaid-%BANK_KEY%-%ACCOUNT_ID%-%IMPORTER_PROFILE%-%CURSOR_HASH%.csv"
CONNECTION_EXPORT_FIELDS = ("account_aliases", "cursor_hash_override", "export_filename_template", "firefly_tag_templates")
FIELDS = {"BANK_KEY", "ACCOUNT_ID", "ACCOUNT_ALIAS", "IMPORTER_PROFILE", "CURSOR_HASH", "DATE", "TIME", "BATCH_ID"}
TOKEN = re.compile(r"%([A-Z][A-Z0-9_]*)%", re.IGNORECASE)


def cursor_hash(cursor):
    return hashlib.sha256(cursor.encode("utf-8")).hexdigest()[:16] if cursor else ""


def path_component(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._") or "unknown"


def account_folder(account_id, alias=""):
    return f"account_{path_component(account_id)}" + (f"_{path_component(alias)}" if alias else "")


def validate_template(template, *, filename=False):
    if (not isinstance(template, str) or not template.strip() or len(template) > (200 if filename else 255)
            or any(not character.isprintable() for character in template)):
        raise ValueError("Enter a non-empty template with printable characters within the length limit.")
    if any(field.upper() not in FIELDS for field in TOKEN.findall(template)) or "%" in TOKEN.sub("", template):
        raise ValueError("Use supported placeholders such as %DATE% and %CURSOR_HASH%.")
    if filename and not re.fullmatch(r"[A-Za-z0-9._ -]+", TOKEN.sub("X", template)):
        raise ValueError("A CSV filename template must be a single filename using letters, numbers, spaces, dots, underscores or hyphens.")


def template_values(bank, account_id, mapping, batch, cursor):
    config = bank["config"]
    timestamp = datetime.fromtimestamp(batch["created"], timezone.utc)
    return {"BANK_KEY": bank["key"], "ACCOUNT_ID": account_id,
            "ACCOUNT_ALIAS": config.get("account_aliases", {}).get(account_id, account_id),
            "IMPORTER_PROFILE": mapping.get("importer_profile", ""),
            "CURSOR_HASH": config.get("cursor_hash_override") or cursor_hash(cursor),
            "DATE": timestamp.strftime("%Y-%m-%d"), "TIME": timestamp.strftime("%H-%M-%S"),
            "BATCH_ID": str(batch["id"] or "preview")}


def expand_template(template, values):
    return TOKEN.sub(lambda match: values[match[1].upper()], template).strip()


def export_filename(template, values):
    validate_template(template, filename=True)
    stem = expand_template(template, values)
    if stem.lower().endswith(".csv"):
        stem = stem[:-4]
    return path_component(stem)[:200] + ".csv"


def firefly_tags(templates, values):
    tags = dict.fromkeys(expand_template(template, values) for template in templates)
    tags.pop("", None)
    if any(len(tag) > 255 for tag in tags):
        raise ValueError("An expanded Firefly tag exceeds 255 characters. Shorten its template.")
    return list(tags)

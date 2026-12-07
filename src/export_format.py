"""Shared template validation and expansion for scheduled delivery."""
import hashlib
import re
from datetime import datetime, timezone

DEFAULT_FILENAME = "plaid-%EXPORT_DATE%-%BANK_KEY%-%ACCOUNT_ALIAS_OR_ID_LAST10%-%IMPORTER_PROFILE%-%CURSOR_HASH%.csv"
DEFAULT_CSV_TAG = "%BANK_NAME%-%ACCOUNT_ALIAS%-plaid-di-import-%%date%%@%%time%%"
CONNECTION_EXPORT_FIELDS = ("account_aliases", "cursor_hash_override", "export_filename_template", "firefly_tag_templates")
FIELDS = {"BANK_KEY", "BANK_NAME", "ACCOUNT_ID", "ACCOUNT_NAME", "ACCOUNT_ALIAS", "IMPORTER_PROFILE", "CURSOR_HASH", "DATE", "TIME", "BATCH_ID"}
FILENAME_FIELDS = {"EXPORT_DATE", "ACCOUNT_ALIAS_OR_ID_LAST10"}
TOKEN = re.compile(r"%([A-Z][A-Z0-9_]*)%", re.IGNORECASE)
CSV_TAG_TOKEN = re.compile(r"%%|" + TOKEN.pattern, TOKEN.flags)


def cursor_hash(cursor):
    return hashlib.sha256(cursor.encode("utf-8")).hexdigest()[:16] if cursor else ""


def path_component(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._") or "unknown"


def account_folder(account_id, alias=""):
    return f"account_{path_component(account_id)}" + (f"_{path_component(alias)}" if alias else "")


def validate_template(template, *, filename=False, escape_percent=False, extra_fields=()):
    if (not isinstance(template, str) or not template.strip() or len(template) > (200 if filename else 255)
            or any(not character.isprintable() for character in template)):
        raise ValueError("Enter a non-empty template with printable characters within the length limit.")
    pattern = CSV_TAG_TOKEN if escape_percent else TOKEN
    allowed = FIELDS.union(extra_fields, FILENAME_FIELDS if filename else ())
    if any(field and field.upper() not in allowed for field in pattern.findall(template)) or "%" in pattern.sub("", template):
        hint = " Use %% to pass a percent sign through to Data Importer." if escape_percent else ""
        raise ValueError("Use supported placeholders such as %DATE% and %CURSOR_HASH%." + hint)
    if filename and not re.fullmatch(r"[A-Za-z0-9._ -]+", TOKEN.sub("X", template)):
        raise ValueError("A CSV filename template must be a single filename using letters, numbers, spaces, dots, underscores or hyphens.")


def template_values(bank, account_id, mapping, batch, cursor):
    config = bank["config"]
    timestamp = datetime.fromtimestamp(batch["created"], timezone.utc)
    return {"BANK_KEY": bank["key"], "ACCOUNT_ID": account_id,
            "BANK_NAME": bank.get("institution_name") or bank["key"],
            "ACCOUNT_NAME": mapping.get("firefly_account_name") or account_id,
            "ACCOUNT_ALIAS": config.get("account_aliases", {}).get(account_id, account_id),
            "IMPORTER_PROFILE": mapping.get("importer_profile", ""),
            "CURSOR_HASH": config.get("cursor_hash_override") or cursor_hash(cursor),
            "DATE": timestamp.strftime("%Y-%m-%d"), "TIME": timestamp.strftime("%H-%M-%S"),
            "BATCH_ID": str(batch["id"] or "preview")}


def expand_template(template, values, *, pattern=TOKEN):
    return pattern.sub(lambda match: values[match[1].upper()] if match[1] else "%", template).strip()


def export_filename(template, values, *, account_alias=None, export_date=None):
    validate_template(template, filename=True)
    stem = expand_template(template, {
        **values,
        "EXPORT_DATE": export_date or datetime.now(timezone.utc).date().isoformat(),
        "ACCOUNT_ALIAS_OR_ID_LAST10": account_alias or values.get("ACCOUNT_ID", "")[-10:],
    })
    if stem.lower().endswith(".csv"):
        stem = stem[:-4]
    return path_component(stem)[:200] + ".csv"


def firefly_tags(templates, values):
    tags = dict.fromkeys(expand_template(template, values) for template in templates)
    tags.pop("", None)
    if any(len(tag) > 255 for tag in tags):
        raise ValueError("An expanded Firefly tag exceeds 255 characters. Shorten its template.")
    return list(tags)


def csv_import_tag(template, values):
    values = {**values, "TIME": values["TIME"].replace("-", ":")}
    template = template or DEFAULT_CSV_TAG
    if template == DEFAULT_CSV_TAG:
        # Keep the importer placeholders intact even with long bank names and aliases.
        fixed_length = len(expand_template(template, {**values, "BANK_NAME": "", "ACCOUNT_ALIAS": ""}, pattern=CSV_TAG_TOKEN))
        name_limit = 255 - fixed_length
        bank = values["BANK_NAME"][:max(name_limit // 2, name_limit - len(values["ACCOUNT_ALIAS"]))]
        alias = values["ACCOUNT_ALIAS"][:name_limit - len(bank)]
        values.update(BANK_NAME=bank, ACCOUNT_ALIAS=alias)
    tag = expand_template(template, values, pattern=CSV_TAG_TOKEN)
    if not tag:
        raise ValueError("The CSV import tag expands to an empty value.")
    if len(tag) > 255:
        raise ValueError("An expanded Firefly tag exceeds 255 characters. Shorten its template.")
    return tag

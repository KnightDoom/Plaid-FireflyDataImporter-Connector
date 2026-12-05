"""Supported Plaid source fields for direct Firefly transaction writes."""
import re
from datetime import date

from export_format import FIELDS, firefly_tags, validate_template


DIRECT_SOURCES = {
    "text": {
        "description": "Merchant name, then Plaid name",
        "name": "Plaid name",
        "merchant_name": "Merchant name",
        "original_description": "Original bank description (when provided)",
        "personal_finance_category.primary": "Primary Plaid category",
        "personal_finance_category.detailed": "Detailed Plaid category",
        "payment_channel": "Payment channel",
        "check_number": "Check number",
        "transaction_id": "Plaid transaction ID",
        "payment_meta.reference_number": "Payment reference number",
    },
    "date": {"date": "Posted date", "authorized_date": "Authorized date"},
}
CACHED_BALANCE_SOURCE = "cached_balance_at_import"
DIRECT_SOURCES["notes"] = {**DIRECT_SOURCES["text"], CACHED_BALANCE_SOURCE: "Cached balance at import"}

# Firefly field, UI label, compatible sources, and built-in source.
DIRECT_FIELDS = (
    ("description", "Description", "text", "description"),
    ("counterparty", "Counterparty name", "text", "description"),
    ("date", "Transaction date", "date", "date"),
    ("book_date", "Book date", "date", ""),
    ("process_date", "Process date", "date", ""),
    ("category_name", "Category name", "text", ""),
    ("notes", "Notes", "notes", ""),
    ("internal_reference", "Internal reference", "text", ""),
    ("tags", "Additional tag", "text", ""),
)
SOURCE_GROUPS = {field: group for field, _, group, _ in DIRECT_FIELDS}
DIRECT_REQUIRED_SOURCES = {"description": ("merchant_name", "name"), "date": ("date",)}
DIRECT_SOURCE_ERRORS = {"description": "DIRECT_DESCRIPTION_MISSING", "date": "DIRECT_DATE_MISSING"}
OMIT_COUNTERPARTY = "omit"
TEXT_LIMITS = {
    "description": 1000, "counterparty": 255, "category_name": 255,
    "notes": 32768, "internal_reference": 255, "tags": 255,
}
TRANSACTION_TAG_FIELDS = {"TRANSACTION_DATE", "AUTHORIZED_DATE", "TRANSACTION_ID", "DIRECT_PROFILE"}
DIRECT_TAG_FIELDS = sorted(FIELDS | TRANSACTION_TAG_FIELDS)


def check_direct_profiles(profiles):
    if not isinstance(profiles, dict):
        raise ValueError("Direct mode profiles must be a JSON object.")
    for name, profile in profiles.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
            raise ValueError("Use 1–80 letters, digits, underscores or hyphens for direct mode profile names.")
        if not isinstance(profile, dict) or set(profile) - {"fields", "tag_templates", "version"}:
            raise ValueError("Direct mode profiles support fields and tag templates.")
        version = profile.get("version", 1)
        if type(version) is not int or version not in (1, 2):
            raise ValueError("Unsupported direct mode profile version.")
        fields = profile.get("fields", {})
        if not isinstance(fields, dict):
            raise ValueError("Each direct mode profile must contain field mappings.")
        if version == 2 and DIRECT_REQUIRED_SOURCES.keys() - fields.keys():
            raise ValueError("Select at least one Plaid source for Description and Transaction date.")
        for target, source in fields.items():
            group = SOURCE_GROUPS.get(target)
            if target == "counterparty" and source == OMIT_COUNTERPARTY:
                continue
            if version == 2 and (target in DIRECT_REQUIRED_SOURCES or target == "notes"):
                allowed = DIRECT_SOURCES[group].keys()
                if target == "description":
                    allowed = allowed - {"description"}
                if (not isinstance(source, list) or (target in DIRECT_REQUIRED_SOURCES and not source)
                        or any(not isinstance(value, str) or value not in allowed for value in source)
                        or len(source) != len(set(source))):
                    raise ValueError("Choose distinct Plaid sources, with at least one for each required field.")
                continue
            if group == "notes":
                group = "text"
            if group is None or not isinstance(source, str) or source not in DIRECT_SOURCES[group]:
                raise ValueError("Choose a supported Plaid source for each Firefly field.")
        templates = profile.get("tag_templates", [])
        if not isinstance(templates, list) or len(templates) > 30:
            raise ValueError("Enter up to 30 Firefly tag templates per direct mode profile.")
        for template in templates:
            validate_template(template, extra_fields=TRANSACTION_TAG_FIELDS)


def missing_direct_profiles(profile_config, account_mappings):
    names = {mapping["direct_profile"] for mapping in account_mappings.values() if mapping.get("direct_profile")}
    return names - profile_config.get("direct_profiles", {}).keys()


def direct_source(tx, source, description):
    if source == "description":
        return description
    value = tx
    for segment in source.split("."):
        value = value.get(segment) if isinstance(value, dict) else None
    return value.strip() if isinstance(value, str) else ""


def direct_overrides(tx, fields, description):
    values = {}
    for target, source in fields.items():
        value = direct_source(tx, source, description)
        if not value:
            continue
        if SOURCE_GROUPS[target] == "date":
            try:
                value = date.fromisoformat(value).isoformat()
            except ValueError:
                continue
        else:
            value = value[:TEXT_LIMITS[target]]
        values[target] = value
    return values


def direct_payload_overrides(tx, profile, description, *, cached_balance_at_import=""):
    fields = profile.get("fields", {})
    if profile.get("version") != 2:
        overrides = direct_overrides(tx, {k: v for k, v in fields.items() if v != OMIT_COUNTERPARTY}, description)
        return overrides, None

    reported_description = direct_source(tx, "merchant_name", "") or direct_source(tx, "name", "")
    overrides = direct_overrides(tx, {k: v for k, v in fields.items() if isinstance(v, str) and v != OMIT_COUNTERPARTY},
                                 reported_description)
    for target in DIRECT_REQUIRED_SOURCES:
        for source in fields[target]:
            if resolved := direct_overrides(tx, {target: source}, reported_description):
                overrides.update(resolved)
                break
        else:
            return {}, DIRECT_SOURCE_ERRORS[target]

    lines = []
    for source in fields.get("notes", []):
        value = (cached_balance_at_import if source == CACHED_BALANCE_SOURCE
                 else direct_source(tx, source, reported_description))
        if value:
            label = DIRECT_SOURCES["notes"][source].removesuffix(" (when provided)")
            lines.append(f"{label}: {value}")
    if lines:
        overrides["notes"] = "\n".join(lines)[:TEXT_LIMITS["notes"]]
    return overrides, None


def direct_tags(profile_name, templates, batch_values, tx):
    values = {**dict.fromkeys(FIELDS, ""), **(batch_values or {}),
              "DIRECT_PROFILE": profile_name, "TRANSACTION_DATE": tx.get("date") or "",
              "AUTHORIZED_DATE": tx.get("authorized_date") or "", "TRANSACTION_ID": tx.get("transaction_id") or ""}
    return firefly_tags(templates, values)

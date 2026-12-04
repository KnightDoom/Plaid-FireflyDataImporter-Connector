"""Send connector job outcomes to configured notification endpoints."""
from urllib.parse import urlsplit

import requests


PROVIDERS = {
    "ntfy": ("url", "token"),
    "apprise": ("url", "username", "password"),
}


def validate_notifications(settings):
    if not isinstance(settings, dict) or settings.keys() - {*PROVIDERS, "success", "failure"}:
        raise ValueError("Invalid notification settings.")
    if any(type(settings.get(event, False)) is not bool for event in ("success", "failure")):
        raise ValueError("Select which job outcomes should send notifications.")
    for provider, fields in PROVIDERS.items():
        if provider not in settings:
            continue
        destination = settings[provider]
        if not isinstance(destination, dict) or destination.keys() - set(fields):
            raise ValueError("Invalid notification destination.")
        if any(not isinstance(value, str) or len(value) > 2048 or (value and not value.isprintable())
               for value in destination.values()):
            raise ValueError("Use printable notification settings of up to 2048 characters.")
        url = destination.get("url", "")
        endpoint = urlsplit(url)
        if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username is not None
                or endpoint.query or endpoint.fragment or not endpoint.path.strip("/")
                or any(character.isspace() for character in url)):
            raise ValueError("Enter a full HTTP(S) notification URL with a topic or notify path.")
        if endpoint.port == 0:
            raise ValueError("Enter a valid notification port.")
        if provider == "ntfy" and not all(character.isascii() and not character.isspace()
                                         for character in destination.get("token", "")):
            raise ValueError("Enter an ntfy access token without spaces.")
        if provider == "apprise":
            username, password = destination.get("username", ""), destination.get("password", "")
            if (bool(username) != bool(password) or ":" in username
                    or any(ord(character) > 255 for character in username + password)):
                raise ValueError("Provide both Apprise Basic Auth fields or leave both blank.")


def merge_notifications(draft, previous):
    if not isinstance(draft, dict):
        raise ValueError("Invalid notification settings.")
    settings = dict(draft)
    for provider, fields in PROVIDERS.items():
        destination = settings.get(provider)
        if not isinstance(destination, dict):
            continue
        saved = previous.get(provider, {})
        url = destination.get("url", "")
        if url == "":
            url = saved.get("url", "")
        merged = dict(destination, url=url)
        if url == saved.get("url"):
            for field in fields[1:]:
                if field == "password" and destination.get("username", saved.get("username")) != saved.get("username"):
                    continue
                merged.setdefault(field, saved.get(field, ""))
        settings[provider] = merged
    return settings


def send_notifications(settings, title, message, *, success=True):
    results = {}
    for provider in PROVIDERS:
        if not (destination := settings.get(provider)):
            continue
        if provider == "ntfy":
            headers = {"Title": title, "Content-Type": "text/plain; charset=utf-8"}
            if token := destination.get("token"):
                headers["Authorization"] = f"Bearer {token}"
            options = {"headers": headers, "data": message.encode("utf-8")}
        else:
            options = {"json": {"title": title, "body": message, "type": "success" if success else "failure"}}
            if username := destination.get("username"):
                options["auth"] = (username, destination["password"])
        try:
            with requests.post(destination["url"], **options, timeout=5, stream=True, allow_redirects=False) as response:
                results[provider] = "sent" if 200 <= response.status_code < 300 else f"HTTP {response.status_code}"
        except requests.RequestException as error:
            results[provider] = f"request failed ({type(error).__name__})"
    return results

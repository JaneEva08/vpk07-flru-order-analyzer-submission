"""Local, editable screening profiles. No credentials are stored here."""
import ipaddress
import json
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
from tenancy import AccountPath

PATH = AccountPath("profiles.json")
DEFAULT = {
    "active": "landing",
    "profiles": {
        "landing": {
            "name": "Лендинги FL.ru",
            "category_url": "https://www.fl.ru/projects/category/saity/landing/",
            "category_urls": ["https://www.fl.ru/projects/category/saity/landing/"],
            "include_terms": ["лендинг", "лэндинг", "landing"],
            "priorities": {"Лендинг": 3, "Сайт-визитка": 2, "Многостраничный сайт": 1},
            "type_rules": {
                "Лендинг": ["лендинг", "лэндинг", "landing", "одностранич"],
                "Сайт-визитка": ["визитк"],
                "Многостраничный сайт": ["многостранич", "корпоративн", "сайт для отеля"],
                "Интернет-магазин": ["магазин", "корзин", "товаров"],
                "Доработка сайта": ["доработ", "передел", "редизайн", "правки"],
            },
            "capabilities": ["форма заявки", "калькулятор", "мини-CRM", "Битрикс24", "LLM-чат-бот"],
        }
    },
}


def validate_public_https_url(value):
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise ValueError("URL должен быть публичным HTTPS-адресом без логина и пароля")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("Локальные адреса не разрешены")
    try:
        if not ipaddress.ip_address(host).is_global:
            raise ValueError("Внутренние IP-адреса не разрешены")
    except ValueError as exc:
        if "не разрешены" in str(exc):
            raise
    return value


# Legacy standalone RSS importer compatibility. The active web service does
# not import or expose this helper; its only intake is the category page.
def validate_feed_url(value):
    return validate_public_https_url(value)


def fetch_feed(url):
    validate_public_https_url(url)
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            raise ValueError("Переадресация RSS требует отдельной проверки")
    request = urllib.request.Request(url, headers={"User-Agent": "VPk07-legacy-feed/1.0"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
        data = response.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("RSS превышает лимит 2 МБ")
    return data


def load_profiles():
    if not PATH.exists():
        save_profiles(DEFAULT)
    data = json.loads(PATH.read_text(encoding="utf-8"))
    if data.get("active") not in data.get("profiles", {}):
        raise ValueError("Активный профиль отсутствует")
    for profile_id, profile in data["profiles"].items():
        # Stop phrases were removed from the product rules: remove the legacy
        # setting from loaded profiles so it cannot reappear in the UI.
        profile.pop("stop_phrases", None)
        profile.setdefault("type_rules", DEFAULT["profiles"]["landing"]["type_rules"])
        profile.setdefault("category_url", DEFAULT["profiles"]["landing"]["category_url"] if profile_id == "landing" else "")
        profile.setdefault("category_urls", [profile["category_url"]] if profile.get("category_url") else [])
        profile.setdefault("archived", False)
    if data["profiles"][data["active"]].get("archived"):
        active_profiles = [key for key, profile in data["profiles"].items() if not profile.get("archived")]
        if active_profiles:
            data["active"] = active_profiles[0]
    return data


def save_profiles(data):
    for profile in data.get("profiles", {}).values():
        profile.pop("stop_phrases", None)
    PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def lines(value):
    return [line.strip() for line in value.splitlines() if line.strip()]

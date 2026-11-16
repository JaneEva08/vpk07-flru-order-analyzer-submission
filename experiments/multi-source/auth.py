"""Single-user local authentication and encrypted LLM credential storage."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "auth.json"
SESSION_COOKIE = "vpk07_session"
SESSION_SECONDS = 30 * 24 * 60 * 60
_unlocked = None
_login_failures = {}


def _b64(data):
    return base64.urlsafe_b64encode(data).decode("ascii")


def _unb64(value):
    value = value.encode("ascii") if isinstance(value, str) else value
    return base64.urlsafe_b64decode(value + b"=" * (-len(value) % 4))


def _derive(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


def _read():
    if not STORE.exists():
        return None
    return json.loads(STORE.read_text(encoding="utf-8"))


def _write(data):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    temp = STORE.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, STORE)


def is_initialized():
    return _read() is not None


def _default_profiles():
    return {
        "primary": {
            "provider": "openai",
            "model": "",
            "base_url": "",
        },
        "backup": {
            "provider": "anthropic",
            "model": "",
            "base_url": "",
        },
    }


def setup(username, password):
    global _unlocked
    if is_initialized():
        raise ValueError("Учетная запись уже создана. Выполните вход.")
    username = username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.@+-]{3,80}", username):
        raise ValueError("Логин: 3–80 символов, латинские буквы, цифры и . _ @ + -.")
    if len(password) < 8:
        raise ValueError("Пароль должен содержать не менее 8 символов.")
    p_salt, key_salt = secrets.token_bytes(16), secrets.token_bytes(16)
    enc_key = _derive(password, key_salt)
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(enc_key).encrypt(nonce, b"{}", b"VPk07 API keys v1")
    data = {
        "version": 1,
        "username": username,
        "password_salt": _b64(p_salt),
        "password_hash": _b64(_derive(password, p_salt)),
        "key_salt": _b64(key_salt),
        "encrypted_keys": _b64(nonce + encrypted),
        "providers": _default_profiles(),
        "provider_config_version": 2,
    }
    _write(data)
    _unlocked = {"data": data, "key": enc_key, "keys": {}}
    return _new_session()


def _new_session():
    global _unlocked
    session_id = secrets.token_urlsafe(32)
    expiry = int(time.time() + SESSION_SECONDS)
    data = _read()
    if data and _unlocked:
        data.pop("remembered_unlock_key", None)
        data.pop("session_token_hash", None)
        data["session_id_hash"] = hashlib.sha256(session_id.encode("ascii")).hexdigest()
        data["session_expires_at"] = expiry
        _write(data)
        _unlocked["data"] = data
    payload = json.dumps({"sid": session_id, "exp": expiry, "key": _b64(_unlocked["key"])},
                         separators=(",", ":")).encode("utf-8")
    encoded = _b64(payload).rstrip("=")
    signature = hmac.new(_unb64(data["password_hash"]), encoded.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded}.{_b64(signature).rstrip('=')}"


def login(username, password):
    global _unlocked
    data = _read()
    if not data:
        raise ValueError("Сначала создайте учетную запись.")
    login_key = username.strip().casefold()
    failures, locked_until = _login_failures.get(login_key, (0, 0))
    if locked_until > time.time():
        raise ValueError("Слишком много попыток. Подожди минуту и повтори вход.")
    p_salt = _unb64(data["password_salt"])
    if username.strip().casefold() != data["username"].casefold() or not hmac.compare_digest(
            _derive(password, p_salt), _unb64(data["password_hash"])):
        failures += 1
        _login_failures[login_key] = (0, time.time() + 60) if failures >= 5 else (failures, 0)
        raise ValueError("Неверный логин или пароль.")
    _login_failures.pop(login_key, None)
    key = _derive(password, _unb64(data["key_salt"]))
    packed = _unb64(data["encrypted_keys"])
    keys = json.loads(AESGCM(key).decrypt(packed[:12], packed[12:], b"VPk07 API keys v1").decode("utf-8"))
    profiles = data.get("providers") or _default_profiles()
    defaults = _default_profiles()
    migrated = False
    old_provider_config = data.get("provider_config_version", 0) < 2
    for role in ("primary", "backup"):
        profile = dict(profiles.get(role) or defaults[role])
        if profile.pop("use_env", False):
            # These values were imported from .env by the older setup flow.
            profile = dict(defaults[role])
            migrated = True
        elif old_provider_config and profile.get("model") in ("gpt-4o-mini", "claude-sonnet-4-5"):
            # Clear model names previously inserted as examples by the setup UI.
            profile["model"] = ""
            migrated = True
        profiles[role] = profile
    if old_provider_config:
        data["provider_config_version"] = 2
        migrated = True
    if data.get("providers") != profiles:
        data["providers"] = profiles
        migrated = True
    if migrated:
        _write(data)
    _unlocked = {"data": data, "key": key, "keys": keys}
    return _new_session()


def session_valid(cookie_header):
    global _unlocked
    if not cookie_header:
        return False
    from http.cookies import SimpleCookie
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
        token = cookie[SESSION_COOKIE].value
    except (KeyError, AttributeError, ValueError):
        return False
    try:
        encoded, supplied_signature = token.split(".", 1)
        payload = json.loads(_unb64(encoded))
        data = _read()
        if not data:
            return False
        expected = hmac.new(_unb64(data["password_hash"]), encoded.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64(expected).rstrip("="), supplied_signature):
            return False
        session_id = payload["sid"]
        expiry = int(payload["exp"])
        if expiry <= time.time() or expiry != int(data.get("session_expires_at", 0)):
            return False
        session_hash = hashlib.sha256(session_id.encode("ascii")).hexdigest()
        if not hmac.compare_digest(session_hash, data.get("session_id_hash", "")):
            return False
        key = _unb64(payload["key"])
        if len(key) != 32:
            return False
        if _unlocked and _unlocked.get("session_id") == session_id:
            return True
        packed = _unb64(data["encrypted_keys"])
        keys = json.loads(AESGCM(key).decrypt(packed[:12], packed[12:], b"VPk07 API keys v1").decode("utf-8"))
        _unlocked = {"data": data, "key": key, "keys": keys, "session_id": session_id}
        return True
    except Exception:
        unlock_clear()
        return False


def logout(cookie_header):
    session_id = ""
    if cookie_header:
        from http.cookies import SimpleCookie
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
            encoded, supplied_signature = cookie[SESSION_COOKIE].value.split(".", 1)
            data = _read()
            payload = json.loads(_unb64(encoded))
            if data:
                expected = hmac.new(_unb64(data["password_hash"]), encoded.encode("ascii"), hashlib.sha256).digest()
                if hmac.compare_digest(_b64(expected).rstrip("="), supplied_signature):
                    session_id = payload.get("sid", "")
        except (KeyError, AttributeError, ValueError):
            pass
    data = _read()
    if data and session_id:
        session_hash = hashlib.sha256(session_id.encode("ascii")).hexdigest()
        if hmac.compare_digest(session_hash, data.get("session_id_hash", "")):
            data.pop("session_id_hash", None)
            data.pop("session_expires_at", None)
        data.pop("remembered_unlock_key", None)
        data.pop("session_token_hash", None)
        _write(data)
    unlock_clear()


def unlock_clear():
    global _unlocked
    _unlocked = None


def username():
    data = _read()
    return data.get("username", "") if data else ""


def settings_view():
    data = _read()
    if not data or not _unlocked:
        return {}
    result = {}
    for role in ("primary", "backup"):
        config = dict(data["providers"].get(role, {}))
        config["key_saved"] = bool(_unlocked["keys"].get(role))
        result[role] = config
    return result


def _validate_profile(profile):
    provider = profile.get("provider", "")
    model = profile.get("model", "").strip()
    base_url = profile.get("base_url", "").strip()
    if provider not in ("openai", "anthropic"):
        raise ValueError("Выбери OpenAI-совместимый API или Anthropic.")
    if not model or len(model) > 160:
        raise ValueError("Укажи идентификатор модели (до 160 символов).")
    if not base_url:
        raise ValueError("Укажи базовый URL API для выбранного провайдера.")
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    local_http = parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")
    if parsed.scheme != "https" and not local_http:
        raise ValueError("Адрес API должен использовать HTTPS (HTTP допускается только для localhost).")
    if not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Проверь базовый URL API.")
    return {"provider": provider, "model": model, "base_url": base_url}


def save_provider_settings(form):
    if not _unlocked:
        raise ValueError("Сеанс входа закончился. Войди снова.")
    data = _read()
    keys = dict(_unlocked["keys"])
    profiles = {}
    for role in ("primary", "backup"):
        base_url = form.get(f"{role}_base_url", "").strip()
        profiles[role] = _validate_profile({
            "provider": form.get(f"{role}_provider", ""),
            "model": form.get(f"{role}_model", ""),
            "base_url": base_url,
        })
        new_key = form.get(f"{role}_api_key", "").strip()
        if new_key and form.get(f"{role}_clear_key") == "on":
            raise ValueError("Для каждого слота выбери: сохранить новый ключ или удалить сохраненный.")
        if len(new_key) > 1000:
            raise ValueError("Ключ API слишком длинный.")
        if form.get(f"{role}_clear_key") == "on":
            keys.pop(role, None)
        elif new_key:
            keys[role] = new_key
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(_unlocked["key"]).encrypt(
        nonce, json.dumps(keys, ensure_ascii=False).encode("utf-8"), b"VPk07 API keys v1")
    data["providers"] = profiles
    data["provider_config_version"] = 2
    data["encrypted_keys"] = _b64(nonce + encrypted)
    _write(data)
    _unlocked["data"], _unlocked["keys"] = data, keys


def provider_profiles():
    """Return ordered primary/fallback configs, including keys only in memory."""
    if _unlocked:
        data, keys = _unlocked["data"], _unlocked["keys"]
        profiles = data.get("providers") or _default_profiles()
        result = []
        for role in ("primary", "backup"):
            item = dict(profiles.get(role, {}))
            provider = item.get("provider", "openai")
            api_key = keys.get(role, "")
            item.update(role=role, api_key=api_key)
            result.append(item)
        return result
    defaults = _default_profiles()
    result = []
    for role in ("primary", "backup"):
        item = dict(defaults[role])
        item.update(role=role, api_key="")
        result.append(item)
    return result



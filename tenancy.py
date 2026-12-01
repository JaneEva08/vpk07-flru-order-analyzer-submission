"""Request-local account storage; legacy files remain owned by the original user."""
import os
import re
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_account = ContextVar("vpk07_account", default="legacy")


def root():
    return Path(os.environ.get("VPK07_DATA_DIR", ROOT))


def select(account_id):
    if account_id != "legacy" and not re.fullmatch(r"[a-f0-9]{64}", account_id):
        raise ValueError("Неверный идентификатор аккаунта.")
    _account.set(account_id)


def account_id():
    return _account.get()


def data_dir():
    current = account_id()
    return root() if current == "legacy" else root() / "accounts" / current


class AccountPath(os.PathLike):
    """Resolve at use time, including paths imported as module constants/defaults."""
    def __init__(self, name):
        self.name = name

    def __fspath__(self):
        return os.fspath(data_dir() / self.name)

    def __str__(self):
        return os.fspath(self)

    def __truediv__(self, other):
        return Path(self) / other

    def __getattr__(self, name):
        return getattr(Path(self), name)


def request_scope(method):
    @wraps(method)
    def wrapped(*args, **kwargs):
        import auth
        token = _account.set("legacy")
        auth.unlock_clear()
        try:
            return method(*args, **kwargs)
        finally:
            auth.unlock_clear()
            _account.reset(token)
    return wrapped

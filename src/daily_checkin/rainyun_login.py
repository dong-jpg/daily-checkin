"""Rainyun login automation, driven only by credentials in the environment.

Credentials never reach the database, the UI, the logs or a task argument: they
are read here, handed to one page action, and dropped. The reference
implementation's Tencent icon-click solver lives in rainyun_slider; without its
optional dependencies a slider still fails closed and asks for one manual login
instead of attempting an unverified click.
"""

import os

ACCOUNT_ENV = "DAILY_CHECKIN_RAINYUN_ACCOUNT"
PASSWORD_ENV = "DAILY_CHECKIN_RAINYUN_PASSWORD"

#: Fields on the Rainyun login page, as observed by the reference implementation.
ACCOUNT_FIELD = "login-field"
PASSWORD_FIELD = "login-password"
SUBMIT_SELECTOR = "button[type=submit]"

_MAX_LENGTH = 256


def credentials() -> tuple[str, str] | None:
    """The configured (account, password) pair, or None when either is absent."""
    account = os.environ.get(ACCOUNT_ENV, "")
    password = os.environ.get(PASSWORD_ENV, "")
    if not account or not password:
        return None
    if len(account) > _MAX_LENGTH or len(password) > _MAX_LENGTH:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in account + password):
        return None
    return account, password


def configured() -> bool:
    return credentials() is not None

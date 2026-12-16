"""Sub2api login automation, driven only by credentials in the environment.

Credentials never reach the database, the UI, the logs or a task argument: they
are read here, handed to one page action, and dropped. The token that comes
back stays in the site's own localStorage on the site's own origin -- the same
place the site's SPA keeps it -- so nothing secret is ever returned to Python.

Each site draws its pair from DAILY_CHECKIN_<ID>_ACCOUNT / _PASSWORD (the site
id uppercased, every non-alphanumeric character becoming an underscore), so
two sub2api sites never share an account by accident.
"""

import os
import re

#: The sub2api auth endpoint, as fixed by the family's own SPA.
LOGIN_PATH = "/api/v1/auth/login"

_SITE_KEY = re.compile(r"[^A-Z0-9]")
_MAX_LENGTH = 256


def env_prefix(site_id: str) -> str:
    key = _SITE_KEY.sub("_", str(site_id).upper())
    return "DAILY_CHECKIN_" + key


def credentials(site_id: str) -> tuple[str, str] | None:
    """The configured (account, password) pair for one site, or None."""
    prefix = env_prefix(site_id)
    account = os.environ.get(prefix + "_ACCOUNT", "")
    password = os.environ.get(prefix + "_PASSWORD", "")
    if not account or not password:
        return None
    if len(account) > _MAX_LENGTH or len(password) > _MAX_LENGTH:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in account + password):
        return None
    return account, password


def configured(site_id: str) -> bool:
    return credentials(site_id) is not None

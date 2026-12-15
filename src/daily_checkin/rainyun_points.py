"""Rainyun point accounting: renewal planning shared by two request channels.

The API lives on api.v2.rainyun.com. RainyunClient authenticates with an
x-api-key header; rainyun_web.RainyunWebClient sends the same requests from
inside the signed-in website page, because the service refuses point spending
for API keys. plan_renewals accepts either: it only needs points(), instances(),
detail() and renew(). Every decision here defaults to "skip": points are only
spent when a price is known.
"""

import os
import re
from datetime import datetime, timezone

import httpx

BASE_URL = "https://api.v2.rainyun.com"
API_KEY_ENV = "DAILY_CHECKIN_RAINYUN_API_KEY"
#: Every Rainyun product type an account may own (2026-12-14 API probe: each
#: answers 200 to /product/id_list). Renewal checks all of them by default --
#: no product or datacenter is singled out.
PRODUCT_TYPES = ("rcs", "rgs", "rcd", "rdb", "robs", "rbal", "rpk", "rvm", "rtt", "rap")
_PRODUCT_TYPE = re.compile(r"[a-z]{2,8}")
_ID_FIELDS = ("ID", "id", "UserId", "user_id", "Uid", "uid")
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_MAX_DAYS = 30


class RainyunError(Exception):
    """Raised when the API cannot be used; messages never carry credentials."""


def api_key() -> str | None:
    value = os.environ.get(API_KEY_ENV, "").strip()
    return value or None


def account_id() -> str:
    """The bound account identity, read from the API key's own profile."""
    key = api_key()
    if key is None:
        raise RainyunError("A Rainyun API key is required")
    return RainyunClient(key).account_id()


def _product_type(value: object) -> str:
    if not isinstance(value, str) or not _PRODUCT_TYPE.fullmatch(value):
        raise RainyunError("Invalid product type")
    return value


def _instance_id(value: object) -> int:
    if type(value) is not int or not 0 < value <= 2**53 - 1:
        raise RainyunError("Invalid instance id")
    return value


def _days(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_DAYS:
        raise RainyunError("Invalid renewal length")
    return value


class RainyunClient:
    def __init__(self, key: str, *, client: httpx.Client | None = None, timeout: float = 15.0):
        if not isinstance(key, str) or not key.strip():
            raise RainyunError("A Rainyun API key is required")
        self._key = key.strip()
        self._client = client
        self._timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None) -> object:
        headers = {"x-api-key": self._key, "Accept": "application/json"}
        url = BASE_URL + path
        try:
            if self._client is None:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.request(method, url, json=payload, headers=headers)
            else:
                response = self._client.request(method, url, json=payload, headers=headers)
        except httpx.HTTPError:
            raise RainyunError("The Rainyun API is unreachable") from None
        try:
            body = response.json()
        except ValueError:
            raise RainyunError("The Rainyun API did not return JSON") from None
        if not isinstance(body, dict):
            raise RainyunError("The Rainyun API response was not recognized")
        if body.get("code") != 200:
            message = body.get("message")
            detail = message.strip()[:200] if isinstance(message, str) else "no message"
            raise RainyunError("The Rainyun API rejected the request: " + detail)
        return body.get("data")

    def account(self) -> dict:
        data = self._request("GET", "/user/")
        if not isinstance(data, dict):
            raise RainyunError("The Rainyun account response was not recognized")
        return data

    def account_id(self) -> str:
        data = self.account()
        for field in _ID_FIELDS:
            if field not in data:
                continue
            candidate = data[field]
            if isinstance(candidate, str) and _ACCOUNT_ID.fullmatch(candidate):
                return candidate
            if type(candidate) is int and 0 < candidate <= 2**63 - 1:
                return str(candidate)
            raise RainyunError("The Rainyun account identity was not recognized")
        raise RainyunError("The Rainyun account response has no identity field")

    def points(self, data: dict | None = None) -> int:
        return account_points(self.account() if data is None else data)

    def instances(self, product_type: str = "rcs") -> list[int]:
        product_type = _product_type(product_type)
        data = self._request("GET", f"/product/id_list?product_type={product_type}")
        return instance_ids(data, product_type)

    def detail(self, product_type: str, instance_id: int) -> dict:
        product_type, instance_id = _product_type(product_type), _instance_id(instance_id)
        data = self._request("GET", f"/product/{product_type}/{instance_id}/")
        if not isinstance(data, dict):
            raise RainyunError("The Rainyun instance detail was not recognized")
        return data

    def renew(self, product_type: str, instance_id: int, days: int) -> object:
        product_type, instance_id, days = _product_type(product_type), _instance_id(instance_id), _days(days)
        return self._request("POST", "/product/point_renew",
                             {"duration_day": days, "product_id": instance_id, "product_type": product_type})


def _as_id(value: object) -> int | None:
    if type(value) is int and 0 < value <= 2**53 - 1:
        return value
    return None


def account_points(data: object) -> int:
    """The point balance of an account response shared by both channels."""
    if not isinstance(data, dict):
        raise RainyunError("The Rainyun account response was not recognized")
    value = data.get("Points")
    if type(value) not in (int, float) or isinstance(value, bool) or value < 0:
        raise RainyunError("The Rainyun point balance was not recognized")
    return int(value)


def instance_ids(data: object, product_type: str) -> list[int]:
    """The owned instance ids of one id_list response shared by both channels."""
    if not isinstance(data, dict):
        raise RainyunError("The Rainyun instance list was not recognized")
    ids = data.get(product_type)
    # The API omits the product type entirely when the account owns none of them.
    if ids is None:
        return []
    if not isinstance(ids, list):
        raise RainyunError("The Rainyun instance list was not recognized")
    return [item for item in (_as_id(value) for value in ids) if item is not None]


def expiry_days(expires: object, now: datetime) -> int | None:
    """Days left before an instance expires, or None when unreadable."""
    try:
        if type(expires) in (int, float) and not isinstance(expires, bool) and expires > 0:
            seconds = expires / 1000 if expires > 10**11 else expires
            moment = datetime.fromtimestamp(seconds, timezone.utc)
        elif isinstance(expires, str) and expires.strip():
            text = expires.strip()
            moment = None
            for shape in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    moment = datetime.strptime(text, shape)
                    break
                except ValueError:
                    continue
            if moment is None:
                return None
            moment = moment.replace(tzinfo=timezone.utc)
        else:
            return None
        return int((moment - now).total_seconds() // 86400)
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def renew_price(detail: dict, days: int) -> int | None:
    prices = detail.get("RenewPointPrice")
    if not isinstance(prices, dict):
        return None
    value = prices.get(str(days))
    if type(value) not in (int, float) or isinstance(value, bool) or value < 0:
        return None
    return int(value)


def plan_renewals(client, *, product_types=None, days: int = 7,
                  threshold_days: int = 3, blacklist=(),
                  max_renewals: int = 5, execute: bool = False,
                  now: datetime | None = None) -> dict:
    """Report, and only when execute is set perform, one renewal per instance.

    The client is either channel: a RainyunClient on an API key or a
    rainyun_web.RainyunWebClient on the signed-in page.
    """
    product_types = tuple(product_types) if product_types is not None else PRODUCT_TYPES
    days = _days(days)
    if type(threshold_days) is not int or not 0 <= threshold_days <= 365:
        raise RainyunError("Invalid renewal threshold")
    if type(max_renewals) is not int or not 1 <= max_renewals <= 50:
        raise RainyunError("Invalid renewal limit")
    moment = now or datetime.now(timezone.utc)
    blocked = {str(value) for value in blacklist}
    available = client.points()
    report = {"points": available, "points_after": available, "executed": 0, "errors": 0,
              "product_types": list(product_types), "renewals": []}
    for product_type in product_types:
        try:
            instance_ids = client.instances(product_type)
        except RainyunError as error:
            # One unknown or unreachable product type never aborts the whole
            # report; the other types still get their renewal check.
            report["renewals"].append({"instance_id": None, "product_type": product_type,
                                        "action": "skipped", "reason": str(error),
                                        "days_left": None, "points_cost": 0})
            continue
        for instance_id in instance_ids:
            entry = {"instance_id": instance_id, "product_type": product_type,
                     "action": "skipped", "reason": "", "days_left": None,
                     "points_cost": 0}
            report["renewals"].append(entry)
            try:
                detail = client.detail(product_type, instance_id)
            except RainyunError as error:
                entry["reason"] = str(error)
                report["errors"] += 1
                continue
            data = detail.get("Data") if isinstance(detail.get("Data"), dict) else {}
            left = expiry_days(data.get("ExpDate"), moment)
            entry["days_left"] = left
            if left is None:
                entry["reason"] = "The expiry date could not be read"
                continue
            if left > threshold_days:
                entry["reason"] = f"{left} days remain; renewal is not due"
                continue
            if str(instance_id) in blocked:
                entry["reason"] = "The instance is on the renewal blacklist"
                continue
            cost = renew_price(detail, days)
            if cost is None:
                entry["reason"] = f"The API has no {days}-day point price"
                continue
            if report["executed"] >= max_renewals:
                entry["reason"] = "The renewal limit for this run was reached"
                continue
            if not execute:
                entry["action"] = "planned"
                entry["points_cost"] = cost
                entry["reason"] = f"Would renew {days} days for {cost} points"
                available -= cost
                report["points_after"] = available
                continue
            try:
                client.renew(product_type, instance_id, days)
            except RainyunError as error:
                entry["reason"] = str(error)
                report["errors"] += 1
                continue
            entry["action"] = "renewed"
            entry["points_cost"] = cost
            entry["reason"] = f"Renewed {days} days for {cost} points"
            available -= cost
            report["points_after"] = available
            report["executed"] += 1
    return report

"""Rainyun renewal through the signed-in website session.

The service refuses point spending for API keys ("该接口未对 API Key 开放"),
so renewals that must actually execute ride the browser session instead: the
transport runs the same api.v2.rainyun.com calls inside the signed-in
app.rainyun.com page, with the page's cookies and the site's own CSRF
handshake. RainyunWebClient offers the same surface as
rainyun_points.RainyunClient, so plan_renewals accepts either.
"""

from .models import CheckinError
from .rainyun_points import (
    RainyunError,
    _days,
    _instance_id,
    _product_type,
    account_points,
    instance_ids,
)


class RainyunWebClient:
    """Every request rides the logged-in page; nothing is readable logged out."""

    def __init__(self, transport):
        self._transport = transport

    def _request(self, method: str, path: str, payload: dict | None = None) -> object:
        try:
            raw = self._transport.rainyun_api(method, path, payload)
        except CheckinError:
            raise RainyunError("The Rainyun web session could not reach the API") from None
        except Exception:
            raise RainyunError("The Rainyun web session could not reach the API") from None
        if raw.get("code") != 200:
            message = raw.get("message")
            detail = message.strip()[:200] if isinstance(message, str) else "no message"
            raise RainyunError("The Rainyun API rejected the request: " + detail)
        return raw.get("data")

    def account(self) -> dict:
        data = self._request("GET", "/user/")
        if not isinstance(data, dict):
            raise RainyunError("The Rainyun account response was not recognized")
        return data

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
                             {"duration_day": days, "product_id": instance_id,
                              "product_type": product_type})

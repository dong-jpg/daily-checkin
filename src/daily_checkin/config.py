import hashlib
import ipaddress
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from .catalog import builtin_sites
from .models import SiteConfig


def normalize_origin(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\x00-\x20\\]", value):
        raise ValueError("Invalid site origin")
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        port = parsed.port
    except (ValueError, UnicodeError):
        raise ValueError("Invalid site origin") from None
    if (parsed.scheme != "https" or not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or port not in (None, 443)):
        raise ValueError("Only public HTTPS site origins are accepted")
    if "." not in host or host.endswith((".local", ".localhost", ".internal")):
        raise ValueError("Private site origins are not accepted")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # WHATWG treats a numeric final label as IPv4, including octal/hex and
        # shortened forms that ipaddress deliberately does not accept.
        if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", host.rsplit(".", 1)[-1]):
            raise ValueError("Noncanonical numeric site origins are not accepted") from None
        if not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host:
            raise ValueError("Invalid site hostname")
    else:
        if not address.is_global:
            raise ValueError("Private site origins are not accepted")
    return "https://" + host


def validate_request_path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or len(path) > 8192:
        raise ValueError("Only registered relative request paths are accepted")
    decoded = path
    for _ in range(3):
        decoded = unquote(decoded)
    if (re.search(r"[\x00-\x20\\]", decoded) or decoded.startswith("//")
            or "#" in decoded or any(x == ".." for x in urlsplit(decoded).path.split("/"))):
        raise ValueError("Unsafe request path")
    return path


def site_day(site: SiteConfig, now: datetime | None = None) -> str:
    when = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        raise ValueError("Clock must include timezone")
    return when.astimezone(ZoneInfo(site.timezone)).date().isoformat()


def validate_site(site: SiteConfig) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", site.id):
        raise ValueError("Invalid site ID")
    if normalize_origin(site.origin) != site.origin:
        raise ValueError("Site origin must be normalized")
    for path in (site.login_path, site.user_path, site.checkin_path, site.status_path, site.page_path):
        if path:
            validate_request_path(path)
    if site.family not in {"newapi", "anyrouter", "sub2api", "sidrune", "welfare", "agentrouter", "rainyun",
                           "altare"}:
        raise ValueError("Unsupported site family")
    if (site.login_method not in {"manual", "linuxdo", "github", "rainyun-auto", "sub2api-auto"}
            or site.solver not in {"none", "solverq", "pigeon"}
            or site.lottery not in {"off", "bonus", "free", "paid"}):
        raise ValueError("Unsupported site option")
    if site.login_surface not in {"dedicated", "daily"}:
        raise ValueError("Unsupported login surface")
    if not isinstance(site.enabled, bool) or not isinstance(site.name, str) or len(site.name) > 120:
        raise ValueError("Invalid site metadata")
    if site.expected_uid is not None and not valid_uid(site.expected_uid):
        raise ValueError("Invalid account identity")
    ZoneInfo(site.timezone)


def valid_uid(value: object) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool) and bool(
        re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(value))
    )


@dataclass
class ImportReport:
    sites: list[SiteConfig] = field(default_factory=list)
    imported: int = 0
    skipped_unhealthy: int = 0
    skipped_disabled: int = 0
    duplicates: int = 0
    warnings: list[str] = field(default_factory=list)


def import_backup(payload: dict) -> ImportReport:
    if not isinstance(payload, dict):
        raise ValueError("Invalid backup structure")
    group = payload.get("accounts")
    rows = group.get("accounts") if isinstance(group, dict) else group
    if not isinstance(rows, list) or len(rows) > 1000:
        raise ValueError("Invalid backup account list")
    report = ImportReport()
    builtins = {site.origin: site for site in builtin_sites()}
    selected: dict[str, SiteConfig] = {}
    conflicts: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            report.warnings.append(f"Record {index + 1}: malformed metadata skipped")
            continue
        health = row.get("health")
        if not isinstance(health, dict) or health.get("status") != "healthy":
            report.skipped_unhealthy += 1
            continue
        if row.get("disabled") is True:
            report.skipped_disabled += 1
            continue
        try:
            origin = normalize_origin(row.get("site_url", ""))
            info = row.get("account_info") or {}
            uid = info.get("id")
            if uid is not None and not valid_uid(uid):
                raise ValueError("Invalid identity")
            checkin = row.get("checkIn") or {}
            enabled = checkin.get("automaticExecutionEnabled", False) is True
            if origin in builtins:
                template = builtins[origin]
            else:
                if row.get("site_type", "new-api") not in {"new-api", "newapi", "one-api"}:
                    raise ValueError("Unknown route family")
                template = SiteConfig("site-" + hashlib.sha256(origin.encode()).hexdigest()[:12],
                                      urlsplit(origin).hostname or origin, origin, source="backup")
            name = row.get("site_name", template.name)
            if not isinstance(name, str):
                name = template.name
            name = re.sub(r"[\x00-\x1f]", "", name)[:120] or template.name
            site = replace(template, name=name, expected_uid=str(uid) if uid is not None else None,
                           enabled=enabled, source="backup+builtin" if origin in builtins else "backup")
            validate_site(site)
        except (ValueError, TypeError, AttributeError):
            report.warnings.append(f"Record {index + 1}: invalid or unsupported metadata skipped")
            continue
        if origin in selected or origin in conflicts:
            report.duplicates += 1
            previous = selected.get(origin)
            if previous and previous.expected_uid != site.expected_uid:
                conflicts.add(origin)
                del selected[origin]
                report.warnings.append(f"Record {index + 1}: conflicting account identities excluded")
            elif previous:
                selected[origin] = replace(previous, enabled=previous.enabled and site.enabled)
            continue
        selected[origin] = site
    report.sites = list(selected.values())
    report.imported = len(report.sites)
    return report

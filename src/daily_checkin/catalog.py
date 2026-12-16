"""Explicit public route metadata, independently described from the reference app."""

from .models import SiteConfig


def builtin_sites() -> list[SiteConfig]:
    return [
        SiteConfig("sidrune", "Sidrune AI", "https://sidrune.ai", family="sidrune",
                   login_path="/login", user_path="/api/v1/auth/me", page_path="/welfare",
                   checkin_path="/api/v1/welfare/checkin", status_path="/api/v1/welfare/records"),
        SiteConfig("code28", "Code28", "https://code28.ccwu.cc", login_path="/sign-in", page_path="/profile"),
        SiteConfig("cun", "CUN.AI", "https://www.cun.ai", login_path="/sign-in", page_path="/profile"),
        SiteConfig("anyrouter", "AnyRouter", "https://anyrouter.top", family="anyrouter",
                   checkin_path="/api/user/sign_in", status_path="", timezone="UTC", timezone_verified=True),
        SiteConfig("ark717", "Ark717", "https://api.ark717.com", page_path="/profile"),
        SiteConfig("mofas", "Mofas", "https://www.mofas.one"),
        SiteConfig("motomoto", "MotoMoto", "https://motomoto.lol", page_path="/profile"),
        SiteConfig("seekai", "SeekAi", "https://seekai.cc", login_path="/sign-in", page_path="/profile"),
        SiteConfig("fuli", "Lucky Welfare", "https://fuli.lucky0625.qzz.io", family="welfare",
                   checkin_path="/api/checkin", status_path="/api/checkin", page_path="/"),
        SiteConfig("luckyg", "LuckyG", "https://luckyg.131518.xyz", checkin_path="/api/user/daily",
                   status_path="/api/user/daily", page_path="/profile"),
        SiteConfig("k40", "K40", "https://k40.shengqainbang.cn", family="sub2api",
                   user_path="/api/v1/auth/me", checkin_path="/api/v1/check-in",
                   status_path="/api/v1/check-in/status", page_path="/check-in",
                   login_method="sub2api-auto", lottery="free"),
        SiteConfig("100xlabs", "100xLabs", "https://sub.100xlabs.space", family="sub2api",
                   user_path="/api/v1/auth/me", checkin_path="/api/v1/check-in",
                   status_path="/api/v1/check-in/status", page_path="/check-in"),
        SiteConfig("kktoken", "KKtoken AI", "https://kktoken.cc", page_path="/profile"),
        SiteConfig("agentrouter", "AgentRouter", "https://agentrouter.org", family="agentrouter",
                   checkin_path="/api/user/sign_in", status_path="/api/log/self"),
        SiteConfig("jianzhile", "Jianzhile", "https://jianzhile.vip", page_path="/budele/checkin"),
        SiteConfig("laomo", "Laomo", "https://api.2020111.xyz", page_path="/profile"),
        SiteConfig("justdowork", "JustDoWork", "https://api.justwoker.icu", page_path="/profile"),
        # Rainyun has no check-in API; this family drives a fixed set of page
        # actions instead, so it registers no request routes at all.
        SiteConfig("rainyun", "雨云 RainYun", "https://app.rainyun.com", family="rainyun",
                   login_path="/auth/login", user_path="", checkin_path="", status_path="",
                   page_path="/account/reward/earn", login_method="rainyun-auto",
                   timezone="Asia/Shanghai", timezone_verified=True),
        # Altare claims once per person per UTC day, on one team the account
        # owns; the adapter accepts only the site's own daily-status receipt.
        SiteConfig("altare", "Altare", "https://console.altare.gg", family="altare",
                   login_path="/login", user_path="/api/user/me",
                   checkin_path="/api/tenants/{tenant}/rewards/claim",
                   status_path="/api/tenants/{tenant}/rewards",
                   page_path="/billing/rewards/daily", timezone="UTC", timezone_verified=True),
    ]

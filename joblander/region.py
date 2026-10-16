"""用户所在地：按国家给默认值，别把新加坡当成所有人的默认。

国家来自网关（登录 IP 离线推算，经 x-joblander-country 头转来，存进 config 的 home_country）；
本机版没有网关，home_country 为空，一切照旧按新加坡。用户自己填的地点偏好永远优先。
"""

from __future__ import annotations

from typing import Any

# ISO 国家代码 → (搜岗位用的地点名, 默认币种)
COUNTRIES = {
    "SG": ("Singapore", "SGD"), "US": ("United States", "USD"), "IN": ("India", "INR"),
    "CA": ("Canada", "CAD"), "GB": ("United Kingdom", "GBP"), "MY": ("Malaysia", "MYR"),
    "AU": ("Australia", "AUD"), "NZ": ("New Zealand", "NZD"), "HK": ("Hong Kong", "HKD"),
    "CN": ("China", "RMB"), "JP": ("Japan", "JPY"), "AE": ("United Arab Emirates", "AED"),
    "DE": ("Germany", "EUR"), "NL": ("Netherlands", "EUR"), "FR": ("France", "EUR"),
    "IE": ("Ireland", "EUR"), "ES": ("Spain", "EUR"), "IT": ("Italy", "EUR"), "CH": ("Switzerland", "CHF"),
}


def home_country(cfg) -> str:
    return str((cfg.raw.get("home_country") if cfg is not None else "") or "").upper()


def default_location(cfg) -> str:
    """没填地点时拿去搜岗位的地点：所在国家；不知道就新加坡（本机版的老行为）。"""
    return COUNTRIES.get(home_country(cfg), ("Singapore", ""))[0]


def default_currency(cfg) -> str:
    return COUNTRIES.get(home_country(cfg), ("", "SGD"))[1]


def singapore_market(cfg, prefs: dict[str, Any] | None = None) -> bool:
    """MyCareersFuture 的岗位与薪资只有新加坡：偏好地点里有新加坡才算；没填地点就看所在国家。"""
    from joblander.targets import _loc_words
    if prefs is None:
        from joblander.sourcing import load_prefs
        prefs = load_prefs(cfg)
    locs = [w for w in (_loc_words(l) for l in prefs.get("locations") or []) if w]
    if locs:
        return any("singapore" in w for w in locs)
    return home_country(cfg) in ("", "SG")

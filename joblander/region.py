"""用户所在地：按国家给默认值，别把新加坡当成所有人的默认。

国家来自网关（登录 IP 离线推算，经 x-joblander-country 头转来，存进 config 的 home_country）；
本机版没有网关，home_country 为空，一切照旧按新加坡。用户自己填的地点偏好永远优先。
"""

from __future__ import annotations

from typing import Any

# ISO 国家代码 → 搜岗位用的地点名（LinkedIn 认英文国家名）。以前只列了 19 个，名单外的国家（如罗马尼亚）
# 没填地点时就退回「新加坡」去搜，推来的全是地点不对的岗——所以这里是全量。
COUNTRY_NAMES = {
    "AF": "Afghanistan", "AL": "Albania", "DZ": "Algeria", "AD": "Andorra", "AO": "Angola",
    "AR": "Argentina", "AM": "Armenia", "AU": "Australia", "AT": "Austria", "AZ": "Azerbaijan",
    "BS": "Bahamas", "BH": "Bahrain", "BD": "Bangladesh", "BB": "Barbados", "BY": "Belarus",
    "BE": "Belgium", "BZ": "Belize", "BJ": "Benin", "BT": "Bhutan", "BO": "Bolivia",
    "BA": "Bosnia and Herzegovina", "BW": "Botswana", "BR": "Brazil", "BN": "Brunei", "BG": "Bulgaria",
    "BF": "Burkina Faso", "BI": "Burundi", "KH": "Cambodia", "CM": "Cameroon", "CA": "Canada",
    "CV": "Cape Verde", "CF": "Central African Republic", "TD": "Chad", "CL": "Chile", "CN": "China",
    "CO": "Colombia", "KM": "Comoros", "CG": "Congo", "CD": "Democratic Republic of the Congo", "CR": "Costa Rica",
    "CI": "Ivory Coast", "HR": "Croatia", "CU": "Cuba", "CY": "Cyprus", "CZ": "Czechia",
    "DK": "Denmark", "DJ": "Djibouti", "DM": "Dominica", "DO": "Dominican Republic", "EC": "Ecuador",
    "EG": "Egypt", "SV": "El Salvador", "GQ": "Equatorial Guinea", "ER": "Eritrea", "EE": "Estonia",
    "SZ": "Eswatini", "ET": "Ethiopia", "FJ": "Fiji", "FI": "Finland", "FR": "France",
    "GA": "Gabon", "GM": "Gambia", "GE": "Georgia", "DE": "Germany", "GH": "Ghana",
    "GR": "Greece", "GD": "Grenada", "GT": "Guatemala", "GN": "Guinea", "GW": "Guinea-Bissau",
    "GY": "Guyana", "HT": "Haiti", "HN": "Honduras", "HK": "Hong Kong", "HU": "Hungary",
    "IS": "Iceland", "IN": "India", "ID": "Indonesia", "IR": "Iran", "IQ": "Iraq",
    "IE": "Ireland", "IL": "Israel", "IT": "Italy", "JM": "Jamaica", "JP": "Japan",
    "JO": "Jordan", "KZ": "Kazakhstan", "KE": "Kenya", "KI": "Kiribati", "KW": "Kuwait",
    "KG": "Kyrgyzstan", "LA": "Laos", "LV": "Latvia", "LB": "Lebanon", "LS": "Lesotho",
    "LR": "Liberia", "LY": "Libya", "LI": "Liechtenstein", "LT": "Lithuania", "LU": "Luxembourg",
    "MO": "Macau", "MG": "Madagascar", "MW": "Malawi", "MY": "Malaysia", "MV": "Maldives",
    "ML": "Mali", "MT": "Malta", "MH": "Marshall Islands", "MR": "Mauritania", "MU": "Mauritius",
    "MX": "Mexico", "FM": "Micronesia", "MD": "Moldova", "MC": "Monaco", "MN": "Mongolia",
    "ME": "Montenegro", "MA": "Morocco", "MZ": "Mozambique", "MM": "Myanmar", "NA": "Namibia",
    "NR": "Nauru", "NP": "Nepal", "NL": "Netherlands", "NZ": "New Zealand", "NI": "Nicaragua",
    "NE": "Niger", "NG": "Nigeria", "KP": "North Korea", "MK": "North Macedonia", "NO": "Norway",
    "OM": "Oman", "PK": "Pakistan", "PW": "Palau", "PS": "Palestine", "PA": "Panama",
    "PG": "Papua New Guinea", "PY": "Paraguay", "PE": "Peru", "PH": "Philippines", "PL": "Poland",
    "PT": "Portugal", "PR": "Puerto Rico", "QA": "Qatar", "RO": "Romania", "RU": "Russia",
    "RW": "Rwanda", "KN": "Saint Kitts and Nevis", "LC": "Saint Lucia", "VC": "Saint Vincent and the Grenadines", "WS": "Samoa",
    "SM": "San Marino", "ST": "Sao Tome and Principe", "SA": "Saudi Arabia", "SN": "Senegal", "RS": "Serbia",
    "SC": "Seychelles", "SL": "Sierra Leone", "SG": "Singapore", "SK": "Slovakia", "SI": "Slovenia",
    "SB": "Solomon Islands", "SO": "Somalia", "ZA": "South Africa", "KR": "South Korea", "SS": "South Sudan",
    "ES": "Spain", "LK": "Sri Lanka", "SD": "Sudan", "SR": "Suriname", "SE": "Sweden",
    "CH": "Switzerland", "SY": "Syria", "TW": "Taiwan", "TJ": "Tajikistan", "TZ": "Tanzania",
    "TH": "Thailand", "TL": "Timor-Leste", "TG": "Togo", "TO": "Tonga", "TT": "Trinidad and Tobago",
    "TN": "Tunisia", "TR": "Turkey", "TM": "Turkmenistan", "TV": "Tuvalu", "UG": "Uganda",
    "UA": "Ukraine", "AE": "United Arab Emirates", "GB": "United Kingdom", "US": "United States", "UY": "Uruguay",
    "UZ": "Uzbekistan", "VU": "Vanuatu", "VA": "Vatican City", "VE": "Venezuela", "VN": "Vietnam",
    "YE": "Yemen", "ZM": "Zambia", "ZW": "Zimbabwe", "XK": "Kosovo"
}
# 国家 → 默认币种（只列汇率表里有的；其余默认 USD）
CURRENCIES = {"SG": "SGD", "US": "USD", "IN": "INR", "CA": "CAD", "GB": "GBP", "MY": "MYR", "AU": "AUD",
              "NZ": "NZD", "HK": "HKD", "CN": "RMB", "JP": "JPY", "AE": "AED", "CH": "CHF",
              **{c: "EUR" for c in ("DE", "NL", "FR", "IE", "ES", "IT", "AT", "BE", "PT", "FI", "GR", "LU", "SK",
                                    "SI", "EE", "LV", "LT", "MT", "CY", "HR")}}


def home_country(cfg) -> str:
    return str((cfg.raw.get("home_country") if cfg is not None else "") or "").upper()


def default_location(cfg) -> str:
    """没填地点时拿去搜岗位的地点：所在国家；完全不知道国家（本机版）才用新加坡。"""
    c = home_country(cfg)
    return COUNTRY_NAMES.get(c, "Singapore") if c else "Singapore"


def default_currency(cfg) -> str:
    c = home_country(cfg)
    return CURRENCIES.get(c, "USD") if c else "SGD"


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

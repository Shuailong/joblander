"""按用户所在地适配：别把新加坡当成所有人的默认。"""

import pytest

from joblander.config import Config


def _cfg(tmp_path, home=None, locations=None):
    import yaml
    ws = tmp_path / "ws"
    (ws / "02-targets").mkdir(parents=True)
    if locations is not None:
        (ws / "02-targets" / "sourcing-prefs.yaml").write_text(
            yaml.safe_dump({"keywords": ["Product Manager"], "locations": locations}), encoding="utf-8")
    raw = {"workspace_dir": str(ws), "sentinel": {"rules": []}}
    if home:
        raw["home_country"] = home
    return Config(raw=raw, path=tmp_path / "c.yaml")


@pytest.mark.parametrize("home,locs,sg", [
    (None, None, True),                    # 本机版老行为
    ("US", None, False), ("SG", None, True),
    ("US", ["Singapore"], True),           # 填了的地点优先
    ("SG", ["Bengaluru"], False),
    (None, ["新加坡", "Remote"], True),
])
def test_singapore_market(tmp_path, home, locs, sg):
    from joblander.region import singapore_market
    assert singapore_market(_cfg(tmp_path, home, locs)) is sg


def test_defaults_follow_home_country(tmp_path):
    from joblander.region import default_currency, default_location
    c0 = _cfg(tmp_path / "a")
    assert (default_location(c0), default_currency(c0)) == ("Singapore", "SGD")
    c = _cfg(tmp_path / "b", "IN")
    assert (default_location(c), default_currency(c)) == ("India", "INR")


def test_mcf_skipped_outside_singapore_and_linkedin_uses_home_country(tmp_path, monkeypatch):
    from joblander import sourcing
    calls = {"mcf": 0, "li": []}
    monkeypatch.setattr(sourcing, "mcf_search", lambda *a, **k: calls.__setitem__("mcf", calls["mcf"] + 1) or [])
    monkeypatch.setattr(sourcing, "linkedin_search", lambda kw, loc, **k: calls["li"].append(loc) or [])
    cfg = _cfg(tmp_path, "US", [])
    assert sourcing.source_mcf(cfg, None) == [] and calls["mcf"] == 0
    sourcing.source_linkedin(cfg, None)
    assert calls["li"] == ["United States"]
    cfg2 = _cfg(tmp_path / "b", "US", ["Singapore"])
    sourcing.source_mcf(cfg2, None)
    assert calls["mcf"] == 1                                  # 填了新加坡就照搜


def test_search_links_and_comp_report_respect_market(tmp_path):
    from joblander.compensation import build_comp_report
    from joblander.sourcing import search_links
    links = search_links({"keywords": ["PM"]}, "India", mcf=False)
    assert len(links) == 1 and "location=India" in links[0]["url"]
    with pytest.raises(ValueError, match="只有新加坡"):
        build_comp_report(_cfg(tmp_path, "US", ["Austin"]), None, keywords=["PM"])


def test_new_currencies_convert_even_with_old_fx_table():
    from joblander.analyst import _fx, to_sgd
    fx = _fx({"fx": {"SGD": 1.0, "USD": 1.30}})              # 老配置里没有 INR
    assert fx["USD"] == 1.30 and to_sgd(1_000_000, "INR", fx) == pytest.approx(15600)


def test_home_country_header_saved_once_in_cloud(tmp_path, monkeypatch):
    from tests.test_cloud_ui import _client
    c = _client(tmp_path, monkeypatch, cloud=True)
    from joblander.web import app as A
    cfg = A.load_config()
    c.get("/sourcing", headers={"x-joblander-country": "in"})
    assert cfg.raw.get("home_country") == "IN"
    c.get("/sourcing", headers={"x-joblander-country": "US"})   # 只记第一次
    assert cfg.raw.get("home_country") == "IN"
    html = c.get("/sourcing").text
    assert "MyCareersFuture" in html                          # 没填地点 + 在印度：MCF 显示为不适用
    assert "所以不搜" in html or "so it's skipped" in html


def test_countries_outside_old_list_get_their_own_location(tmp_path):
    from joblander.region import default_currency, default_location
    c = _cfg(tmp_path, "RO")
    assert default_location(c) == "Romania" and default_currency(c) == "USD"   # 以前退回到新加坡
    assert default_currency(_cfg(tmp_path / "pt", "PT")) == "EUR"


def test_linkedin_searches_first_two_locations(tmp_path, monkeypatch):
    from joblander import sourcing
    seen = []
    monkeypatch.setattr(sourcing, "linkedin_search", lambda kw, loc, **k: seen.append(loc) or [])
    sourcing.source_linkedin(_cfg(tmp_path, "IN", ["Bengaluru", "Hyderabad", "Pune"]), None)
    assert seen == ["Bengaluru", "Hyderabad"]


def test_reject_reasons_feed_scoring_prompt(tmp_path):
    from joblander import sourcing
    cfg = _cfg(tmp_path, "US", ["Austin"])
    assert sourcing.reject_hint(cfg) == ""
    for r in ("location", "location", "seniority", "batch: low-fit/noise"):
        sourcing.note_reject(cfg, r)
    assert sourcing.reject_hint(cfg) == "\n他最近否决的原因：地点不对 2 次、级别不对 1 次"
    prompts = []

    class L:
        def generate(self, prompt, system=None, json_mode=False, effort=None):
            prompts.append((prompt, system)); return '{"fit": 2, "why": "x"}'
    sourcing.assess_fit(cfg, L(), {"company": "A", "position": "PM", "location": "Bucharest, Romania"})
    assert "地点不对 2 次" in prompts[0][0] and "地点不符" in prompts[0][1]

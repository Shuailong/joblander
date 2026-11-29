"""自带 OpenAI key（BYOK）：存得安全、用得对、出错时说清楚是谁的问题。外部依赖（OpenAI、KMS）全部 mock。"""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from gw.byok import ByokError, FakeCipher, KeyRing, validate
from gw.meter import BYOK_FREE_SEARCHES, create_meter_app
from gw.store import Store
from gw.web import create_web_app, make_session

from test_gateway import PRICES, SETTINGS, _fly, _openai, _upstream

OWN = "sk-proj-" + "A" * 40 + "wxyz"
OK = {"Origin": "https://app.test"}


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "gw.sqlite"))


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _models(status_by_key: dict):
    """假 OpenAI /v1/models/{m}：按 key 回状态码；记下问过谁。"""
    seen = []

    def handler(req: httpx.Request):
        key = req.headers["authorization"].removeprefix("Bearer ")
        seen.append((key, req.url.path))
        return httpx.Response(status_by_key.get(key, 401), json={})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _web(store, email, models_http):
    from dataclasses import replace
    s = replace(SETTINGS, byok_cipher=FakeCipher(), byok_http=models_http, byok_models=["m-pro"])
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    c.cookies.set("jl_session", make_session("s", email))
    from gw.pages import PRIVACY_VERSION
    store.consent(email, PRIVACY_VERSION)
    return c


# ---------- 存：只存密文、绑定账户、网关不回明文 ----------

def test_save_verifies_encrypts_and_never_echoes_key(store):
    store.create("a@x.com", 2.0)
    http, seen = _models({OWN: 200})
    c = _web(store, "a@x.com", http)
    r = c.post("/_gw/byok", data={"key": OWN}, headers=OK, follow_redirects=True)
    assert "已保存并验证通过" in r.text and OWN not in r.text and "wxyz" in r.text
    assert seen == [(OWN, "/v1/models/m-pro")]                   # 存之前问过 OpenAI
    row = store.byok_get("a@x.com")
    assert row["status"] == "active" and row["last4"] == "wxyz"
    assert OWN not in row["ciphertext"] and OWN not in json.dumps(store.export("a@x.com"))
    # 密文绑在这个账户上：搬到别人名下解不开
    assert run(FakeCipher().decrypt(row["ciphertext"], "a@x.com")) == OWN
    with pytest.raises(RuntimeError):
        run(FakeCipher().decrypt(row["ciphertext"], "b@x.com"))
    me = c.get("/_gw/me").json()
    assert me["byok"] == {"status": "active", "last4": "wxyz"} and OWN not in json.dumps(me)
    page = c.get("/_gw/byok")
    assert page.headers["cache-control"] == "no-store"
    # no-referrer 会让浏览器的表单提交带 Origin: null → 被自己的同源检查拒（线上踩过）
    assert page.headers["referrer-policy"] == "same-origin"


def test_save_rejects_bad_keys_and_cross_origin(store):
    store.create("a@x.com", 2.0)
    http, _ = _models({OWN: 200, "sk-" + "n" * 30: 404})
    c = _web(store, "a@x.com", http)
    assert c.post("/_gw/byok", data={"key": OWN}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/_gw/byok", data={"key": OWN}).status_code == 403            # 缺 Origin 也不收
    assert "不是 OpenAI 的 API key" in c.post("/_gw/byok", data={"key": "hello"}, headers=OK, follow_redirects=True).text
    assert "无效或已过期" in c.post("/_gw/byok", data={"key": "sk-" + "x" * 30}, headers=OK, follow_redirects=True).text
    assert "m-pro" in c.post("/_gw/byok", data={"key": "sk-" + "n" * 30}, headers=OK, follow_redirects=True).text
    assert store.byok_get("a@x.com") is None


def test_save_is_rate_limited(store):
    store.create("a@x.com", 2.0)
    http, seen = _models({})
    c = _web(store, "a@x.com", http)
    for _ in range(10):
        c.post("/_gw/byok", data={"key": "sk-" + "x" * 30}, headers=OK)
    r = c.post("/_gw/byok", data={"key": "sk-" + "x" * 30}, headers=OK, follow_redirects=True)
    assert "试得太频繁" in r.text and len(seen) == 10


def test_reenable_only_after_quota(store):
    store.create("a@x.com", 2.0)
    http, _ = _models({OWN: 200})
    c = _web(store, "a@x.com", http)
    c.post("/_gw/byok", data={"key": OWN}, headers=OK)
    store.byok_mark("a@x.com", "invalid")
    c.post("/_gw/byok/reenable", headers=OK)
    assert store.byok_get("a@x.com")["status"] == "invalid"          # 失效的 key 只能换，不能「重新启用」
    store.byok_set("a@x.com", store.byok_get("a@x.com")["ciphertext"], "wxyz")
    store.byok_mark("a@x.com", "quota")
    assert "重新启用" in c.get("/_gw/byok").text
    c.post("/_gw/byok/reenable", headers=OK)
    assert store.byok_get("a@x.com")["status"] == "active"


def test_delete_and_account_deletion_remove_key(store):
    store.create("a@x.com", 2.0)
    http, _ = _models({OWN: 200})
    c = _web(store, "a@x.com", http)
    c.post("/_gw/byok", data={"key": OWN}, headers=OK)
    c.post("/_gw/byok/delete", headers=OK)
    assert store.byok_get("a@x.com") is None
    store.byok_set("a@x.com", "ct", "wxyz")
    store.delete_user("a@x.com")
    assert store.byok_get("a@x.com") is None


def test_byok_hidden_without_kms(store):
    store.create("a@x.com", 2.0)
    c = TestClient(create_web_app(SETTINGS, store, _fly([]), _upstream([])), base_url="https://app.test")
    c.cookies.set("jl_session", make_session("s", "a@x.com"))
    from gw.pages import PRIVACY_VERSION
    store.consent("a@x.com", PRIVACY_VERSION)
    assert c.get("/_gw/byok").status_code == 404
    assert "byok" not in c.get("/_gw/me").json()


def test_validate_accepts_restricted_key_without_models_permission():
    http, _ = _models({OWN: 403})
    run(validate(http, OWN, ["m-pro"]))                     # 403 = 受限 key 没开 Models: read，放行
    with pytest.raises(ByokError):
        run(validate(http, "sk-short", ["m-pro"]))


# ---------- 用：计量换成他的 key、不扣额度 ----------

def _meter(store, seen, **kw):
    ring = KeyRing(store, FakeCipher())
    return TestClient(create_meter_app(store, "sk-PLATFORM", PRICES,
                                       httpx.AsyncClient(transport=httpx.MockTransport(_openai(seen))),
                                       byok=ring, **kw))


def _own(store, email="a@x.com"):
    store.byok_set(email, run(FakeCipher().encrypt(OWN, email)), "wxyz")


def test_meter_uses_own_key_ignores_balance_and_budget(store):
    _, key = store.create("a@x.com", 0.0)                   # 余额 0：没 BYOK 会被拒
    _own(store)
    seen: list = []
    client = _meter(store, seen, monthly_budget_usd=0.000001)
    store.charge("b@x.com", "m-pro", 0, 0, 5.0)              # 平台预算早就超了
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                    json={"model": "m-pro", "stream": True, "messages": []})
    assert r.status_code == 200 and seen[0]["auth"] == f"Bearer {OWN}"
    u = store.get("a@x.com")
    assert u.spent_usd == 0                                  # 他付给 OpenAI，不扣我们的额度
    rows = store.db.execute("SELECT prompt_tokens, cost_usd, note FROM usage WHERE email='a@x.com'").fetchall()
    assert [tuple(r) for r in rows] == [(1000000, 0.0, "byok")]


def test_meter_other_users_still_use_platform_key(store):
    _, key = store.create("b@x.com", 5.0)
    _own(store, "a@x.com")
    seen: list = []
    _meter(store, seen).post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                             json={"model": "m-pro"})
    assert seen[0]["auth"] == "Bearer sk-PLATFORM"


@pytest.mark.parametrize("status,body,state", [
    (401, {"error": {"code": "invalid_api_key"}}, "invalid"),
    (429, {"error": {"code": "insufficient_quota"}}, "quota"),
])
def test_meter_own_key_failure_marks_and_notifies_user_not_operator(store, status, body, state):
    _, key = store.create("a@x.com", 5.0)                    # 有余额也不悄悄改扣平台
    _own(store)
    calls, told, alerts = [], [], []

    def handler(req):
        calls.append(req.headers["authorization"])
        return httpx.Response(status, json=body)

    async def on_byok(email, st):
        told.append((email, st))

    async def on_error(st, kind):
        alerts.append(kind)
    client = TestClient(create_meter_app(store, "sk-PLATFORM", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                                         byok=KeyRing(store, FakeCipher()), on_byok=on_byok, on_error=on_error))
    for _ in range(2):
        r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                        json={"model": "m-pro", "stream": True})
    assert calls == [f"Bearer {OWN}"]                         # 第二次不再打 OpenAI，也没改用平台 key
    assert r.status_code == 400 and r.json()["error"]["type"] == f"byok_{state}"
    assert store.byok_get("a@x.com")["status"] == state and store.get("a@x.com").spent_usd == 0
    assert told == [("a@x.com", state)] and alerts == []    # 只通知本人一次；运营者不收告警
    kinds = [r["kind"] for r in store.db.execute("SELECT kind FROM ai_errors")]
    assert kinds and all(k.startswith("byok:") for k in kinds)


def test_meter_byok_error_reaches_engine_as_clear_message(store):
    _, key = store.create("a@x.com", 5.0)
    _own(store)
    client = TestClient(create_meter_app(
        store, "sk-PLATFORM", PRICES,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={}))),
        byok=KeyRing(store, FakeCipher())))
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json={"model": "m-pro"})
    assert r.status_code == 400 and r.json()["error"]["type"] == "byok_invalid"
    import pathlib
    import sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
    import io
    import urllib.error

    from joblander.llm import RateLimited, _http_error
    e = _http_error(urllib.error.HTTPError("u", 400, "x", {}, io.BytesIO(r.content)))
    assert "自带的 OpenAI API key" in str(e) and not isinstance(e, RateLimited)


def test_meter_kms_outage_does_not_fall_back_to_platform(store):
    _, key = store.create("a@x.com", 5.0)
    store.byok_set("a@x.com", "garbage", "wxyz")
    seen: list = []
    r = _meter(store, seen).post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                 json={"model": "m-pro"})
    assert r.status_code == 503 and seen == []


def test_search_free_quota_for_byok_users_without_balance(store):
    _, key = store.create("a@x.com", 0.0)
    _own(store)

    def tavily(req):
        return httpx.Response(200, json={"results": [{"title": "t", "url": "u", "content": "c"}]})
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(tavily)),
                                         tavily_key="tv", byok=KeyRing(store, FakeCipher())))
    h = {"Authorization": f"Bearer {key}"}
    for _ in range(BYOK_FREE_SEARCHES):
        assert client.post("/v1/search", headers=h, json={"query": "q"}).status_code == 200
    assert client.post("/v1/search", headers=h, json={"query": "q"}).status_code == 400
    assert store.get("a@x.com").spent_usd == 0
    store.byok_delete("a@x.com")                             # 没有 BYOK：余额 0 照旧拒
    _, key2 = store.create("c@x.com", 0.0)
    assert client.post("/v1/search", headers={"Authorization": f"Bearer {key2}"}, json={"query": "q"}).status_code == 400


def test_contact_email_and_service_restored_mail(store):
    from dataclasses import replace

    from gw.notify import render_user
    store.create("a@x.com", 2.0)
    s = replace(SETTINGS, contact_email="dev@x.com")
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    c.cookies.set("jl_session", make_session("s", "a@x.com"))
    from gw.pages import PRIVACY_VERSION
    store.consent("a@x.com", PRIVACY_VERSION)
    assert c.get("/_gw/me").json()["contact"] == "dev@x.com"
    for lg in ("zh", "en", None):
        subject, body = render_user("service_restored", lg, email="a@x.com", days=7)
        assert subject and "{" not in body

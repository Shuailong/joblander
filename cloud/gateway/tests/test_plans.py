"""订阅（试用 + 按月订阅 + Stripe 自动开通）：谁能用 AI、钱到了能不能自动开通、乱序与重发、到期怎么提示。"""

import hashlib
import hmac
import json
import time
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from gw import plans
from gw.byok import FakeCipher, KeyRing
from gw.meter import create_meter_app
from gw.store import Store
from gw.web import create_web_app, make_pay_ref, make_session

from test_gateway import PRICES, SETTINGS, _fly, _openai, _upstream

LINKS = {"pro": "https://buy.stripe.com/pro", "byok": "https://buy.stripe.com/byok", "founding": "https://buy.stripe.com/f"}
SUB = {"admins": {"boss@x.com"}, "fair_use_usd": 10.0, "search_daily": 3}
SECRET = "whsec_test"


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "gw.sqlite"))


def _meter(store, seen, **kw):
    return TestClient(create_meter_app(store, "sk-PLATFORM", PRICES,
                                       httpx.AsyncClient(transport=httpx.MockTransport(_openai(seen))),
                                       subscription=SUB, byok=KeyRing(store, FakeCipher()), **kw))


def _chat(client, key):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "m-pro", "messages": []})


# ---------- 谁能用 AI ----------

def test_new_user_gets_trial_and_can_use_ai_without_credit(store):
    _, key = store.create("a@x.com", 0.0, trial_days=7)       # 没有额度也能用：订阅模式不看余额
    seen: list = []
    assert _chat(_meter(store, seen), key).status_code == 200 and seen


def test_expired_trial_is_refused_with_plan_required(store):
    _, key = store.create("a@x.com", 5.0, trial_days=-1)
    seen: list = []
    r = _chat(_meter(store, seen), key)
    assert r.status_code == 400 and r.json()["error"]["type"] == "plan_required" and seen == []
    # 引擎直接说清楚，不重试
    import io
    import pathlib
    import sys
    import urllib.error
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
    from joblander.llm import RateLimited, _http_error
    e = _http_error(urllib.error.HTTPError("u", 400, "x", {}, io.BytesIO(r.content)))
    assert "试用已结束" in str(e) and not isinstance(e, RateLimited)


def test_paid_plan_works_after_trial_and_lapses_after_grace(store):
    _, key = store.create("a@x.com", 0.0, trial_days=-1)
    store.set_plan("a@x.com", "pro", time.time() + 86400)
    seen: list = []
    client = _meter(store, seen)
    assert _chat(client, key).status_code == 200
    store.set_plan("a@x.com", "pro", time.time() - 86400)            # 续费晚一天：宽限期内照常
    assert _chat(client, key).status_code == 200
    store.set_plan("a@x.com", "pro", time.time() - plans.GRACE_S - 1)
    assert _chat(client, key).json()["error"]["type"] == "plan_required"


def test_byok_plan_needs_own_key_and_is_unlimited(store):
    _, key = store.create("a@x.com", 0.0, trial_days=-1)
    store.set_plan("a@x.com", "byok", time.time() + 86400)
    seen: list = []
    client = _meter(store, seen)
    assert _chat(client, key).json()["error"]["type"] == "byok_required" and seen == []
    store.byok_set("a@x.com", __import__("asyncio").new_event_loop().run_until_complete(
        FakeCipher().encrypt("sk-own-" + "x" * 30, "a@x.com")), "xxxx")
    store.charge("a@x.com", "m-pro", 0, 0, 50.0)                      # 远超合理用量：自带 key 不受限
    assert _chat(client, key).status_code == 200 and seen[-1]["auth"] == "Bearer sk-own-" + "x" * 30


def test_fair_use_cap_on_platform_ai(store):
    _, key = store.create("a@x.com", 0.0)
    store.charge("a@x.com", "m-pro", 0, 0, 10.0)
    seen: list = []
    assert _chat(_meter(store, seen), key).json()["error"]["type"] == "fair_use" and seen == []


def test_admin_always_allowed(store):
    _, key = store.create("boss@x.com", 0.0, trial_days=-1)
    store.charge("boss@x.com", "m-pro", 0, 0, 99.0)
    seen: list = []
    assert _chat(_meter(store, seen), key).status_code == 200


def test_search_daily_cap(store):
    _, key = store.create("a@x.com", 0.0)

    def tavily(req):
        return httpx.Response(200, json={"results": []})
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(tavily)),
                                         tavily_key="tv", subscription=SUB))
    h = {"Authorization": f"Bearer {key}"}
    for _ in range(3):
        assert client.post("/v1/search", headers=h, json={"query": "q"}).status_code == 200
    assert client.post("/v1/search", headers=h, json={"query": "q"}).json()["error"]["type"] == "search_daily"


def test_trial_start_backfills_only_old_users(store):
    store.create("new@x.com", 0.0, trial_days=7)
    store.db.execute("INSERT INTO users (email, gateway_token, meter_key_hash, created_at) VALUES ('old@x.com','t','h',0)")
    until = time.time() + 7 * 86400
    assert store.start_trials(until) == 1
    assert store.get("old@x.com").trial_until == pytest.approx(until)


# ---------- Stripe ----------

def _signed(event: dict, secret=SECRET, t=None):
    body = json.dumps(event).encode()
    t = int(t or time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"stripe-signature": f"t={t},v1={sig}", "content-type": "application/json"}


def _web(store, queued=None):
    s = replace(SETTINGS, stripe_links=LINKS, stripe_webhook_secret=SECRET, stripe_portal="https://billing.stripe.com/p/x",
                mail_from="j <j@x.com>")
    return TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")


def test_webhook_rejects_bad_signature_and_old_timestamp(store):
    c = _web(store)
    body, h = _signed({"id": "evt_1", "type": "invoice.paid"}, secret="wrong")
    assert c.post("/_gw/stripe/webhook", content=body, headers=h).status_code == 400
    body, h = _signed({"id": "evt_1", "type": "invoice.paid"}, t=time.time() - 3600)
    assert c.post("/_gw/stripe/webhook", content=body, headers=h).status_code == 400


def test_checkout_then_renewal_then_cancel(store):
    store.create("a@x.com", 0.0)
    c = _web(store)
    ref = make_pay_ref("s", "a@x.com")
    checkout = {"id": "evt_c", "type": "checkout.session.completed", "data": {"object": {
        "mode": "subscription", "client_reference_id": ref, "customer": "cus_1", "subscription": "sub_1",
        "amount_total": 500}}}
    body, h = _signed(checkout)
    assert c.post("/_gw/stripe/webhook", content=body, headers=h).status_code == 200
    u = store.get("a@x.com")
    assert (u.plan, u.stripe_customer, u.stripe_sub) == ("founding", "cus_1", "sub_1") and u.plan_until > time.time() + 30 * 86400
    assert c.post("/_gw/stripe/webhook", content=body, headers=h).status_code == 200      # 重发：不重复处理
    assert store.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
    assert store.db.execute("SELECT COUNT(*) FROM mail_queue WHERE kind='subscribed'").fetchone()[0] == 1

    end = time.time() + 62 * 86400
    body, h = _signed({"id": "evt_i", "type": "invoice.paid", "data": {"object": {
        "subscription": "sub_1", "amount_paid": 500, "lines": {"data": [{"period": {"end": end}}]}}}})
    c.post("/_gw/stripe/webhook", content=body, headers=h)
    assert store.get("a@x.com").plan_until == pytest.approx(end)

    body, h = _signed({"id": "evt_d", "type": "customer.subscription.deleted", "data": {"object": {"id": "sub_1"}}})
    c.post("/_gw/stripe/webhook", content=body, headers=h)
    assert plans.access(store.get("a@x.com"), set(), now=time.time() + plans.GRACE_S + 1).state == "trial" or \
        store.get("a@x.com").plan_until <= time.time() + 1


def test_invoice_before_checkout_is_applied_later(store):
    store.create("a@x.com", 0.0)
    c = _web(store)
    end = time.time() + 30 * 86400                                   # 发票账期比「现在 + 31 天」短：以发票为准
    body, h = _signed({"id": "evt_i", "type": "invoice.paid", "data": {"object": {
        "subscription": "sub_9", "amount_paid": 1200, "lines": {"data": [{"period": {"end": end}}]}}}})
    c.post("/_gw/stripe/webhook", content=body, headers=h)
    body, h = _signed({"id": "evt_c", "type": "checkout.session.completed", "data": {"object": {
        "mode": "subscription", "client_reference_id": "", "customer_details": {"email": "A@x.com"},
        "customer": "cus_9", "subscription": "sub_9", "amount_total": 1200}}})
    c.post("/_gw/stripe/webhook", content=body, headers=h)
    u = store.get("a@x.com")
    assert u.plan == "pro" and u.plan_until == pytest.approx(end)


# ---------- 应用里看到的 ----------

def test_me_shows_plan_links_and_hides_credit_pack(store):
    store.create("a@x.com", 2.0)
    c = _web(store)
    c.cookies.set("jl_session", make_session("s", "a@x.com"))
    from gw.pages import PRIVACY_VERSION
    store.consent("a@x.com", PRIVACY_VERSION)
    me = c.get("/_gw/me").json()
    p = me["plan"]
    assert p["state"] == "trial" and p["days_left"] == 7 and "pay" not in me and me["low"] is False
    ref = make_pay_ref("s", "a@x.com")
    assert p["links"]["pro"] == f"{LINKS['pro']}?client_reference_id={ref}" and "a@x.com" not in json.dumps(p["links"])
    assert p["prices"] == {"pro": "$12", "byok": "$9", "founding": "$5"} and p["portal"] == ""
    for i in range(20):                                               # 创始名额满了就不再给链接
        store.create(f"f{i}@x.com", 0.0)
        store.set_plan(f"f{i}@x.com", "founding", time.time() + 86400)
    assert "founding" not in c.get("/_gw/me").json()["plan"]["links"]


def test_trial_reminders_once_each(store):
    store.create("a@x.com", 0.0, trial_days=1)                         # 剩 1 天：提醒「快到期」
    store.create("b@x.com", 0.0, trial_days=-0.5)                      # 半天前到期：提醒「已结束」
    store.create("c@x.com", 0.0, trial_days=-1)
    store.set_plan("c@x.com", "pro", time.time() + 86400)              # 订了的人不提醒
    c = _web(store)
    c.post("/_gw/cron")
    store.set_kv("trial_mail_hour", "")
    c.post("/_gw/cron")
    kinds = sorted(tuple(r) for r in store.db.execute("SELECT to_email, kind FROM mail_queue"))
    assert kinds == [("a@x.com", "trial_ending"), ("b@x.com", "trial_ended")]


def test_tax_on_top_and_new_invoice_shape(store):
    """Managed Payments 在价格外加税：按小计认套餐；新版 API 的发票把订阅号放在 parent.subscription_details 里。"""
    store.create("a@x.com", 0.0)
    c = _web(store)
    body, h = _signed({"id": "evt_c2", "type": "checkout.session.completed", "data": {"object": {
        "mode": "subscription", "client_reference_id": make_pay_ref("s", "a@x.com"), "customer": "cus_2",
        "subscription": "sub_2", "amount_subtotal": 900, "amount_total": 981}}})
    c.post("/_gw/stripe/webhook", content=body, headers=h)
    assert store.get("a@x.com").plan == "byok"
    end = time.time() + 70 * 86400
    body, h = _signed({"id": "evt_i2", "type": "invoice.paid", "data": {"object": {
        "parent": {"subscription_details": {"subscription": "sub_2"}}, "subtotal": 900, "amount_paid": 981,
        "lines": {"data": [{"period": {"end": end}}]}}}})
    c.post("/_gw/stripe/webhook", content=body, headers=h)
    u = store.get("a@x.com")
    assert u.plan == "byok" and u.plan_until == pytest.approx(end)

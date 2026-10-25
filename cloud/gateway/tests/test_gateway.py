"""网关回归：钱（计量/额度）、隔离（口令/会话）、开通流程。外部依赖（OpenAI、Fly、Google）全部 mock。"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from gw.flyapi import Fly
from gw.meter import create_meter_app
from gw.store import Store
from gw.web import Settings, create_web_app, make_session, read_session

PRICES = {"m-pro": {"input": 2.0, "output": 8.0}}


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "gw.sqlite"))


# ---------- 计量 ----------

def _openai(captured: list):
    def handler(req: httpx.Request):
        body = json.loads(req.content)
        captured.append({"auth": req.headers["authorization"], "body": body})
        if body.get("stream"):
            sse = (b'data: {"choices":[{"delta":{"content":"hi"}}],"usage":null}\n\n'
                   b'data: {"choices":[],"usage":{"prompt_tokens":1000000,"completion_tokens":500000}}\n\n'
                   b"data: [DONE]\n\n")
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 10}})
    return handler


def test_meter_charges_stream_usage_and_hides_real_key(store):
    user, key = store.create("a@x.com", 10.0)
    seen: list = []
    client = TestClient(create_meter_app(store, "sk-REAL", PRICES,
                                         httpx.AsyncClient(transport=httpx.MockTransport(_openai(seen)))))
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                    json={"model": "m-pro", "stream": True, "messages": []})
    assert r.status_code == 200 and '"content":"hi"' in r.text
    assert seen[0]["auth"] == "Bearer sk-REAL"                     # 真 key 只在网关
    assert seen[0]["body"]["stream_options"] == {"include_usage": True}
    # 1M 输入 × $2 + 0.5M 输出 × $8 = $6
    assert store.get("a@x.com").spent_usd == pytest.approx(6.0)


def test_meter_refuses_when_balance_exhausted(store):
    _, key = store.create("a@x.com", 1.0)
    store.charge("a@x.com", "m-pro", 0, 0, 1.0)
    seen: list = []
    client = TestClient(create_meter_app(store, "sk", PRICES,
                                         httpx.AsyncClient(transport=httpx.MockTransport(_openai(seen)))))
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                    json={"model": "m-pro", "stream": True})
    assert r.status_code == 400 and seen == []                     # 拒在花钱之前
    # 引擎侧 _is_budget_error 认这段正文 → 「额度已用完」
    import sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
    from joblander.llm import LLMError, _is_budget_error
    assert _is_budget_error(LLMError(f"400: {r.text}"))


def test_meter_rejects_unknown_key_and_unpriced_model(store):
    _, key = store.create("a@x.com", 5.0)
    client = TestClient(create_meter_app(store, "sk", PRICES,
                                         httpx.AsyncClient(transport=httpx.MockTransport(_openai([])))))
    assert client.post("/v1/chat/completions", headers={"Authorization": "Bearer nope"},
                       json={"model": "m-pro"}).status_code == 401
    assert client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "gpt-expensive"}).status_code == 400


def test_meter_non_stream_charges(store):
    _, key = store.create("a@x.com", 5.0)
    client = TestClient(create_meter_app(store, "sk", PRICES,
                                         httpx.AsyncClient(transport=httpx.MockTransport(_openai([])))))
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                    json={"model": "m-pro"})
    assert r.status_code == 200
    assert store.get("a@x.com").spent_usd == pytest.approx((100 * 2 + 10 * 8) / 1e6)


# ---------- 会话 ----------

def test_session_roundtrip_tamper_and_expiry():
    c = make_session("k", "a@x.com", now=1000)
    assert read_session("k", c, now=2000) == "a@x.com"
    assert read_session("other", c, now=2000) is None
    import base64
    forged = base64.urlsafe_b64encode(
        base64.urlsafe_b64decode(c).replace(b"a@x.com", b"b@x.com")).decode()
    assert read_session("k", forged, now=2000) is None
    assert read_session("k", c, now=1000 + 31 * 86400) is None


# ---------- 开通 + 转发 ----------

SETTINGS = Settings(public_host="app.test", session_secret="s", google_client_id="cid",
                    google_client_secret="cs", user_image="img:v1",
                    meter_url="http://gw.internal:8081/v1", admins={"boss@x.com"})


def _fly(calls: list):
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/volumes"):
            return httpx.Response(200, json={"id": "vol_1"})
        if req.url.path.endswith("/machines"):
            return httpx.Response(200, json={"id": "m_1"})
        return httpx.Response(200, json={})
    return Fly("tok", "users", "sin", httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _wait(cond, tries: int = 100):
    import time
    for _ in range(tries):
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("等不到")


def _upstream(seen: list):
    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, html="<h1>指挥中心</h1>", headers={"set-cookie": "x=1"})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _client(store, fly, upstream, email=None, consent=True):
    c = TestClient(create_web_app(SETTINGS, store, fly, upstream), base_url="https://app.test")
    if email:
        c.cookies.set("jl_session", make_session("s", email))
        if consent and store.get(email):
            from gw.pages import PRIVACY_VERSION
            store.consent(email, PRIVACY_VERSION)
    return c


def test_anonymous_sees_login_and_api_gets_401(store):
    c = _client(store, _fly([]), _upstream([]))
    assert "用 Google 登录" in c.get("/").text
    assert c.get("/_gw/static/shots/command-center-zh-light.webp").status_code == 200
    assert c.post("/api/drill/run").status_code == 401


def test_first_visit_provisions_then_proxies_with_token(store):
    store.create("a@x.com", 2.0)
    calls, seen = [], []
    c = _client(store, _fly(calls), _upstream(seen), "a@x.com")
    r = c.get("/")
    assert "准备独立空间" in r.text and "/_gw/status" in r.text
    import time
    for _ in range(50):
        if store.get("a@x.com").status == "ready":
            break
        time.sleep(0.02)
    u = store.get("a@x.com")
    assert u.status == "ready" and u.machine_id == "m_1" and u.volume_id == "vol_1"
    assert c.get("/_gw/status").json() == {"status": "ready", "stage": 3}
    machine = next(b for m, p, b in calls if p.endswith("/machines"))
    env = machine["config"]["env"]
    assert env["JOBLANDER_GATEWAY_TOKEN"] == u.gateway_token
    assert env["OPENAI_BASE_URL"] == "http://gw.internal:8081/v1"
    assert store.by_meter_key(env["OPENAI_API_KEY"]).email == "a@x.com"   # 子 key 可用
    assert "services" not in machine["config"]                            # 公网不可达

    r = c.get("/pipeline?x=1")
    assert "指挥中心" in r.text
    req = seen[-1]
    assert str(req.url) == "http://m_1.vm.users.internal:8899/pipeline?x=1"
    assert req.headers["x-joblander-gateway"] == u.gateway_token
    assert req.headers["host"] == "app.test"
    assert "cookie" not in req.headers                    # 网关登录态不外泄给 machine
    c.cookies.set("jl_lang", "en")
    c.get("/", headers={"Accept-Language": "zh-CN"})
    assert seen[-1].headers["accept-language"] == "en"   # 首页选的语言带进引擎


def test_client_cannot_forge_gateway_header(store):
    store.create("a@x.com", 2.0)
    store.set_status("a@x.com", "ready", machine_id="m_1")
    seen = []
    c = _client(store, _fly([]), _upstream(seen), "a@x.com")
    c.get("/", headers={"X-Joblander-Gateway": "forged"})
    assert seen[-1].headers["x-joblander-gateway"] == store.get("a@x.com").gateway_token


def test_uninvited_login_is_refused(store, monkeypatch):
    def google(req: httpx.Request):
        if "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"email": "stranger@x.com", "email_verified": True})
    import gw.web as W
    orig = httpx.AsyncClient
    monkeypatch.setattr(W.httpx, "AsyncClient",
                        lambda *a, **k: orig(transport=httpx.MockTransport(google)))
    c = _client(store, _fly([]), _upstream([]))
    c.cookies.set("jl_state", "st")
    r = c.get("/auth/callback?code=c&state=st", follow_redirects=False)
    assert "邀请名单" in r.text and store.get("stranger@x.com") is None
    store.invite("stranger@x.com")
    r = c.get("/auth/callback?code=c&state=st", follow_redirects=False)
    assert r.status_code == 302 and store.get("stranger@x.com").credit_usd == 2.0


def test_blocked_login_sends_no_mail_but_lands_in_daily_digest(store, monkeypatch):
    mails = []
    def google(req: httpx.Request):
        if "resend" in req.url.host:
            mails.append(json.loads(req.content))
            return httpx.Response(200, json={"id": "e1"})
        if "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"email": "Friend@x.com", "email_verified": True})
    import gw.web as W
    orig = httpx.AsyncClient
    monkeypatch.setattr(W.httpx, "AsyncClient",
                        lambda *a, **k: orig(transport=httpx.MockTransport(google)))
    s = Settings(**{**SETTINGS.__dict__, "feedback_to": "boss@x.com", "resend_api_key": "re_x"})
    app = create_web_app(s, store, _fly([]), _upstream([]))
    c = TestClient(app, base_url="https://app.test")
    for _ in range(3):
        c.cookies.set("jl_state", "st")
        assert "已经收到通知" in c.get("/auth/callback?code=c&state=st", follow_redirects=False).text
    assert mails == []                                           # 被拦当场不发信（量大会撞 Resend 上限）
    assert [(w["email"], w["attempts"]) for w in store.waitlist()] == [("friend@x.com", 3)]
    import asyncio
    assert asyncio.run(app.state.send_digest()) is True          # 每天一封汇总给管理员
    assert len(mails) == 1 and mails[0]["to"] == ["boss@x.com"]
    assert "1 人申请" in mails[0]["subject"] and "friend@x.com" in mails[0]["html"]
    assert asyncio.run(app.state.send_digest()) is None and len(mails) == 1     # 没有新内容就不发
    store.invite("friend@x.com")
    assert store.waitlist() == []
    assert store.uninvite("friend@x.com") and not store.is_invited("friend@x.com")


def test_bad_state_is_refused(store):
    c = _client(store, _fly([]), _upstream([]))
    c.cookies.set("jl_state", "a")
    assert "登录失败" in c.get("/auth/callback?code=c&state=b").text


def test_balance_endpoint(store):
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 0, 0, 0.5)
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    assert c.get("/_gw/balance").json() == {"balance_usd": 1.5, "credit_usd": 2.0, "spent_usd": 0.5}
    assert _client(store, _fly([]), _upstream([])).get("/_gw/balance").status_code == 401


def test_me_endpoint_and_usage_page(store):
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 0, 0, 0.5)
    store.charge("a@x.com", "m-flash", 0, 0, 1.25)
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    assert {k: v for k, v in c.get("/_gw/me").json().items() if k != "news"} == {"email": "a@x.com", "admin": False, "balance_usd": 0.25,
                                       "credit_usd": 2.0, "spent_usd": 1.75, "low": True, "request": None}
    assert _client(store, _fly([]), _upstream([])).get("/_gw/me").status_code == 401
    page = c.get("/_gw/account").text
    assert "用量明细" in page and "$0.25" in page and "/settings#account" in page
    assert "2次" in page and "$1.75" in page                                  # 同一天两次调用并成一行
    assert "/auth/logout" not in page and "m-pro" not in page                 # 退出在设置页；明细不列模型
    en = _client(store, _fly([]), _upstream([]), "a@x.com")
    en.cookies.set("jl_lang", "en")
    assert "Back to settings" in en.get("/_gw/account").text


def test_search_charges_per_call_and_respects_budget(store):
    _, key = store.create("a@x.com", 0.015)
    seen = []

    def tavily(req: httpx.Request):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"results": [{"title": "T", "url": "U", "content": "C"}]})
    client = TestClient(create_meter_app(store, "sk", PRICES,
                                         httpx.AsyncClient(transport=httpx.MockTransport(tavily)),
                                         tavily_key="tvly-REAL", search_price_usd=0.01))
    h = {"Authorization": f"Bearer {key}"}
    r = client.post("/v1/search", headers=h, json={"query": "Acme", "max_results": 50})
    assert r.json()["results"] == [{"title": "T", "url": "U", "snippet": "C"}]
    assert seen[0]["api_key"] == "tvly-REAL" and seen[0]["max_results"] == 10   # 封顶
    assert store.get("a@x.com").spent_usd == pytest.approx(0.01)
    client.post("/v1/search", headers=h, json={"query": "Acme"})                 # 余额 0.005 → 还能搜
    r = client.post("/v1/search", headers=h, json={"query": "Acme"})             # 透支后拒
    assert r.status_code == 400 and "Budget" in r.text and len(seen) == 2


def test_gateway_pages_follow_language(store):
    c = _client(store, _fly([]), _upstream([]))
    assert "Continue with Google" in c.get("/", headers={"Accept-Language": "en-US"}).text
    assert "用 Google 登录" in c.get("/", headers={"Accept-Language": "zh-CN"}).text
    r = c.get("/_gw/lang?to=en", follow_redirects=False)
    assert r.status_code == 302 and "jl_lang=en" in r.headers["set-cookie"]
    c.cookies.set("jl_lang", "en")
    assert "Continue with Google" in c.get("/", headers={"Accept-Language": "zh-CN"}).text
    c.cookies.set("jl_state", "a")
    assert "Sign-in failed" in c.get("/auth/callback?code=c&state=b").text
    store.create("a@x.com", 2.0)
    c2 = _client(store, _fly([]), _upstream([]), "a@x.com")
    assert "Setting up your private space" in c2.get("/", headers={"Accept-Language": "en"}).text


def test_reset_destroys_and_reprovisions(store):
    import time
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 0, 0, 0.5)
    store.set_status("a@x.com", "ready", machine_id="m_old", volume_id="vol_old")
    old_token = store.get("a@x.com").gateway_token
    calls = []
    c = _client(store, _fly(calls), _upstream([]), "a@x.com")
    assert c.post("/_gw/reset", data={"confirm": "nope"}).json() == {"error": "confirm"}
    assert c.post("/_gw/reset", data={"confirm": "RESET"},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    assert store.get("a@x.com").machine_id == "m_old"            # 前两次都没动
    assert c.post("/_gw/reset", data={"confirm": "RESET"},
                  headers={"Origin": "https://app.test"}).json() == {"ok": True}
    for _ in range(50):
        if store.get("a@x.com").status == "new":
            break
        time.sleep(0.02)
    u = store.get("a@x.com")
    assert (u.status, u.machine_id, u.volume_id) == ("new", None, None)
    assert u.gateway_token != old_token
    assert u.spent_usd == 0.5 and u.credit_usd == 2.0              # 额度不随重置回血
    assert ("DELETE", "/v1/apps/users/machines/m_old", None) in calls
    assert ("DELETE", "/v1/apps/users/volumes/vol_old", None) in calls
    assert "准备独立空间" in c.get("/").text                        # 下次访问 = 新用户开通


def test_cli_reset_runs(store, tmp_path, monkeypatch):
    """管理命令 reset 走得通（曾因函数定义在入口之后而 NameError——网页路径的测试覆盖不到）。"""
    import runpy, sys
    store.create("a@x.com", 1.0)
    store.set_status("a@x.com", "ready", machine_id="m1", volume_id="v1")
    calls = []
    monkeypatch.setenv("GW_DB", store.db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setenv("FLY_API_TOKEN", "tok")
    import gw.flyapi as F
    orig = F.Fly.__init__
    transport = httpx.MockTransport(lambda req: calls.append((req.method, req.url.path)) or httpx.Response(200, json={}))
    def fake_init(self, token, app, region, client=None):
        orig(self, token, app, region, httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(F.Fly, "__init__", fake_init)
    monkeypatch.setattr(sys, "argv", ["gw.cli", "reset", "a@x.com"])
    runpy.run_module("gw.cli", run_name="__main__")
    assert store.get("a@x.com").machine_id is None
    assert {m for m, *_ in calls} == {"DELETE"}


def test_landing_language_choice_reaches_engine_once(store):
    store.create("a@x.com", 2.0)
    store.set_status("a@x.com", "ready", machine_id="m_1")
    seen = []
    c = _client(store, _fly([]), _upstream(seen), "a@x.com")
    r = c.get("/_gw/lang?to=en", follow_redirects=False)
    assert "jl_lang_set=en" in str(r.headers.get_list("set-cookie"))
    c.get("/", headers={"X-Joblander-Set-Lang": "zh"})          # 客户端自带的同名头被丢弃
    assert seen[-1].headers["x-joblander-set-lang"] == "en"
    assert "jl_lang_set" not in c.cookies                         # 送达后即清掉
    c.get("/")
    assert "x-joblander-set-lang" not in seen[-1].headers


def test_reset_form_parses_in_real_dependency_set():
    """/_gw/reset 用表单：python-multipart 必须在网关依赖里（线上曾因缺它 500）。"""
    from pathlib import Path
    req = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
    assert "python-multipart" in req


def test_feedback_stored_emailed_and_rate_limited(store):
    store.create("a@x.com", 1.0)
    sent = []
    def handler(req: httpx.Request):
        sent.append(json.loads(req.content)); return httpx.Response(200, json={"id": "e1"})
    s = Settings(**{**SETTINGS.__dict__, "feedback_to": "boss@x.com", "resend_api_key": "re_x"})
    app = create_web_app(s, store, _fly([]), _upstream([]))
    c = TestClient(app, base_url="https://app.test")
    c.cookies.set("jl_session", make_session("s", "a@x.com"))
    # 邮件走网关里的共享 httpx client：替换它的 transport
    import httpx as _h
    orig = _h.AsyncClient.post
    async def fake_post(self, url, **kw):
        if "resend" in str(url):
            return handler(_h.Request("POST", url, json=kw.get("json")))
        return await orig(self, url, **kw)
    _h.AsyncClient.post = fake_post
    try:
        assert c.post("/_gw/feedback", data={"message": "x"}).json() == {"error": "empty"}
        r = c.post("/_gw/feedback", data={"message": "The brief button is slow\nmore detail",
                                          "page": "/company/1", "lang": "en"},
                   headers={"Origin": "https://app.test", "User-Agent": "UA"})
        assert r.json() == {"ok": True}
        assert sent == [] and store.list_feedback()[0]["emailed"] == 0          # 不逐条发信
        import asyncio
        asyncio.run(app.state.send_digest())
        assert sent[0]["to"] == ["boss@x.com"] and "1 条反馈" in sent[0]["subject"]
        assert "The brief button is slow" in sent[0]["html"] and "a@x.com" in sent[0]["html"]
        assert store.list_feedback()[0]["emailed"] == 1                         # 已进汇总
        assert c.post("/_gw/feedback", data={"message": "hi"}, headers={"Origin": "https://evil.example"}).status_code == 403
        for _ in range(9):
            c.post("/_gw/feedback", data={"message": "again"})
        assert c.post("/_gw/feedback", data={"message": "again"}).json() == {"error": "rate"}
    finally:
        _h.AsyncClient.post = orig


def test_feedback_kept_when_email_not_configured(store):
    store.create("a@x.com", 1.0)
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    assert c.post("/_gw/feedback", data={"message": "works offline"}).json() == {"ok": True}
    f = store.list_feedback()[0]
    assert f["message"] == "works offline" and f["emailed"] == 0


# ---------- 隐私：同意、导出、彻底删除 ----------

def test_privacy_page_is_public_and_landing_links_it(store):
    c = _client(store, _fly([]), _upstream([]))
    r = c.get("/_gw/privacy")
    assert r.status_code == 200 and "OpenAI" in r.text and "30 天" in r.text
    assert "Privacy notice" in c.get("/_gw/privacy?lang=en").text
    assert "/_gw/privacy" in c.get("/").text


def test_no_provisioning_before_consent(store):
    import time
    store.create("a@x.com", 2.0)
    calls = []
    c = _client(store, _fly(calls), _upstream([]), "a@x.com", consent=False)
    r = c.get("/")
    assert "/_gw/consent" in r.text and "准备独立空间" not in r.text
    assert c.get("/api/whatever").status_code == 403
    assert c.get("/_gw/status").json()["status"] == "consent"
    time.sleep(0.05)
    assert calls == [] and store.get("a@x.com").status == "new"        # 没同意就不开卷、不开机器
    assert c.post("/_gw/consent", headers={"Origin": "https://evil.example"}).status_code == 403
    r = c.post("/_gw/consent", headers={"Origin": "https://app.test"}, follow_redirects=False)
    assert r.status_code == 303 and store.get("a@x.com").privacy_version
    assert "准备独立空间" in c.get("/").text                             # 同意后才开通


def test_export_has_records_but_no_credentials(store):
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 10, 5, 0.01)
    store.add_feedback("a@x.com", "hello", "/", "zh", "ua")
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    r = c.get("/_gw/export")
    assert "attachment" in r.headers["content-disposition"]
    data = r.json()
    assert data["account"]["email"] == "a@x.com" and len(data["usage"]) == 1
    assert data["feedback"][0]["message"] == "hello"
    raw = r.text
    u = store.get("a@x.com")
    assert u.gateway_token not in raw and u.meter_key_hash not in raw


def test_delete_destroys_machine_and_all_records(store):
    import time
    store.invite("a@x.com")
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 0, 0, 0.5)
    store.add_feedback("a@x.com", "hi", "/", "zh", "ua")
    store.set_status("a@x.com", "ready", machine_id="m_old", volume_id="vol_old")
    store.create("b@x.com", 2.0)
    calls = []
    c = _client(store, _fly(calls), _upstream([]), "a@x.com")
    assert c.post("/_gw/delete", data={"confirm": "RESET"}).json() == {"error": "confirm"}
    assert c.post("/_gw/delete", data={"confirm": "DELETE"},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/_gw/delete", data={"confirm": "DELETE"},
                  headers={"Origin": "https://app.test"}).json() == {"ok": True}
    for _ in range(50):
        if store.get("a@x.com") is None:
            break
        time.sleep(0.02)
    assert store.get("a@x.com") is None and not store.is_invited("a@x.com")
    for t in ("usage", "grants", "feedback"):
        assert store.db.execute(f"SELECT COUNT(*) FROM {t} WHERE email='a@x.com'").fetchone()[0] == 0
    assert store.get("b@x.com") is not None                              # 别人不受影响
    assert ("DELETE", "/v1/apps/users/machines/m_old", None) in calls
    assert ("DELETE", "/v1/apps/users/volumes/vol_old", None) in calls
    assert c.get("/", follow_redirects=False).headers["location"] == "/auth/logout"


def test_access_log_has_no_paths(store, caplog):
    import logging
    store.create("a@x.com", 2.0)
    store.set_status("a@x.com", "ready", machine_id="m_1")
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        c.get("/wsdoc/18-companies/SecretCo/brief.md")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "GET page 200" in text and "SecretCo" not in text


# ---------- 给用户本人的通知邮件 ----------

def _resend_mock(monkeypatch, mails, who="friend@x.com"):
    def handler(req: httpx.Request):
        if "resend" in req.url.host:
            mails.append(json.loads(req.content))
            return httpx.Response(200, json={"id": "e"})
        if "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"email": who, "email_verified": True})
    orig = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: orig(transport=httpx.MockTransport(handler)))


def test_blocked_person_gets_no_auto_reply_even_with_domain(store, monkeypatch):
    mails = []
    _resend_mock(monkeypatch, mails)
    s = Settings(**{**SETTINGS.__dict__, "feedback_to": "boss@x.com", "resend_api_key": "re_x",
                    "mail_from": "joblander <hello@ailayoff.me>"})
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    c.cookies.set("jl_state", "st"); c.cookies.set("jl_lang", "en")
    r = c.get("/auth/callback?code=c&state=st", follow_redirects=False).text
    assert "you'll get an email at this address once you're in" in r and "confirmation" not in r
    assert mails == []                                           # 不给每个申请人发回执，也不逐条通知管理员


def test_invite_cli_queues_mail_in_persons_language(store, monkeypatch, capsys):
    import runpy, sys
    mails = []
    _resend_mock(monkeypatch, mails)
    monkeypatch.setenv("GW_DB", store.db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("MAIL_FROM", "joblander <hello@ailayoff.me>")
    monkeypatch.setenv("FEEDBACK_TO", "boss@x.com")
    store.record_blocked("friend@x.com", "en")
    monkeypatch.setattr(sys, "argv", ["gw.cli", "invite", "Friend@x.com", "new@x.com"])
    runpy.run_module("gw.cli", run_name="__main__")
    assert mails == []                                                   # 不直接发：进网关的发信队列
    q = [store.next_mail()]
    store.mail_done(q[0]["id"])
    q.append(store.next_mail())
    assert [(m["to_email"], m["kind"], m["lang"]) for m in q] == [("friend@x.com", "invited", "en"),  # 被拦时是英文界面
                                                                  ("new@x.com", "invited", None)]
    assert store.is_invited("friend@x.com") and store.waitlist() == []
    from gw.notify import render_user
    subj, body = render_user("invited", None, email="new@x.com")
    assert "/" in subj and "已加入内测" in body and "https://app.ailayoff.me" in body   # 语言未知：中英都放
    assert render_user("invited", "en", email="a@x.com")[0] == "You're in — joblander beta"
    monkeypatch.setattr(sys, "argv", ["gw.cli", "invite", "q@x.com", "--quiet"])
    runpy.run_module("gw.cli", run_name="__main__")
    assert store.mail_stats(0)["pending"] == 1 and store.is_invited("q@x.com")


def test_low_balance_reminder_fires_once_until_topped_up(store):
    _, key = store.create("a@x.com", 1.0)
    store.charge("a@x.com", "m-pro", 0, 0, 0.4999)                      # 余额 0.5001，还没跌破
    fired: list = []

    async def on_low(email):
        fired.append(email)
    client = TestClient(create_meter_app(store, "sk", PRICES,
                                         httpx.AsyncClient(transport=httpx.MockTransport(_openai([]))),
                                         low_balance_usd=0.5, on_low=on_low))
    for _ in range(2):
        assert client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                           json={"model": "m-pro"}).status_code == 200
    assert fired == ["a@x.com"]                                          # 跌破只提醒一次
    store.grant("a@x.com", 1.0, "续")
    assert store.get("a@x.com").low_notified_at is None                  # 加额度后重新武装
    assert store.charge("a@x.com", "m-pro", 0, 0, 1.2, low_at=0.5)


def test_user_mail_templates_escape_and_fall_back_to_both_languages():
    from gw.notify import render_user
    subj, body = render_user("low_balance", None, email="<x>@y.com", balance="0.42")
    assert subj == "你的 AI 额度快用完了 / Your AI credit is running low"
    assert "$0.42" in body and "<x>" not in body


# ---------- 管理后台 ----------

def test_admin_portal_is_admin_only_and_shows_numbers(store):
    store.create("boss@x.com", 2.0)
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 1000, 200, 1.7)
    store.record_blocked("<script>@x.com", "en")
    store.add_feedback("a@x.com", "按钮点不动", "/pipeline", "zh", "ua")
    anon = _client(store, _fly([]), _upstream([]))
    assert anon.get("/_gw/admin").status_code == 404
    assert _client(store, _fly([]), _upstream([]), "a@x.com").get("/_gw/admin").status_code == 404
    c = _client(store, _fly([]), _upstream([]), "boss@x.com")
    r = c.get("/_gw/admin")
    assert r.status_code == 200
    for s in ("a@x.com", "$1.70", "m-pro", "按钮点不动", "被拦的登录", "&lt;script&gt;@x.com"):
        assert s in r.text, s
    assert "<script>@x.com" not in r.text                                     # 名单里的邮箱要转义
    assert 'class="n low">$0.30' in r.text                                    # 低于提醒线标红
    assert "gateway_token" not in r.text and store.get("a@x.com").gateway_token not in r.text
    assert c.get("/_gw/me").json()["admin"] is True                          # 应用里的「后台」入口靠这个
    assert _client(store, _fly([]), _upstream([]), "a@x.com").get("/_gw/me").json()["admin"] is False


def test_admin_actions_invite_dismiss_grant(store):
    store.create("boss@x.com", 2.0)
    store.create("a@x.com", 2.0)
    store.record_blocked("w@x.com", "zh")
    store.record_blocked("spam@x.com", "zh")
    c = _client(store, _fly([]), _upstream([]), "boss@x.com")
    r = c.post("/_gw/admin/invite", data={"email": "W@x.com"}, follow_redirects=False)
    assert r.status_code == 303 and store.is_invited("w@x.com")
    assert [w["email"] for w in store.waitlist()] == ["spam@x.com"]
    c.post("/_gw/admin/dismiss", data={"email": "spam@x.com"})
    assert store.waitlist() == []
    r = c.post("/_gw/admin/grant", data={"email": "a@x.com", "usd": "5"}, follow_redirects=True)
    assert store.get("a@x.com").credit_usd == 7.0 and "已给 a•••@x.com 加 $5" in r.text
    c.post("/_gw/admin/grant", data={"email": "a@x.com", "usd": "500"})                # 超上限不加
    c.post("/_gw/admin/grant", data={"email": "nobody@x.com", "usd": "5"})
    assert store.get("a@x.com").credit_usd == 7.0 and store.get("nobody@x.com") is None
    # 非管理员与跨站请求一律拒
    u = _client(store, _fly([]), _upstream([]), "a@x.com")
    assert u.post("/_gw/admin/grant", data={"email": "a@x.com", "usd": "5"}).status_code == 404
    assert c.post("/_gw/admin/grant", data={"email": "a@x.com", "usd": "5"},
                  headers={"Origin": "https://evil.test"}).status_code == 404
    assert store.get("a@x.com").credit_usd == 7.0


def test_home_screen_icons_are_public(store):
    """存到手机主屏幕：未登录也能拿到 PNG 图标与 manifest（iOS 不认 SVG，抓图标不一定带 cookie）。"""
    c = _client(store, _fly([]), _upstream([]))
    assert 'rel="apple-touch-icon" href="/_gw/static/icon-180.png"' in c.get("/").text
    r = c.get("/_gw/static/icon-180.png")
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    m = c.get("/_gw/static/manifest.webmanifest")
    assert m.status_code == 200 and m.json()["icons"][0]["src"] == "/_gw/static/icon-192.png"


def test_admin_masks_emails_and_charts_growth_and_tokens(store):
    from gw.admin import mask
    assert mask("liangshuailong@gmail.com") == "li•••g@gmail.com" and mask("ab@x.com") == "a•••@x.com"
    store.create("boss@x.com", 2.0)
    store.create("alice.wong@x.com", 2.0)
    store.set_status("alice.wong@x.com", "ready", machine_id="m_1")
    store.charge("alice.wong@x.com", "m-pro", 1234, 567, 0.42)
    store.add_feedback("alice.wong@x.com", "hi", "/", "zh", "ua")
    u = _client(store, _fly([]), _upstream([]), "alice.wong@x.com")
    u.get("/")
    u.get("/pipeline")
    assert len(store.export("alice.wong@x.com")["active_days"]) == 1        # 每天只记一条，只记日期
    r = _client(store, _fly([]), _upstream([]), "boss@x.com").get("/_gw/admin")
    assert "用户增长" in r.text and "每日活跃" in r.text and "每日 token 与花费" in r.text
    assert "b|输入 1,234 token" in r.text and "a|输出 567 token" in r.text and "l|花费 $0.420" in r.text
    assert "a|已注册 2" in r.text and "className='tip'" in r.text
    assert "al•••g@x.com" in r.text
    assert ">alice.wong@x.com<" not in r.text                                 # 只在表单的隐藏字段里出现全名
    store.delete_user("alice.wong@x.com")
    assert store.db.execute("SELECT COUNT(*) FROM active_days").fetchone()[0] == 0


def test_credit_request_flow(store, monkeypatch):
    mails = []

    async def fake_post(self, url, **kw):
        mails.append(kw["json"])
        return httpx.Response(200)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(SETTINGS, "resend_api_key", "re_x")
    monkeypatch.setattr(SETTINGS, "mail_from", "joblander <hi@x.com>")
    monkeypatch.setattr(SETTINGS, "feedback_to", "boss@x.com")
    monkeypatch.setattr(SETTINGS, "digest_at", "")              # 别让每日汇总在测试里插一封
    store.create("boss@x.com", 2.0)
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 0, 0, 1.9)
    u = _client(store, _fly([]), _upstream([]), "a@x.com")
    ok = {"Origin": "https://app.test"}
    assert u.post("/_gw/credit-request", data={"message": "多给点"}, headers=ok).json() == {"error": "short"}
    assert u.post("/_gw/credit-request", data={"message": "x" * 20},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    out = u.post("/_gw/credit-request", data={"message": "在投三家公司，尽调很好用；希望简历定制能更快"}, headers=ok).json()
    assert out["ok"] and out["request"]["status"] == "pending"
    assert u.post("/_gw/credit-request", data={"message": "再来一次申请更多的额度"}, headers=ok).json() == {"error": "pending"}
    assert u.get("/_gw/me").json()["request"]["status"] == "pending"
    assert mails == []                                           # 申请不逐条发信，进每日汇总
    from gw.notify import render_digest
    subject, body = render_digest(store.digest_since(0), day="2026-10-13")
    assert "1 条额度申请" in subject and "尽调很好用" in body and "a@x.com" in body

    rid = out["request"]["id"]
    assert u.post("/_gw/admin/request", data={"id": rid, "usd": "5", "action": "approve"}).status_code == 404
    boss = TestClient(create_web_app(SETTINGS, store, _fly([]), _upstream([])), base_url="https://app.test")
    boss.__enter__()                                             # 同一个事件循环：排队的邮件才发得出去
    boss.cookies.set("jl_session", make_session("s", "boss@x.com"))
    store.consent("boss@x.com", __import__("gw.pages").pages.PRIVACY_VERSION)
    page = boss.get("/_gw/admin").text
    assert 'id="requests"' in page and "尽调很好用" in page and "a•••@x.com" in page
    r = boss.post("/_gw/admin/request", data={"id": rid, "usd": "5", "action": "approve"}, follow_redirects=True)
    assert "已批：给 a•••@x.com 加 $5" in r.text
    assert store.get("a@x.com").credit_usd == 7.0
    _wait(lambda: mails)
    assert mails[-1]["to"] == ["a@x.com"] and "$5" in mails[-1]["html"] and "$5.10" in mails[-1]["html"]
    assert u.get("/_gw/me").json()["request"]["status"] == "approved"
    r = boss.post("/_gw/admin/request", data={"id": rid, "usd": "5", "action": "approve"}, follow_redirects=True)
    assert "已处理过" in r.text and store.get("a@x.com").credit_usd == 7.0            # 不会重复发
    # 批完可以再申请；不批不发额度
    rid2 = u.post("/_gw/credit-request", data={"message": "还想再多一点额度试试"}, headers=ok).json()["request"]["id"]
    boss.post("/_gw/admin/request", data={"id": rid2, "usd": "5", "action": "decline"})
    assert store.get("a@x.com").credit_usd == 7.0
    assert u.get("/_gw/me").json()["request"]["status"] == "declined"
    assert len(store.export("a@x.com")["credit_requests"]) == 2
    store.delete_user("a@x.com")
    assert store.db.execute("SELECT COUNT(*) FROM credit_requests").fetchone()[0] == 0
    boss.__exit__(None, None, None)


def test_growth_counts_blocked_and_invited(store):
    store.create("boss@x.com", 2.0)
    store.record_blocked("w1@x.com", "zh")
    store.record_blocked("w2@x.com", "zh")
    store.invite("w2@x.com")                                   # 被拦后获邀：仍记得首次被拦的时间
    store.invite("fresh@x.com")
    store.record_blocked("spam@x.com", "en")
    store.dismiss("spam@x.com")                                # 清掉的不计
    assert store.db.execute("SELECT requested_at FROM invites WHERE email='w2@x.com'").fetchone()[0]
    html = _client(store, _fly([]), _upstream([]), "boss@x.com").get("/_gw/admin").text
    assert "a|已注册 1\nb|已邀请未登录 2\nc|被拦待处理 1\n|累计 4" in html


def test_meter_records_upstream_failures_and_alerts(store):
    _, key = store.create("a@x.com", 5.0)
    store.create("boss@x.com", 2.0)
    alerts = []

    async def on_error(status, kind):
        alerts.append((status, kind))

    def handler(req: httpx.Request):
        return httpx.Response(429, json={"error": {"message": "slow down", "type": "requests",
                                                   "code": "rate_limit_exceeded"}})
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                                         on_error=on_error))
    for stream in (True, False):
        r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                        json={"model": "m-pro", "stream": stream, "messages": []})
        assert r.status_code == 429 and "rate_limit_exceeded" in r.text      # 原样回给引擎，引擎据此退避重试
    errs = store.ai_errors_since(0)
    assert [(e["status"], e["kind"]) for e in errs] == [(429, "rate_limit_exceeded")] * 2
    assert alerts == [(429, "rate_limit_exceeded")] * 2                   # 去重在 main.on_error 里做
    assert store.get("a@x.com").spent_usd == 0
    html = _client(store, _fly([]), _upstream([]), "boss@x.com").get("/_gw/admin").text
    assert "AI 调用失败" in html and "rate_limit_exceeded" in html and "24 小时 AI 失败" in html


def test_usage_events_feed_funnel_and_features(store):
    import time as _t
    now = _t.time()
    _, key = store.create("a@x.com", 2.0)
    store.create("b@x.com", 2.0)
    store.create("boss@x.com", 2.0)
    store.invite("c@x.com")                                       # 获邀未注册
    store.record_blocked("d@x.com", "en")                         # 被拦
    from gw.pages import PRIVACY_VERSION
    for e in ("a@x.com", "b@x.com"):
        store.consent(e, PRIVACY_VERSION)
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(_openai([])))))
    evs = [{"name": "GET /sourcing", "at": now}, {"name": "POST /api/setup/resume", "at": now},
           {"name": "POST /api/proposal/apply", "at": now}, {"name": "GET /sourcing", "at": now},
           {"name": "GET /company/Acme Secret", "at": now},           # 夹带具体值：丢
           {"name": "rm -rf", "at": now}, {"name": "GET /", "at": now - 30 * 86400}]   # 格式不对 / 太旧：丢
    r = client.post("/v1/events", headers={"Authorization": f"Bearer {key}"}, json={"events": evs})
    assert r.json() == {"ok": True, "n": 4}
    assert client.post("/v1/events", headers={"Authorization": "Bearer nope"}, json={"events": evs}).status_code == 401
    rows = store.db.execute("SELECT name, n FROM events WHERE email='a@x.com' ORDER BY name").fetchall()
    assert [tuple(r) for r in rows] == [("GET /sourcing", 2), ("POST /api/proposal/apply", 1), ("POST /api/setup/resume", 1)]
    store.charge("b@x.com", "m-pro", 1, 1, 0.01)                  # b 没有使用记录、但用过 AI：前面各步补齐

    html = _client(store, _fly([]), _upstream([]), "boss@x.com").get("/_gw/admin").text
    assert "转化漏斗" in html and "功能使用" in html and "新用户回访" in html
    from gw import bi
    from zoneinfo import ZoneInfo
    b = bi.compute(store.admin_snapshot(0), ZoneInfo("Asia/Singapore"), now)
    f = dict(b["funnel"])
    assert f["来过（被拦 / 获邀 / 注册）"] == 5 and f["注册"] == 3 and f["同意隐私说明"] == 3      # 管理员也同意过
    assert f["看过新机会"] == 2 and f["用上 AI"] == 2 and f["批准第一条机会进作战室"] == 1
    assert ("新机会", "GET /sourcing", 1, 2) in b["features"]
    assert "Acme" not in html


# ---------- 后台：分页 / 批量 / 地理 ----------

def _boss(store, monkeypatch=None, mail=False):
    """管理员客户端；mail=True 时配好发信并进入同一个事件循环（排队的邮件才发得出去）。"""
    s = Settings(**{**SETTINGS.__dict__, "digest_at": "", "mail_gap_s": 0,
                    **({"resend_api_key": "re_x", "mail_from": "joblander <hi@x.com>", "feedback_to": "boss@x.com"}
                       if mail else {})})
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    if mail:
        c.__enter__()
    if not store.get("boss@x.com"):
        store.create("boss@x.com", 2.0)
    from gw.pages import PRIVACY_VERSION
    store.consent("boss@x.com", PRIVACY_VERSION)
    c.cookies.set("jl_session", make_session("s", "boss@x.com"))
    return c


def test_admin_tables_paginate_and_search(store):
    for i in range(120):
        store.create(f"user{i:03d}@x.com", 2.0)
    for i in range(60):
        store.record_blocked(f"wait{i:02d}@x.com", "zh")
    for i in range(12):
        store.charge(f"user{i:03d}@x.com", f"model-{i}", 10, 10, 0.01 * (i + 1))      # 12 个模型
    c = _boss(store)
    p1 = c.get("/_gw/admin").text
    assert "第 1–10 条 · 共 121 条" in p1 and "第 1–10 条 · 共 60 条" in p1           # 每页 10 条
    assert 'href="?pu=13#users"' in p1 and "<b>1</b>" in p1
    assert "第 1–10 条 · 共 12 条" in p1 and 'href="?pm=2#models"' in p1             # 按模型也分页
    assert 'href="?pg=2#grants"' in p1                                              # 发放记录（121 条）也分页
    assert p1.count('class="pager"') == 4                                     # 用户 / 名单 / 模型 / 发放
    p13 = c.get("/_gw/admin?pu=13").text
    assert "第 121–121 条 · 共 121 条" in p13
    assert "第 121–121 条" in c.get("/_gw/admin?pu=999").text                       # 越界夹到末页
    assert "第 1–10 条 · 共 121 条" in c.get("/_gw/admin?pu=abc").text               # 乱写页码当第一页
    q = c.get("/_gw/admin?q=user007").text
    assert 'value="user007@x.com"' in q and 'value="user008@x.com"' not in q and "没有匹配的人" in q
    # 不超过 10 条的表不出翻页条
    assert "共 1 条" not in q
    # 操作完回到原来那页、原来的搜索
    r = c.post("/_gw/admin/dismiss", data={"email": "wait00@x.com", "ret": "pw=2&q=wait&evil=1"},
               follow_redirects=False)
    loc = r.headers["location"]
    assert loc.startswith("/_gw/admin?pw=2&q=wait&m=") and loc.endswith("#waitlist") and "evil" not in loc


def test_admin_select_all_across_pages(store):
    for i in range(25):
        store.record_blocked(f"wait{i:02d}@x.com", "zh")
    store.record_blocked("other@y.com", "zh")
    ids = []
    for i in range(14):
        store.create(f"a{i}@x.com", 2.0)
        ids.append(store.request_credit(f"a{i}@x.com", "想多试几家公司的尽调"))
    c = _boss(store)
    page = c.get("/_gw/admin").text
    assert "选中全部 26 人（含其他页）" in page and "选中全部 14 条待批（含其他页）" in page
    # 「选中全部」只作用于当前搜索结果
    r = c.post("/_gw/admin/waitlist", data={"act": "dismiss", "all": "1", "ret": "q=wait"}, follow_redirects=True)
    assert "已清掉 25 人" in r.text and [w["email"] for w in store.waitlist()] == ["other@y.com"]
    r = c.post("/_gw/admin/requests", data={"act": "approve", "usd": "2", "all": "1"}, follow_redirects=True)
    assert "已批 14 条" in r.text and all(store.get(f"a{i}@x.com").credit_usd == 4.0 for i in range(14))
    # 行内按钮不受 all 影响
    store.record_blocked("x1@x.com", "zh")
    c.post("/_gw/admin/waitlist", data={"act": "dismiss:x1@x.com", "all": "1"})
    assert [w["email"] for w in store.waitlist()] == ["other@y.com"]


def test_admin_bulk_invite_and_dismiss_waitlist(store, monkeypatch):
    mails, broken = [], {"w2@x.com"}

    async def fake_post(self, url, **kw):
        mails.append(kw["json"])
        return httpx.Response(500 if kw["json"]["to"][0] in broken else 200)    # w2 一直发不出去
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    for e in ("w1@x.com", "w2@x.com", "w3@x.com", "spam1@x.com", "spam2@x.com"):
        store.record_blocked(e, "en")
    c = _boss(store, mail=True)
    page = c.get("/_gw/admin").text
    assert 'action="/_gw/admin/waitlist"' in page and 'name="sel" value="w1@x.com"' in page
    r = c.post("/_gw/admin/waitlist", data={"act": "invite", "sel": ["w1@x.com", "W2@x.com", "w3@x.com"]},
               follow_redirects=True)
    assert "已邀请 3 人" in r.text and "3 封邀请邮件已排队" in r.text
    assert all(store.is_invited(e) for e in ("w1@x.com", "w2@x.com", "w3@x.com"))
    _wait(lambda: store.mail_stats(0) == {"pending": 0, "sent": 2, "failed": 1})
    assert sum(m["to"] == ["w2@x.com"] for m in mails) == 5                   # 失败重试 5 次后放弃
    assert mails[0]["subject"] == "You're in — joblander beta"
    page = c.get("/_gw/admin").text                                           # 发不出去的标出来
    assert page.count("邮件未发出") == 1 and "重发 1 封没发出的邀请邮件" in page
    assert "24 小时已发 2/90 · 放弃 1" in page
    broken.clear()
    r = c.post("/_gw/admin/resend-invites", follow_redirects=True)
    assert "1 封邀请邮件已重新排队" in r.text
    _wait(lambda: mails[-1]["to"] == ["w2@x.com"] and store.mail_stats(0)["sent"] == 3)
    assert "邮件未发出" not in c.get("/_gw/admin").text
    # 行内按钮只处理那一行；批量清掉
    c.post("/_gw/admin/waitlist", data={"act": "dismiss:spam1@x.com", "sel": ["spam2@x.com"]})
    assert [w["email"] for w in store.waitlist()] == ["spam2@x.com"]
    r = c.post("/_gw/admin/waitlist", data={"act": "dismiss", "sel": ["spam2@x.com"]}, follow_redirects=True)
    assert "已清掉 1 人" in r.text and store.waitlist() == []
    assert "没勾选任何人" in c.post("/_gw/admin/waitlist", data={"act": "invite"}, follow_redirects=True).text
    # 非管理员 / 跨站一律拒
    assert c.post("/_gw/admin/waitlist", data={"act": "invite", "sel": ["x@x.com"]},
                  headers={"Origin": "https://evil.test"}).status_code == 404
    assert not store.is_invited("x@x.com")
    c.__exit__(None, None, None)


def test_admin_bulk_approve_credit_requests(store, monkeypatch):
    mails = []

    async def fake_post(self, url, **kw):
        mails.append(kw["json"])
        return httpx.Response(200)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    ids = {}
    for e in ("a@x.com", "b@x.com", "c@x.com", "d@x.com"):
        store.create(e, 2.0)
        ids[e] = store.request_credit(e, "想多试几家公司的尽调")
    c = _boss(store, mail=True)
    assert 'name="usd_%d"' % ids["a@x.com"] in c.get("/_gw/admin").text
    r = c.post("/_gw/admin/requests", data={"act": "approve", "usd": "3",
                                            "sel": [ids["a@x.com"], ids["b@x.com"]]}, follow_redirects=True)
    assert "已批 2 条，每人加 $3" in r.text and "2 封通知邮件已排队" in r.text
    assert store.get("a@x.com").credit_usd == 5.0 and store.get("b@x.com").credit_usd == 5.0
    _wait(lambda: len(mails) == 2)
    assert sorted(m["to"][0] for m in mails) == ["a@x.com", "b@x.com"]
    # 行内：用那一行自己的金额
    c.post("/_gw/admin/requests", data={"act": f"approve:{ids['c@x.com']}", f"usd_{ids['c@x.com']}": "7",
                                        "usd": "1", "sel": [ids["d@x.com"]]})
    assert store.get("c@x.com").credit_usd == 9.0 and store.get("d@x.com").credit_usd == 2.0
    # 已处理过的跳过，不重复发额度
    r = c.post("/_gw/admin/requests", data={"act": "approve", "usd": "3", "sel": [ids["a@x.com"], ids["d@x.com"]]},
               follow_redirects=True)
    assert "已批 1 条" in r.text and "1 条已处理过，跳过" in r.text
    assert store.get("a@x.com").credit_usd == 5.0 and store.get("d@x.com").credit_usd == 5.0
    assert "没批：金额须在 0–100 之间" in c.post("/_gw/admin/requests", data={
        "act": "approve", "usd": "500", "sel": [ids["a@x.com"]]}, follow_redirects=True).text
    c.__exit__(None, None, None)


def test_geo_recorded_at_login_and_daily_visit_and_shown_masked(store, monkeypatch):
    from gw.geo import Geo, mask_ip
    assert mask_ip("203.0.113.57") == "203.0.113.x" and mask_ip("2001:db8:1:2::5") == "2001:0db8:0001::x"
    assert mask_ip(None) == "—" and mask_ip("junk") == "—"
    assert Geo("/nonexistent.mmdb").lookup("8.8.8.8")["country"] == ""         # 没库：只记 IP
    places = {"1.2.3.4": ("CN", "中国", "Shanghai", "Shanghai", 31.2, 121.4),
              "5.6.7.8": ("SG", "新加坡", "", "Singapore", 1.3, 103.8)}

    def lookup(self, ip):
        c, n, r, city, lat, lon = places.get(ip, ("", "", "", "", None, None))
        return {"country": c, "country_name": n, "region": r, "city": city, "lat": lat, "lon": lon}
    monkeypatch.setattr(Geo, "lookup", lookup)
    seen = []

    def google(req: httpx.Request):
        if "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"email": seen[-1], "email_verified": True})
    import gw.web as W
    orig = httpx.AsyncClient
    monkeypatch.setattr(W.httpx, "AsyncClient", lambda *a, **k: orig(transport=httpx.MockTransport(google)))
    store.create("a@x.com", 2.0)
    c = TestClient(create_web_app(SETTINGS, store, _fly([]), _upstream([])), base_url="https://app.test")
    for who, ip in (("a@x.com", "1.2.3.4"), ("stranger@x.com", "5.6.7.8")):
        seen.append(who)
        c.cookies.set("jl_state", "st")
        c.get("/auth/callback?code=c&state=st", headers={"Fly-Client-IP": ip}, follow_redirects=False)
    g = {r["email"]: r for r in store.admin_snapshot(0)["geo"]}
    assert g["a@x.com"]["city"] == "Shanghai" and g["stranger@x.com"]["country"] == "SG"
    assert store.export("a@x.com")["location"][0]["ip"] == "1.2.3.4"
    page = _boss(store).get("/_gw/admin").text
    assert 'id="geomap"' in page and "用户分布" in page and "DB-IP" in page
    assert "1.2.3.x" in page and "1.2.3.4" not in page                          # IP 打码
    import re
    pts = json.loads(re.search(r'id="geodata">(.*?)</script>', page).group(1))
    assert {(p["city"], p["reg"], p["wl"]) for p in pts} == {("Shanghai", 1, 0), ("Singapore", 0, 1)}
    assert "<td>中国</td>" in page and "<td>新加坡</td>" in page
    # 被拦的人被清掉 / 用户删号：地点一并删
    store.dismiss("stranger@x.com")
    store.delete_user("a@x.com")
    assert store.admin_snapshot(0)["geo"] == []


def test_mail_queue_respects_daily_limit_and_survives_restart(store, monkeypatch):
    mails = []

    async def fake_post(self, url, **kw):
        mails.append(kw["json"])
        return httpx.Response(200)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    # 上次进程排了没发完的信：新进程一启动就接着发
    store.create("a@x.com", 2.0)
    store.enqueue_mail("a@x.com", "credit_granted", "zh", {"amount": "5", "balance": "7.00"})
    s = Settings(**{**SETTINGS.__dict__, "digest_at": "", "mail_gap_s": 0, "mail_daily_limit": 2,
                    "resend_api_key": "re_x", "mail_from": "joblander <hi@x.com>", "feedback_to": "boss@x.com"})
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    c.__enter__()
    _wait(lambda: len(mails) == 1)
    assert "$5" in mails[0]["html"] and "$7.00" in mails[0]["html"]
    # 24 小时内最多 2 封：第 3 封顺延
    ids = [store.request_credit(e, "想多试几家公司的尽调") for e in ("b@x.com", "c@x.com") if store.create(e, 2.0)]
    store.create("boss@x.com", 2.0)
    from gw.pages import PRIVACY_VERSION
    store.consent("boss@x.com", PRIVACY_VERSION)
    c.cookies.set("jl_session", make_session("s", "boss@x.com"))
    r = c.post("/_gw/admin/requests", data={"act": "approve", "usd": "3", "sel": ids}, follow_redirects=True)
    assert "已批 2 条" in r.text and store.get("c@x.com").credit_usd == 5.0
    _wait(lambda: len(mails) == 3)                       # 额度批准是交易类：超出上限也照发（留了几个名额）
    # 批量信（邀请）受上限约束：顺延
    c.post("/_gw/admin/invite", data={"email": "new@x.com"})
    import time
    time.sleep(0.2)
    assert len(mails) == 3 and store.mail_stats(0)["pending"] == 1
    assert "24 小时已发 3/2（已满，顺延）" in c.get("/_gw/admin").text
    # 过了 24 小时腾出名额：接着发
    store.db.execute("UPDATE mail_queue SET sent_at = sent_at - 2 * 86400")
    c.post("/_gw/admin/invite", data={"email": "new2@x.com"})                      # 入队会叫醒它
    _wait(lambda: len(mails) == 5)
    assert [m["to"][0] for m in mails[3:]] == ["new@x.com", "new2@x.com"]
    c.__exit__(None, None, None)


def test_mail_queue_pauses_on_resend_quota_without_dropping(store, monkeypatch):
    calls = []

    async def fake_post(self, url, **kw):
        calls.append(kw["json"])
        return httpx.Response(429, json={"name": "daily_quota_exceeded", "message": "You have reached your daily quota"})
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    store.record_blocked("w@x.com", "zh")
    c = _boss(store, mail=True)
    c.post("/_gw/admin/waitlist", data={"act": "invite", "sel": ["w@x.com"]})
    _wait(lambda: calls)
    import time
    time.sleep(0.2)
    m = store.next_mail()
    assert len(calls) == 1 and m["status"] == "pending" and m["tries"] == 0      # 额度用完：停下等，不算失败
    c.__exit__(None, None, None)


def test_admin_reminds_invited_but_not_signed_in(store, monkeypatch):
    mails = []

    async def fake_post(self, url, **kw):
        mails.append(kw["json"])
        return httpx.Response(200)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    store.record_blocked("en@x.com", "en")
    for e in ("en@x.com", "zh@x.com", "cn@x.com", "done@x.com"):
        store.invite(e)                                                          # 被拦记录删了，语言留在邀请里
    store.set_geo("cn@x.com", "1.2.3.4", {"country": "CN"})                    # 不知道界面语言：按 IP 国家推断
    store.create("done@x.com", 2.0)                                             # 已登录的不提醒
    c = _boss(store, mail=True)
    assert "给这 3 人发登录提醒" in c.get("/_gw/admin").text
    r = c.post("/_gw/admin/remind-invites", follow_redirects=True)
    assert "3 封提醒已排队" in r.text
    _wait(lambda: len(mails) == 3)
    by = {m["to"][0]: m for m in mails}
    assert set(by) == {"en@x.com", "zh@x.com", "cn@x.com"}
    assert by["en@x.com"]["subject"] == "Reminder: you're in — joblander beta" and "已加入" not in by["en@x.com"]["html"]
    assert by["cn@x.com"]["subject"] == "提醒：你的 joblander 内测已开通" and "You're" not in by["cn@x.com"]["html"]
    assert "/" in by["zh@x.com"]["subject"]                                    # 什么线索都没有：中英都放
    assert all(i["mailed_at"] for i in store.admin_snapshot(0)["pending_invites"])
    c.__exit__(None, None, None)


# ---------- 维护模式（切流） ----------

def test_maintenance_mode_lets_only_admins_in(store, capsys, monkeypatch):
    from gw import cli
    monkeypatch.setattr(cli, "Store", lambda target: store)
    for e, m in (("a@x.com", "m_1"), ("boss@x.com", "m_2")):
        store.create(e, 2.0)
        store.set_status(e, "ready", machine_id=m, volume_id="vol_" + m)
    cli.main(["maintenance", "on", "预计 11:00 恢复"])
    assert "维护模式：开" in capsys.readouterr().out
    seen = []
    user = _client(store, _fly([]), _upstream(seen), "a@x.com")
    r = user.get("/")
    assert r.status_code == 503 and "正在搬家" in r.text and "预计 11:00 恢复" in r.text and not seen
    assert user.get("/api/tasks").json()["maintenance"] is True
    assert user.get("/healthz").status_code == 200 and user.get("/auth/login", follow_redirects=False).status_code != 503
    boss = _client(store, _fly([]), _upstream(seen), "boss@x.com")
    assert boss.get("/").status_code == 200 and seen                     # 管理员照常进（切流后先自测）
    cli.main(["maintenance", "off"])
    seen.clear()
    assert _client(store, _fly([]), _upstream(seen), "a@x.com").get("/").status_code == 200 and seen


def test_sleeper_neither_wakes_nor_suspends_during_maintenance(store):
    import asyncio
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from gw.sleep import Sleeper
    store.create("a@x.com", 1.0)
    store.set_status("a@x.com", "ready", machine_id="m_1", volume_id="vol_1")
    after_wake = datetime(2026, 10, 13, 2, 36, tzinfo=ZoneInfo("Asia/Singapore")).timestamp()
    for paused, expect in ((True, []), (False, ["POST"])):
        calls = []
        s = Sleeper(store, _fly(calls), _upstream([]), idle_minutes=15, wake_at="02:35", tz="Asia/Singapore",
                    public_host="app.test", now=after_wake - 3600, paused=lambda p=paused: p)
        s.asleep.add("a@x.com")
        asyncio.run(s.tick(now=after_wake))
        assert [m for m, *_ in calls][:1] == expect


# ---------- 功能标签 / 全局预算 / 来源 ----------

def test_meter_records_feature_and_latency_and_drops_bad_tags(store):
    _, key = store.create("a@x.com", 50.0)
    store.create("boss@x.com", 2.0)
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(_openai([])))))
    for tag, stream in (("POST /api/resume/react", True), ("job:nightly_sourcing", False),
                        ("POST /api/company/Acme Secret", False), (None, False)):
        h = {"Authorization": f"Bearer {key}", **({"X-Joblander-Feature": tag} if tag else {})}
        assert client.post("/v1/chat/completions", headers=h,
                           json={"model": "m-pro", "stream": stream, "messages": []}).status_code == 200
    rows = store.db.execute("SELECT feature, latency_ms FROM usage ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["POST /api/resume/react", "job:nightly_sourcing", None, None]   # 夹带内容的标签当没带
    assert all(r[1] is not None and r[1] >= 0 for r in rows)
    assert store.export("a@x.com")["usage"][0]["feature"] == "POST /api/resume/react"
    page = _client(store, _fly([]), _upstream([]), "boss@x.com").get("/_gw/admin").text
    assert "按功能花费" in page and "定制简历" in page and "定时：夜间搜岗" in page and "未标注" in page
    assert "中位数" in page and "P90" in page and "Acme" not in page


def test_global_monthly_budget_alerts_then_pauses_everyone(store):
    _, ka = store.create("a@x.com", 100.0)
    _, kb = store.create("b@x.com", 100.0)
    seen, alerts = [], []

    async def on_budget(level, spent, budget):
        alerts.append(level)
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(_openai(seen))),
                                         tavily_key="tv", monthly_budget_usd=10.0, on_budget=on_budget))
    call = lambda k: client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {k}"},   # noqa: E731
                                 json={"model": "m-pro", "stream": True, "messages": []})
    assert call(ka).status_code == 200                         # $6 → 60%：不告警
    assert alerts == []
    assert call(kb).status_code == 200                         # $12 → 跨过 70% / 90% / 100%：只发最高一档
    assert alerts == [1.0]
    n = len(seen)
    r = call(ka)
    assert r.status_code == 400 and "platform_budget" in r.text and len(seen) == n     # 拒在花钱之前，谁都一样
    assert client.post("/v1/search", headers={"Authorization": f"Bearer {kb}"}, json={"query": "x"}).status_code == 400
    assert call(kb).status_code == 400 and alerts == [1.0]     # 同一档本月不重发
    # 引擎侧：认出是平台预算，不当成用户自己的额度用完
    import sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
    from joblander.llm import PlatformPaused, _http_error
    import urllib.error, io
    e = _http_error(urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(r.content)))
    assert isinstance(e, PlatformPaused) and "平台本月" in str(e)


def test_budget_levels_fire_once_each(store):
    _, key = store.create("a@x.com", 100.0)
    alerts = []

    async def on_budget(level, spent, budget):
        alerts.append(level)
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(_openai([]))),
                                         monthly_budget_usd=8.0, on_budget=on_budget))
    client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                json={"model": "m-pro", "stream": True, "messages": []})      # $6 = 75%
    assert alerts == [0.7]
    page_budget = store.get_kv(f"budget_alert:{__import__('datetime').datetime.now(__import__('zoneinfo').ZoneInfo('Asia/Singapore')):%Y-%m}")
    assert page_budget == "0.7"


def test_no_budget_means_no_cap(store):
    _, key = store.create("a@x.com", 100.0)
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(_openai([])))))
    for _ in range(3):
        assert client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                           json={"model": "m-pro", "stream": True, "messages": []}).status_code == 200


def test_admin_shows_month_spend_against_budget(store):
    store.create("a@x.com", 10.0)
    store.charge("a@x.com", "m-pro", 1, 1, 7.5)
    s = Settings(**{**SETTINGS.__dict__, "digest_at": "", "monthly_budget_usd": 10.0})
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    store.create("boss@x.com", 2.0)
    from gw.pages import PRIVACY_VERSION
    store.consent("boss@x.com", PRIVACY_VERSION)
    c.cookies.set("jl_session", make_session("s", "boss@x.com"))
    page = c.get("/_gw/admin").text
    assert "$7.50 / $10" in page and "75%" in page
    assert "本月花费（未设预算上限）" in _boss(store).get("/_gw/admin").text


def test_source_recorded_on_first_login_only(store, monkeypatch):
    who = []

    def google(req: httpx.Request):
        if "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"email": who[-1], "email_verified": True})
    import gw.web as W
    orig = httpx.AsyncClient
    monkeypatch.setattr(W.httpx, "AsyncClient", lambda *a, **k: orig(transport=httpx.MockTransport(google)))
    store.create("a@x.com", 2.0)
    c = _client(store, _fly([]), _upstream([]))
    # 从官网点进来：官网把外站来源带在链接上；Referer 是官网本身
    r = c.get("/?utm_source=Reddit&utm_campaign=launch-1&ref_host=www.reddit.com&utm_medium=<script>",
              headers={"Referer": "https://ailayoff.me/some/page?secret=1"})
    assert "jl_src" in r.cookies
    for email in ("stranger@x.com", "a@x.com"):
        who.append(email)
        c.cookies.set("jl_state", "st")
        c.get("/auth/callback?code=c&state=st", follow_redirects=False)
    src = {s["email"]: s for s in store.admin_snapshot(0)["sources"]}
    assert src["stranger@x.com"]["utm_source"] == "reddit" and src["stranger@x.com"]["utm_campaign"] == "launch-1"
    assert src["stranger@x.com"]["ref"] == "www.reddit.com" and src["stranger@x.com"]["utm_medium"] is None
    # 之后换了来源再登录：不覆盖
    c.cookies.clear()
    c.get("/", headers={"Referer": "https://news.ycombinator.com/item?id=1"})
    who.append("stranger@x.com")
    c.cookies.set("jl_state", "st")
    c.get("/auth/callback?code=c&state=st", follow_redirects=False)
    src = {s["email"]: s for s in store.admin_snapshot(0)["sources"]}
    assert src["stranger@x.com"]["ref"] == "www.reddit.com" and src["stranger@x.com"]["utm_source"] == "reddit"
    assert src["a@x.com"]["utm_source"] == "reddit"                # 同一个浏览器里先后登录的两个人
    # 自家域名的 Referer 不算来源；直接访问也记一条（来源未知）
    c.cookies.clear()
    c.get("/", headers={"Referer": "https://app.test/"})
    assert "jl_src" not in c.cookies
    page = _boss(store).get("/_gw/admin").text
    assert "来源" in page and "reddit · launch-1" in page and "secret" not in page
    assert store.export("stranger@x.com")["source"][0]["ref"] == "www.reddit.com"
    store.dismiss("stranger@x.com")
    store.delete_user("a@x.com")
    assert store.admin_snapshot(0)["sources"] == []


def test_landing_shows_latest_news_and_news_page_lists_all(store, monkeypatch):
    from datetime import date
    from gw import news
    monkeypatch.setattr(news, "NEWS", [
        {"date": "2026-10-15", "tone": "ok", "zh": ("AI 服务已恢复", "正文<b>没扣额度</b>"), "en": ("AI is back", "Body")},
        {"date": "2026-09-01", "tone": "info", "zh": ("旧公告", "旧"), "en": ("Old", "old")}])
    monkeypatch.setattr(news, "date", type("D", (date,), {"today": classmethod(lambda c: date(2026, 10, 16))}))
    c = _client(store, _fly([]), _upstream([]))
    page = c.get("/").text
    assert 'class="news"' in page and "AI 服务已恢复" in page and "旧公告" not in page
    allp = c.get("/_gw/news").text
    assert "AI 服务已恢复" in allp and "<b>没扣额度</b>" in allp and "旧公告" in allp
    assert "AI is back" in c.get("/_gw/news?lang=en").text
    monkeypatch.setattr(news, "date", type("D", (date,), {"today": classmethod(lambda c: date(2026, 11, 30))}))
    assert 'class="news"' not in c.get("/").text                     # 过了 SHOW_DAYS 就不在登录页挂着（页脚的更新日志链接还在）


def test_engine_treats_credit_exhausted_as_out_of_money_not_rate_limit():
    import io, sys, pathlib, urllib.error
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
    from joblander.llm import RateLimited, _http_error
    body = b'{"error":{"message":"Your credit balance is too low","type":"insufficient_quota","code":"credit_balance_exhausted"}}'
    e = _http_error(urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO(body.replace(b'"insufficient_quota"', b'"requests"'))))
    assert not isinstance(e, RateLimited) and "额度耗尽" in str(e)


def test_retention_counts_only_user_visits_and_reject_reasons_by_country(store):
    import time as _t
    from zoneinfo import ZoneInfo
    from gw import bi
    tz = ZoneInfo("Asia/Singapore")
    now = _t.time()
    _, key = store.create("a@x.com", 5.0)
    store.db.execute("UPDATE users SET created_at=? WHERE email='a@x.com'", (now - 3 * 86400,))
    store.charge("a@x.com", "m-pro", 1, 1, 0.01, feature="job:nightly_sourcing")      # 夜扫花的钱：不算回访
    store.set_geo("a@x.com", "1.2.3.4", {"country": "US", "country_name": "美国"})
    client = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(_openai([])))))
    evs = [{"name": "reject:location", "at": now}, {"name": "reject:location", "at": now}, {"name": "reject:seniority", "at": now},
           {"name": "reject:Acme", "at": now}]                                          # 不在固定类别里：丢
    assert client.post("/v1/events", headers={"Authorization": f"Bearer {key}"}, json={"events": evs}).json()["n"] == 3
    b = bi.compute(store.admin_snapshot(0), tz, now)
    d0, n, cells = next(r for r in b["retention"] if r[1] == 1)
    assert cells[0] == (0, 1)                                                           # 只有夜扫：没回来
    assert b["rejects"] == [("美国", {"location": 2, "seniority": 1})]
    assert not any(k.startswith("reject:") for _, k, _, _ in b["features"])
    store.create("boss@x.com", 2.0)
    page = _client(store, _fly([]), _upstream([]), "boss@x.com").get("/_gw/admin").text
    assert "否决原因" in page and "地点不对" in page and "Acme" not in page


def test_me_carries_latest_news_in_users_language(store, monkeypatch):
    from datetime import date
    from gw import news
    monkeypatch.setattr(news, "NEWS", [{"date": "2026-10-15", "tone": "ok", "zh": ("AI 服务已恢复", "x"), "en": ("AI is back", "x")}])
    monkeypatch.setattr(news, "date", type("D", (date,), {"today": classmethod(lambda c: date(2026, 10, 16))}))
    store.create("a@x.com", 2.0)
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    c.cookies.set("jl_lang", "en")
    assert c.get("/_gw/me").json()["news"] == {"date": "2026-10-15", "tone": "ok", "kind": "", "title": "AI is back",
                                               "url": "/_gw/news?lang=en"}
    assert c.get("/_gw/me?lang=zh").json()["news"]["title"] == "AI 服务已恢复"   # 应用界面语言优先于浏览器语言
    monkeypatch.setattr(news, "date", type("D", (date,), {"today": classmethod(lambda c: date(2026, 12, 1))}))
    assert c.get("/_gw/me").json()["news"] is None


def test_country_forwarded_to_engine_and_client_cannot_forge_it(store, monkeypatch):
    from gw.geo import Geo
    monkeypatch.setattr(Geo, "lookup", lambda self, ip: {"country": "IN", "country_name": "印度"})
    seen = []
    store.create("a@x.com", 2.0)
    store.set_status("a@x.com", "ready", machine_id="m1")
    c = _client(store, _fly([]), _upstream(seen), "a@x.com")
    c.get("/sourcing", headers={"x-joblander-country": "SG"})
    assert seen[-1].headers["x-joblander-country"] == "IN"


def test_changelog_lists_kinds_and_is_linked(store):
    c = _client(store, _fly([]), _upstream([]))
    page = c.get("/_gw/changelog").text
    assert "更新日志" in page and "新功能" in page and "服务状态" in page and "按你所在的地区找岗位" in page
    assert "What's new" in c.get("/_gw/news?lang=en").text
    assert 'href="/_gw/news"' in c.get("/").text


# ---------- 回收闲置机器 ----------

def test_reclaim_keeps_volume_and_returning_user_gets_same_volume(store, monkeypatch):
    import asyncio
    import time as _t
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = _t.time()
    old = now - 10 * 86400
    for e in ("idle@x.com", "ghost@x.com", "active@x.com", "fresh@x.com", "boss@x.com"):
        store.create(e, 2.0)
        store.set_status(e, "ready", machine_id=f"m-{e[:4]}", volume_id=f"v-{e[:4]}")
        store.db.execute("UPDATE users SET created_at=? WHERE email=?", (old, e))
    store.db.execute("UPDATE users SET created_at=? WHERE email='fresh@x.com'", (now - 3600,))
    tz = ZoneInfo("Asia/Singapore")
    day = lambda n: datetime.fromtimestamp(now - n * 86400, tz).strftime("%Y-%m-%d")
    store.touch_day("idle@x.com", day(9))
    store.charge("idle@x.com", "m-pro", 1, 1, 0.01)               # 用过 AI，但 9 天没来
    store.touch_day("ghost@x.com", day(4))                        # 没用过 AI、4 天没来
    store.touch_day("active@x.com", day(1))
    store.charge("active@x.com", "m-pro", 1, 1, 0.01, feature="job:nightly_sourcing")
    assert sorted(store.reclaim_candidates(now, tz, 7, 3, keep={"boss@x.com"})) == ["ghost@x.com", "idle@x.com"]

    calls: list = []
    s = Settings(**{**SETTINGS.__dict__, "digest_at": "", "reclaim_idle_days": 7, "reclaim_ghost_days": 3})
    app = create_web_app(s, store, _fly(calls), _upstream([]))
    gone = asyncio.run(app.state.reclaim_once(now))
    assert sorted(gone) == ["ghost@x.com", "idle@x.com"]
    u = store.get("idle@x.com")
    assert (u.status, u.machine_id, u.volume_id) == ("released", None, "v-idle")      # 卷留着
    assert any(c[0] == "DELETE" and "/machines/m-idle" in c[1] for c in calls)
    assert not any(c[0] == "DELETE" and "/volumes/" in c[1] for c in calls)
    # 回来：等待页说「欢迎回来」，按原卷重新开通
    c = TestClient(app, base_url="https://app.test")
    c.cookies.set("jl_session", make_session("s", "idle@x.com"))
    from gw.pages import PRIVACY_VERSION
    store.consent("idle@x.com", PRIVACY_VERSION)
    assert "欢迎回来" in c.get("/").text
    _wait(lambda: store.get("idle@x.com").status == "ready")
    create = next(c for c in calls if c[0] == "POST" and c[1].endswith("/machines"))
    assert create[2]["config"]["mounts"][0]["volume"] == "v-idle"
    assert not any(c[0] == "POST" and c[1].endswith("/volumes") for c in calls)


def test_mail_ready_requeues_failed_user(store, capsys, monkeypatch):
    from gw import cli
    store.create("late@x.com", 2.0)
    store.set_status("late@x.com", "failed", volume_id="v1", error="machine limit")
    monkeypatch.setenv("GW_DB", store.db.execute("PRAGMA database_list").fetchone()[2])
    cli.main(["mail-ready", "late@x.com"])
    assert store.get("late@x.com").status == "new"
    assert store.mail_pending("late@x.com", "space_ready")
    from gw.notify import render_user
    subj, body = render_user("space_ready", "en", email="late@x.com", url="https://app.test")
    assert "full" in body and "late@x.com" in body


def test_feedback_screenshots_stored_and_admin_only(store):
    import io
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 100
    store.create("a@x.com", 2.0)
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    r = c.post("/_gw/feedback", data={"message": "", "page": "/x"},
               files=[("image", ("a.png", png, "image/png")), ("image", ("b.png", png, "image/png"))])
    assert r.json() == {"ok": True, "images": 2}
    assert c.post("/_gw/feedback", data={"message": "hi there"},
                  files=[("image", ("evil.png", b"<svg onload=alert(1)>", "image/png"))]).json() == {"error": "image_type"}
    ids = [r["id"] for r in store.admin_snapshot(0)["feedback_images"]]
    assert len(ids) == 2
    assert c.get(f"/_gw/admin/feedback-image/{ids[0]}").status_code == 404          # 非管理员拿不到
    boss = _boss(store)
    r = boss.get(f"/_gw/admin/feedback-image/{ids[0]}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content == png
    assert f"/_gw/admin/feedback-image/{ids[0]}" in boss.get("/_gw/admin").text
    assert store.export("a@x.com")["feedback_images"][0]["mime"] == "image/png"
    store.delete_user("a@x.com")
    assert store.admin_snapshot(0)["feedback_images"] == []


def test_admin_follows_admin_language(store):
    """应用菜单的后台链接带 ?lang=：英文界面的管理员看到英文后台（记进 cookie），用户写的内容原样不翻。"""
    import re
    import time as _time
    store.create("boss@x.com", 2.0)
    store.create("ro@x.com", 2.0)
    store.set_status("ro@x.com", "ready", machine_id="m_1")
    store.charge("ro@x.com", "m-pro", 1234, 567, 0.42, feature="POST /api/resume/react", latency_ms=900)
    store.charge("ro@x.com", "m-pro", 10, 5, 0.01, feature="job:nightly_sourcing")
    store.charge("ro@x.com", "m-pro", 10, 5, 0.01)
    store.record_ai_error("ro@x.com", "m-pro", 429, "rate_limit")
    store.add_feedback("ro@x.com", "截图里这个按钮点不动", "/", "zh", "ua")
    store.set_geo("ro@x.com", "1.2.3.4", {"country": "RO", "country_name": "罗马尼亚", "city": "Bucharest",
                                         "region": "", "lat": 44.4, "lon": 26.1})
    d = _time.strftime("%Y-%m-%d")
    store.add_events("ro@x.com", [("GET /sourcing", d, _time.time()), ("reject:location", d, _time.time())])
    store.record_blocked("w@x.com", "en")
    store.invite("inv@x.com")
    store.request_credit("ro@x.com", "在投三家公司，希望多给点额度")
    store.grant("ro@x.com", 1.0, "admin")
    store.charge("ro@x.com", "m-pro", 0, 0, 0.0, note="no_usage")
    store.charge("ro@x.com", "search:tavily", 0, 0, 0.01)
    store.set_kv("openai_bill", json.dumps(_bill(_time.time())))     # 成本对账卡片也得翻干净
    boss = _client(store, _fly([]), _upstream([]), "boss@x.com")
    zh = boss.get("/_gw/admin").text
    assert "用户增长" in zh and "罗马尼亚" in zh
    en = boss.get("/_gw/admin?lang=en&m=已邀请 3 人").text
    assert 'lang="en"' in en and "User growth" in en and "Romania" in en and "Invited 3" in en
    assert "截图里这个按钮点不动" in en and "希望多给点额度" in en                                          # 用户写的反馈不翻
    left = re.sub(r'<td class="fb">.*?</td>', "", en, flags=re.S)
    assert not re.findall(r"[㐀-鿿]+", left), sorted(set(re.findall(r"[^<>\"'\n]*[㐀-鿿][^<>\"'\n]*", left)))
    import shutil, subprocess, tempfile
    if shutil.which("node"):                     # 翻过的脚本还得是合法 JS（地图曾因英文里的直撇号整段不跑）
        for i, js in enumerate(re.findall(r"<script>(.*?)</script>", en, flags=re.S)):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(js)
            r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
            assert r.returncode == 0, (i, r.stderr[-400:])
    assert "User growth" in boss.get("/_gw/admin").text                        # 记住了：下次不带参数也是英文
    assert "用户增长" in boss.get("/_gw/admin?lang=zh").text


# ---------- 成本对账 ----------

def _bill(now: float) -> dict:
    """计量服务存进 kv 的 OpenAI 账单（gw.openai_bill.fetch 的输出）：昨天 proj_a 花 $0.50、proj_b $0.10。"""
    from gw.openai_bill import utc_day
    y = utc_day(now - 86400)
    return {"at": now, "tried": now, "start": int(now // 86400 * 86400 - 29 * 86400),
            "projects": {"proj_a": "joblander", "proj_b": "playground"},
            "costs": [{"day": y, "project": "proj_a", "line_item": "m-pro, input", "usd": 0.30},
                      {"day": y, "project": "proj_a", "line_item": "m-pro, output", "usd": 0.20},
                      {"day": y, "project": "proj_b", "line_item": "m-pro, input", "usd": 0.10}],
            "usage": [{"day": y, "project": "proj_a", "model": "m-pro-2026-09-01", "input": 200_000, "cached": 150_000,
                       "output": 20_000, "requests": 12},
                      {"day": y, "project": "proj_b", "model": "m-pro", "input": 50_000, "cached": 0,
                       "output": 0, "requests": 3}]}


def test_meter_records_cached_tokens_and_dropped_streams(store):
    _, key = store.create("a@x.com", 5.0)

    def handler(req: httpx.Request):
        if json.loads(req.content).get("stream"):                  # 流在 usage 之前就结束了
            return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10,
                                                                  "prompt_tokens_details": {"cached_tokens": 80}}})
    c = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    h = {"Authorization": f"Bearer {key}"}
    assert c.post("/v1/chat/completions", headers=h, json={"model": "m-pro"}).status_code == 200
    assert c.post("/v1/chat/completions", headers=h, json={"model": "m-pro", "stream": True}).status_code == 200
    rows = store.admin_snapshot(0)["usage"]
    assert [(r["prompt_tokens"], r["cached_tokens"], r["note"]) for r in rows] == [(100, 80, None), (0, None, "no_usage")]
    assert store.get("a@x.com").spent_usd == pytest.approx((100 * 2 + 10 * 8) / 1e6)   # 计费照旧按全价


def test_meter_pulls_openai_bill_with_admin_key(store):
    """配了 Admin key：记账时发现账单该拉了就后台拉（Costs / Usage / 项目，分页取完），存进 kv；失败记原因。"""
    _, key = store.create("a@x.com", 5.0)
    calls: list = []

    def handler(req: httpx.Request):
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        calls.append((req.url.path, dict(req.url.params.multi_items()), req.headers["authorization"]))
        if req.url.path.endswith("/costs"):
            if "page" not in req.url.params:
                return httpx.Response(200, json={"data": [{"start_time": 86400 * 20000, "results": [
                    {"amount": {"value": 0.3, "currency": "usd"}, "line_item": "m-pro, input", "project_id": "p1"}]}],
                    "has_more": True, "next_page": "pg2"})
            return httpx.Response(200, json={"data": [{"start_time": 86400 * 20001, "results": [
                {"amount": {"value": 0.2}, "line_item": "m-pro, output", "project_id": "p1"}]}], "has_more": False})
        if req.url.path.endswith("/usage/completions"):
            return httpx.Response(200, json={"data": [{"start_time": 86400 * 20000, "results": [
                {"input_tokens": 10, "input_cached_tokens": 4, "output_tokens": 2, "num_model_requests": 1,
                 "model": "m-pro", "project_id": "p1"}]}], "has_more": False})
        return httpx.Response(200, json={"data": [{"id": "p1", "name": "joblander"}], "has_more": False})
    c = TestClient(create_meter_app(store, "sk", PRICES, httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                                    openai_admin_key="sk-admin-ro"))
    assert c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json={"model": "m-pro"}).status_code == 200
    _wait(lambda: json.loads(store.get_kv("openai_bill") or "{}").get("projects"))
    bill = json.loads(store.get_kv("openai_bill"))
    assert [c["usd"] for c in bill["costs"]] == [0.3, 0.2] and bill["projects"] == {"p1": "joblander"}
    assert bill["usage"][0]["cached"] == 4 and bill["costs"][0]["day"] == "2024-10-04"
    assert {a for _, _, a in calls} == {"Bearer sk-admin-ro"}
    costs_q = next(p for path, p, _ in calls if path.endswith("/costs"))
    assert costs_q["bucket_width"] == "1d" and costs_q["group_by"] in ("project_id", "line_item")
    n = len(calls)
    c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json={"model": "m-pro"})
    assert len(calls) == n                                         # 6 小时内不重拉

    from gw import openai_bill
    import asyncio
    bad = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403, json={})))
    asyncio.run(openai_bill.sync(store, bad, "sk-x"))
    kept = json.loads(store.get_kv("openai_bill"))
    assert kept["error"] == "HTTP 403" and kept["projects"] == {"p1": "joblander"}   # 失败留着上一份


def test_admin_cost_reconciliation(store):
    import re
    import time as _time
    from gw import admin
    now = _time.time()
    store.create("a@x.com", 5.0)
    store.charge("a@x.com", "m-pro", 200_000, 20_000, 0.56, cached=150_000)   # 200k × $2 + 20k × $8 = $0.56
    store.charge("a@x.com", "search:tavily", 0, 0, 0.01)
    store.charge("a@x.com", "m-pro", 0, 0, 0.0, note="no_usage")
    store.db.execute("UPDATE usage SET at = ?", (now - 86400,))
    store.set_kv("openai_bill", json.dumps(_bill(now)))
    snap = store.admin_snapshot(now - 30 * 86400)
    html = admin.render(snap, low_usd=0.5, tz_name="UTC", privacy_version="v2", now=now, prices=PRICES).body.decode()
    card = html[html.index('id="recon"'):]
    card = card[:card.index('<div class="card"')]
    assert "成本对账" in card and "joblander" in card and "playground $0.10" in card
    # 我们记 $0.56（搜索不算）· 按我们价目重算 OpenAI 的 token 也是 $0.56 · 实际 $0.50 → 差 -$0.06
    assert re.search(r"\$0\.56</td><td class=\"n\">\$0\.56</td><td class=\"n\">\$0\.50</td><td[^>]*>-\$0\.06 \(-11%\)", card)
    assert "150,000" in card and "1 次流式调用" in card and "搜索（Tavily）$0.01" in card
    assert "m-pro-2026-09-01" not in card                           # 带日期的模型名对回价目表
    # 顶部数字卡片：OpenAI 实际口径（只算选中的项目），附上占同期记账的比例
    assert '<b>$0.50</b><span>OpenAI 实际 · 7 天（记账的 89%）</span>' in html
    snap["openai_bill"] = None
    empty = admin.render(snap, low_usd=0.5, tz_name="UTC", privacy_version="v2", now=now, prices=PRICES).body.decode()
    assert "还没有 OpenAI 账单数据" in empty and "OpenAI 实际 · 7 天" not in empty


def test_admin_translation_stays_linear_on_long_unbroken_text():
    """英文后台整页翻译：图表数据是一大段没有空格的 JSON，句式规则不许在上面回溯爆炸（曾卡死数分钟）。"""
    import json as _json
    import time as _time
    from gw import admin_en
    data = _json.dumps({"days": [f"2026-10-{i:02d}" for i in range(90)] * 30, "x": list(range(20000)),
                        "s": ["已注册", "a•••b@x.com"] * 2000}, ensure_ascii=False, separators=(",", ":"))
    page = (f'<p>{"a" * 30000}@{"b" * 30000}</p><script type="application/json" id="chart-data">{data}</script>'
            '<div class="flash">已邀请 a•••b@x.com，邮件已排队发送</div>')
    t0 = _time.time()
    out = admin_en.translate(page)
    assert _time.time() - t0 < 3
    assert '"Signed up"' in out and "Invited a•••b@x.com; email queued" in out


# ---------- 付费续用（验证付费意愿） ----------

def test_pay_flow_click_activate_mail_export_delete(store, monkeypatch):
    import re
    from gw.web import make_pay_ref
    queued = []
    monkeypatch.setattr(Store, "enqueue_mail", lambda self, to, kind, lang, ctx=None: queued.append((to, kind, ctx)) or 1)
    monkeypatch.setattr(SETTINGS, "resend_api_key", "re_x")
    monkeypatch.setattr(SETTINGS, "mail_from", "joblander <hi@x.com>")
    store.create("boss@x.com", 2.0)
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 0, 0, 2.0)
    u = _client(store, _fly([]), _upstream([]), "a@x.com")
    assert "pay" not in u.get("/_gw/me").json()                       # 没配就不出现
    monkeypatch.setattr(SETTINGS, "pay_url", "https://buy.stripe.com/test_123")
    monkeypatch.setattr(SETTINGS, "pay_price", "$9")
    assert "pay" not in u.get("/_gw/me").json()                       # 三个都配了才出现
    monkeypatch.setattr(SETTINGS, "pay_credit_usd", 10.0)
    pay = u.get("/_gw/me").json()["pay"]
    ref = make_pay_ref("s", "a@x.com")
    assert pay == {"url": f"https://buy.stripe.com/test_123?client_reference_id={ref}", "price": "$9", "credit_usd": 10.0}
    assert "a@x.com" not in pay["url"] and re.fullmatch(r"jl-[0-9a-f]{12}", ref)   # 邮箱不进网址
    ok = {"Origin": "https://app.test"}
    assert u.post("/_gw/pay-click", headers={"Origin": "https://evil.example"}).status_code == 403
    assert u.post("/_gw/pay-click", headers=ok).json() == {"ok": True}
    assert u.post("/_gw/admin/pay", data={"who": "a@x.com"}, headers=ok).status_code == 404   # 只给管理员

    boss = _client(store, _fly([]), _upstream([]), "boss@x.com")
    page = boss.get("/_gw/admin").text
    assert 'id="pay"' in page and ref in page and "未付" in page and "付费入口已开启" in page
    r = boss.post("/_gw/admin/pay", data={"who": ref}, headers=ok, follow_redirects=True)   # 按 Stripe 上的参考号开通
    assert "已开通 a•••@x.com：加 $10" in r.text
    assert store.get("a@x.com").balance_usd == pytest.approx(10.0)
    assert queued[-1][:2] == ("a@x.com", "paid") and queued[-1][2]["amount"] == "10"
    boss.post("/_gw/admin/pay", data={"who": "nobody@x.com"}, headers=ok)
    assert store.get("a@x.com").balance_usd == pytest.approx(10.0)
    page = boss.get("/_gw/admin").text
    assert "已付" in page and "Stripe · $9" in page
    en = boss.get("/_gw/admin?lang=en").text
    assert not re.findall(r"[㐀-鿿]+", re.sub(r'<td class="fb">.*?</td>', "", en, flags=re.S))

    ex = store.export("a@x.com")
    assert len(ex["pay_clicks"]) == 1 and ex["payments"][0]["credit_usd"] == 10.0
    store.delete_user("a@x.com")
    assert store.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM pay_clicks").fetchone()[0] == 0


def test_paid_mail_renders_both_languages():
    from gw.notify import render_user
    for lg, word in (("zh", "付款已收到"), ("en", "Payment received")):
        subject, body = render_user("paid", lg, email="a@x.com", amount="10", balance="10.00")
        assert word in subject and "$10" in body and "a@x.com" in body


def test_cli_mail_pay_offer_dry_run_then_send(store, monkeypatch, capsys):
    """余额低的人发「可以付费续用」：默认只列名单；跳过管理员、已付费、已收过的；没配付费入口不发。"""
    from gw import cli
    from gw.notify import render_user
    monkeypatch.setenv("GW_DB", store.db.execute("PRAGMA database_list").fetchone()[2])
    for e in ("low@x.com", "boss@x.com", "paid@x.com", "rich@x.com"):
        store.create(e, 2.0)
    for e in ("low@x.com", "boss@x.com", "paid@x.com"):
        store.charge(e, "m-pro", 0, 0, 1.8)
    store.record_payment("paid@x.com", 0.1, "test")                  # 付过费（余额仍低）
    monkeypatch.setenv("ADMIN_EMAILS", "boss@x.com")
    with pytest.raises(SystemExit):
        cli.main(["mail-pay-offer"])                                 # 付费入口没配
    monkeypatch.setenv("PAY_URL", "https://buy.stripe.com/x")
    monkeypatch.setenv("PAY_PRICE", "$9")
    monkeypatch.setenv("PAY_CREDIT_USD", "9")
    cli.main(["mail-pay-offer"])
    out = capsys.readouterr().out
    assert "low@x.com" in out and "boss@x.com" not in out and "paid@x.com" not in out and "rich@x.com" not in out
    assert not store.mail_pending("low@x.com", "pay_offer")         # 演练不发
    cli.main(["mail-pay-offer", "--send"])
    assert store.mail_pending("low@x.com", "pay_offer")
    cli.main(["mail-pay-offer", "--send"])                          # 不重复发
    assert store.db.execute("SELECT COUNT(*) FROM mail_queue WHERE kind='pay_offer'").fetchone()[0] == 1
    for lg, word in (("zh", "付费续用"), ("en", "top up")):
        subj, body = render_user("pay_offer", lg, email="low@x.com", balance="0.20", price="$9", credit="9")
        assert word in subj and "$9" in body and "$0.20" in body and "/settings#account" in body


def test_transactional_mail_jumps_the_queue(store):
    """付款开通这类交易邮件排在批量信（登录提醒等）前面发。"""
    for i in range(3):
        store.enqueue_mail(f"r{i}@x.com", "invite_reminder", "en")
    store.enqueue_mail("payer@x.com", "paid", "en", {"amount": "9", "balance": "9.00"})
    assert store.next_mail()["kind"] == "paid"
    store.mail_done(store.next_mail()["id"])
    assert store.next_mail()["to_email"] == "r0@x.com"


def test_account_page_lists_credit_history_without_internal_reasons(store):
    """用户自己的「用量明细」页列出额度记录：按类别显示（付费续用 / 注册赠送 / 申请批准 / 赠送），不露管理员邮箱。"""
    store.create("a@x.com", 2.0)                                       # 注册赠送
    store.grant("a@x.com", 3.0, "后台手工发放（boss@x.com）")
    rid = store.request_credit("a@x.com", "在投三家公司，希望多给点额度")
    store.decide_request(rid, True, 5.0, f"额度申请 #{rid} 批准（boss@x.com）")
    store.record_payment("a@x.com", 9.0, "Stripe · $9")
    c = _client(store, _fly([]), _upstream([]), "a@x.com")
    zh = c.get("/_gw/account").text
    assert all(w in zh for w in ("额度记录", "付费续用", "+$9.00", "注册赠送", "额度申请批准", "赠送"))
    assert "boss@x.com" not in zh and zh.index("付费续用") < zh.index("注册赠送")    # 新的在前
    c.cookies.set("jl_lang", "en")
    en = c.get("/_gw/account").text
    assert "Credit history" in en and "Paid top-up" in en and "boss@x.com" not in en


def test_slow_engine_gets_a_friendly_warming_page_for_navigations(store, monkeypatch):
    """引擎冷启动（一时没回）：浏览器整页打开先给唤醒页（纸飞机 + 鼓励的话），页面带 x-jl-wait 再请求时照常等；
    接口请求、引擎回得快的时候都不受影响。"""
    import asyncio
    seen = []

    async def handler(req: httpx.Request):
        seen.append(dict(req.headers))
        if req.url.path == "/slow":
            await asyncio.sleep(0.6)
        return httpx.Response(200, text="<html>engine page</html>", headers={"content-type": "text/html"})
    monkeypatch.setattr(SETTINGS, "warm_wait_s", 0.2)
    store.create("a@x.com", 2.0)
    store.set_status("a@x.com", "ready", machine_id="m1")
    c = _client(store, _fly([]), httpx.AsyncClient(transport=httpx.MockTransport(handler)), "a@x.com")
    nav = {"sec-fetch-mode": "navigate", "accept": "text/html,application/xhtml+xml"}
    r = c.get("/slow", headers=nav)
    assert "正在唤醒你的作战室" in r.text and "x-jl-wait" in r.text and r.headers["cache-control"] == "no-store"
    assert "engine page" in c.get("/slow", headers={**nav, "x-jl-wait": "1"}).text      # 唤醒页自己再请求：等到底
    assert "engine page" in c.get("/slow").text                                        # 不是整页导航：照常等
    assert "engine page" in c.get("/fast", headers=nav).text                           # 引擎回得快：直接给
    assert all("x-jl-wait" not in h for h in seen)                                     # 这个头不往引擎带
    c.cookies.set("jl_lang", "en")
    assert "Waking up your War Room" in c.get("/slow", headers=nav).text


def test_cron_sends_queued_mail_inside_the_request(store, monkeypatch):
    """网关不常占 CPU 时，发信靠 Cloud Scheduler 每分钟调 /_gw/cron：请求挂着把队列发完再返回。"""
    mails = []

    async def fake_post(self, url, **kw):
        mails.append(kw["json"])
        return httpx.Response(200)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    s = Settings(**{**SETTINGS.__dict__, "digest_at": "", "mail_gap_s": 0, "resend_api_key": "re_x",
                    "mail_from": "joblander <hi@x.com>", "feedback_to": "boss@x.com"})
    store.create("a@x.com", 2.0)
    for i in range(3):
        store.enqueue_mail("a@x.com", "credit_granted", "en", {"amount": "1", "balance": "3.00"})
    c = TestClient(create_web_app(s, store, _fly([]), _upstream([])), base_url="https://app.test")
    with c:
        r = c.post("/_gw/cron")
    assert r.json() == {"ok": True, "pending": 0} and len(mails) == 3


def test_client_ip_behind_lb_or_direct(monkeypatch):
    from gw.geo import client_ip

    class R:
        client = None
        headers = {"x-forwarded-for": "6.6.6.6, 1.2.3.4, 34.1.1.1"}
    monkeypatch.setenv("GW_MODE", "gcp")
    assert client_ip(R()) == "1.2.3.4"                      # 负载均衡：倒数第二段
    monkeypatch.setenv("GW_BEHIND_LB", "0")
    assert client_ip(R()) == "34.1.1.1"                     # 直连 Cloud Run：最后一段


def test_unexpected_errors_show_a_friendly_self_refreshing_page(store, monkeypatch):
    """数据库重启 / 连不上这类意外错误：页面给说明、30 秒自己刷新，接口给 503，而不是光秃秃的 500。"""
    store.create("a@x.com", 2.0)
    c = TestClient(create_web_app(SETTINGS, store, _fly([]), _upstream([])), base_url="https://app.test",
                   raise_server_exceptions=False)
    c.cookies.set("jl_session", make_session("s", "a@x.com"))
    monkeypatch.setattr(Store, "get", lambda self, e: (_ for _ in ()).throw(RuntimeError("db down")))
    r = c.get("/pipeline", headers={"accept": "text/html"})
    assert r.status_code == 200 and "服务升级中" in r.text and 'http-equiv="refresh" content="30"' in r.text
    assert c.get("/_gw/me").status_code == 503


def test_gateway_serves_the_site_by_host_from_the_bucket(store, monkeypatch):
    """去掉负载均衡后：ailayoff.me / www 由网关从官网存储桶取文件；目录取 index.html，找不到回首页（404）；
    /_pv 照旧走埋点；app 域名不受影响。"""
    got = []
    files = {"index.html": (b"<h1>home</h1>", "text/html"), "interested/index.html": (b"<h1>ok</h1>", "text/html")}

    async def fake_get(self, url, **kw):
        got.append(url)
        key = url.split("/site-bkt/", 1)[1]
        if key in files:
            return httpx.Response(200, content=files[key][0], headers={"content-type": files[key][1]})
        return httpx.Response(404)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(SETTINGS, "site_bucket", "site-bkt")
    monkeypatch.setattr(SETTINGS, "site_domain", "ailayoff.me")
    c = TestClient(create_web_app(SETTINGS, store, _fly([]), _upstream([])), base_url="https://ailayoff.me")
    r = c.get("/")
    assert r.status_code == 200 and "home" in r.text and r.headers["cache-control"] == "public, max-age=600"
    assert "ok" in c.get("/interested").text and "ok" in c.get("/interested/").text
    r = c.get("/nope")
    assert r.status_code == 404 and "home" in r.text
    assert "ok" in c.get("/interested", headers={"host": "www.ailayoff.me"}).text
    n = len(got)
    c.get("/")
    assert len(got) == n                                            # 60 秒内走缓存
    assert c.post("/").status_code == 405
    app = TestClient(create_web_app(SETTINGS, store, _fly([]), _upstream([])), base_url="https://app.test")
    assert "home" not in app.get("/").text                          # app 域名照旧是登录页


def test_client_ip_during_lb_to_direct_switch(monkeypatch):
    """DNS 切换期间两种来路并存：末段是负载均衡自己的 IP 就取倒数第二段，否则取末段。"""
    from gw.geo import client_ip

    class R:
        client = None

        def __init__(self, xff):
            self.headers = {"x-forwarded-for": xff}
    monkeypatch.setenv("GW_MODE", "gcp")
    monkeypatch.setenv("GW_LB_IP", "35.241.14.247")
    assert client_ip(R("6.6.6.6, 1.2.3.4, 35.241.14.247")) == "1.2.3.4"
    assert client_ip(R("6.6.6.6, 5.6.7.8")) == "5.6.7.8"


def test_cli_admin_text_prints_the_dashboard_as_plain_text(store, monkeypatch, capsys):
    """浏览器不方便时用 gw.cli admin-text 看后台：数字同一套计算，没有脚本 / 样式 / 图表数据。"""
    from gw import cli
    monkeypatch.setenv("GW_DB", store.db.execute("PRAGMA database_list").fetchone()[2])
    store.create("a@x.com", 2.0)
    store.charge("a@x.com", "m-pro", 100, 10, 0.5)
    store.record_payment("a@x.com", 9.0, "Stripe · $9")
    cli.main(["admin-text"])
    out = capsys.readouterr().out
    assert "用户增长" in out and "付费人数（累计）" in out and "已开通" in out and "a•••@x.com" in out
    assert "<script" not in out and "function" not in out and "chart-data" not in out


def test_free_credit_requests_close_once_paying_is_open(store, monkeypatch):
    """开放付费后不再受理免费额度申请（验证真实付费意愿）；没开付费时照旧。"""
    store.create("a@x.com", 2.0)
    u = _client(store, _fly([]), _upstream([]), "a@x.com")
    ok = {"Origin": "https://app.test"}
    monkeypatch.setattr(SETTINGS, "pay_url", "https://buy.stripe.com/x")
    monkeypatch.setattr(SETTINGS, "pay_price", "$9")
    monkeypatch.setattr(SETTINGS, "pay_credit_usd", 9.0)
    assert u.post("/_gw/credit-request", data={"message": "在投三家公司，希望多给点额度"}, headers=ok).json() == {"error": "closed"}
    monkeypatch.setattr(SETTINGS, "pay_credit_usd", 0.0)
    assert u.post("/_gw/credit-request", data={"message": "在投三家公司，希望多给点额度"}, headers=ok).json()["ok"]

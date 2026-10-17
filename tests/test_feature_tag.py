"""云端版的功能标签：AI / 搜索调用带上「当前在做哪件事」，网关按它记每个功能的花费。"""

import time

from joblander.llm import FEATURE


def test_metered_calls_carry_feature_header_direct_calls_dont(monkeypatch):
    from joblander import llm as L
    seen = []
    monkeypatch.setattr(L, "_http_sse_text", lambda url, body, headers, timeout=300: seen.append(headers) or "ok")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    tok = FEATURE.set("POST /api/resume/react")
    try:
        L.OpenAIChat("gpt-4o", base_url="http://meter/v1").generate("hi")
        L.OpenAIChat("gpt-4o").generate("hi")                    # 本机直连 OpenAI：不带
    finally:
        FEATURE.reset(tok)
    L.OpenAIChat("gpt-4o", base_url="http://meter/v1").generate("hi")   # 没有当前功能：不带
    assert seen[0]["X-Joblander-Feature"] == "POST /api/resume/react"
    assert "X-Joblander-Feature" not in seen[1] and "X-Joblander-Feature" not in seen[2]


def test_request_route_and_background_task_inherit_feature(tmp_path, monkeypatch):
    from tests.test_cloud_ui import _client
    monkeypatch.setenv("OPENAI_BASE_URL", "http://meter/v1")
    monkeypatch.delenv("JOBLANDER_TASKS_SYNC", raising=False)
    c = _client(tmp_path, monkeypatch, cloud=True)
    app = c.app
    from joblander.web.app import TASKS, start_task

    @app.get("/_t/now/{x}")
    def now(x: str):
        return {"f": FEATURE.get()}

    @app.post("/_t/task/{x}")
    def task(x: str):
        return {"tid": start_task("t", "t", lambda: FEATURE.get())}
    assert c.get("/_t/now/acme-secret").json() == {"f": "GET /_t/now/{x}"}       # 模板，不含具体值
    tid = c.post("/_t/task/acme").json()["tid"]
    for _ in range(100):
        if TASKS[tid]["status"] != "running":
            break
        time.sleep(0.02)
    assert TASKS[tid]["result"] == "POST /_t/task/{x}"
    assert FEATURE.get() == ""


def test_daemon_jobs_are_tagged(tmp_path):
    from joblander.daemon import Daemon
    seen = []
    d = Daemon.__new__(Daemon)
    d.jobs = [("nightly_sourcing", lambda: seen.append(FEATURE.get()))]
    d.running = None
    d._save_state = lambda: None
    d.tick()
    assert seen == ["job:nightly_sourcing"] and FEATURE.get() == ""


def test_search_threads_keep_feature(monkeypatch):
    from joblander import search as S
    seen = []
    monkeypatch.setattr(S, "_providers", lambda cfg: [{"provider": "gateway", "url": "http://meter/v1/search"}])
    monkeypatch.setattr(S, "_one_provider", lambda pv, q, n: seen.append(FEATURE.get()) or [])
    tok = FEATURE.set("POST /api/company/research")
    try:
        S.web_search(None, "q")
    except Exception:                                          # noqa: BLE001  空结果怎么报错不关心
        pass
    finally:
        FEATURE.reset(tok)
    assert seen == ["POST /api/company/research"]


def test_reject_reason_is_kept_and_reported_as_fixed_category(tmp_path, monkeypatch):
    import json
    from joblander import telemetry
    from tests.test_cloud_ui import _client
    monkeypatch.setenv("OPENAI_BASE_URL", "http://meter/v1")
    c = _client(tmp_path, monkeypatch, cloud=True)
    props = tmp_path / "ws" / "07-proposals"
    props.mkdir(parents=True, exist_ok=True)
    seen = {}
    monkeypatch.setattr("joblander.web.app.reject_proposal",
                        lambda cfg, f, reason: seen.update(f=f, reason=reason) or {"rejected": f})
    telemetry.drain()
    assert c.post("/api/proposal/reject", data={"file": "p1.json", "reason": "location"}).status_code == 200
    assert c.post("/api/proposal/reject", data={"file": "p2.json", "reason": "batch: low-fit/noise"}).status_code == 200
    names = [n for n, _ in telemetry.drain()]
    assert names.count("reject:location") == 1 and not any("batch" in n or "p1" in n for n in names)
    assert seen["reason"] == "batch: low-fit/noise"
    html = c.get("/sourcing").text
    assert "rejectAsk(" in html and "为什么否决" in html


def test_task_label_returned_in_ui_language(tmp_path, monkeypatch):
    """后台任务的提示条用接口返回的 label：英文界面下必须是英文（曾经写死中文）。"""
    from tests.test_cloud_ui import _client
    monkeypatch.setenv("JOBLANDER_TASKS_SYNC", "1")
    monkeypatch.setattr("joblander.compensation.build_comp_report",
                        lambda *a, **k: __import__("pathlib").Path("r.md"))   # 不碰网络与模型
    c = _client(tmp_path, monkeypatch, cloud=False)
    from joblander.web import app as A
    A.load_config().raw["ui_lang"] = "en"
    out = c.post("/api/comp/research", data={"keywords": "PM"}).json()
    assert out["task"] and out["label"] and not any("一" <= ch <= "鿿" for ch in out["label"])


def test_pasted_leads_pinned_even_when_unscored(tmp_path, monkeypatch):
    """手动贴入的机会置顶单列（含旧提案），不被折叠进「低匹配」；自动搜到的照旧按分数分组。"""
    import json
    from tests.test_cloud_ui import _client
    c = _client(tmp_path, monkeypatch, cloud=False)
    d = tmp_path / "ws" / "12-intake"
    d.mkdir(parents=True, exist_ok=True)
    mk = lambda name, **kw: (d / name).write_text(json.dumps({"kind": "lead.intake", "approved": None, "dedupe": {}, **kw}))
    mk("2026-10-17-1-a.json", lead={"company": "PastedCo", "position": "PM"}, fit={}, source_hint="whatsapp",
       raw_excerpt="hi there", manual=True)
    mk("2026-10-16-1-b.json", lead={"company": "OldPaste", "position": "PM"}, fit={"fit": 1}, source_hint="linkedin",
       raw_excerpt="Hiring a PM at OldPaste…")                       # 旧提案：没有 manual 标记
    mk("2026-10-16-2-c.json", lead={"company": "AutoCo", "position": "PM"}, fit={"fit": 1}, source_hint="linkedin",
       raw_excerpt="LINKEDIN Product Manager · PM @ AutoCo")
    mk("2026-10-16-3-d.json", lead={"company": "TargetCo", "position": "PM", "target": True}, fit={"fit": 4},
       source_hint="targets", raw_excerpt="TARGETS TargetCo · PM @ TargetCo")
    from joblander.sourcing import save_prefs
    from joblander.web import app as A
    save_prefs(A.load_config(), {"targets": ["TargetCo"]})          # 有目标公司时，置顶一节不能被目标公司的岗位顶替
    html = c.get("/sourcing").text
    sec = html.split('id="mine"')[1]
    sec = sec[:sec.index("AutoCo")]                                 # 置顶一节在所有自动搜到的之前
    assert "PastedCo" in sec and "OldPaste" in sec
    assert sec.index("PastedCo") < sec.index("OldPaste")            # 新的在前
    assert html.count("PastedCo") == html.count("OldPaste")         # 只出现在置顶一节，不重复进分组
    assert "TargetCo" not in html.split('id="mine"')[1].split('id="targets"')[0]

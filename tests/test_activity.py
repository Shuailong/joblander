"""云端版：N 天没自己打开过的账户，夜扫与周报不跑（不来的人不再天天花 AI 钱）。"""

import time

from joblander import activity
from joblander.config import Config


def _cfg(tmp_path):
    ws = tmp_path / "ws"
    (ws / "08-events").mkdir(parents=True)
    return Config(raw={"workspace_dir": str(ws)}, path=tmp_path / "c.yaml")


def test_idle_only_in_cloud_and_grace_for_accounts_without_record(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.delenv("JOBLANDER_MODE", raising=False)
    monkeypatch.delenv("JOBLANDER_GATEWAY_TOKEN", raising=False)
    assert not activity.idle(cfg, now=10**10)                    # 本机版从不跳过
    monkeypatch.setenv("JOBLANDER_MODE", "multi")
    now = time.time()
    assert not activity.idle(cfg, now=now)                       # 没记录：记成现在，给满宽限期
    assert activity.last(cfg) == int(now)
    assert not activity.idle(cfg, now=now + 6 * 86400)
    assert activity.idle(cfg, now=now + 8 * 86400)
    monkeypatch.setenv("JOBLANDER_IDLE_SKIP_DAYS", "0")
    assert not activity.idle(cfg, now=now + 80 * 86400)           # 可关


def test_note_writes_at_most_hourly(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(activity, "_written", {})
    activity.note(cfg, now=1000.0)
    activity.note(cfg, now=2000.0)                                # 一小时内不再写
    assert activity.last(cfg) == 1000
    activity.note(cfg, now=1000.0 + 3600)
    assert activity.last(cfg) == 4600


def test_daemon_skips_nightly_and_weekly_for_idle_accounts(tmp_path, monkeypatch):
    from joblander import daemon as dmod
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("JOBLANDER_MODE", "multi")
    (cfg.workspace_dir / activity.FILE).write_text(str(int(time.time() - 30 * 86400)))
    ran = []
    monkeypatch.setattr("joblander.sourcing.source_all", lambda *a, **k: ran.append("sourcing") or {})
    d = dmod.Daemon(cfg)
    monkeypatch.setattr(d, "_due_daily", lambda *a, **k: True)
    monkeypatch.setattr(d, "_llm", lambda *a, **k: None)
    d.job_nightly_sourcing()
    d.job_weekly()
    assert ran == []
    log = (cfg.workspace_dir / "08-events" / "event-log.jsonl").read_text()
    assert log.count("job.skipped") == 2 and "nightly_sourcing" in log and "weekly_report" in log
    activity.note(cfg)                                            # 回来了：次日照常
    monkeypatch.setattr(activity, "_written", {})
    activity.note(cfg)
    d.job_nightly_sourcing()
    assert ran == ["sourcing"]

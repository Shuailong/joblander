"""CloudPath 与 pathlib.Path 行为一致：同一串操作分别跑在本地临时目录与账户空间（内存后端），
每一步的可观察结果（内容、列表、异常类型）必须相同。另测账户空间走不出自己的根、账户之间互不可见。"""

from __future__ import annotations

import pytest

from joblander.eventlog import EventLog
from joblander.storage.cloudpath import CloudPath
from joblander.storage.memfs import MemoryStore


def _cloud_root(tenant: str = "tenant-aaaaaa", store: MemoryStore | None = None) -> CloudPath:
    store = store or MemoryStore()
    store.create_tenant(tenant)
    return CloudPath(store.fs(tenant))


def _try(fn):
    try:
        return ("ok", fn())
    except Exception as e:                      # 比较异常类型，不比较消息
        return ("err", type(e).__name__)


def scenario(root) -> list:
    out = []
    ws = root / "workspace"
    out.append(_try(lambda: ws.mkdir()))
    out.append(_try(lambda: ws.mkdir()))                                  # FileExistsError
    out.append(_try(lambda: ws.mkdir(exist_ok=True)))
    out.append(_try(lambda: (ws / "a" / "b").mkdir()))                    # FileNotFoundError
    out.append(_try(lambda: (ws / "a" / "b").mkdir(parents=True)))
    f = ws / "a" / "note.md"
    out.append(_try(lambda: f.write_text("第一行\r\nsecond\n", encoding="utf-8")))
    out.append(_try(lambda: f.read_text(encoding="utf-8")))               # 通用换行：\r\n → \n
    out.append(_try(lambda: f.read_bytes()))
    with f.open("a", encoding="utf-8") as fh:
        fh.write("追加\n")
    out.append(_try(lambda: f.read_text(encoding="utf-8")))
    out.append(_try(lambda: f.stat().st_size))
    out.append(_try(lambda: (ws / "missing.txt").read_text()))            # FileNotFoundError
    out.append(_try(lambda: (ws / "nodir" / "x.txt").write_text("x")))    # FileNotFoundError
    out.append(_try(lambda: (ws / "a").read_text()))                      # IsADirectoryError
    (ws / "a" / "b" / "deep.md").write_text("deep", encoding="utf-8")
    (ws / "a" / "data.json").write_bytes(b'{"k": 1}')
    (ws / ".credentials").mkdir()
    (ws / ".credentials" / "tok.json").write_text("{}", encoding="utf-8")
    out.append(sorted(p.name for p in ws.iterdir()))
    out.append(sorted(p.relative_to(ws).as_posix() for p in ws.glob("a/*.json")))
    out.append(sorted(p.relative_to(ws).as_posix() for p in ws.glob("**/*.md")))
    out.append(sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file()))
    out.append(sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_dir()))
    out.append((f.exists(), f.is_file(), f.is_dir(), (ws / "a").is_dir(), (ws / "zz").exists()))
    out.append((f.name, f.stem, f.suffix, f.with_suffix(".txt").name, f.parent.name))
    # 改名：文件、覆盖已有文件、整个目录
    g = f.rename(ws / "a" / "renamed.md")
    out.append((f.exists(), g.read_text(encoding="utf-8")))
    (ws / "a" / "other.md").write_text("other", encoding="utf-8")
    (ws / "a" / "other.md").replace(g)
    out.append(g.read_text(encoding="utf-8"))
    moved = (ws / "a" / "b").rename(ws / "moved")
    out.append(sorted(p.relative_to(ws).as_posix() for p in moved.rglob("*")))
    out.append((ws / "a" / "b").exists())
    out.append(_try(lambda: (ws / "a").rmdir()))                          # 非空：OSError
    out.append(_try(lambda: g.unlink()))
    out.append(_try(lambda: g.unlink()))                                  # FileNotFoundError
    out.append(_try(lambda: g.unlink(missing_ok=True)))
    out.append(_try(lambda: (ws / "a" / "data.json").open("x")))          # FileExistsError
    out.append(_try(lambda: ws.joinpath("a", "data.json").read_text()))
    return out


def test_cloudpath_matches_pathlib(tmp_path):
    local = scenario(tmp_path)
    cloud = scenario(_cloud_root())
    for i, (a, b) in enumerate(zip(local, cloud)):
        assert a == b, f"第 {i} 步不一致：本地 {a!r} ≠ 账户空间 {b!r}"
    assert len(local) == len(cloud)


def test_eventlog_on_both_backends(tmp_path):
    for root in (tmp_path, _cloud_root()):
        log = EventLog(root / "workspace" / "08-events" / "event-log.jsonl")
        for i in range(5):
            log.append("k", "test", {"i": i})
        assert [e["payload"]["i"] for e in log.tail(2)] == [3, 4]
        assert log.last("k")["payload"]["i"] == 4
        assert log.count() == 5


def test_cannot_escape_tenant_root():
    root = _cloud_root()
    ws = root / "workspace"
    ws.mkdir()
    assert (ws / "/etc/passwd").key == "etc/passwd"           # 绝对路径落在账户根下
    assert (ws / "../../../../x").resolve().key == "x"         # .. 夹在账户根
    p = ws / "a.txt"
    assert ws.from_str(str(p)) == p                            # 字符串往返（网页表单回传路径）
    assert str(p) == "/data/workspace/a.txt"


def test_tenants_cannot_see_each_other():
    store = MemoryStore()
    a = _cloud_root("tenant-aaaaaa", store)
    b = _cloud_root("tenant-bbbbbb", store)
    (a / "secret.txt").write_text("A 的薪资底线", encoding="utf-8")
    assert not (b / "secret.txt").exists()
    assert list(b.iterdir()) == []
    with pytest.raises(OSError):
        (a / "secret.txt").rename(b / "stolen.txt")            # 跨账户移动直接拒绝
    assert a / "secret.txt" != b / "secret.txt"


def test_listing_entries_spare_extra_stats_and_go_stale_on_write():
    """glob / iterdir 顺带拿到的条目：之后 stat / read 不再多问存储；本对象改了就作废。"""
    from joblander.storage.cloudpath import CloudPath
    from joblander.storage.memfs import MemoryStore
    store = MemoryStore()
    store.create_tenant("t1")
    fs = store.fs("t1")
    root = CloudPath(fs)
    (root / "d").mkdir()
    for i in range(3):
        (root / "d" / f"{i}.json").write_text("{}")
    calls = []
    orig = type(fs).stat
    type(fs).stat = lambda self, k: calls.append(k) or orig(self, k)
    try:
        files = sorted(root.joinpath("d").glob("*.json"))
        calls.clear()
        for f in files:
            f.stat(); f.read_text()
        assert calls == []                                   # 全靠列目录时的条目
        files[0].write_text('{"x": 1}')
        assert files[0].stat().st_size == len('{"x": 1}')   # 写过之后重新问存储
    finally:
        type(fs).stat = orig


def test_pending_cache_rereads_changed_files(tmp_path):
    import json, os, time
    from joblander.applyops import list_pending
    from joblander.config import Config
    cfg = Config(raw={"workspace_dir": str(tmp_path), "sentinel": {"rules": []}}, path=tmp_path / "c.yaml")
    d = tmp_path / "12-intake"
    d.mkdir()
    f = d / "a.json"
    f.write_text(json.dumps({"approved": None, "lead": {"company": "Old"}}))
    assert list_pending(cfg)[0]["lead"]["company"] == "Old"
    list_pending(cfg)[0]["lead"]["company"] = "mutated"       # 调用方改了也不污染缓存
    assert list_pending(cfg)[0]["lead"]["company"] == "Old"
    f.write_text(json.dumps({"approved": None, "lead": {"company": "Newer"}}))
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert list_pending(cfg)[0]["lead"]["company"] == "Newer"
    f.unlink()
    assert list_pending(cfg) == []


def test_read_texts_batches_cloud_reads_and_falls_back_locally(tmp_path):
    """批量读：云端路径一次 read_many（不再逐个 stat + read）；本机路径逐个读；读不到给 None。"""
    from joblander.storage.cloudpath import CloudPath, read_texts
    from joblander.storage.memfs import MemoryStore
    store = MemoryStore()
    store.create_tenant("t1")
    fs = store.fs("t1")
    root = CloudPath(fs)
    (root / "d").mkdir()
    for i in range(3):
        (root / "d" / f"{i}.txt").write_text(f"v{i}")
    calls = []
    for name in ("stat", "read", "read_many"):
        orig = getattr(type(fs), name)
        setattr(fs, name, (lambda o, n: lambda *a: calls.append(n) or o(fs, *a))(orig, name))
    got = read_texts([root / "d" / "0.txt", root / "d" / "nope.txt", root / "d" / "2.txt"])
    assert got == ["v0", None, "v2"] and calls == ["read_many"]
    (tmp_path / "a.txt").write_text("A")
    assert read_texts([tmp_path / "a.txt", tmp_path / "b.txt"]) == ["A", None]


def test_command_center_reads_company_timelines_in_one_batch(tmp_path):
    import json
    from joblander.company import all_local_entries
    from joblander.config import Config
    from joblander.diary import today_battle_events
    cfg = Config(raw={"workspace_dir": str(tmp_path)}, path=tmp_path / "c.yaml")
    for name, date in (("Acme", "2026-10-22"), ("Beta", "2026-10-01")):
        d = tmp_path / "18-companies" / name
        d.mkdir(parents=True)
        (d / "timeline.jsonl").write_text(json.dumps({"date": date, "kind": "interview", "title": "R1"}) + "\n")
    (tmp_path / "18-companies" / "Empty").mkdir()
    assert sorted(all_local_entries(cfg)) == ["Acme", "Beta"]
    ev = today_battle_events(cfg, "2026-10-22")
    assert [(e["company"], e["title"]) for e in ev] == [("Acme", "R1")]


def test_eventlog_last_many_single_pass_and_byte_prefilter(tmp_path):
    """新机会页一次找三类事件：只读一遍日志；正文里提到事件名的别的事件不算数。"""
    import json
    from joblander.eventlog import EventLog
    log = EventLog(tmp_path / "event-log.jsonl")
    log.append("sourcing.linkedin_run", "s", {"n": 1})
    log.append("job.note", "s", {"text": "mentions sourcing.mcf_run"})
    log.append("sourcing.linkedin_run", "s", {"n": 2})
    got = log.last_many(["sourcing.mcf_run", "sourcing.linkedin_run", "sourcing.targets_run"])
    assert got["sourcing.mcf_run"] is None and got["sourcing.targets_run"] is None
    assert got["sourcing.linkedin_run"]["payload"] == {"n": 2}
    assert log.last("sourcing.mcf_run") is None and log.last("sourcing.linkedin_run")["payload"] == {"n": 2}
    assert EventLog(tmp_path / "none.jsonl").last_many(["x"]) == {"x": None}

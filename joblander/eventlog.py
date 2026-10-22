"""Event Log — append-only JSONL，唯一事实源（DESIGN P3 / ADR-1）。

P0 形态：单文件、单进程、无锁。重放 = 重建投影 = 回归测试。
路径可以是本地 Path，也可以是账户空间的 CloudPath（多租户形态）：一律经 path.open 读写。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterator

from joblander.storage import as_path
from joblander.tz import LOCAL_TZ as SGT   # 单一来源，JOBLANDER_TZ 可覆盖


class EventLog:
    def __init__(self, path: str | Path):
        self.path = as_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(
        self,
        kind: str,
        source: str,
        payload: dict[str, Any] | None = None,
        ts: str | None = None,
    ) -> dict[str, Any]:
        event = {
            "ts": ts or datetime.now(SGT).isoformat(timespec="seconds"),
            "kind": kind,
            "source": source,
            "payload": payload or {},
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def events(self) -> Iterator[dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def iter_reversed(self, chunk: int = 64 * 1024, contains: bytes | None = None) -> Iterator[dict[str, Any]]:
        """从文件尾往回读，逐条 yield（新→旧）。

        日志只增不减。此前「取最近 N 条」「找最后一条某类事件」都是
        list(events())——把整份日志materialize 进内存再切片，成本随使用时间
        线性增长且永不回落。倒着读 + 早停，代价只跟真正要看的条数有关。"""
        if not self.path.exists():
            return
        with self.path.open("rb") as f:
            f.seek(0, 2)
            pos = f.tell()
            buf = b""
            while pos > 0:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
                parts = buf.split(b"\n")
                buf = parts.pop(0)          # 首段可能是半行，留给下一轮拼
                for raw in reversed(parts):
                    raw = raw.strip()
                    if raw and (contains is None or contains in raw):
                        try:
                            yield json.loads(raw.decode("utf-8"))
                        except Exception:
                            continue
            raw = buf.strip()
            if raw and (contains is None or contains in raw):
                try:
                    yield json.loads(raw.decode("utf-8"))
                except Exception:
                    pass

    def last(self, kind: str) -> dict[str, Any] | None:
        """最后一条某类事件；命中即停。没有这类事件时要扫完整份日志——先按字节找事件名，
        不含它的行不做 JSON 解析（新机会页每次找三类，有的账户从来不会有，比如非新加坡用户的 MCF）。"""
        needle = json.dumps(kind, ensure_ascii=False).encode("utf-8")
        return next((e for e in self.iter_reversed(contains=needle) if e.get("kind") == kind), None)

    def last_many(self, kinds: list[str]) -> dict[str, dict[str, Any] | None]:
        """几类事件各自的最后一条，只读一遍日志（云端每读一遍都是把整份日志从数据库取回来解密）。"""
        want = set(kinds)
        out: dict[str, dict[str, Any] | None] = {k: None for k in kinds}
        if not self.path.exists():
            return out
        needles = [json.dumps(k, ensure_ascii=False).encode("utf-8") for k in kinds]
        data = self.path.read_bytes()
        for raw in reversed(data.split(b"\n")):
            if not want:
                break
            if not any(n in raw for n in needles):
                continue
            try:
                e = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            k = e.get("kind")
            if k in want:
                out[k] = e
                want.discard(k)
        return out

    def tail(self, n: int) -> list[dict[str, Any]]:
        out = []
        for e in self.iter_reversed():
            out.append(e)
            if len(out) >= n:
                break
        out.reverse()                       # 对外仍是旧→新
        return out

    def count(self) -> int:
        return sum(1 for _ in self.events())

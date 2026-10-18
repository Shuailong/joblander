"""账户最近一次「自己打开」的时间：云端版的夜扫与周报只给最近来过的人跑——不来的人不再天天花 AI 钱。

网页请求都是用户自己发的（定时作业走任务服务，不经过网页），所以成功的页面 / 接口请求记一下就是来访
（轮询类请求在 telemetry.SKIP 里，不算）。同一账户一小时最多写一次文件。
没有记录的老账户：第一次查的时候记成「现在」，等于给一个完整的宽限期，而不是一上线就停掉。
本机版不跑这套（只有一个人，开着就是在用）。JOBLANDER_IDLE_SKIP_DAYS=0 关掉。
"""

from __future__ import annotations

import os
import time

FILE = "08-events/last-visit.txt"
NOTE_EVERY = 3600
_written: dict[str, float] = {}


def idle_days() -> int:
    try:
        return int(os.environ.get("JOBLANDER_IDLE_SKIP_DAYS", "7"))
    except ValueError:
        return 7


def _write(cfg, now: float) -> None:
    p = cfg.workspace_dir / FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(int(now)), encoding="utf-8")


def note(cfg, now: float | None = None) -> None:
    from joblander.tenancy import tenant_id
    now = now or time.time()
    tid = tenant_id()
    if tid in _written and now - _written[tid] < NOTE_EVERY:
        return
    _written[tid] = now
    try:
        _write(cfg, now)
    except OSError:
        pass


def last(cfg) -> float | None:
    try:
        return float((cfg.workspace_dir / FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def idle(cfg, now: float | None = None) -> bool:
    """这个账户是不是已经 idle_days() 天没自己打开过了（云端版才判断）。"""
    from joblander import runtime
    days = idle_days()
    if not runtime.is_cloud() or days <= 0:
        return False
    now = now or time.time()
    t = last(cfg)
    if t is None:
        try:
            _write(cfg, now)
        except OSError:
            pass
        return False
    return now - t > days * 86400

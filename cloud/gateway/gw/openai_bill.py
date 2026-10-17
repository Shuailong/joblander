"""OpenAI 账单：用只读 Admin key 拉组织的 Costs / Usage，后台拿来和我们自己记的账对。

计量服务（只有它能碰 OpenAI 的 key）记账时顺手检查：上次拉取满 SYNC_EVERY 秒就后台拉一次最近 DAYS 天，
整份 JSON 存进 kv（KV_KEY），网关后台只读这份。OpenAI 的桶按 UTC 自然日切，数据有几小时延迟。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import httpx

API = "https://api.openai.com/v1/organization"
KV_KEY = "openai_bill"
DAYS = 30
SYNC_EVERY = 6 * 3600


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


async def _pages(http: httpx.AsyncClient, key: str, path: str, params: dict) -> list[dict]:
    """取完所有分页：Costs / Usage 用 page=next_page，项目列表用 after=last_id。"""
    out: list[dict] = []
    params = dict(params)
    for _ in range(20):
        r = await http.get(API + path, params=params, headers={"Authorization": f"Bearer {key}"})
        r.raise_for_status()
        j = r.json()
        out += j.get("data") or []
        if j.get("next_page"):
            params["page"] = j["next_page"]
        elif j.get("has_more") and j.get("last_id"):
            params["after"] = j["last_id"]
        else:
            break
    return out


async def fetch(http: httpx.AsyncClient, key: str, now: float | None = None, days: int = DAYS) -> dict:
    now = now or time.time()
    start = int(now // 86400 * 86400 - (days - 1) * 86400)          # 对齐到 UTC 零点
    base = {"start_time": start, "bucket_width": "1d", "limit": days}
    costs = await _pages(http, key, "/costs", {**base, "group_by": ["project_id", "line_item"]})
    usage = await _pages(http, key, "/usage/completions", {**base, "group_by": ["project_id", "model"]})
    projects = await _pages(http, key, "/projects", {"limit": 100, "include_archived": "true"})
    return {
        "at": now, "start": start,
        "projects": {p["id"]: p.get("name") or p["id"] for p in projects if p.get("id")},
        "costs": [{"day": utc_day(b["start_time"]), "project": r.get("project_id") or "",
                   "line_item": r.get("line_item") or "", "usd": float((r.get("amount") or {}).get("value") or 0)}
                  for b in costs for r in b.get("results") or []],
        "usage": [{"day": utc_day(b["start_time"]), "project": r.get("project_id") or "", "model": r.get("model") or "",
                   "input": int(r.get("input_tokens") or 0), "cached": int(r.get("input_cached_tokens") or 0),
                   "output": int(r.get("output_tokens") or 0), "requests": int(r.get("num_model_requests") or 0)}
                  for b in usage for r in b.get("results") or []],
    }


def due(raw: str | None, now: float) -> bool:
    try:
        return now - float(json.loads(raw or "{}").get("tried", 0)) >= SYNC_EVERY
    except (ValueError, AttributeError, TypeError):
        return True


async def sync(store, http: httpx.AsyncClient, key: str) -> None:
    """拉一次存进 kv；失败也记下（后台显示原因），上一份成功的数据留着。"""
    now = time.time()
    old = json.loads(store.get_kv(KV_KEY) or "{}")
    store.set_kv(KV_KEY, json.dumps({**old, "tried": now}))            # 先占位：多实例 / 连续请求不重复拉
    try:
        data = await fetch(http, key, now)
        store.set_kv(KV_KEY, json.dumps({**data, "tried": now}))
    except httpx.HTTPStatusError as e:
        store.set_kv(KV_KEY, json.dumps({**old, "tried": now, "error": f"HTTP {e.response.status_code}"}))
    except (httpx.HTTPError, ValueError, KeyError) as e:
        store.set_kv(KV_KEY, json.dumps({**old, "tried": now, "error": type(e).__name__}))

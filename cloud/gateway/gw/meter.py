"""计量代理：用户 machine 拿子 key 调这里（OpenAI 兼容），这里查余额 → 转发 OpenAI → 按用量记账。

- 只监听私网端口（fly.toml 不暴露），公网打不到
- 余额 ≤ 0 直接拒；拒绝正文带 "budget exceeded"——引擎侧据此转成「额度已用完」提示
- 价目表未知的模型一律拒（fail closed）：宁可报错，不可无限花钱
- 记账发生在流结束后，并发请求可能让余额小幅透支（一次调用的量级），可接受
- 全局月度预算（MONTHLY_BUDGET_USD）：全平台本月花费到 70% / 90% 各告警一次，到 100% 停掉 AI 与搜索
  （正文带 "platform_budget"，引擎据此提示「平台本月预算已用完」，不当成用户自己的额度）
- 每次调用记下功能标签（引擎带来的 X-Joblander-Feature：路由模板 / 定时作业名）与耗时，后台按功能算花费
- 自带 key（BYOK，见 gw/byok.py）：这个账户填了自己的 OpenAI key 就用他的 key 转发，不看余额、不受平台预算熔断、
  记 token 但记账 $0；他的 key 失效 / 没钱时回 byok_invalid / byok_quota（引擎据此提示他去换 key），
  不告警运营者，也不悄悄改用平台 key。搜索仍用平台的 Tavily：有余额照常扣，余额用完的 BYOK 用户每天免费 BYOK_FREE_SEARCHES 次
- 订阅模式（subscription 配了，见 gw/plans.py）：不再看余额，按试用 / 订阅判断——到期回 plan_required；
  byok 套餐没填 key 回 byok_required；平台 AI 每 30 天超过合理用量回 fair_use；搜索每天最多 search_daily 次
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from gw import openai_bill
from gw.store import Store

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
# 使用记录只收「方法 + 路由模板」：路径里只许出现字母数字与 / _ - . { } :，挡住任何夹带内容的尝试
ROUTE = r"(GET|POST|PUT|PATCH|DELETE) /[A-Za-z0-9_/{}:.\-]{0,100}"
# 另收否决机会时选的原因类别（固定几个，不含岗位或任何内容）
EVENT_NAME = re.compile(ROUTE + r"|reject:(location|seniority|role|company|other)")
# 功能标签：同样只收路由模板，或定时作业名（job:nightly_sourcing）；不合格式的当没带
FEATURE_NAME = re.compile(ROUTE + r"|job:[a-z_]{1,40}")
BUDGET_LEVELS = (0.7, 0.9, 1.0)
BYOK_FREE_SEARCHES = 30          # 余额用完的 BYOK 用户每 24 小时免费搜索几次（平台 Tavily，一次约 $0.01）


def byok_status_of(status: int, body: bytes | dict | None) -> str | None:
    """用户自己的 key 被 OpenAI 拒：401 = key 不对 / 过期 / 被删；insufficient_quota = 他的账户没钱了。其余（限流、5xx）是一时的。"""
    if status == 401:
        return "invalid"
    text = body.decode(errors="replace") if isinstance(body, bytes) else json.dumps(body or {})
    if "insufficient_quota" in text or "credit_balance_exhausted" in text:
        return "quota"
    return None


SUB_MSG = {"plan_required": "Your free trial has ended. Subscribe under Settings > Account to keep using AI; your data is all still there.",
           "byok_required": "Your plan uses your own OpenAI API key. Add it under Settings > Account.",
           "fair_use": "You've reached this month's fair-use limit for platform AI. Add your own OpenAI key under Settings > Account, or reply to any Joblander email."}

BYOK_MSG = {"invalid": "Your own OpenAI API key was rejected (invalid, expired or revoked). Update it in Settings > Account.",
            "quota": "Your own OpenAI account has run out of credit. Top it up on OpenAI, or remove the key to use JobLander credit.",
            "unavailable": "Could not unlock your saved API key right now; try again in a minute."}


def feature_of(request: Request) -> str | None:
    f = (request.headers.get("x-joblander-feature") or "").strip()
    return f if FEATURE_NAME.fullmatch(f) else None


def _reject(msg: str, status: int = 400, kind: str = "invalid_request") -> JSONResponse:
    return JSONResponse({"error": {"message": msg, "type": kind}}, status_code=status)


def cached_of(usage: dict) -> int | None:
    """OpenAI usage 里命中缓存的输入 token（prompt_tokens_details.cached_tokens）；没给就是不知道。"""
    v = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    return int(v) if isinstance(v, (int, float)) else None


def cost_usd(prices: dict, model: str, prompt: int, completion: int) -> float:
    p = prices[model]
    return (prompt * p["input"] + completion * p["output"]) / 1_000_000


TAVILY_URL = "https://api.tavily.com/search"


def create_meter_app(store: Store, openai_key: str, prices: dict,
                     client: httpx.AsyncClient | None = None, *,
                     tavily_key: str = "", search_price_usd: float = 0.01,
                     low_balance_usd: float | None = None,
                     on_low: Callable[[str], Awaitable[None]] | None = None,
                     on_error: Callable[[int, str], Awaitable[None]] | None = None,
                     timezone: str = "Asia/Singapore", trust_tenant_header: bool = False,
                     monthly_budget_usd: float = 0.0,
                     on_budget: Callable[[float, float, float], Awaitable[None]] | None = None,
                     openai_admin_key: str = "", byok=None,
                     on_byok: Callable[[str, str], Awaitable[None]] | None = None,
                     subscription: dict | None = None) -> FastAPI:
    """trust_tenant_header（GCP 形态）：调用方只可能是引擎 / 任务服务（Cloud Run IAM 保证），
    它们在 X-Joblander-Tenant 里指明账户；Fly 形态按每台机器的计量子 key 认人。"""
    app = FastAPI(title="joblander-meter")
    sub = subscription            # {"admins": set, "fair_use_usd": float, "search_daily": int}；None = 旧的额度模式

    def sub_gate(user, own: bool) -> JSONResponse | None:
        """订阅模式下这次调用放不放行（own = 走他自己的 key）。"""
        from gw.plans import access
        acc = access(user, sub["admins"])
        if not acc.active:
            return _reject(SUB_MSG["plan_required"], 400, "plan_required")
        if own:
            return None
        if not acc.platform_ai:
            return _reject(SUB_MSG["byok_required"], 400, "byok_required")
        if acc.state != "admin" and store.spent_by(user.email, time.time() - 30 * 86400) >= sub["fair_use_usd"]:
            return _reject(SUB_MSG["fair_use"], 400, "fair_use")
        return None

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    def who(request: Request):
        if trust_tenant_header:
            return store.by_tenant(request.headers.get("x-joblander-tenant") or "")
        auth = request.headers.get("authorization") or ""
        return store.by_meter_key(auth.removeprefix("Bearer ").strip()) if auth else None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))
    pending: set[asyncio.Task] = set()
    tz = ZoneInfo(timezone)

    def spawn(coro) -> None:
        t = asyncio.create_task(coro)
        pending.add(t)
        t.add_done_callback(pending.discard)

    # ---- 全局月度预算：本月花费缓存 60 秒（多实例时各自定期回库对账），记账时就地累加 ----
    month = {"key": "", "spent": 0.0, "at": 0.0}

    def month_start(now: float) -> tuple[str, float]:
        d = datetime.fromtimestamp(now, tz)
        return d.strftime("%Y-%m"), d.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()

    def month_spent(now: float | None = None) -> float:
        now = now or time.time()
        key, start = month_start(now)
        if month["key"] != key or now - month["at"] > 60:
            month.update(key=key, spent=store.spent_since(start), at=now)
        return month["spent"]

    def paused() -> JSONResponse | None:
        if monthly_budget_usd > 0 and month_spent() >= monthly_budget_usd:
            return _reject("Platform monthly AI budget is used up; AI is paused until the operator raises it",
                           400, "platform_budget")
        return None

    def check_budget_levels() -> None:
        """跨过 70% / 90% / 100% 时各告警一次（按月记在 kv 里，重启不重发）。"""
        if not (monthly_budget_usd > 0 and on_budget):
            return
        spent = month_spent()
        hit = max((lv for lv in BUDGET_LEVELS if spent >= lv * monthly_budget_usd), default=0)
        k = f"budget_alert:{month['key']}"
        if hit > float(store.get_kv(k) or 0):
            store.set_kv(k, str(hit))
            spawn(on_budget(hit, spent, monthly_budget_usd))

    bill = {"checked": 0.0}

    def maybe_sync_bill() -> None:
        """配了 OpenAI Admin key 时，记账顺手看一眼账单是不是该重拉了（每 6 小时一次，后台跑）。"""
        now = time.time()
        if not openai_admin_key or now - bill["checked"] < 300:
            return
        bill["checked"] = now
        if openai_bill.due(store.get_kv(openai_bill.KV_KEY), now):
            spawn(openai_bill.sync(store, http, openai_admin_key))

    def charge(email: str, model: str, pt: int, ct: int, cost: float,
               feature: str | None = None, t0: float | None = None,
               cached: int | None = None, note: str | None = None) -> None:
        """记账；余额首次跌破提醒线时异步发提醒（发信失败不影响计量）。"""
        latency = int((time.monotonic() - t0) * 1000) if t0 else None
        if store.charge(email, model, pt, ct, cost, low_at=low_balance_usd if on_low else None,
                        feature=feature, latency_ms=latency, cached=cached, note=note):
            spawn(on_low(email))
        month_spent()                                   # 先确保缓存是本月的，再累加
        month["spent"] += cost
        check_budget_levels()
        maybe_sync_bill()

    def failed(email: str, model: str, status: int, body: bytes | dict | None, feature: str | None = None,
               own: bool = False) -> None:
        """上游失败记一条（状态码 + OpenAI 的错误类型，如 rate_limit_exceeded / insufficient_quota），并通知告警。"""
        try:
            err = (json.loads(body) if isinstance(body, bytes) else body or {}).get("error") or {}
            kind = str(err.get("code") or err.get("type") or "")
        except (ValueError, AttributeError):
            kind = ""
        kind = kind or f"http_{status}"
        if own:                            # 用户自己的 key 出的错：记一笔（后台看得到），但不是平台故障，不告警
            store.record_ai_error(email, model, status, f"byok:{kind}", feature)
            return
        store.record_ai_error(email, model, status, kind, feature)
        if trust_tenant_header:            # GCP：结构化日志 → 日志指标 → 告警（额度耗尽 P1、限流 P2）
            print(json.dumps({"severity": "WARNING", "event": "upstream_error", "kind": kind,
                              "status": status, "model": model, "feature": feature}), flush=True)
        if on_error:
            spawn(on_error(status, kind))

    @app.post("/v1/events")
    async def events(request: Request):
        """引擎每分钟报一批使用记录（方法 + 路由模板 + 时间），后台画漏斗用。格式不对的条目直接丢。"""
        user = who(request)
        if user is None:
            return _reject("unknown key", 401, "auth")
        try:
            raw = (await request.json()).get("events") or []
        except ValueError:
            return _reject("bad json", 400)
        now = time.time()
        rows = []
        for ev in raw[:2000] if isinstance(raw, list) else []:
            name, at = str((ev or {}).get("name") or ""), (ev or {}).get("at")
            if not EVENT_NAME.fullmatch(name) or not isinstance(at, (int, float)) or not now - 7 * 86400 < at <= now + 300:
                continue
            rows.append((name, datetime.fromtimestamp(at, tz).strftime("%Y-%m-%d"), float(at)))
        if rows:
            store.add_events(user.email, rows)
        return {"ok": True, "n": len(rows)}

    @app.post("/v1/search")
    async def search(request: Request):
        """公司调研的搜索：平台 Tavily key 只在这里；按次计费，与 AI 共用一份额度。"""
        user = who(request)
        if user is None:
            return _reject("unknown key", 401, "auth")
        if not tavily_key:
            return _reject("search not configured", 503)
        free = False
        if sub is not None:
            from gw.plans import access
            if not access(user, sub["admins"]).active:
                return _reject(SUB_MSG["plan_required"], 400, "plan_required")
            used = sum(1 for u in store.usage_since(user.email, time.time() - 86400) if u["model"] == "search:tavily")
            if used >= sub["search_daily"]:
                return _reject("Daily search limit reached; try again tomorrow", 400, "search_daily")
        elif user.balance_usd <= 0:
            if (store.byok_get(user.email) or {}).get("status") != "active" or byok is None:
                return _reject(f"Budget has been exceeded: balance {user.balance_usd:.4f} USD",
                               400, "budget_exceeded")
            used = sum(1 for u in store.usage_since(user.email, time.time() - 86400) if u["model"] == "search:tavily")
            if used >= BYOK_FREE_SEARCHES:
                return _reject(f"Budget has been exceeded: free searches with your own key are limited to "
                               f"{BYOK_FREE_SEARCHES} a day", 400, "budget_exceeded")
            free = True
        if stop := paused():
            return stop
        feature, t0 = feature_of(request), time.monotonic()
        body = await request.json()
        q = str(body.get("query") or "").strip()[:400]
        if not q:
            return _reject("empty query", 400)
        n = max(1, min(int(body.get("max_results") or 6), 10))
        try:
            r = await http.post(TAVILY_URL, json={"api_key": tavily_key, "query": q, "max_results": n})
        except httpx.HTTPError:
            failed(user.email, "search:tavily", 502, {"error": {"type": "network"}}, feature)
            return _reject("search upstream unreachable", 502)
        if r.status_code >= 400:
            failed(user.email, "search:tavily", r.status_code, None, feature)
            return _reject(f"search upstream {r.status_code}", 502)
        charge(user.email, "search:tavily", 0, 0, 0.0 if free else search_price_usd, feature, t0,
               note="byok_free" if free else None)
        return {"results": [{"title": x.get("title", ""), "url": x.get("url", ""),
                             "snippet": (x.get("content") or "")[:800]}
                            for x in r.json().get("results", [])][:n]}

    async def own_key(email: str) -> tuple[str | None, str | None]:
        if byok is None:
            return None, None
        return await byok.key_for(email)

    def own_failed(email: str, status: int, body) -> JSONResponse | None:
        """BYOK 调用被 OpenAI 拒：key 不对 / 没钱 → 标在这把 key 上、通知本人一次，回引擎认得的错误类型。"""
        st = byok_status_of(status, body)
        if st is None:
            return None
        if store.byok_mark(email, st) and on_byok:
            spawn(on_byok(email, st))
        return _reject(BYOK_MSG[st], 400, f"byok_{st}")

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        user = who(request)
        if user is None:
            return _reject("unknown key", 401, "auth")
        try:
            state, own = await own_key(user.email)
        except Exception:                            # noqa: BLE001  KMS 一时不通：不改用平台 key，说清楚
            return _reject(BYOK_MSG["unavailable"], 503, "byok_unavailable")
        if state in ("invalid", "quota"):            # 他的 key 还没处理好：照样拒，不悄悄改扣平台额度
            return _reject(BYOK_MSG[state], 400, f"byok_{state}")
        if sub is not None:
            if gate := sub_gate(user, own is not None):
                return gate
            if own is None and (stop := paused()):
                return stop
        elif own is None:
            if user.balance_usd <= 0:
                return _reject(f"Budget has been exceeded: balance {user.balance_usd:.4f} USD",
                               400, "budget_exceeded")
            if stop := paused():
                return stop
        feature, t0 = feature_of(request), time.monotonic()
        body = await request.json()
        model = body.get("model") or ""
        if model not in prices:
            return _reject(f"model not allowed: {model}", 400)
        stream = bool(body.get("stream"))
        if stream:                                   # 没有 usage 就没法记账：强制要
            body["stream_options"] = {"include_usage": True}
        headers = {"Authorization": f"Bearer {own or openai_key}", "Content-Type": "application/json"}

        def bill(pt: int, ct: int, u: dict) -> None:
            if own:                                  # 他自己付给 OpenAI：记 token，不扣额度
                charge(user.email, model, pt, ct, 0.0, feature, t0, cached_of(u), note="byok")
            else:
                charge(user.email, model, pt, ct, cost_usd(prices, model, pt, ct), feature, t0, cached_of(u))

        if not stream:
            try:
                r = await http.post(OPENAI_URL, json=body, headers=headers)
            except httpx.HTTPError:
                failed(user.email, model, 502, {"error": {"type": "network"}}, feature, own=bool(own))
                return _reject("upstream unreachable", 502, "upstream")
            out = r.json()
            if r.status_code >= 400:
                failed(user.email, model, r.status_code, out, feature, own=bool(own))
                if own and (resp := own_failed(user.email, r.status_code, out)):
                    return resp
            u = out.get("usage") or {}
            if r.status_code < 400:
                bill(u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0, u)
            return JSONResponse(out, status_code=r.status_code)

        req = http.build_request("POST", OPENAI_URL, json=body, headers=headers)
        try:
            upstream = await http.send(req, stream=True)
        except httpx.HTTPError:
            failed(user.email, model, 502, {"error": {"type": "network"}}, feature, own=bool(own))
            return _reject("upstream unreachable", 502, "upstream")
        if upstream.status_code >= 400:
            text = await upstream.aread()
            await upstream.aclose()
            failed(user.email, model, upstream.status_code, text, feature, own=bool(own))
            if own and (resp := own_failed(user.email, upstream.status_code, text)):
                return resp
            return JSONResponse(json.loads(text or b"{}"), status_code=upstream.status_code)

        async def relay():
            usage: dict = {}
            buf = b""
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        if line.startswith(b"data: ") and b'"usage"' in line:
                            try:
                                usage = json.loads(line[6:]).get("usage") or usage
                            except json.JSONDecodeError:
                                pass
            finally:
                await upstream.aclose()
                pt, ct = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
                if pt or ct:
                    bill(pt, ct, usage)
                else:                            # 流在 usage 到达前断了：OpenAI 照样收钱，我们只能记下「有这么一次」
                    charge(user.email, model, 0, 0, 0.0, feature, t0, note="no_usage")

        return StreamingResponse(relay(), status_code=upstream.status_code,
                                 media_type="text/event-stream")

    return app

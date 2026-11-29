"""网关进程。

Fly 形态（默认）：同一个进程起两个端口。
- 8080 公网（fly.toml 的 services 只暴露它）：登录、开 machine、转发
- 8081 私网（不暴露）：计量代理，只有用户 machine 经 joblander-gw.internal 访问得到

GCP 形态（GW_MODE=gcp）：网关与计量拆成两个 Cloud Run 服务，按 GW_ROLE 只起一个（端口用 $PORT）：
- web：登录、同意、后台、转发到共享引擎（带账户令牌）
- meter：计量代理（只接受引擎与任务服务的调用，账户由请求头指明）
状态在 Cloud SQL（GW_DB_HOST / NAME / USER / PASSWORD），多实例时后台循环只由领头实例跑。
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import uvicorn

from gw.flyapi import Fly
from gw.byok import KeyRing
from gw.meter import create_meter_app
from gw.notify import send_ai_alert, send_budget_alert
from gw.store import Store
from gw.web import Settings, create_web_app


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None:
        raise SystemExit(f"缺环境变量 {name}")
    return v


def gcp() -> bool:
    return os.environ.get("GW_MODE") == "gcp"


def db_target() -> str:
    """Fly：卷上的 SQLite 文件；GCP：Cloud SQL 私有 IP 上的 Postgres。"""
    if not gcp():
        return env("GW_DB", "/data/gw.sqlite")
    from psycopg.conninfo import make_conninfo
    return make_conninfo(host=env("GW_DB_HOST"), port=os.environ.get("GW_DB_PORT", "5432"),
                         dbname=os.environ.get("GW_DB_NAME", "gateway"),
                         user=os.environ.get("GW_DB_USER", "gateway"), password=env("GW_DB_PASSWORD"),
                         sslmode=os.environ.get("GW_DB_SSLMODE", "require"))


def build():
    store = Store(db_target())
    prices = json.loads(env("MODEL_PRICES"))    # {"gpt-x": {"input": 每百万 token 美元, "output": ...}}
    for m, p in prices.items():
        if not {"input", "output"} <= set(p):
            raise SystemExit(f"MODEL_PRICES 里 {m} 缺 input/output 单价")
    # GCP 的计量服务只起计量口：网关那边的登录、会话、引擎地址它没有，也用不到
    meter_only = gcp() and os.environ.get("GW_ROLE") == "meter"
    web_env = (lambda name: env(name, "")) if meter_only else env
    if meter_only:
        fly = None
    elif gcp():
        from gw.shared import PgLeader, SharedEngine
        fly = SharedEngine(env("ENGINE_URL"), env("WORKER_URL"), env("JOBLANDER_TENANT_TOKEN_SECRET"))
    else:
        fly = Fly(env("FLY_API_TOKEN"), env("USER_APP", "joblander-users"), env("FLY_REGION", "sin"))
    settings = Settings(
        public_host=web_env("PUBLIC_HOST"),
        session_secret=web_env("SESSION_SECRET"),
        google_client_id=web_env("GOOGLE_CLIENT_ID"),
        google_client_secret=web_env("GOOGLE_CLIENT_SECRET"),
        user_image=env("USER_IMAGE", "" if gcp() else None),
        meter_url=env("METER_URL", "http://joblander-gw.internal:8081/v1"),
        free_credit_usd=float(env("FREE_CREDIT_USD", "2")),
        memory_mb=int(env("USER_MEMORY_MB", "1024")),
        admins={e.strip().lower() for e in env("ADMIN_EMAILS", "").split(",") if e.strip()},
        feedback_to=env("FEEDBACK_TO", env("ADMIN_EMAILS", "").split(",")[0].strip()),
        resend_api_key=env("RESEND_API_KEY", ""),
        mail_from=env("MAIL_FROM", ""),
        low_balance_usd=float(env("LOW_BALANCE_USD", "0.5")),
        idle_minutes=0 if gcp() else int(env("IDLE_MINUTES", "15")),     # 共享引擎没有机器可睡
        wake_at=env("WAKE_AT", "02:35,08:20,21:35,sun 20:05"),
        digest_at=env("DIGEST_AT", "09:00"),
        mail_daily_limit=int(env("MAIL_DAILY_LIMIT", "90")),
        monthly_budget_usd=float(env("MONTHLY_BUDGET_USD", "0")),
        # 回收闲置机器只对 Fly（每人一台机器）有意义；GCP 是共享服务，没有机器可回收
        reclaim_idle_days=0 if gcp() else int(env("RECLAIM_IDLE_DAYS", "7")),
        reclaim_ghost_days=0 if gcp() else int(env("RECLAIM_GHOST_DAYS", "3")),
        model_prices=prices,
        openai_project=env("OPENAI_PROJECT_ID", ""),
        pay_url=env("PAY_URL", ""),
        pay_price=env("PAY_PRICE", ""),
        pay_credit_usd=float(env("PAY_CREDIT_USD", "0")),
        site_bucket=env("SITE_BUCKET", ""),
        site_domain=env("SITE_DOMAIN", ""),
    )
    byok_key = os.environ.get("BYOK_KMS_KEY", "")   # 自带 key：网关只有加密权限、计量只有解密权限（见 gw/byok.py）
    if byok_key:
        from gw.byok import KmsCipher
        settings.byok_cipher = KmsCipher(byok_key)
        if os.environ.get("BYOK_MODELS"):
            settings.byok_models = [m.strip() for m in env("BYOK_MODELS").split(",") if m.strip()]
    settings.contact_email = env("CONTACT_EMAIL", settings.feedback_to)
    settings.trial_days = float(env("TRIAL_DAYS", "7"))
    settings.stripe_links = {p: env(f"STRIPE_LINK_{p.upper()}", "") for p in ("pro", "byok", "founding")}
    settings.stripe_portal = env("STRIPE_PORTAL_URL", "")
    settings.stripe_webhook_secret = env("STRIPE_WEBHOOK_SECRET", "")
    settings.fair_use_usd = float(env("FAIR_USE_USD", "10"))
    settings.search_daily = int(env("SEARCH_DAILY", "50"))
    sub = ({"admins": settings.admins, "fair_use_usd": settings.fair_use_usd, "search_daily": settings.search_daily}
           if settings.sub_on() else None)
    if settings.mail_from:                   # 有了已验证域名，给管理员的通知也用它发
        settings.feedback_from = settings.mail_from
    if gcp() and not meter_only:
        settings.leader = PgLeader(db_target())
        topic = os.environ.get("EVENTS_TOPIC", "")
        if topic:                                # 隐私 v2 的行为数据：会话事件进 Pub/Sub → BigQuery
            from gw.events import Publisher, SessionEvents
            settings.events = SessionEvents(Publisher(topic), tz=settings.timezone)
    web = None if meter_only else create_web_app(settings, store, fly)
    if gcp() and not meter_only:                 # 隐私 v2 的保存期限：领头实例每天清理（见 gw/events.py）
        from gw.events import Sweeper
        sweeper = Sweeper(store, os.environ.get("EVENTS_TABLE") or None, leader=settings.leader)

        async def start_sweeper():
            web.state.sweeper_task = asyncio.create_task(sweeper.run())
        web.router.on_startup.append(start_sweeper)
    mail_http = httpx.AsyncClient(timeout=15)

    async def on_low(email: str) -> None:
        u = store.get(email)                                    # 进发信队列，和别的信一起按每日上限发
        bal = f"{max(u.balance_usd, 0) if u else 0:.2f}"
        if settings.pay_on():                                   # 开放付费后：提醒信里给付费续用，不再提免费申请
            store.enqueue_mail(email, "pay_offer", store.mail_lang(email),
                               {"balance": bal, "price": settings.pay_price, "credit": f"{settings.pay_credit_usd:g}"})
        else:
            store.enqueue_mail(email, "low_balance", store.mail_lang(email), {"balance": bal})

    alerted: dict[str, float] = {}

    async def on_error(status: int, kind: str) -> None:
        """同一类上游错误 3 小时内最多告警一次。"""
        now = time.time()
        if now - alerted.get(kind, 0) < 3 * 3600:
            return
        alerted[kind] = now
        recent = sum(1 for e in store.ai_errors_since(now - 3600) if e["kind"] == kind)
        try:
            await send_ai_alert(mail_http, settings.resend_api_key, settings.feedback_to,
                                sender=settings.feedback_from, status=status, kind=kind, recent=recent)
        except Exception:                                       # noqa: BLE001
            pass

    async def on_budget(level: float, spent: float, budget: float) -> None:
        try:
            await send_budget_alert(mail_http, settings.resend_api_key, settings.feedback_to,
                                    sender=settings.feedback_from, level=level, spent=spent, budget=budget)
        except Exception:                                       # noqa: BLE001
            pass

    async def on_byok(email: str, status: str) -> None:
        """他自己的 key 失效 / 没钱：发信告诉本人（只在状态刚变时发一次）。"""
        row = store.byok_get(email) or {}
        store.enqueue_mail(email, f"byok_{status}", store.mail_lang(email), {"last4": row.get("last4", "")})

    if gcp() and os.environ.get("GW_ROLE") == "web":
        return web, None                     # 计量是另一个服务：上游 key 不进网关
    meter = create_meter_app(store, env("OPENAI_API_KEY"), prices,
                             tavily_key=env("TAVILY_API_KEY", ""),
                             search_price_usd=float(env("SEARCH_PRICE_USD", "0.01")),
                             low_balance_usd=settings.low_balance_usd,
                             on_low=on_low if settings.mail_from and sub is None else None, on_error=on_error,
                             timezone=settings.timezone, trust_tenant_header=gcp(),
                             monthly_budget_usd=settings.monthly_budget_usd, on_budget=on_budget,
                             openai_admin_key=env("OPENAI_ADMIN_KEY", ""),
                             byok=KeyRing(store, settings.byok_cipher) if settings.byok_cipher else None,
                             on_byok=on_byok if settings.mail_from else None,
                             subscription=sub)
    return web, meter


async def serve() -> None:
    if gcp():                                # Cloud Run：一个服务一个端口
        role = os.environ.get("GW_ROLE", "web")
        web, meter = build()
        app = web if role == "web" else meter
        port = int(os.environ.get("PORT", "8080"))
        await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, proxy_headers=True,
                                            forwarded_allow_ips="*", access_log=False)).serve()
        return
    web, meter = build()
    # 公网口给 Fly 入口代理（走 IPv4）；计量口只给私网（6PN 是 IPv6）——绑 :: 在 Fly 上是 v6-only
    servers = [uvicorn.Server(uvicorn.Config(web, host="0.0.0.0", port=8080, proxy_headers=True,
                                             forwarded_allow_ips="*", access_log=False)),
               uvicorn.Server(uvicorn.Config(meter, host="::", port=8081, access_log=False))]
    # access 日志器是全局共享的：任一 Config 开着就会把它重新装回去，两边都得关
    await asyncio.gather(*(s.serve() for s in servers))


if __name__ == "__main__":
    asyncio.run(serve())

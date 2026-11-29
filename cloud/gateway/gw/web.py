"""公网入口：Google 登录 → 邀请名单 → 首次登录开 machine → 之后所有请求转发到这个人自己的 machine。

浏览器只认识 app.ailayoff.me 一个域名；用户 machine 在私网里，公网打不到。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from gw import pages
from gw.flyapi import Fly
from gw.store import MAINTENANCE_KEY, PRIORITY_MAIL, Store, User

MAIL_PRIORITY_EXTRA = 5          # 交易类邮件可超出每日上限几封（Resend 免费档每天 100，上限 90，留给汇总与告警）
SESSION_COOKIE = "jl_session"
SESSION_TTL = 30 * 86400
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
# 逐跳头不转发；cookie 是网关自己的登录态，不给用户 machine
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
       "trailer", "transfer-encoding", "upgrade", "host", "cookie", "content-length",
       "x-joblander-gateway", "x-joblander-set-lang", "x-joblander-country",
       "x-joblander-tenant-token", "x-serverless-authorization",   # 只能由网关自己填，客户端带来的一律丢
       "x-joblander-analytics", "x-jl-wait"}


@dataclass
class Settings:
    public_host: str                    # app.ailayoff.me
    session_secret: str
    google_client_id: str
    google_client_secret: str
    user_image: str                     # registry.fly.io/joblander-users:vN
    meter_url: str                      # http://joblander-gw.internal:8081/v1
    free_credit_usd: float = 2.0
    memory_mb: int = 1024        # chromium 转 PDF 在 512MB 下卡死
    timezone: str = "Asia/Singapore"
    admins: set[str] = field(default_factory=set)   # 管理员免邀请
    feedback_to: str = ""                            # 反馈收件人（管理员邮箱）
    resend_api_key: str = ""
    feedback_from: str = "joblander <onboarding@resend.dev>"
    low_balance_usd: float = 0.5  # 额度提醒线（后台标红也用它）
    mail_from: str = ""          # 已验证域名的发件人，如 "joblander <hello@ailayoff.me>"；空 = 不给用户发信
    idle_minutes: int = 0        # 用户 machine 闲置多久就挂起；0 = 不休眠（常开）
    wake_at: str = "02:35,08:20,21:35,sun 20:05"   # 定时叫醒（引擎夜扫 / 晨报 / 日记 / 周报之后）
    digest_at: str = "09:00"     # 每天几点给管理员发汇总邮件（新申请 / 额度申请 / 反馈）；空 = 不发
    geoip_db: str = "/app/geo.mmdb"   # 离线 IP 库（镜像构建时下载）；不在就只记 IP
    mail_gap_s: float = 0.6      # 给用户发信时每封之间的间隔（Resend 默认每秒 2 封）
    mail_daily_limit: int = 90   # 最近 24 小时最多给用户发几封（Resend 免费档每天 100，留几封给汇总与告警）；超了就等
    mail_idle_s: float = 3       # 队列空着时多久看一次
    leader: object | None = None # 多实例（GCP）：只有拿到领头锁的实例跑发信与每日汇总；None = 单实例
    events: object | None = None # 隐私 v2 的会话事件（gw.events.SessionEvents）；None = 不采集
    reclaim_idle_days: int = 0   # （Fly）注册满这么多天、这么久没自己打开过 → 回收机器（留卷）；0 = 不回收
    reclaim_ghost_days: int = 0  # （Fly）注册满这么多天、一次 AI 都没用过、这么久没来 → 回收；0 = 不回收
    monthly_budget_usd: float = 0.0   # 全平台每月 AI 预算（计量口按它熔断）；0 = 不设上限
    model_prices: dict = field(default_factory=dict)   # 计量价目表（后台成本对账：拿 OpenAI 的 token 按它重算）
    openai_project: str = ""     # 成本对账对哪个 OpenAI 项目；空 = 取花费最多的那个
    # 付费续用（验证付费意愿）：Stripe 付款链接 + 显示的价格 + 付一次加多少额度；三个都配了才在应用里出现
    pay_url: str = ""            # https://buy.stripe.com/…（会附上 client_reference_id，后台按它对人）
    pay_price: str = ""          # 显示给用户的价格，如 "$9"
    pay_credit_usd: float = 0.0  # 管理员确认收款后，开通时加多少额度
    site_bucket: str = ""        # 官网存储桶（公开读）：直连 Cloud Run 时由网关按域名提供官网；空 = 不提供
    site_domain: str = ""        # 官网域名（ailayoff.me；www 同）
    warm_wait_s: float = 1.2    # 打开页面时引擎多久没回就先给唤醒页（冷启动几秒）；0 = 不给，一直等
    # 自带 OpenAI key（BYOK，见 gw/byok.py）：配了加密器才出现；网关只加密，解密只在计量服务
    byok_cipher: object | None = None
    byok_models: list = field(default_factory=lambda: ["gpt-5.6-sol", "gpt-5.6-luna"])   # 保存前验证这把 key 能用这些模型
    byok_http: object | None = None   # 验证 key 时问 OpenAI 用的客户端（测试里换成假的）
    contact_email: str = ""      # 应用里「给作者发邮件」的地址（CONTACT_EMAIL，默认 = 反馈收件人）；空 = 不显示
    # 订阅（见 gw/plans.py）：三个 Stripe 付款链接都配了才启用，替代额度包
    trial_days: float = 7
    stripe_links: dict = field(default_factory=dict)     # {"pro": url, "byok": url, "founding": url}
    plan_amounts: dict = field(default_factory=lambda: {"pro": 1200, "byok": 900, "founding": 500})   # 每月美分
    founding_limit: int = 20     # 创始价只给前这么多位
    stripe_portal: str = ""      # Stripe 客户门户的登录链接（改卡、取消订阅）
    stripe_webhook_secret: str = ""
    fair_use_usd: float = 10.0   # 平台 AI 每 30 天的合理用量上限（自带 key 不算）
    search_daily: int = 50

    def sub_on(self) -> bool:
        return all(str(self.stripe_links.get(p, "")).startswith("https://") for p in ("pro", "byok", "founding"))

    def pay_on(self) -> bool:
        return self.pay_url.startswith("https://") and bool(self.pay_price) and self.pay_credit_usd > 0


# ---------- 来源：从哪来的（来源网站域名 + utm 标签），只记第一次 ----------

SRC_COOKIE = "jl_src"
_TAG = re.compile(r"[a-z0-9][a-z0-9._\-]{0,59}")


def _tag(v: str | None) -> str | None:
    v = (v or "").strip().lower()
    return v if _TAG.fullmatch(v) else None


def source_of(request: Request, own_host: str) -> dict:
    """这次请求带来的来源：Referer 只取域名（外站才算），utm_* / ref 参数只收短标签。"""
    host = (urlparse(request.headers.get("referer") or "").hostname or "").lower()
    q = request.query_params
    src = {"ref": _tag(q.get("ref_host")) or (_tag(host) if host and host != own_host else None),
           "utm_source": _tag(q.get("utm_source")) or _tag(q.get("ref")),
           "utm_medium": _tag(q.get("utm_medium")), "utm_campaign": _tag(q.get("utm_campaign"))}
    return {k: v for k, v in src.items() if v}


def read_source(cookie: str | None) -> dict:
    keys = ("ref", "utm_source", "utm_medium", "utm_campaign")
    return {k: t for k, v in parse_qsl(cookie or "") if k in keys and (t := _tag(v))}


# ---------- 会话：HMAC 签名的 email|过期时间，不存服务端 ----------

def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_pay_ref(secret: str, email: str) -> str:
    """付款链接里带的 client_reference_id：不把邮箱放进网址，后台用同一算法把 Stripe 上的这串对回是谁。"""
    return "jl-" + hmac.new(secret.encode(), b"pay:" + email.lower().encode(), hashlib.sha256).hexdigest()[:12]


def make_session(secret: str, email: str, now: float | None = None) -> str:
    payload = f"{email}|{int((now or time.time()) + SESSION_TTL)}"
    raw = f"{payload}|{_sign(secret, payload)}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def read_session(secret: str, cookie: str | None, now: float | None = None) -> str | None:
    if not cookie:
        return None
    try:
        email, exp, sig = base64.urlsafe_b64decode(cookie.encode()).decode().rsplit("|", 2)
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(secret, f"{email}|{exp}")):
        return None
    if int(exp) < (now or time.time()):
        return None
    return email


def _image_mime(data: bytes) -> str | None:
    """按文件头认图片（不信客户端给的类型）：PNG / JPEG / WebP / GIF，其余一律不收。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _page(title: str, body: str, refresh: int = 0, lang: str = "zh") -> HTMLResponse:
    return pages.simple(title, body, refresh, lang=lang)


def create_web_app(settings: Settings, store: Store, fly: Fly,
                   upstream: httpx.AsyncClient | None = None) -> FastAPI:
    app = FastAPI(title="joblander-gateway", docs_url=None, redoc_url=None, openapi_url=None)
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles
    app.mount("/_gw/static", StaticFiles(directory=Path(__file__).parent / "static"), name="gwstatic")

    @app.get("/healthz")
    async def healthz():                   # Cloud Run 启动探针与 Uptime 检查
        return {"ok": True}

    @app.post("/_pv")
    async def site_pageview(request: Request):
        """官网（存储桶 + CDN）的自有页面埋点：负载均衡器把官网域名下的 /_pv 转到这里。
        只记页面路径、来源网站（只留域名）、国家与设备类型；不记 IP、不设 Cookie、不认人。"""
        if settings.events is not None:
            from gw.events import site_pageview as _pv
            try:
                body = json.loads((await request.body())[:2048] or b"{}")
            except ValueError:
                body = {}
            _pv(settings.events.pub, request, body)
        return Response(status_code=204)

    def leading() -> bool:
        return settings.leader is None or settings.leader.ok()

    maint = {"at": 0.0, "on": None}

    def maintenance() -> dict | None:
        """维护模式（切流时打开，见 gw.cli maintenance）：多实例共用库里的开关，每 5 秒看一次。"""
        now = time.time()
        if now - maint["at"] > 5:
            raw = store.get_kv(MAINTENANCE_KEY)
            try:
                maint.update(at=now, on=json.loads(raw) if raw else None)
            except ValueError:
                maint.update(at=now, on={"note": ""})
        return maint["on"]
    http = upstream or httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10))
    google = httpx.AsyncClient(timeout=20)
    provisioning: dict[str, asyncio.Task] = {}
    from gw.sleep import Sleeper
    sleeper = Sleeper(store, fly, http, idle_minutes=settings.idle_minutes, wake_at=settings.wake_at,
                      tz=settings.timezone, public_host=settings.public_host,
                      paused=lambda: maintenance() is not None)     # 维护中：不叫醒、不挂起（导出要用机器）
    app.state.sleeper = sleeper

    async def start_sleeper():
        if settings.idle_minutes:
            app.state.sleeper_task = asyncio.create_task(sleeper.run())
    app.router.on_startup.append(start_sleeper)

    # ---------- 回收闲置机器：机器数跟着活跃人数走，而不是跟着注册人数涨（Fly 账户有机器数上限） ----------

    async def reclaim_once(now: float | None = None) -> list[str]:
        gone = []
        for email in store.reclaim_candidates(now or time.time(), ZoneInfo(settings.timezone),
                                              settings.reclaim_idle_days, settings.reclaim_ghost_days,
                                              keep=settings.admins | set(provisioning)):
            u = store.get(email)
            try:
                await fly.destroy_machine(u.machine_id)
            except Exception as e:                              # noqa: BLE001  删不掉下轮再试
                log.warning("reclaim %s failed: %s", email[:3] + "***", str(e)[:200])
                continue
            store.release_machine(email)
            sleeper.asleep.discard(email)
            gone.append(email)
        if gone:
            log.info("reclaimed %d idle machine(s)", len(gone))
        return gone
    app.state.reclaim_once = reclaim_once

    async def reclaim_loop() -> None:
        while True:
            try:
                await reclaim_once()
            except Exception as e:                              # noqa: BLE001
                log.warning("reclaim loop: %s", str(e)[:200])
            await asyncio.sleep(3600)

    async def start_reclaim():
        if settings.reclaim_idle_days or settings.reclaim_ghost_days:
            app.state.reclaim_task = asyncio.create_task(reclaim_loop())
    app.router.on_startup.append(start_reclaim)

    from gw.geo import Geo, client_ip
    geo = Geo(settings.geoip_db)

    def note_geo(email: str, request: Request) -> None:
        ip = client_ip(request)
        if ip:
            store.set_geo(email, ip, geo.lookup(ip))

    # ---------- 发信：给用户的信排队慢慢发；给管理员的每天汇总一封 ----------

    mail_task: list[asyncio.Task] = []
    mail_hold = {"until": 0.0}                  # Resend 说额度用完了：到这个时间之前不再试
    mail_wake: list[asyncio.Event] = []         # 有新信入队就叫醒（余额提醒从计量口入队，靠定时看）

    async def mail_nap(seconds: float) -> None:
        try:
            await asyncio.wait_for(mail_wake[0].wait(), seconds)
        except asyncio.TimeoutError:
            pass
        mail_wake[0].clear()

    async def mail_worker() -> None:
        """一直跑：从库里的队列按顺序取信，间隔 mail_gap_s 发；最近 24 小时发满 mail_daily_limit 就等到腾出名额。
        429 不算失败：限流就稍等，当日额度用完就停一小时；其他失败重试，满 5 次放弃。"""
        from gw.notify import post_user
        mail_wake[:] = [asyncio.Event()]
        last_prune = 0.0
        while True:
            if not leading() or maintenance():  # 多实例：别的实例在发；维护中：队列原样留给切流后的新网关
                await asyncio.sleep(30)
                continue
            now = time.time()
            if now - last_prune > 3600:
                store.prune_mail(now - 7 * 86400)
                last_prune = now
            m = store.next_mail() if now >= mail_hold["until"] else None
            # 交易类（付款开通等）可以多用几个名额：批量信把当天额度用满时，付了钱的人也不用等到明天
            cap = settings.mail_daily_limit + (MAIL_PRIORITY_EXTRA if m and m["kind"] in PRIORITY_MAIL else 0)
            if m is None or store.mail_stats(now - 86400)["sent"] >= cap:
                await mail_nap(settings.mail_idle_s if m is None else 60)
                continue
            try:
                r = await post_user(google, settings.resend_api_key, settings.mail_from, settings.feedback_to,
                                    to=m["to_email"], kind=m["kind"], lang=m["lang"], **m["ctx"])
                if r.status_code < 300:
                    store.mail_done(m["id"])
                    if m["kind"] in ("invited", "invite_reminder"):
                        store.mark_invite_mailed(m["to_email"])
                elif r.status_code == 429:
                    quota = "quota" in r.text
                    mail_hold["until"] = time.time() + (3600 if quota else 5)
                    if quota:
                        log.warning("Resend 当日额度用完，发信队列停一小时（还剩 %d 封）", store.mail_stats(0)["pending"])
                else:
                    store.mail_retry(m["id"], f"{r.status_code} {r.text[:200]}")
            except Exception as e:                              # noqa: BLE001  网络问题：记一次失败，稍后重试
                store.mail_retry(m["id"], repr(e))
            await asyncio.sleep(settings.mail_gap_s)

    def mail_on() -> bool:
        return bool(settings.resend_api_key and settings.mail_from)

    def ensure_mail_worker() -> None:
        if mail_on() and (not mail_task or mail_task[0].done()):
            mail_task[:] = [asyncio.create_task(mail_worker())]

    def queue_mail(to: str, kind: str, lang: str | None, **ctx) -> bool:
        """排进库里的发信队列；没配发件域名返回 False（不排）。"""
        if not mail_on():
            return False
        store.enqueue_mail(to, kind, lang, ctx)
        ensure_mail_worker()
        if mail_wake:
            mail_wake[0].set()
        return True

    async def start_mail():                     # 重启后接着发上次没发完的
        ensure_mail_worker()
    app.router.on_startup.append(start_mail)

    async def send_digest(now: float | None = None) -> bool | None:
        """把上次汇总以来的新申请 / 额度申请 / 反馈发给管理员；发出才往前推进时间点（失败下次再带上）。"""
        from gw.notify import send_digest as _send
        now = now or time.time()
        since = float(store.get_kv("digest_at") or now - 86400)
        d = store.digest_since(since)
        ok = await _send(google, settings.resend_api_key, settings.feedback_to, sender=settings.feedback_from, d=d,
                         day=datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).strftime("%Y-%m-%d"))
        if ok is not False:
            store.set_kv("digest_at", str(now))
            for f in d["feedback"] if ok else []:
                store.mark_feedback_emailed(f["id"])
        return ok

    app.state.send_digest = send_digest

    def digest_on() -> bool:
        return bool(settings.digest_at and settings.resend_api_key and settings.feedback_to)

    async def digest_check() -> None:
        """到点且今天还没发：发每日汇总。"""
        tz = ZoneInfo(settings.timezone)
        hh, mm = (int(x) for x in settings.digest_at.split(":"))
        now = datetime.now(tz)
        if (leading() and not maintenance() and (now.hour, now.minute) >= (hh, mm)
                and store.get_kv("digest_day") != now.strftime("%Y-%m-%d")):
            try:
                if await send_digest() is not False:
                    store.set_kv("digest_day", now.strftime("%Y-%m-%d"))
            except Exception:                                   # noqa: BLE001
                log.exception("每日汇总发送失败")

    async def digest_loop() -> None:
        while True:
            await digest_check()
            await asyncio.sleep(300)

    @app.post("/_gw/cron")
    async def cron():
        """Cloud Scheduler 每分钟叫一次。网关只在处理请求时有 CPU（省钱：不常驻、不常占 CPU），
        发信队列与每日汇总这些后台活就借这个请求的时间跑：把请求挂着，等队列发完（或发满当日额度）再返回，最多 50 秒。
        只做幂等的事（发已排队的信、到点的汇总），谁叫都无害。"""
        if digest_on():
            await digest_check()
        if leading():
            trial_mail_check()
        if not mail_on():
            return {"ok": True}
        ensure_mail_worker()
        if mail_wake:
            mail_wake[0].set()
        end = time.time() + 50
        while time.time() < end and leading() and not maintenance():
            now = time.time()
            m = store.next_mail() if now >= mail_hold["until"] else None
            cap = settings.mail_daily_limit + (MAIL_PRIORITY_EXTRA if m and m["kind"] in PRIORITY_MAIL else 0)
            if m is None or store.mail_stats(now - 86400)["sent"] >= cap:
                break                                           # 没信可发 / 今天额度满了：不必再挂着
            await asyncio.sleep(1)
        return {"ok": True, "pending": store.mail_stats(0)["pending"]}

    async def start_digest():
        if digest_on():
            app.state.digest_task = asyncio.create_task(digest_loop())
    app.router.on_startup.append(start_digest)
    redirect_uri = f"https://{settings.public_host}/auth/callback"

    log = logging.getLogger("uvicorn.error")

    @app.middleware("http")
    async def maintenance_gate(request: Request, call_next):
        """维护中：只放管理员（切流后自测用），其他人看「正在搬家」。登录流程照常，好让管理员登进来。"""
        m = maintenance()
        p = request.url.path
        if m is None or p in ("/healthz", "/_pv") or p.startswith(("/_gw/static/", "/auth/", "/_gw/lang")):
            return await call_next(request)
        if (current(request) or "").lower() in settings.admins:
            return await call_next(request)
        lg = lang(request)
        t, body = pages.msg("maint_title", lg), pages.msg("maint_body", lg)
        if p.startswith(("/api/", "/_gw/")) or "application/json" in (request.headers.get("accept") or ""):
            return JSONResponse({"error": body, "maintenance": True}, status_code=503, headers={"retry-after": "600"})
        note = f'<p class="muted">{html.escape(m.get("note") or "")}</p>' if m.get("note") else ""
        r = _page(t, f"<h1>{t}</h1><p>{body}</p>{note}", refresh=300, lang=lg)
        r.status_code = 503
        r.headers["retry-after"] = "600"
        return r

    @app.middleware("http")
    async def redacted_access_log(request: Request, call_next):
        """访问日志只记方法、路由大类、状态码、IP——URL 里可能有公司名与文档名，不进日志。"""
        t0 = time.time()
        resp = await call_next(request)
        p = request.url.path
        kind = next((k for k in ("/_gw/static", "/_gw/", "/auth/", "/api/", "/static/") if p.startswith(k)), "page")
        ip = client_ip(request) or "-"
        log.info("%s %s %s %dms %s", request.method, kind, resp.status_code, (time.time() - t0) * 1000, ip)
        return resp

    def current(request: Request) -> str | None:
        return read_session(settings.session_secret, request.cookies.get(SESSION_COOKIE))

    def lang(request: Request) -> str:
        return pages.lang_of(request.cookies.get("jl_lang"), request.headers.get("accept-language"))

    def failed(request: Request, key: str, retry: bool = True) -> HTMLResponse:
        lg = lang(request)
        t = pages.msg("login_failed", lg)
        btn = f'<a class="btn" href="/auth/login">{pages.msg("relogin", lg)}</a>' if retry else ""
        return _page(t, f"<h1>{t}</h1><p>{pages.msg(key, lg)}</p>{btn}", lang=lg)

    @app.get("/_gw/lang")
    async def switch_lang(to: str = "zh"):
        """未登录首页的中 / 英切换；登录后界面语言在引擎的设置页里改。"""
        lg = "en" if to == "en" else "zh"
        resp = RedirectResponse("/", status_code=302)
        resp.set_cookie("jl_lang", lg, max_age=365 * 86400, samesite="lax")
        # 主动切换 = 明确选择：登录后的第一个请求把它写进引擎配置，盖过之前自动检测记下的语言
        resp.set_cookie("jl_lang_set", lg, max_age=86400, samesite="lax")
        return resp

    async def provision(email: str, meter_key: str) -> None:
        """开卷 + 开 machine。失败记在 users.error，用户刷新页面可重试。"""
        user = store.get(email)
        try:
            store.set_status(email, "provisioning")
            volume_id = user.volume_id or await fly.create_volume()
            store.set_status(email, "provisioning", volume_id=volume_id)
            env = {"JOBLANDER_GATEWAY_TOKEN": user.gateway_token,
                   "JOBLANDER_ALLOWED_HOSTS": settings.public_host,
                   "OPENAI_API_KEY": meter_key,
                   "OPENAI_BASE_URL": settings.meter_url,
                   "JOBLANDER_SEARCH_URL": settings.meter_url.rstrip("/") + "/search",
                   "JOBLANDER_TZ": settings.timezone}
            name = "u-" + hashlib.sha256(email.encode()).hexdigest()[:12]
            mid = await fly.create_machine(
                name, fly.machine_config(settings.user_image, env, volume_id, settings.memory_mb))
            store.set_status(email, "provisioning", machine_id=mid)
            await fly.wait_started(mid)
            store.set_status(email, "ready")
        except Exception as e:                                  # noqa: BLE001
            store.set_status(email, "failed", error=str(e)[:500])
        finally:
            provisioning.pop(email, None)

    async def reset(email: str) -> None:
        """一键重置：销毁 machine 与卷（数据不可恢复），账号回到新用户状态。"""
        user = store.get(email)
        try:
            if user.machine_id:
                await fly.destroy_machine(user.machine_id)
            if user.volume_id:
                await fly.delete_volume(user.volume_id)
                if v2():                                        # 旧账户号的行为数据也清掉（新空间是新账户号）
                    from gw.events import forget
                    forget(store, user.volume_id)
            store.clear_machine(email)
        except Exception as e:                                  # noqa: BLE001
            store.set_status(email, "failed", error=f"reset: {e}"[:500])
        finally:
            provisioning.pop(email, None)

    app.state.reset = reset                                      # 管理命令复用同一条路径

    async def delete(email: str) -> None:
        """彻底删除：先销毁 machine 与卷，成功后再删网关里关于此人的全部记录。"""
        user = store.get(email)
        try:
            if user.machine_id:
                await fly.destroy_machine(user.machine_id)
            if user.volume_id:
                await fly.delete_volume(user.volume_id)
            if v2():                                            # 行为数据随账户一起删（清理任务每天跑）
                from gw.events import forget
                forget(store, user.volume_id)
            store.delete_user(email)
        except Exception as e:                                  # noqa: BLE001  删不干净就别删记录，留着重试
            store.set_status(email, "failed", error=f"delete: {e}"[:500])
        finally:
            provisioning.pop(email, None)

    app.state.delete = delete

    def needs_consent(user: User) -> bool:
        return user.privacy_version != pages.PRIVACY_VERSION

    def v2() -> bool:
        from gw import privacy_v2
        return pages.PRIVACY_VERSION == privacy_v2.VERSION

    def analytics_state(user: User) -> dict | None:
        """设置页显示用：开没开、退出期内的话几时开始。v1 没有这一项。"""
        if not v2():
            return None
        from gw import privacy_v2
        on = user.analytics_off is None
        return {"on": on, "active": privacy_v2.analytics_allowed(user),
                "starts": privacy_v2.analytics_starts(user) if on else None}

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin") or ""
        return not origin or origin == f"https://{settings.public_host}"

    def kick_provision(user: User) -> None:
        if user.email in provisioning:
            return
        # 重试时子 key 明文已不可得（只存哈希）：轮换一把新的
        meter_key = store.rotate_meter_key(user.email)
        provisioning[user.email] = asyncio.create_task(provision(user.email, meter_key))

    # ---------- 登录 ----------

    def keep_source(request: Request, resp: Response) -> Response:
        """第一次带着来源进来就记进 cookie（30 天），登录时落库；已有就不覆盖（只记最初的来源）。"""
        if not request.cookies.get(SRC_COOKIE) and (src := source_of(request, settings.public_host)):
            resp.set_cookie(SRC_COOKIE, urlencode(src), max_age=30 * 86400, httponly=True, secure=True,
                            samesite="lax")
        return resp

    @app.get("/auth/login")
    async def login(request: Request):
        state = secrets.token_urlsafe(16)
        url = GOOGLE_AUTH + "?" + urlencode({
            "client_id": settings.google_client_id, "redirect_uri": redirect_uri,
            "response_type": "code", "scope": "openid email", "state": state,
            "prompt": "select_account"})
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie("jl_state", state, max_age=600, httponly=True, secure=True, samesite="lax")
        return keep_source(request, resp)

    @app.get("/auth/callback")
    async def callback(request: Request, code: str = "", state: str = ""):
        if not state or not hmac.compare_digest(state, request.cookies.get("jl_state") or ""):
            return failed(request, "state_expired")
        tok = await google.post(GOOGLE_TOKEN, data={
            "code": code, "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret, "redirect_uri": redirect_uri,
            "grant_type": "authorization_code"})
        if tok.status_code != 200:
            return failed(request, "google_refused")
        info = (await google.get(GOOGLE_USERINFO, headers={
            "Authorization": f"Bearer {tok.json()['access_token']}"})).json()
        email = (info.get("email") or "").lower()
        if not email or not info.get("email_verified"):
            return failed(request, "unverified", retry=False)
        if email not in settings.admins and not store.is_invited(email) and not store.get(email):
            lg = lang(request)
            store.record_blocked(email, lg)                     # 不当场发信：每天汇总一封给管理员
            note_geo(email, request)
            store.note_source(email, read_source(request.cookies.get(SRC_COOKIE)))
            t = pages.msg("beta", lg)
            return _page(t, f"<h1>{t}</h1><p>{pages.msg('not_invited_mail' if settings.mail_from else 'not_invited', lg,
                                                                email=html.escape(email))}</p>",
                         lang=lg)
        if not store.get(email):
            store.create(email, settings.free_credit_usd, settings.trial_days)
        store.set_lang(email, lang(request))
        note_geo(email, request)
        store.note_source(email, read_source(request.cookies.get(SRC_COOKIE)))
        resp = RedirectResponse("/", status_code=302)
        resp.set_cookie(SESSION_COOKIE, make_session(settings.session_secret, email),
                        max_age=SESSION_TTL, httponly=True, secure=True, samesite="lax")
        resp.delete_cookie("jl_state")
        return resp

    @app.get("/auth/logout")
    async def logout():
        resp = RedirectResponse("/", status_code=302)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.get("/_gw/status")
    async def status(request: Request):
        """等待页轮询：真实开通进度（0 分配存储 → 1 启动 → 2 热身 → 3 就绪）。"""
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return Response(status_code=401)
        if needs_consent(user):
            return {"status": "consent", "stage": 0}
        if user.status in ("new", "failed", "released") and email not in provisioning:
            kick_provision(user)
        stage = (3 if user.status == "ready" else 0 if user.status == "resetting"
                 else 2 if user.machine_id else 1 if user.volume_id else 0)
        return {"status": user.status, "stage": stage}

    @app.post("/_gw/reset")
    async def reset_account(request: Request):
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return Response(status_code=401)
        # 写操作：浏览器跨站提交一定带 Origin，必须是本站；再要一次手打确认
        origin = request.headers.get("origin") or ""
        if origin and origin != f"https://{settings.public_host}":
            return Response(status_code=403)
        form = await request.form()
        if (form.get("confirm") or "").strip() != "RESET":
            return {"error": "confirm"}
        if email in provisioning:
            return {"error": "busy"}
        store.set_status(email, "resetting")
        provisioning[email] = asyncio.create_task(reset(email))
        return {"ok": True}

    @app.post("/_gw/feedback")
    async def feedback(request: Request):
        """应用内反馈：先存库（不丢），再尽力发邮件给管理员；每人每小时最多 10 条。"""
        email = current(request)
        if not email or store.get(email) is None:
            return Response(status_code=401)
        origin = request.headers.get("origin") or ""
        if origin and origin != f"https://{settings.public_host}":
            return Response(status_code=403)
        form = await request.form()
        message = str(form.get("message") or "").strip()[:5000]
        images = []                                             # 粘贴 / 附上的截图：最多 3 张，每张 ≤ 2 MB，只收常见图片
        for f in form.getlist("image")[:3]:
            data = await f.read() if hasattr(f, "read") else b""
            mime = _image_mime(data)
            if not mime:
                return {"error": "image_type"}
            if len(data) > 2 * 1024 * 1024:
                return {"error": "image_size"}
            images.append((mime, data))
        if len(message) < 3 and not images:
            return {"error": "empty"}
        if store.feedback_count_since(email, time.time() - 3600) >= 10:
            return {"error": "rate"}
        page = str(form.get("page") or "")[:300]
        lg = str(form.get("lang") or lang(request))[:5]
        ua = (request.headers.get("user-agent") or "")[:300]
        fid = store.add_feedback(email, message or "（截图）", page, lg, ua)   # 邮件进每日汇总
        for mime, data in images:
            store.add_feedback_image(fid, email, mime, data)
        return {"ok": True, **({"images": len(images)} if images else {})}

    @app.get("/_gw/admin/feedback-image/{iid}")
    async def admin_feedback_image(request: Request, iid: int):
        if not admin_of(request):
            return Response(status_code=404)
        got = store.feedback_image(iid)
        if got is None:
            return Response(status_code=404)
        return Response(got[1], media_type=got[0], headers={
            "cache-control": "private, max-age=3600", "x-content-type-options": "nosniff",
            "content-security-policy": "default-src 'none'"})

    @app.get("/_gw/privacy")
    async def privacy_page(request: Request, lang_q: str = Query("", alias="lang")):
        return pages.privacy(lang_q if lang_q in ("zh", "en") else lang(request))

    @app.get("/_gw/changelog")
    @app.get("/_gw/news")
    async def news_page(request: Request, lang_q: str = Query("", alias="lang")):
        return pages.news_page(lang_q if lang_q in ("zh", "en") else lang(request))

    @app.post("/_gw/consent")
    async def give_consent(request: Request):
        email = current(request)
        if not email or store.get(email) is None:
            return Response(status_code=401)
        if not same_origin(request):
            return Response(status_code=403)
        store.consent(email, pages.PRIVACY_VERSION)
        if v2():                                    # 隐私 v2：确认页上的「帮助改进产品」开关
            form = await request.form()
            store.set_analytics(email, bool(form.get("analytics")))
        return RedirectResponse("/", status_code=303)

    @app.post("/_gw/analytics")
    async def set_analytics(request: Request):
        """设置页「数据与隐私」里的行为数据开关。"""
        email = current(request)
        if not email or store.get(email) is None:
            return Response(status_code=401)
        if not same_origin(request) or not v2():
            return Response(status_code=403)
        form = await request.form()
        store.set_analytics(email, str(form.get("on") or "") in ("1", "true", "on"))
        return {"ok": True, "analytics": analytics_state(store.get(email))}

    @app.get("/_gw/export")
    async def export(request: Request):
        """网关侧记录（账户、额度、用量、反馈）；空间里的文件由引擎 /api/export 打包。"""
        email = current(request)
        if not email or store.get(email) is None:
            return Response(status_code=401)
        body = json.dumps(store.export(email), ensure_ascii=False, indent=1)
        return Response(body, media_type="application/json", headers={
            "content-disposition": 'attachment; filename="joblander-account.json"'})

    @app.post("/_gw/delete")
    async def delete_account(request: Request):
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return Response(status_code=401)
        if not same_origin(request):
            return Response(status_code=403)
        form = await request.form()
        if (form.get("confirm") or "").strip() != "DELETE":
            return {"error": "confirm"}
        if email in provisioning:
            return {"error": "busy"}
        store.set_status(email, "deleting")
        provisioning[email] = asyncio.create_task(delete(email))
        return {"ok": True}

    @app.get("/_gw/balance")
    async def balance(request: Request):
        """侧栏额度显示：浏览器同源直接问网关，不经用户 machine。"""
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return Response(status_code=401)
        return {"balance_usd": round(max(user.balance_usd, 0), 4),
                "credit_usd": round(user.credit_usd, 4), "spent_usd": round(user.spent_usd, 4)}

    def pay_ref(email: str) -> str:
        return make_pay_ref(settings.session_secret, email)

    @app.get("/_gw/me")
    async def me(request: Request):
        """应用侧栏的账户菜单与设置页「账户」一节用：同源直接问网关，不经用户 machine。"""
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return Response(status_code=401)
        bal = max(user.balance_usd, 0)
        from gw import news
        q = request.query_params.get("lang")                 # 应用当前的界面语言（设置里选的）优先于浏览器语言
        n, lg = news.latest(), (q if q in ("zh", "en") else lang(request))
        out = {"email": user.email, "admin": user.email in settings.admins,
               "balance_usd": round(bal, 4), "credit_usd": round(user.credit_usd, 4),
               "spent_usd": round(user.spent_usd, 4), "low": bal < settings.low_balance_usd,
               "request": store.latest_request(user.email),
               # 最新公告（应用顶部横幅；用户关掉后按日期记在浏览器里，不再出现）
               "news": {"date": n["date"], "tone": n["tone"], "kind": n.get("kind", ""), "title": n[lg][0],
                        "url": f"/_gw/news?lang={lg}"} if n else None}
        if v2():
            out["analytics"] = analytics_state(user)
        if settings.pay_on():
            out["pay"] = {"url": f"{settings.pay_url}?client_reference_id={pay_ref(user.email)}",
                          "price": settings.pay_price, "credit_usd": settings.pay_credit_usd}
        if settings.contact_email:
            out["contact"] = settings.contact_email
        if settings.sub_on():                        # 订阅模式：不再有额度包与「额度偏低」
            out.pop("pay", None)
            out["low"] = False
            out["plan"] = plan_state(user)
        if settings.byok_cipher is not None:         # 只给状态与末 4 位，密文不出网关
            row = store.byok_get(user.email)
            out["byok"] = {"status": row["status"], "last4": row["last4"]} if row else {"status": "none"}
            if row and row["status"] == "active":
                out["low"] = False                   # 用自己的 key：额度多少不影响 AI，不提醒
        return out

    # ---------- 订阅（见 gw/plans.py）----------

    def plan_state(user: User) -> dict:
        from gw import plans
        acc = plans.access(user, settings.admins)
        ref = pay_ref(user.email)
        links = {p: f"{u}?client_reference_id={ref}" for p, u in settings.stripe_links.items()}
        if store.plan_count("founding") >= settings.founding_limit and user.plan != "founding":
            links.pop("founding", None)                  # 创始价名额满了
        left = max(0.0, (acc.until or 0) - time.time()) / 86400 if acc.until else None
        return {"state": acc.state, "until": acc.until, "days_left": None if left is None else int(left + 0.999),
                "links": links, "prices": {p: f"${c / 100:g}" for p, c in settings.plan_amounts.items()},
                "portal": settings.stripe_portal if user.stripe_customer else "",
                "fair_use_usd": settings.fair_use_usd}

    def who_by_ref(ref: str) -> User | None:
        if not ref.startswith("jl-"):
            return None
        return next((u for u in store.all() if hmac.compare_digest(pay_ref(u.email), ref)), None)

    @app.post("/_gw/stripe/webhook")
    async def stripe_webhook(request: Request):
        """Stripe 回调：只认签名对的；处理出错回 500 让 Stripe 重发（事件处理成功才记下，见 plans.handle）。"""
        from gw import plans
        payload = await request.body()
        if not plans.verify(payload, request.headers.get("stripe-signature") or "", settings.stripe_webhook_secret):
            return Response(status_code=400)
        try:
            event = json.loads(payload)
            out = plans.handle(event, store, who_by_ref=who_by_ref, amounts=settings.plan_amounts)
        except Exception:                                    # noqa: BLE001
            log.exception("stripe webhook failed")
            return Response(status_code=500)
        log.info("stripe %s: %s", event.get("type"), out)
        if out.startswith("subscribed"):
            obj = (event.get("data") or {}).get("object") or {}
            u = who_by_ref(obj.get("client_reference_id") or "") or store.get(
                ((obj.get("customer_details") or {}).get("email") or "").lower())
            if u and settings.mail_from:
                store.enqueue_mail(u.email, "subscribed", store.mail_lang(u.email), {"plan": out.split()[-1]})
        return {"ok": True}

    def trial_mail_check() -> None:
        """试用快到期（剩 2 天内）与刚到期（1 天内）各提醒一次；订了的人不发。每小时最多看一次。"""
        if not (settings.sub_on() and settings.mail_from):
            return
        hour = time.strftime("%Y%m%d%H")
        if store.get_kv("trial_mail_hour") == hour:
            return
        store.set_kv("trial_mail_hour", hour)
        now = time.time()
        sent = {(r[0], r[1]) for r in store.db.execute(
            "SELECT to_email, kind FROM mail_queue WHERE kind IN ('trial_ending', 'trial_ended')")}
        for u in store.all():
            if u.email in settings.admins or not u.trial_until or (u.plan_until and u.plan_until > now):
                continue
            kind = ("trial_ending" if now < u.trial_until <= now + 2 * 86400
                    else "trial_ended" if u.trial_until <= now < u.trial_until + 86400 else None)
            if kind and (u.email, kind) not in sent:
                days = max(1, int((u.trial_until - now) / 86400 + 0.999))
                store.enqueue_mail(u.email, kind, store.mail_lang(u.email), {"days": days})

    # ---------- 自带 OpenAI key（BYOK）----------
    # 表单提交一律要求同源 Origin（比别处严：这里改的是付钱的凭据，不接受缺 Origin 的请求）

    byok_tries: dict[str, list[float]] = {}
    byok_http = settings.byok_http or httpx.AsyncClient(timeout=15)

    def byok_user(request: Request) -> User | None:
        email = current(request)
        return store.get(email) if email and settings.byok_cipher is not None else None

    def byok_origin_ok(request: Request) -> bool:
        return (request.headers.get("origin") or "") == f"https://{settings.public_host}"

    def byok_back(flash: str, detail: str = "") -> RedirectResponse:
        q = {"m": flash, **({"d": detail} if detail else {})}
        return RedirectResponse("/_gw/byok?" + urlencode(q), status_code=303)

    @app.get("/_gw/byok")
    async def byok_get(request: Request, m: str = "", d: str = ""):
        user = byok_user(request)
        if user is None:
            return RedirectResponse("/auth/login", status_code=302) if settings.byok_cipher is not None \
                else Response(status_code=404)
        from gw.meter import BYOK_FREE_SEARCHES
        resp = pages.byok_page(email=user.email, row=store.byok_get(user.email), lang=lang(request),
                               flash=m if re.fullmatch(r"[a-z]{1,12}", m) else "", detail=d[:40],
                               models=settings.byok_models, searches=BYOK_FREE_SEARCHES)
        resp.headers["Cache-Control"] = "no-store"
        # 不能用 no-referrer：那样浏览器提交表单时带 Origin: null，同源检查会把用户自己的提交拒掉
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    @app.post("/_gw/byok")
    async def byok_save(request: Request):
        user = byok_user(request)
        if user is None:
            return Response(status_code=401)
        if not byok_origin_ok(request):
            return Response(status_code=403)
        now = time.time()                            # 每人每小时最多试 10 次：不给拿我们当撞 key 的跳板
        tries = [t for t in byok_tries.get(user.email, []) if now - t < 3600]
        if len(tries) >= 10:
            return byok_back("slow")
        byok_tries[user.email] = tries + [now]
        form = await request.form()
        key = str(form.get("key") or "").strip()
        from gw import byok as B
        try:
            await B.validate(byok_http, key, settings.byok_models)
        except B.ByokError as e:
            return byok_back(e.code, e.detail if e.code == "model" else "")
        try:
            ct = await settings.byok_cipher.encrypt(key, user.email)
        except Exception:                            # noqa: BLE001  KMS 错误正文不含明文，但也不往外带
            log.warning("byok encrypt failed")
            return byok_back("kms")
        store.byok_set(user.email, ct, B.last4(key))
        return byok_back("saved")

    @app.post("/_gw/byok/delete")
    async def byok_delete(request: Request):
        user = byok_user(request)
        if user is None:
            return Response(status_code=401)
        if not byok_origin_ok(request):
            return Response(status_code=403)
        store.byok_delete(user.email)
        return byok_back("deleted")

    @app.post("/_gw/byok/reenable")
    async def byok_reenable(request: Request):
        """他在 OpenAI 那边充好值了：改回 active（网关解不开 key，没法先验；还不行的话计量会再标回来）。"""
        user = byok_user(request)
        if user is None:
            return Response(status_code=401)
        if not byok_origin_ok(request):
            return Response(status_code=403)
        row = store.byok_get(user.email)
        if row and row["status"] == "quota":
            store.byok_set(user.email, row["ciphertext"], row["last4"])
        return byok_back("reenabled")

    @app.post("/_gw/pay-click")
    async def pay_click(request: Request):
        """点了「付费续用」：记一笔（点了没付 ≠ 没人点），前端随后打开 Stripe 付款页。"""
        email = current(request)
        if not email or store.get(email) is None:
            return Response(status_code=401)
        if not same_origin(request):
            return Response(status_code=403)
        store.note_pay_click(email)
        return {"ok": True}

    @app.post("/_gw/credit-request")
    async def credit_request(request: Request):
        """应用里「申请更多额度」：写几句用途 / 反馈，存库（管理员在每日汇总里看到）；同一时间只能有一条待批。"""
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return Response(status_code=401)
        if not same_origin(request):
            return Response(status_code=403)
        if settings.pay_on() or settings.sub_on():              # 开放付费 / 订阅后不再受理免费申请
            return {"error": "closed"}
        form = await request.form()
        message = str(form.get("message") or "").strip()[:3000]
        if len(message) < 10:
            return {"error": "short"}
        rid = store.request_credit(email, message)
        if rid is None:
            return {"error": "pending"}
        return {"ok": True, "request": store.latest_request(email)}

    @app.get("/_gw/account")
    async def account(request: Request):
        """用量明细：近 30 天按天汇总。账户本身（邮箱、退出、额度概览）在应用的设置页。"""
        email = current(request)
        user = store.get(email) if email else None
        if user is None:
            return RedirectResponse("/auth/login", status_code=302)
        tz = ZoneInfo(settings.timezone)
        days: dict[str, list] = {}
        for u in store.usage_since(user.email, time.time() - 30 * 86400):
            d = days.setdefault(datetime.fromtimestamp(u["at"], tz).strftime("%Y-%m-%d"), [0, 0.0])
            d[0] += 1
            d[1] += u["cost_usd"]
        return pages.usage_page(email=user.email, balance=max(user.balance_usd, 0), credit=user.credit_usd,
                                spent=user.spent_usd, days=[(k, n, c) for k, (n, c) in days.items()],
                                lang=lang(request),
                                grants=[(datetime.fromtimestamp(g["at"], tz).strftime("%Y-%m-%d"), g["reason"],
                                         g["amount_usd"]) for g in store.grants_of(user.email)])

    # ---------- 管理后台（只给管理员；别人一律 404，不暴露它存在） ----------

    def admin_of(request: Request) -> str | None:
        email = current(request)
        return email if email and email in settings.admins else None

    from gw.admin import RET_KEYS, mask

    def back(msg: str, form=None, anchor: str = "") -> RedirectResponse:
        """操作完回后台：带回原来的分页 / 搜索（表单里的 ret），并跳到对应卡片。"""
        from urllib.parse import parse_qsl
        ret = {k: v for k, v in parse_qsl(str(form.get("ret") or "") if form else "")
               if k in RET_KEYS and len(v) <= 100}
        return RedirectResponse("/_gw/admin?" + urlencode({**ret, "m": msg}) + (f"#{anchor}" if anchor else ""),
                                status_code=303)

    @app.get("/_gw/admin")
    async def admin_page(request: Request, m: str = "", lang_q: str = Query("", alias="lang")):
        email = admin_of(request)
        if not email:
            return Response(status_code=404)
        from gw import admin
        # 后台语言：应用菜单的链接带 ?lang=（管理员在设置里选的界面语言），记进 cookie；没有就用账户记下的
        lg = lang_q if lang_q in ("zh", "en") else request.cookies.get("jl_admin_lang")
        if lg not in ("zh", "en"):
            lg = store.mail_lang(email) or "zh"
        snap = store.admin_snapshot(time.time() - admin.CHART_DAYS * 86400)
        resp = admin.render(snap, low_usd=settings.low_balance_usd, tz_name=settings.timezone,
                            asleep=sleeper.asleep if settings.idle_minutes else None,
                            privacy_version=pages.PRIVACY_VERSION, flash=m[:200],
                            params={k: v for k, v in request.query_params.items() if k in RET_KEYS},
                            mail=({**store.mail_stats(time.time() - 86400), "limit": settings.mail_daily_limit}
                                  if mail_on() else None),
                            budget=(store.spent_since(datetime.now(ZoneInfo(settings.timezone)).replace(
                                day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()),
                                settings.monthly_budget_usd), lang=lg,
                            prices=settings.model_prices, openai_project=settings.openai_project,
                            pay={"on": settings.pay_on(), "price": settings.pay_price,
                                 "credit_usd": settings.pay_credit_usd, "ref": pay_ref})
        if lang_q in ("zh", "en"):
            resp.set_cookie("jl_admin_lang", lang_q, max_age=365 * 86400, samesite="lax", httponly=True, secure=True)
        return resp

    async def admin_form(request: Request) -> tuple[str, dict] | None:
        email = admin_of(request)
        if not email or not same_origin(request):
            return None
        return email, await request.form()

    def invite_and_mail(target: str) -> bool:
        lg = store.mail_lang(target)
        store.invite(target)
        return queue_mail(target, "invited", lg)

    def ret_q(form) -> str:
        """表单带回来的搜索词（「选中全部」只作用于当前搜索结果）。"""
        from urllib.parse import parse_qs
        return (parse_qs(str(form.get("ret") or "")).get("q") or [""])[0].strip().lower()

    def emails_of(vals) -> list[str]:
        out = []
        for v in vals:
            e = str(v).strip().lower()
            if "@" in e and len(e) <= 254 and e not in out:
                out.append(e)
        return out

    @app.post("/_gw/admin/invite")
    async def admin_invite(request: Request):
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        form = got[1]
        target = str(form.get("email") or "").strip().lower()
        if "@" not in target or len(target) > 254:
            return back("邮箱不对", form, "invites")
        mailed = invite_and_mail(target)
        return back(f"已邀请 {mask(target)}" + ("，邮件已排队发送" if mailed else "（没配发信，记得自己告诉对方）"),
                    form, "waitlist")

    @app.post("/_gw/admin/waitlist")
    async def admin_waitlist_batch(request: Request):
        """被拦名单批量操作：勾选的人一起邀请（邮件排队慢慢发）或一起清掉。"""
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        form = got[1]
        # 行内按钮 act="invite:邮箱"；表头按钮 act="invite"，对象是勾选的 sel
        action, _, one = str(form.get("act") or "").partition(":")
        if one:
            targets = emails_of([one])
        elif form.get("all") == "1":                            # 「选中全部」：当前搜索下的整个名单
            q = ret_q(form)
            targets = [w["email"] for w in store.waitlist() if q in w["email"]]
        else:
            targets = emails_of(form.getlist("sel"))
        if not targets:
            return back("没勾选任何人", form, "waitlist")
        if action == "dismiss":
            n = sum(store.dismiss(t) for t in targets)
            return back(f"已清掉 {n} 人", form, "waitlist")
        mailed = sum(invite_and_mail(t) for t in targets)
        return back(f"已邀请 {len(targets)} 人" + (f"，{mailed} 封邀请邮件已排队（每天最多 {settings.mail_daily_limit} 封，多的顺延）"
                                                if mailed else "（没配发信，记得自己告诉对方）") if len(targets) > 1 else
                    f"已邀请 {mask(targets[0])}" + ("，邮件已排队发送" if mailed else "（没配发信，记得自己告诉对方）"),
                    form, "waitlist")

    @app.post("/_gw/admin/resend-invites")
    async def admin_resend_invites(request: Request):
        """邀请了、还没登录、邀请邮件也没发出去的人：重新排队发一遍。"""
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        todo = [i["email"] for i in store.admin_snapshot(time.time())["pending_invites"]
                if not i["mailed_at"] and not store.mail_pending(i["email"], "invited")]      # 还在排队的不重复排
        n = sum(queue_mail(e, "invited", store.mail_lang(e)) for e in todo)
        return back(f"{n} 封邀请邮件已重新排队" if n else "没有要重发的（或没配发信）", got[1], "invites")

    @app.post("/_gw/admin/remind-invites")
    async def admin_remind_invites(request: Request):
        """已邀请、还没登录的人：每人再发一封提醒（已在队列里等着发的跳过）。"""
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        todo = [i["email"] for i in store.admin_snapshot(time.time())["pending_invites"]
                if not store.mail_pending(i["email"], "invited") and not store.mail_pending(i["email"], "invite_reminder")]
        n = sum(queue_mail(e, "invite_reminder", store.mail_lang(e)) for e in todo)
        return back(f"{n} 封提醒已排队（每天最多 {settings.mail_daily_limit} 封，多的顺延）" if n
                    else "没有要提醒的人（或没配发信）", got[1], "invites")

    @app.post("/_gw/admin/dismiss")
    async def admin_dismiss(request: Request):
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        form = got[1]
        target = str(form.get("email") or "").strip().lower()
        return back(f"已清掉 {mask(target)}" if store.dismiss(target) else f"{mask(target)} 不在被拦名单", form, "waitlist")

    @app.post("/_gw/admin/grant")
    async def admin_grant(request: Request):
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        admin_email, form = got
        target = str(form.get("email") or "").strip().lower()
        try:
            usd = float(form.get("usd") or 0)
        except ValueError:
            usd = 0
        if not (0 < usd <= 100) or store.get(target) is None:
            return back("没加：金额须在 0–100 之间，且对方已登录过", form, "users")
        store.grant(target, usd, f"后台手工发放（{admin_email}）")
        return back(f"已给 {mask(target)} 加 ${usd:g}，余额 ${store.get(target).balance_usd:.2f}", form, "users")

    @app.post("/_gw/admin/pay")
    async def admin_pay(request: Request):
        """确认收到 Stripe 付款后开通：填邮箱或付款页上的参考号（jl-…），加额度、记一笔付费、发信告诉对方。"""
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        admin_email, form = got
        who = str(form.get("who") or "").strip().lower()
        if who.startswith("jl-"):
            who = next((u["email"] for u in store.admin_snapshot(time.time())["users"]
                        if pay_ref(u["email"]) == who), "")
        try:
            usd = float(form.get("usd") or settings.pay_credit_usd or 0)
        except ValueError:
            usd = 0
        user = store.get(who) if who else None
        if user is None or not 0 < usd <= 100:
            return back("没开通：找不到这个人（邮箱或参考号不对），或额度不在 0–100 之间", form, "pay")
        note = str(form.get("note") or "").strip() or f"Stripe · {settings.pay_price or '?'}（{admin_email}）"
        store.record_payment(user.email, usd, note)
        u = store.get(user.email)
        mailed = queue_mail(u.email, "paid", store.mail_lang(u.email), amount=f"{usd:g}",
                            balance=f"{max(u.balance_usd, 0):.2f}")
        return back(f"已开通 {mask(u.email)}：加 ${usd:g}" + ("，邮件已排队发送" if mailed else ""), form, "pay")

    def decide(rid: int, approve: bool, usd: float, admin_email: str) -> dict | None:
        """批 / 不批一条；批了就发额度，并把通知邮件排进队列。"""
        r = store.decide_request(rid, approve, usd, f"额度申请 #{rid} 批准（{admin_email}）")
        if r and approve and (u := store.get(r["email"])):
            r["mailed"] = queue_mail(u.email, "credit_granted", store.mail_lang(u.email), amount=f"{usd:g}",
                                     balance=f"{max(u.balance_usd, 0):.2f}")
        return r

    @app.post("/_gw/admin/request")
    async def admin_request(request: Request):
        """批 / 不批一条额度申请；批了就发额度并邮件告诉对方。"""
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        admin_email, form = got
        try:
            rid, usd = int(form.get("id") or 0), float(form.get("usd") or 0)
        except ValueError:
            return back("申请编号或金额不对", form, "requests")
        approve = form.get("action") == "approve"
        if approve and not 0 < usd <= 100:
            return back("没批：金额须在 0–100 之间", form, "requests")
        r = decide(rid, approve, usd, admin_email)
        if r is None:
            return back("这条申请已处理过或不存在", form, "requests")
        if not approve:
            return back(f"已婉拒 {mask(r['email'])} 的申请（应用里会显示「未批准」）", form, "requests")
        return back(f"已批：给 {mask(r['email'])} 加 ${usd:g}" + ("，邮件已排队发送" if r.get("mailed") else ""),
                    form, "requests")

    @app.post("/_gw/admin/requests")
    async def admin_requests_batch(request: Request):
        """额度申请批量操作：勾选的一起按同一金额批准，或一起不批。"""
        got = await admin_form(request)
        if got is None:
            return Response(status_code=404)
        admin_email, form = got
        # 行内按钮 act="approve:编号"（金额取那一行的 usd_编号）；表头按钮 act="approve"，对象是勾选的 sel
        action, _, one = str(form.get("act") or "").partition(":")
        try:
            if one:
                ids = [int(one)]
            elif form.get("all") == "1":                        # 「选中全部」：当前搜索下所有待批的
                q = ret_q(form)
                ids = [r["id"] for r in store.admin_snapshot(time.time())["credit_requests"]
                       if r["status"] == "pending" and q in r["email"]]
            else:
                ids = sorted({int(v) for v in form.getlist("sel")})
            usd = float(form.get(f"usd_{one}" if one else "usd") or 0)
        except ValueError:
            return back("申请编号或金额不对", form, "requests")
        if not ids:
            return back("没勾选任何申请", form, "requests")
        approve = action == "approve"
        if approve and not 0 < usd <= 100:
            return back("没批：金额须在 0–100 之间", form, "requests")
        done = [r for r in (decide(i, approve, usd, admin_email) for i in ids) if r]
        skipped = f"（{len(ids) - len(done)} 条已处理过，跳过）" if len(done) < len(ids) else ""
        if not approve:
            return back(f"已婉拒 {len(done)} 条申请{skipped}", form, "requests")
        return back(f"已批 {len(done)} 条，每人加 ${usd:g}{skipped}"
                    + (f"，{sum(1 for r in done if r.get('mailed'))} 封通知邮件已排队" if done else ""), form, "requests")

    # ---------- 其余一切：转发到这个人自己的 machine ----------

    seen_days: set[tuple[str, str]] = set()

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def proxy(request: Request, path: str):
        email = current(request)
        if not email:
            if request.method != "GET" or path.startswith("api/"):
                return Response(status_code=401)
            return keep_source(request, pages.landing(lang(request)))
        user = store.get(email)
        if user is None:                                        # 会话在、人被删了
            return RedirectResponse("/auth/logout", status_code=302)
        if needs_consent(user):                                 # 先看隐私说明并同意，才开通 / 继续使用
            if request.method != "GET" or path.startswith("api/"):
                return Response(status_code=403)
            return pages.consent(lang(request))
        if user.status == "deleting":
            return RedirectResponse("/auth/logout", status_code=302)
        if user.status != "ready":
            back = user.status == "released"                     # 机器被回收过、卷还在：回来的人
            if user.status in ("new", "failed", "released") and email not in provisioning:
                kick_provision(user)
            if request.method != "GET" or path.startswith("api/"):
                return Response(status_code=503)
            return pages.waiting(first_time=not back, back=back, lang=lang(request))

        day = datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d")
        if (email, day) not in seen_days:                      # 每人每天写一次库：后台的活跃曲线
            store.touch_day(email, day)
            note_geo(email, request)                            # 地点也每天更新一次
            seen_days.add((email, day))
        url = fly.url_for(user, path)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        if getattr(fly, "routes_by_host", False):              # Cloud Run 按 Host 找服务：不能改，对外域名另放一个头
            headers["x-forwarded-host"] = settings.public_host
        else:                                                   # Fly：引擎只认对外域名（挡 DNS rebinding）
            headers["host"] = settings.public_host
        if request.cookies.get("jl_lang") in ("zh", "en"):   # 首页选过的语言带进引擎（设置里改的仍优先）
            headers["accept-language"] = request.cookies["jl_lang"]
        headers.update(await fly.auth_headers(user))           # Fly：机器专属口令；GCP：账户令牌 + 服务身份
        if v2():                                                # 引擎据此决定记不记这个账户的行为数据
            from gw import privacy_v2
            allowed = privacy_v2.analytics_allowed(user)
            headers["x-joblander-analytics"] = "on" if allowed else "off"
            if allowed and settings.events is not None and request.method == "GET" and user.volume_id:
                settings.events.on_request(user.volume_id, request)
        if country := store.country(email):                     # 引擎按所在国家定默认值（搜岗地点、币种）
            headers["x-joblander-country"] = country
        chosen = request.cookies.get("jl_lang_set")
        if chosen in ("zh", "en"):
            headers["x-joblander-set-lang"] = chosen
        sleeper.seen(email)
        try:
            await sleeper.ensure_awake(user)
        except Exception:                                       # noqa: BLE001  叫不醒就按连不上处理
            pass
        body_bytes = await request.body()                       # 先读出来：连不上要叫醒后重发一次

        async def send() -> httpx.Response:
            try:
                return await http.send(http.build_request(request.method, url, params=request.query_params,
                                                          headers=headers, content=body_bytes), stream=True)
            except httpx.ConnectError:
                try:
                    woke = await sleeper.recover(user)
                except Exception:                               # noqa: BLE001
                    woke = False
                if not woke:                                    # 不是在睡：真连不上
                    raise
                return await http.send(http.build_request(request.method, url, params=request.query_params,
                                                          headers=headers, content=body_bytes), stream=True)
        task = asyncio.ensure_future(send())
        # 打开页面（浏览器整页导航）而引擎一时没回：多半是闲置缩到零后在冷启动。先给唤醒页（纸飞机 + 一句鼓励），
        # 页面自己再请求一次、好了就刷新进去；这一个请求照常跑完（顺带把引擎叫醒），结果丢掉
        if (settings.warm_wait_s > 0 and request.method == "GET" and not request.headers.get("x-jl-wait")
                and request.headers.get("sec-fetch-mode") == "navigate"
                and "text/html" in (request.headers.get("accept") or "")):
            done, _ = await asyncio.wait({task}, timeout=settings.warm_wait_s)
            if not done:
                def discard(t: asyncio.Task) -> None:
                    if not t.cancelled() and t.exception() is None:
                        asyncio.ensure_future(t.result().aclose())
                task.add_done_callback(discard)
                return pages.warming(lang(request))
        try:
            resp = await task
        except httpx.HTTPError:
            lg = lang(request)
            return _page(pages.msg("unreachable_t", lg), pages.msg("unreachable", lg), refresh=5, lang=lg)
        out_headers = {k: v for k, v in resp.headers.items()
                       if k.lower() not in HOP and k.lower() != "content-encoding"}

        async def body():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await resp.aclose()

        out = StreamingResponse(body(), status_code=resp.status_code, headers=out_headers)
        if chosen in ("zh", "en") and resp.status_code < 400:
            out.delete_cookie("jl_lang_set")                    # 已送达引擎，只生效一次
        return out

    async def unavailable(request: Request, exc: Exception):
        """意外错误（最常见：数据库重启 / 连不上）：给用户一页说清楚、每 30 秒自己刷新，而不是光秃秃的 500。"""
        log.exception("unhandled: %s", str(exc)[:200])
        if request.url.path.startswith(("/api/", "/_gw/")) and "text/html" not in (request.headers.get("accept") or ""):
            return JSONResponse({"error": "unavailable"}, status_code=503)
        lg = lang(request)
        return _page(pages.msg("down_t", lg), pages.msg("down", lg), refresh=30, lang=lg)
    app.add_exception_handler(Exception, unavailable)

    # ---------- 官网（ailayoff.me / www）：去掉负载均衡后由网关从存储桶取文件 ----------
    site_cache: dict[str, tuple[float, int, bytes, str]] = {}

    async def site_object(key: str) -> tuple[int, bytes, str]:
        """取存储桶里的一个文件（公开读）；缓存 60 秒。"""
        from urllib.parse import quote
        hit = site_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return hit[1], hit[2], hit[3]
        r = await google.get(f"https://storage.googleapis.com/{settings.site_bucket}/{quote(key)}")
        out = (r.status_code, r.content, r.headers.get("content-type", "application/octet-stream"))
        if r.status_code in (200, 404):
            if len(site_cache) > 200:
                site_cache.clear()
            site_cache[key] = (time.time(), *out)
        return out

    async def serve_site(path: str) -> Response:
        """与原来存储桶的网站设置一致：目录取 index.html；找不到的一律回首页（404 状态）。"""
        key = path.lstrip("/")
        tries = [key + "index.html"] if (not key or key.endswith("/")) else [key, key + "/index.html"]
        for k in tries:
            status, body, ctype = await site_object(k)
            if status == 200:
                return Response(body, media_type=ctype, headers={"cache-control": "public, max-age=600"})
            if status != 404:
                return Response(status_code=502)
        status, body, ctype = await site_object("index.html")
        return Response(body, status_code=404 if status == 200 else 502, media_type=ctype)

    @app.middleware("http")
    async def site_host(request: Request, call_next):
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if (settings.site_bucket and settings.site_domain and host in (settings.site_domain, f"www.{settings.site_domain}")
                and request.url.path != "/_pv"):
            if request.method not in ("GET", "HEAD"):
                return Response(status_code=405)
            return await serve_site(request.url.path)
        return await call_next(request)

    return app


def load_json_env(raw: str) -> dict:
    return json.loads(raw) if raw else {}

"""订阅：试用 + 按月订阅（2026-11 起替代「额度包」）。

谁能用 AI（计量口每次调用都按这个判断，见 gw/meter.py）：
- 管理员：一直能用
- 试用期内（trial_until 之后不再算）：平台 AI，受合理用量上限
- 订阅有效（plan_until + 宽限期之内）：
    pro / founding：平台 AI，每 30 天合理用量上限 FAIR_USE_USD
    byok：只用他自己的 OpenAI key（没填 key 就提示去填），不设上限
- 以上都不是：AI 与夜间搜岗暂停，数据照常看、导出（拒绝正文带 plan_required，引擎据此提示去订阅）
- 任何状态下填了自带 key 且 key 能用，都走他的 key（不占平台的合理用量）

开关：三个 Stripe 付款链接都配了（STRIPE_LINK_PRO / _BYOK / _FOUNDING）才启用；没配时照旧按额度（credit）计。

Stripe（自动开通与续期）：
- 付款链接带 client_reference_id（= make_pay_ref，按 HMAC 对回是谁，邮箱不进网址）
- webhook /_gw/stripe/webhook 只认 Stripe 签名（STRIPE_WEBHOOK_SECRET），事件按 id 去重
    checkout.session.completed → 认人、记客户与订阅号、按金额定套餐、先给 31 天
    invoice.paid                → 按订阅号找人，已付到 = 本期结束
    customer.subscription.deleted → 到此为止（plan_until = 现在）
  事件可能乱序：invoice.paid 先到、还不知道是谁时先存着，checkout 到了再补上
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass

DAY = 86400
GRACE_S = 2 * DAY            # 续费扣款偶尔晚一两天：宽限期内照常用
SIG_TOLERANCE_S = 300        # webhook 签名时间戳最多差 5 分钟（防重放）
PLANS = ("pro", "byok", "founding")


@dataclass
class Access:
    state: str               # admin | trial | pro | byok | founding | expired
    until: float | None      # 试用 / 订阅到哪天（admin、expired 为 None 或过去的时间）

    @property
    def active(self) -> bool:
        return self.state != "expired"

    @property
    def platform_ai(self) -> bool:
        """能不能用平台的 OpenAI key（byok 套餐不能）。"""
        return self.state in ("admin", "trial", "pro", "founding")


def access(user, admins: set[str], now: float | None = None) -> Access:
    now = now or time.time()
    if user.email in admins:
        return Access("admin", None)
    if user.plan in PLANS and user.plan_until and user.plan_until + GRACE_S > now:
        return Access(user.plan, user.plan_until)
    if user.trial_until and user.trial_until > now:
        return Access("trial", user.trial_until)
    return Access("expired", user.plan_until or user.trial_until)


# ---------- Stripe webhook ----------

def verify(payload: bytes, header: str, secret: str, now: float | None = None) -> bool:
    """Stripe-Signature: t=时间戳,v1=HMAC-SHA256(secret, "t.payload")（可能有多个 v1）。"""
    if not secret or not header:
        return False
    parts: dict[str, list[str]] = {}
    for kv in header.split(","):
        k, _, v = kv.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        t = int(parts.get("t", [""])[0])
    except ValueError:
        return False
    if abs((now or time.time()) - t) > SIG_TOLERANCE_S:
        return False
    want = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(want, s) for s in parts.get("v1", []))


def plan_of_amount(cents: int | None, amounts: dict[str, int]) -> str | None:
    """按每期金额（美分）认是哪个套餐：{"pro": 1200, "byok": 900, "founding": 500}。"""
    for plan, c in amounts.items():
        if cents == c:
            return plan
    return None


def handle(event: dict, store, *, who_by_ref, amounts: dict[str, int], now: float | None = None) -> str:
    """处理一个已验签的事件；返回一句给日志看的结果（不含邮箱）。who_by_ref(ref) → 用户或 None。"""
    now = now or time.time()
    kind, obj = event.get("type", ""), (event.get("data") or {}).get("object") or {}
    eid = str(event.get("id") or "")
    if store.stripe_seen(eid):
        return "duplicate"
    out = _apply(kind, obj, store, who_by_ref, amounts, now)
    store.stripe_mark(eid, kind)
    return out


def _cents(obj: dict, *keys: str) -> int | None:
    """按顺序取第一个有值的金额。用不含税的小计认套餐：Managed Payments 会在价格之外加税，总额随地区变。"""
    for k in keys:
        if isinstance(obj.get(k), int):
            return obj[k]
    return None


def _sub_of_invoice(obj: dict) -> str:
    """发票属于哪个订阅：新版 API（2025-03 起）放在 parent.subscription_details.subscription，旧版在 subscription。"""
    details = ((obj.get("parent") or {}).get("subscription_details") or {})
    return str(details.get("subscription") or obj.get("subscription") or "")


def _apply(kind: str, obj: dict, store, who_by_ref, amounts: dict[str, int], now: float) -> str:

    if kind == "checkout.session.completed":
        if obj.get("mode") != "subscription":
            return "ignored: not a subscription"
        user = who_by_ref(obj.get("client_reference_id") or "")
        if user is None:                         # 没带参考号（比如直接打开了链接）：按付款邮箱对
            email = ((obj.get("customer_details") or {}).get("email") or "").lower()
            user = store.get(email) if email else None
        if user is None:
            return "unmatched checkout"
        plan = plan_of_amount(_cents(obj, "amount_subtotal", "amount_total"), amounts) or "pro"
        sub = obj.get("subscription") or None
        until = now + 31 * DAY                   # 先给一个月，invoice.paid 到了按发票的本期结束改准
        pending = store.get_kv(f"stripe_pending:{sub}") if sub else None
        if pending:                              # invoice.paid 先到了：以发票为准
            until = float(json.loads(pending)["until"])
        store.set_plan(user.email, plan, until, obj.get("customer") or None, sub)
        store.add_payment(user.email, 0.0, f"Stripe 订阅 {plan}")
        return f"subscribed {plan}"

    if kind == "invoice.paid":
        sub = _sub_of_invoice(obj)
        lines = ((obj.get("lines") or {}).get("data") or [{}])
        end = float(((lines[0] or {}).get("period") or {}).get("end") or now + 31 * DAY)
        user = store.by_stripe_sub(sub)
        if user is None:
            if sub:
                store.set_kv(f"stripe_pending:{sub}", json.dumps({"until": end}))
            return "invoice before checkout: kept"
        plan = plan_of_amount(_cents(obj, "subtotal_excluding_tax", "subtotal", "amount_paid"), amounts) or user.plan or "pro"
        store.set_plan(user.email, plan, max(end, user.plan_until or 0))
        return f"renewed {plan}"

    if kind == "customer.subscription.deleted":
        user = store.by_stripe_sub(obj.get("id") or "")
        if user is None:
            return "unknown subscription"
        store.set_plan(user.email, user.plan, now)
        return "cancelled"

    return "ignored"

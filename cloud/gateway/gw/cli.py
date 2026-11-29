"""管理命令（在网关 machine 上跑：fly ssh console -a joblander-gw -C "python -m gw.cli ..."）

  invite <email>... [--quiet]  加进邀请名单（同时从被拦名单移除），并邮件通知对方（配了 MAIL_FROM 时；--quiet 不发）
  uninvite <email>...          移出邀请名单（已开通的账户不受影响；要删账户用 reset 或用户自己删除）
  blocked                      没被邀请就来登录、被拦下的人（首次被拦会邮件通知管理员）
  dismiss <email>...           从被拦名单里清掉（不认识的人）
  grant <email> <usd> [原因]   给额度（充值落地前，手工给朋友加额度也走这里）
  users                        列出用户、状态、余额
  upgrade <image>              把全部用户 machine 换到新镜像（数据在卷上，不受影响）
  feedback [n]                 最近 n 条用户反馈（默认 20）
  reset <email>                销毁该用户的 machine 与卷（数据不可恢复），下次登录按新用户重新开通
  maintenance on [说明] | off | status
                               维护模式（切流时用）：只有管理员能进，其他人看「正在搬家」；停发信、停每日汇总、停叫醒 / 挂起
  reclaim [--dry-run] [--idle N] [--ghost N]
                               （仅 Fly 形态）回收闲置机器（只删机器、留卷，回来时按原卷重新开通）；默认按 RECLAIM_IDLE_DAYS / RECLAIM_GHOST_DAYS
  mail-ready <email>...        给开通失败（如撞上机器上限）的人发「现在可以用了」，并把状态改回可重试
  mail-pay-offer [--send]      给余额低于提醒线的人发「额度快用完，可以付费续用」（默认只列名单；跳过管理员、已付费、已收过的）
  trial-start [DAYS]           新收费上线：还没有试用期的老用户从现在起给 DAYS 天（默认 7）试用；已有的不动
  mail-notice KIND [--send]    给所有注册用户（不含管理员、已收过这封的）发一封通知，如 service_restored；默认只列名单
  admin-text                   把管理后台整页渲染成纯文本打印（浏览器不方便时看后台数据；数字与后台页面同一套计算）
"""

from __future__ import annotations

import asyncio
import os
import sys

from gw.flyapi import Fly
from gw.store import Store


def _backend():
    """Fly：Machines API；GCP（GW_MODE=gcp）：共享引擎的任务服务。"""
    if os.environ.get("GW_MODE") == "gcp":
        from gw.shared import SharedEngine
        return SharedEngine(os.environ["ENGINE_URL"], os.environ["WORKER_URL"],
                            os.environ["JOBLANDER_TENANT_TOKEN_SECRET"])
    return Fly(os.environ["FLY_API_TOKEN"], os.environ.get("USER_APP", "joblander-users"),
               os.environ.get("FLY_REGION", "sin"))


def main(argv: list[str]) -> None:
    from gw.main import db_target
    store = Store(db_target())
    if not argv:
        print(__doc__); return
    cmd, *args = argv
    if cmd == "invite":
        quiet = "--quiet" in args
        emails = [a for a in args if a != "--quiet"]
        langs = {e: store.mail_lang(e) for e in emails}             # 界面语言 / IP 所在国家；都不知道就中英都放
        for e in emails:
            store.invite(e)
        print(f"已邀请 {len(emails)} 人")
        if not quiet:
            _mail_invited(langs, store)
    elif cmd == "uninvite":
        for e in args:
            print(f"{e}: {'已移出' if store.uninvite(e) else '本来就不在邀请名单'}"
                  f"{'（账户仍在）' if store.get(e) else ''}")
    elif cmd == "blocked":
        import time as _t
        rows = store.waitlist()
        for w in rows:
            print(f"{w['email']:36} {w['attempts']:3} 次  首次 {_t.strftime('%m-%d %H:%M', _t.localtime(w['first_at']))}"
                  f"  最近 {_t.strftime('%m-%d %H:%M', _t.localtime(w['last_at']))}  [{w['lang'] or '-'}]")
        print(f"共 {len(rows)} 人" if rows else "没有被拦的人")
    elif cmd == "dismiss":
        for e in args:
            print(f"{e}: {'已清掉' if store.dismiss(e) else '不在被拦名单'}")
    elif cmd == "grant":
        email, usd, *reason = args
        if store.get(email) is None:
            raise SystemExit(f"{email} 还没登录过（先 invite，等对方登录后再 grant）")
        store.grant(email, float(usd), " ".join(reason) or "手工发放")
        u = store.get(email)
        print(f"{email} 余额 ${u.balance_usd:.2f}")
    elif cmd == "users":
        gcp = os.environ.get("GW_MODE") == "gcp"                 # GCP：第三列是账户号（Fly：机器 ID）
        for u in store.all():
            print(f"{u.email:36} {u.status:12} {(u.volume_id if gcp else u.machine_id) or '-':22} "
                  f"余额 ${u.balance_usd:7.2f}  已用 ${u.spent_usd:.2f}  {_plan_str(u)}  {u.error or ''}")
    elif cmd == "upgrade":
        if os.environ.get("GW_MODE") == "gcp":
            raise SystemExit("GCP 形态没有逐台机器：引擎由流水线一次发布（deploy/gcp/release.sh）")
        asyncio.run(_upgrade(store, args[0]))
    elif cmd == "maintenance":
        import json as _json
        import time as _t

        from gw.store import MAINTENANCE_KEY
        sub = args[0] if args else "status"
        if sub == "on":
            store.set_kv(MAINTENANCE_KEY, _json.dumps({"since": _t.time(), "note": " ".join(args[1:])},
                                                      ensure_ascii=False))
        elif sub == "off":
            store.del_kv(MAINTENANCE_KEY)
        elif sub != "status":
            raise SystemExit("用法：maintenance on [说明] | off | status")
        raw = store.get_kv(MAINTENANCE_KEY)
        if raw:
            m = _json.loads(raw)
            print(f"维护模式：开（{_t.strftime('%m-%d %H:%M', _t.localtime(m.get('since', 0)))} 起）{m.get('note') or ''}"
                  "；5 秒内各实例生效")
        else:
            print("维护模式：关")
    elif cmd == "feedback":
        for f in store.list_feedback(int(args[0]) if args else 20):
            import time as _t
            print(f"#{f['id']} {_t.strftime('%m-%d %H:%M', _t.localtime(f['at']))} {f['email']} "
                  f"[{f['lang']}] {f['page']} {'✉' if f['emailed'] else '·'}\n    {f['message'][:300]}")
    elif cmd == "reset":
        asyncio.run(_reset(store, args[0]))
    elif cmd == "reclaim":
        asyncio.run(_reclaim(store, args))
    elif cmd == "admin-text":
        print(_admin_text(store))
    elif cmd == "mail-pay-offer":
        _mail_pay_offer(store, send="--send" in args)
    elif cmd == "trial-start":
        import time as _t
        days = float(args[0]) if args else 7.0
        n = store.start_trials(_t.time() + days * 86400)
        print(f"给 {n} 位老用户开了 {days:g} 天试用")
    elif cmd == "mail-notice" and args:
        _mail_notice(store, args[0], send="--send" in args)
    elif cmd == "mail-ready":
        for e in args:
            u = store.get(e)
            if u is None:
                print(f"{e}: 不存在"); continue
            if u.status == "failed":                       # 下次访问自动重试开通（已建的卷照用）
                store.set_status(e, "new")
            store.enqueue_mail(e, "space_ready", store.mail_lang(e))
            print(f"{e}: 已排进发信队列")
    else:
        print(__doc__)


def _admin_text(store: Store) -> str:
    """管理后台渲染成纯文本：去掉脚本 / 样式 / 图表数据，标签换成换行，表格单元格用 · 隔开。"""
    import html as _html
    import re
    import time as _t
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from gw import admin
    tz = os.environ.get("TIMEZONE", "Asia/Singapore")
    month0 = datetime.now(ZoneInfo(tz)).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    page = admin.render(store.admin_snapshot(_t.time() - admin.CHART_DAYS * 86400), low_usd=float(os.environ.get(
        "LOW_BALANCE_USD", "0.5")), tz_name=tz, privacy_version="", budget=(store.spent_since(month0), float(
            os.environ.get("MONTHLY_BUDGET_USD", "0"))), pay={"on": bool(os.environ.get("PAY_URL")),
                                                              "price": os.environ.get("PAY_PRICE", ""),
                                                              "credit_usd": float(os.environ.get("PAY_CREDIT_USD") or 0)},
        ).body.decode()
    page = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", page, flags=re.S)
    page = re.sub(r'data-tip="[^"]*"', "", page)
    page = re.sub(r"</t[dh]>", " · ", page)
    page = re.sub(r"<(br|/tr|/p|/div|/h[1-6]|/li|/section)[^>]*>", "\n", page)
    text = _html.unescape(re.sub(r"<[^>]+>", "", page))
    lines = [re.sub(r"[ \t]+", " ", ln).strip(" ·") for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _mail_pay_offer(store: Store, send: bool) -> None:
    """余额低于提醒线的人：发一封「额度快用完，可以付费续用」。默认只列名单（演练），--send 才排进发信队列。
    跳过管理员、已经付过费的、已经收过这封信的；付费入口没配（PAY_*）就不发。"""
    low = float(os.environ.get("LOW_BALANCE_USD", "0.5"))
    price, credit = os.environ.get("PAY_PRICE", ""), os.environ.get("PAY_CREDIT_USD", "")
    if not (os.environ.get("PAY_URL") and price and credit):
        raise SystemExit("付费入口没配（PAY_URL / PAY_PRICE / PAY_CREDIT_USD），不发")
    admins = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
    paid = {r[0] for r in store.db.execute("SELECT DISTINCT email FROM payments")}
    sent = {r[0] for r in store.db.execute("SELECT DISTINCT to_email FROM mail_queue WHERE kind='pay_offer'")}
    todo = [u for u in store.all() if u.balance_usd < low and u.email not in admins | paid | sent]
    for u in todo:
        lg = store.mail_lang(u.email)
        print(f"{u.email:36} 余额 ${u.balance_usd:6.2f}  [{lg or '中英'}]")
        if send:
            store.enqueue_mail(u.email, "pay_offer", lg, {"balance": f"{max(u.balance_usd, 0):.2f}",
                                                          "price": price, "credit": f"{float(credit):g}"})
    print(f"共 {len(todo)} 人" + ("，已排进发信队列" if send else "（演练：没发；加 --send 才发）"))


def _plan_str(u) -> str:
    """套餐一栏：订阅（套餐 · 已付到）或试用（到期日），新加坡时间。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    day = lambda ts: datetime.fromtimestamp(ts, ZoneInfo("Asia/Singapore")).strftime("%m-%d %H:%M")   # noqa: E731
    if u.plan and u.plan_until:
        return f"{u.plan} 到 {day(u.plan_until)}"
    return f"试用到 {day(u.trial_until)}" if u.trial_until else "-"


def _mail_notice(store: Store, kind: str, send: bool) -> None:
    """全体注册用户一封通知（进发信队列，按每日上限陆续发）。默认只列名单，--send 才排队。"""
    from gw.notify import _USER
    if kind not in _USER:
        raise SystemExit(f"没有这种信：{kind}")
    admins = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
    sent = {r[0] for r in store.db.execute("SELECT DISTINCT to_email FROM mail_queue WHERE kind=?", (kind,))}
    todo = [u for u in store.all() if u.email not in admins | sent]
    langs = {"zh": 0, "en": 0, None: 0}
    for u in todo:
        lg = store.mail_lang(u.email)
        langs[lg if lg in ("zh", "en") else None] += 1
        if send:                                            # 信里要写「还剩几天试用」的，按各人的试用期算
            import time as _t
            days = max(1, int(((u.trial_until or _t.time()) - _t.time()) / 86400 + 0.999))
            store.enqueue_mail(u.email, kind, lg, {"days": days})
    print(f"共 {len(todo)} 人（中文 {langs['zh']} · 英文 {langs['en']} · 中英都放 {langs[None]}）"
          + ("，已排进发信队列" if send else "（演练：没发；加 --send 才发）"))


def _mail_invited(langs: dict[str, str | None], store: Store) -> None:
    """邀请邮件进网关的发信队列（和后台一样按每日上限发，重启不丢），不在这里直接发。"""
    if not (os.environ.get("RESEND_API_KEY") and os.environ.get("MAIL_FROM")):
        print("（没配 MAIL_FROM / RESEND_API_KEY，没发通知邮件——记得自己告诉对方）")
        return
    for e, lg in langs.items():
        store.enqueue_mail(e, "invited", lg)
    print(f"{len(langs)} 封邀请邮件已排进发信队列，网关会按每日上限陆续发出（后台标题旁可看进度）")


async def _upgrade(store: Store, image: str) -> None:
    fly = Fly(os.environ["FLY_API_TOKEN"], os.environ.get("USER_APP", "joblander-users"),
              os.environ.get("FLY_REGION", "sin"))
    for u in store.all():
        if not u.machine_id:
            continue
        cfg = (await fly.get_machine(u.machine_id))["config"]
        cfg["image"] = image
        # 新版本引入的环境变量补给老 machine（只补不改：口令与子 key 原样保留）
        meter = os.environ.get("METER_URL", "http://joblander-gw.internal:8081/v1")
        cfg.setdefault("env", {}).setdefault("JOBLANDER_SEARCH_URL", meter.rstrip("/") + "/search")
        await fly.update_machine(u.machine_id, cfg)
        print(f"{u.email}: → {image}")



async def _reclaim(store: Store, args: list[str]) -> None:
    import time
    from zoneinfo import ZoneInfo
    opt = lambda k, d: int(args[args.index(k) + 1]) if k in args else d          # noqa: E731
    idle = opt("--idle", int(os.environ.get("RECLAIM_IDLE_DAYS", "7")))
    ghost = opt("--ghost", int(os.environ.get("RECLAIM_GHOST_DAYS", "3")))
    admins = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
    emails = store.reclaim_candidates(time.time(), ZoneInfo(os.environ.get("TIMEZONE", "Asia/Singapore")),
                                      idle, ghost, keep=admins)
    if "--dry-run" in args:
        for e in emails:
            print(f"  {e}")
        print(f"会回收 {len(emails)} 台（--dry-run，没动手）")
        return
    fly = Fly(os.environ["FLY_API_TOKEN"], os.environ.get("USER_APP", "joblander-users"),
              os.environ.get("FLY_REGION", "sin"))
    n = 0
    for e in emails:
        u = store.get(e)
        try:
            await fly.destroy_machine(u.machine_id)
        except Exception as err:                                    # noqa: BLE001
            print(f"{e}: 删机器失败 {str(err)[:120]}"); continue
        store.release_machine(e)
        n += 1
        print(f"{e}: 已回收（卷 {u.volume_id} 保留）")
    print(f"共回收 {n} 台")


async def _reset(store: Store, email: str) -> None:
    u = store.get(email)
    if u is None:
        raise SystemExit(f"{email} 不存在")
    fly = _backend()
    if u.machine_id:
        await fly.destroy_machine(u.machine_id)
    if u.volume_id:
        await fly.delete_volume(u.volume_id)
    store.clear_machine(email)
    print(f"{email}: 已重置，下次登录重新开通（额度保留 ${store.get(email).balance_usd:.2f}）")


if __name__ == "__main__":
    main(sys.argv[1:])

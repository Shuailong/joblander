"""邮件（经 Resend）：给管理员的每日汇总与 AI 故障告警，给用户本人的邀请 / 额度通知。

被拦的申请、额度申请、反馈不再逐条发信（量一大就撞 Resend 的发送上限），每天汇总成一封给管理员。
没配 RESEND_API_KEY 时不发（内容照样存库，后台与 gw.cli 可看）——邮件是通知，不是存储。
"""

from __future__ import annotations

import html

import httpx

RESEND_URL = "https://api.resend.com/emails"


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def render_digest(d: dict, *, day: str) -> tuple[str, str] | None:
    """每日汇总：新被拦的人、新额度申请、新反馈合成一封。都没有就不发（返回 None）。"""
    blocked, reqs, fb = d["blocked"], d["requests"], d["feedback"]
    if not (blocked or reqs or fb):
        return None
    quote = "white-space:pre-wrap;border-left:3px solid #0E6E62;padding-left:10px;margin:4px 0 12px"
    parts = [f"<p>joblander · {_esc(day)} 的汇总（过去一天）。"
             f"<a href='{APP_URL}/_gw/admin'>打开后台</a>批量处理。</p>"]
    if blocked:
        rows = "".join(f"<li>{_esc(b['email'])} <span style='color:#6F6D64'>({_esc(b['lang'] or '—')})</span></li>"
                       for b in blocked[:200])
        more = f"<li>……还有 {len(blocked) - 200} 人</li>" if len(blocked) > 200 else ""
        parts.append(f"<h3>新的内测申请 {len(blocked)} 人 <small style='color:#6F6D64'>（名单里共 {d['waiting']} 人待处理）"
                     f"</small></h3><ul>{rows}{more}</ul>"
                     f"<p><a href='{APP_URL}/_gw/admin#waitlist'>去后台批量邀请</a></p>")
    if reqs:
        items = "".join(f"<p><b>{_esc(r['email'])}</b> #{r['id']} · 余额 ${(r['credit_usd'] or 0) - (r['spent_usd'] or 0):.2f}"
                        f"</p><blockquote style='{quote}'>{_esc(r['message'][:600])}</blockquote>" for r in reqs[:50])
        parts.append(f"<h3>新的额度申请 {len(reqs)} 条 <small style='color:#6F6D64'>（共 {d['pending']} 条待批）</small></h3>"
                     f"{items}<p><a href='{APP_URL}/_gw/admin#requests'>去后台批量批准</a></p>")
    if fb:
        items = "".join(f"<p><b>{_esc(f['email'])}</b> <span style='color:#6F6D64'>#{f['id']} · {_esc(f['page'])}"
                        f"{f' · 附 {n} 张截图（后台看）' if (n := f.get('images') or 0) else ''}</span></p>"
                        f"<blockquote style='{quote}'>{_esc(f['message'][:1500])}</blockquote>" for f in fb[:50])
        parts.append(f"<h3>新反馈 {len(fb)} 条</h3>{items}"
                     "<p style='color:#6F6D64;font-size:12px'>回复反馈：直接给对方邮箱写信。</p>")
    counts = [f"{n} {w}" for n, w in ((len(blocked), "人申请"), (len(reqs), "条额度申请"), (len(fb), "条反馈")) if n]
    return f"[joblander] 每日汇总 {day}：" + "、".join(counts), "".join(parts)


async def send_digest(http: httpx.AsyncClient, api_key: str, to: str, *, sender: str, d: dict, day: str) -> bool | None:
    """发给管理员的每日汇总；没内容返回 None（不发），发出 True，失败 False。"""
    if not (api_key and to):
        return False
    got = render_digest(d, day=day)
    if got is None:
        return None
    subject, body = got
    r = await http.post(RESEND_URL, headers={"Authorization": f"Bearer {api_key}"}, json={
        "from": sender, "to": [to], "subject": subject, "html": body})
    return r.status_code < 300


async def send_ai_alert(http: httpx.AsyncClient, api_key: str, to: str, *, sender: str,
                        status: int, kind: str, recent: int) -> bool:
    """上游 AI 调用开始失败（限流、额度耗尽、网络）：告诉管理员，别等用户来报。"""
    if not (api_key and to):
        return False
    out = "The OpenAI account is out of credit — top up at platform.openai.com/settings/billing."
    hint = {"insufficient_quota": out, "credit_balance_exhausted": out,
            "rate_limit_exceeded": "OpenAI is rate-limiting the platform key — the app retries automatically; "
                                   "if it keeps happening, raise the usage tier."}.get(kind, "")
    body = (f"<p>Upstream AI calls are failing: <b>{status} {html.escape(kind)}</b> "
            f"({recent} failure(s) in the last hour).</p>"
            f"<p>{html.escape(hint)}</p>"
            f"<p><a href='{APP_URL}/_gw/admin'>Admin page</a></p>"
            "<p style='color:#6F6D64;font-size:12px'>At most one email per error type every 3 hours.</p>")
    r = await http.post(RESEND_URL, headers={"Authorization": f"Bearer {api_key}"}, json={
        "from": sender, "to": [to], "subject": f"[joblander] AI calls failing: {status} {kind}", "html": body})
    return r.status_code < 300


async def send_budget_alert(http: httpx.AsyncClient, api_key: str, to: str, *, sender: str,
                            level: float, spent: float, budget: float) -> bool:
    """全平台本月 AI 花费跨过 70% / 90% / 100%：每档每月一封。"""
    if not (api_key and to):
        return False
    pct = f"{level * 100:.0f}%"
    what = ("AI calls and search are now <b>paused for everyone</b> until next month or until you raise "
            "MONTHLY_BUDGET_USD (fly secrets set MONTHLY_BUDGET_USD=…)." if level >= 1 else
            "Nothing is blocked yet; AI stops for everyone at 100%.")
    body = (f"<p>Platform AI spend this month: <b>${spent:.2f}</b> of the ${budget:.2f} budget ({pct}).</p>"
            f"<p>{what}</p><p><a href='{APP_URL}/_gw/admin#features'>Spend by feature</a></p>")
    r = await http.post(RESEND_URL, headers={"Authorization": f"Bearer {api_key}"}, json={
        "from": sender, "to": [to], "html": body,
        "subject": f"[joblander] Monthly AI budget {'reached — AI paused' if level >= 1 else pct + ' used'}"})
    return r.status_code < 300


# ---------- 发给用户本人的邮件（需要已验证的发件域名：MAIL_FROM） ----------

APP_URL = "https://app.ailayoff.me"

_USER = {
    "invited": {
        "zh": ("你的 joblander 内测已开通",
               "<p>你好，</p><p><b>{email}</b> 已加入内测，现在就可以登录了：</p>"
               "<p><a href='{url}' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;"
               "border-radius:8px;text-decoration:none'>打开 joblander</a></p>"
               "<p>用这个 Google 账号登录即可。第一次进去会花一两分钟准备你的独立空间，附送 AI 试用额度。</p>"
               "<p>用着有任何问题，界面里点「反馈」或直接回复这封邮件。</p>"),
        "en": ("You're in — joblander beta",
               "<p>Hi,</p><p><b>{email}</b> is now on the beta. You can sign in right away:</p>"
               "<p><a href='{url}' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;"
               "border-radius:8px;text-decoration:none'>Open joblander</a></p>"
               "<p>Sign in with this Google account. The first visit takes a minute or two to set up your private "
               "workspace, and comes with free AI credit.</p>"
               "<p>Anything off? Use Feedback in the app or just reply to this email.</p>"),
    },
    "space_ready": {
        "zh": ("joblander 现在可以用了",
               "<p>你好，</p><p>抱歉，你之前登录 joblander 时，我们这边的服务器名额满了，没能为 <b>{email}</b> 开好空间。"
               "现在已经腾出位置，直接登录就能用：</p>"
               "<p><a href='{url}' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;"
               "border-radius:8px;text-decoration:none'>打开 joblander</a></p>"
               "<p>第一次进去会花一两分钟准备空间，试用额度一分没少。有任何问题直接回复这封邮件。</p>"),
        "en": ("joblander is ready for you now",
               "<p>Hi,</p><p>Sorry — when you signed in to joblander, our servers were full and we couldn't set up a space "
               "for <b>{email}</b>. There's room now, so you can sign in right away:</p>"
               "<p><a href='{url}' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;"
               "border-radius:8px;text-decoration:none'>Open joblander</a></p>"
               "<p>The first visit takes a minute or two to set up, and your free AI credit is untouched. "
               "Any trouble, just reply to this email.</p>"),
    },
    "low_balance": {
        "zh": ("你的 AI 额度快用完了",
               "<p>你好，</p><p>你在 joblander 的 AI 额度只剩 <b>${balance}</b>。用完后评估、尽调、生成简历等 AI 功能会暂停，"
               "已有数据不受影响。</p><p>内测期间想继续用，直接回复这封邮件就行。</p>"
               "<p><a href='{url}/_gw/account'>查看用量</a></p>"),
        "en": ("Your AI credit is running low",
               "<p>Hi,</p><p>You have <b>${balance}</b> of AI credit left on joblander. Once it runs out, AI features "
               "(scoring, research, tailored CVs) pause; your data stays as is.</p>"
               "<p>Want to keep going during the beta? Click “Request more credit” under Settings › Account in the app, "
               "or just reply to this email.</p>"
               "<p><a href='{url}/_gw/account'>See usage</a></p>"),
    },
    "credit_granted": {
        "zh": ("你的 AI 额度已追加",
               "<p>你好，</p><p>你申请的额度批了：已给 <b>{email}</b> 追加 <b>${amount}</b>，现在余额 <b>${balance}</b>。"
               "暂停的 AI 功能可以接着用了。</p><p>谢谢你的反馈，有想法随时在应用里点「反馈」或回复这封邮件。</p>"
               "<p><a href='{url}'>打开 joblander</a></p>"),
        "en": ("More AI credit added",
               "<p>Hi,</p><p>Your request was approved: <b>${amount}</b> has been added to <b>{email}</b>, "
               "and your balance is now <b>${balance}</b>. Paused AI features work again.</p>"
               "<p>Thanks for the feedback — use Feedback in the app or reply to this email any time.</p>"
               "<p><a href='{url}'>Open joblander</a></p>"),
    },
    "pay_offer": {
        "zh": ("你的 AI 额度快用完了：现在可以付费续用",
               "<p>你好，</p><p>你在 Joblander 的 AI 额度只剩 <b>${balance}</b>。用完后，夜间搜岗、评分、公司尽调、"
               "定制简历等 AI 功能会暂停（已有的数据都在）。</p>"
               "<p>想接着用的话，现在可以在应用里付费续用：<b>{price} 一次，加 ${credit} AI 额度</b>，付款后一般 12 小时内开通。</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;"
               "border-radius:8px;text-decoration:none'>去「设置 › 账户」续用</a></p>"
               "<p>Joblander 是我一个人在做的产品，你的付费是它能继续做下去的理由。暂时不想付费也没关系，"
               "同一个地方可以申请免费额度；哪里不好用，直接回复这封邮件告诉我。</p>"),
        "en": ("Your AI credit is almost used up — you can now top up",
               "<p>Hi,</p><p>You have <b>${balance}</b> of AI credit left on Joblander. Once it runs out, AI features — nightly "
               "lead search, scoring, company research, tailored resumes — pause (your data stays put).</p>"
               "<p>If you'd like to keep going, you can now top up in the app: <b>{price} one-off for ${credit} of AI credit</b>, "
               "usually activated within 12 hours of payment.</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;"
               "border-radius:8px;text-decoration:none'>Top up in Settings › Account</a></p>"
               "<p>Joblander is built by one person, and paying users are what keep it going. If you'd rather not pay yet, "
               "you can still request free credit in the same place — and if anything isn't working, just reply to this email.</p>"),
    },
    "service_restored": {
        "zh": ("Joblander 的 AI 已恢复，另有收费方式的变化",
               "<p>你好，</p><p>坦白说一件事：11 月初起，Joblander 调用 OpenAI 用的密钥过期了，夜间搜岗、评分、公司尽调、"
               "定制简历等 AI 功能一直失败，而我没有及时发现。这是我的疏忽，抱歉。</p>"
               "<p>现在已经换上新的密钥，所有 AI 功能恢复正常。这段时间失败的调用<b>没有扣费</b>，你的数据也都在。</p>"
               "<p><b>收费方式也改了：</b>额度包不再使用，改成按月订阅、随时取消。为了补偿这次中断，"
               "<b>你从今天起有 {days} 天完整的免费试用</b>，之后可以选：</p>"
               "<ul><li><b>Pro · $12/月</b>：全部功能，AI 由 Joblander 提供</li>"
               "<li><b>自带 key · $9/月</b>：全部功能，AI 用你自己的 OpenAI API key，不限用量</li>"
               "<li><b>创始用户 · $5/月</b>：和 Pro 一样，价格长期锁定，只给前 20 位</li></ul>"
               "<p>试用结束不订阅也没关系：你的数据会一直在，可以查看和导出，只是 AI 和夜间搜岗会暂停。</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none'>打开 Joblander</a></p>"
               "<p>有任何问题、或者哪里不好用，<b>直接回复这封邮件</b>就能找到我。</p>"),
        "en": ("Joblander's AI is back, plus a change to pricing",
               "<p>Hi,</p><p>An honest heads-up: from early November, the key Joblander uses to call OpenAI had expired, so "
               "nightly lead search, scoring, company research and tailored resumes kept failing, and I didn't catch it in "
               "time. That's on me, and I'm sorry.</p>"
               "<p>A new key is in place and every AI feature works again. Failed calls were <b>not charged</b>, and your "
               "data is all there.</p>"
               "<p><b>Pricing is changing too:</b> credit packs are replaced by a monthly subscription you can cancel any time. "
               "To make up for the outage, <b>you get a full {days}-day free trial starting today</b>. After that you can pick:</p>"
               "<ul><li><b>Pro · $12/month</b>: everything, AI provided by Joblander</li>"
               "<li><b>Own key · $9/month</b>: everything, AI runs on your own OpenAI API key with no usage limit</li>"
               "<li><b>Founding member · $5/month</b>: same as Pro, price locked in, first 20 people only</li></ul>"
               "<p>If you don't subscribe, that's fine: your data stays, and you can view and export it; only AI and the "
               "nightly lead search pause.</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none'>Open Joblander</a></p>"
               "<p>Questions, or something not working? <b>Just reply to this email</b>; it comes straight to me.</p>"),
    },
    "trial_ending": {
        "zh": ("你的 Joblander 免费试用还剩 {days} 天",
               "<p>你好，</p><p>你的 Joblander 免费试用还剩 <b>{days} 天</b>。之后想继续用 AI 和夜间搜岗，可以在「设置 › 账户」订阅："
               "Pro $12/月，或自带 OpenAI key $9/月，随时取消。</p>"
               "<p>不订阅也没关系，数据会一直在，可以查看和导出。</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none'>去订阅</a></p>"
               "<p>觉得哪里不值这个价、或者有问题，直接回复这封邮件告诉我。</p>"),
        "en": ("Your Joblander trial ends in {days} day(s)",
               "<p>Hi,</p><p>Your Joblander free trial ends in <b>{days} day(s)</b>. To keep AI and the nightly lead search "
               "running after that, subscribe under Settings › Account: Pro $12/month, or $9/month with your own OpenAI key. "
               "Cancel any time.</p><p>If you don't, your data stays and you can still view and export it.</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none'>Subscribe</a></p>"
               "<p>If it doesn't feel worth it, or something isn't working, just reply and tell me.</p>"),
    },
    "trial_ended": {
        "zh": ("你的 Joblander 免费试用已结束",
               "<p>你好，</p><p>你的 Joblander 免费试用今天结束了，AI 和夜间搜岗已暂停。你的数据都在，可以照常查看和导出。</p>"
               "<p>想继续用，可以在「设置 › 账户」订阅：Pro $12/月，或自带 OpenAI key $9/月，随时取消。</p>"
               "<p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none'>去订阅</a></p>"
               "<p>如果没打算继续，能回复一句原因吗？哪怕一个词也对我很有用。</p>"),
        "en": ("Your Joblander trial has ended",
               "<p>Hi,</p><p>Your Joblander free trial ended today, so AI and the nightly lead search are paused. Your data is "
               "all there and you can still view and export it.</p>"
               "<p>To keep going, subscribe under Settings › Account: Pro $12/month, or $9/month with your own OpenAI key. "
               "Cancel any time.</p><p><a href='{url}/settings#account' style='display:inline-block;background:#0C7A68;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none'>Subscribe</a></p>"
               "<p>If you're not planning to continue, would you reply with the reason? Even one word helps a lot.</p>"),
    },
    "subscribed": {
        "zh": ("订阅已开通，谢谢你",
               "<p>你好，</p><p>谢谢你的支持！你的 Joblander 订阅（{plan}）已经开通，所有功能都可以继续用了。"
               "改卡或取消订阅都在「设置 › 账户」。</p>"
               "<p>Joblander 是我一个人在做的产品，你的订阅就是它能继续做下去的理由。有任何问题，直接回复这封邮件。</p>"),
        "en": ("You're subscribed, thank you",
               "<p>Hi,</p><p>Thank you! Your Joblander subscription ({plan}) is active and everything keeps running. "
               "You can update your card or cancel any time under Settings › Account.</p>"
               "<p>Joblander is built by one person, and subscribers are what keep it going. Any questions, just reply.</p>"),
    },
    "byok_invalid": {
        "zh": ("你填的 OpenAI API key 不能用了",
               "<p>你好，</p><p>你在 Joblander 填的自带 OpenAI API key（末 4 位 {last4}）刚被 OpenAI 拒绝了——"
               "可能已过期、被删除或被撤销。在你换一把新的之前，夜间搜岗、评分等 AI 功能会暂停（数据都在）。</p>"
               "<p><a href='{url}/_gw/byok'>去换一把 key</a>，或者删掉它、改用 Joblander 的额度。</p>"),
        "en": ("Your OpenAI API key stopped working",
               "<p>Hi,</p><p>OpenAI just rejected the API key you saved in Joblander (ending in {last4}) — it may have expired "
               "or been revoked. Until you replace it, AI features such as nightly lead search and scoring are paused "
               "(your data is safe).</p>"
               "<p><a href='{url}/_gw/byok'>Replace the key</a>, or remove it to use Joblander credit instead.</p>"),
    },
    "byok_quota": {
        "zh": ("你的 OpenAI 账户没余额了",
               "<p>你好，</p><p>Joblander 用你自带的 OpenAI API key（末 4 位 {last4}）调用时，OpenAI 说这个账户的余额用完了。"
               "AI 功能会暂停到你在 OpenAI 那边充值为止（数据都在）。</p>"
               "<p>充好值后到 <a href='{url}/_gw/byok'>自带 key</a> 页面点「重新启用」即可；也可以删掉 key、改用 Joblander 的额度。</p>"),
        "en": ("Your OpenAI account is out of credit",
               "<p>Hi,</p><p>When Joblander used your own OpenAI API key (ending in {last4}), OpenAI said the account has run "
               "out of credit. AI features are paused until you top up on OpenAI (your data is safe).</p>"
               "<p>Once topped up, click “Re-enable” on the <a href='{url}/_gw/byok'>own key</a> page — or remove the key "
               "to use Joblander credit instead.</p>"),
    },
    "paid": {
        "zh": ("付款已收到，额度已开通",
               "<p>你好，</p><p>谢谢你的支持！付款已收到，已给 <b>{email}</b> 加上 <b>${amount}</b> AI 额度，"
               "现在余额 <b>${balance}</b>，所有 AI 功能都可以接着用了。</p>"
               "<p>Joblander 还是一个人在做的小产品，你的付费就是它能继续下去的理由。"
               "哪里不好用、想要什么，回复这封邮件或在应用里点「反馈」都可以。</p>"
               "<p><a href='{url}'>打开 joblander</a></p>"),
        "en": ("Payment received — credit added",
               "<p>Hi,</p><p>Thank you for your support! Your payment came through and <b>${amount}</b> of AI credit "
               "has been added to <b>{email}</b>. Your balance is now <b>${balance}</b> and every AI feature works again.</p>"
               "<p>Joblander is a small product built by one person — paying users are what keep it going. "
               "Reply to this email or use Feedback in the app with anything that's not working or that you'd like.</p>"
               "<p><a href='{url}'>Open joblander</a></p>"),
    },
}

# 提醒：已邀请、还没登录的人再收一封（正文同邀请信，标题点明是提醒）
_USER["invite_reminder"] = {lg: (("提醒：你的 joblander 内测已开通" if lg == "zh" else "Reminder: you're in — joblander beta"),
                                 _USER["invited"][lg][1]) for lg in ("zh", "en")}

_FOOT = ("<p style='color:#6F6D64;font-size:12px;margin-top:24px'>joblander · <a href='{url}/_gw/privacy'>"
         "{privacy}</a></p>")


def render_user(kind: str, lang: str | None, **ctx) -> tuple[str, str]:
    """(subject, html)。语言未知时中英都放。"""
    ctx = {k: html.escape(str(v)) for k, v in ctx.items()} | {"url": APP_URL}
    langs = [lang] if lang in ("zh", "en") else ["zh", "en"]
    parts = [_USER[kind][lg][1].format(**ctx) + _FOOT.format(url=APP_URL, privacy="隐私说明" if lg == "zh"
                                                             else "Privacy") for lg in langs]
    subject = " / ".join(_USER[kind][lg][0] for lg in langs)
    return subject, "<hr style='border:none;border-top:1px solid #ddd;margin:24px 0'>".join(parts)


async def post_user(http: httpx.AsyncClient, api_key: str, sender: str, reply_to: str, *,
                    to: str, kind: str, lang: str | None, **ctx) -> httpx.Response:
    """发一封给用户的信，原样返回 Resend 的响应（发信队列要看 429 是限流还是当日额度用完）。"""
    subject, body = render_user(kind, lang, email=to, **ctx)
    msg = {"from": sender, "to": [to], "subject": subject, "html": body}
    if reply_to:
        msg["reply_to"] = reply_to
    return await http.post(RESEND_URL, headers={"Authorization": f"Bearer {api_key}"}, json=msg)


async def send_user(http: httpx.AsyncClient, api_key: str, sender: str, reply_to: str, *,
                    to: str, kind: str, lang: str | None, **ctx) -> bool:
    if not (api_key and sender):
        return False
    r = await post_user(http, api_key, sender, reply_to, to=to, kind=kind, lang=lang, **ctx)
    return r.status_code < 300

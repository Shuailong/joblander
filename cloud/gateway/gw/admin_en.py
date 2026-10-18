"""后台的英文版：照常按中文渲染，出页前整页替换成英文。

后台只有管理员看、文案集中在 admin.py / bi.py / web.py 的 back(...)，所以不逐处改成 _()，而是在这里维护对照表：
先套带数字的句式（RULES，语序要变），再按短语从长到短替换（PHRASES）。用户写的内容（反馈、额度申请的
<td class="fb">）原样保留不翻。后台加了中文文案记得在这里补一条——tests 会检查英文页里没剩中文。
"""

from __future__ import annotations

import re

_WEEK = dict(zip("一二三四五六日", ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")))
N = r"([\d,.]+)"

RULES: list[tuple[str, str]] = [
    (r"(\d\d-\d\d) 周([一二三四五六日])", lambda m: f"{m[1]} {_WEEK[m[2]]}"),
    (rf"每人 {N} 天花费（{N} 个用过 AI 的人）：中位数 \$", r"Per-user \1-day spend (AI users: \2): median $"),
    (rf"{N} 天前", r"\1d ago"), (rf"{N} 小时前", r"\1h ago"), (rf"{N} 分钟前", r"\1m ago"),
    (rf"第 {N}–{N} 条 · 共 {N} 条", r"\1–\2 of \3"),
    (rf"本月花费 / 预算（{N}%）", r"This month / budget (\1%)"),
    (rf"{N} 天新来 {N} · 累计 {N}（注册 {N}）", r"\2 new in \1 days · \3 total (\4 signed up)"),
    (rf"今天活跃 {N} · {N} 天新注册 {N}", r"\1 active today · \3 signed up in \2 days"),
    (rf"累计 {N} · 当天新来 {N}", r"\1 total · \2 new that day"),
    (rf"{N} 天 ([\d.]+[kM]?) token · ", r"\2 tokens in \1 days · "),
    (rf" · 失败 {N} 次", r" · \1 failed"),
    (rf"{N} 次调用", r"\1 calls"),
    (rf"{N} 天内没有失败", r"No failures in \1 days"),
    (rf"{N} 天内没有调用", r"No calls in \1 days"),
    (rf"{N} 天内回来", r"Back within \1 days"),
    (rf"近 {N} 天", r"Last \1 days"),
    (rf"{N} 天花费", r"\1-day spend"),
    (rf"{N} 天活跃", r"Active (\1 days)"),
    (r"使用记录 (\S+?) 起才有；", r"Usage tracked since \1; "),
    (rf"选中全部 {N} 人（含其他页）", r"Select all \1 (incl. other pages)"),
    (rf"选中全部 {N} 条待批（含其他页）", r"Select all \1 pending (incl. other pages)"),
    (rf"给这 {N} 人发登录提醒", r"Send sign-in reminder (\1)"),
    (rf"重发 {N} 封没发出的邀请邮件", r"Resend unsent invite emails (\1)"),
    (rf" · 已标注功能的花费占 {N}%", r" · \1% of spend has a feature tag"),
    (rf"共 {N} 人有地点记录，{N} 人能定位到城市 · ", r"Located: \1 · city-level: \2 · "),
    (rf"已邀请 {N} 人", r"Invited \1"), (rf"已清掉 {N} 人", r"Removed \1"),
    (rf"，{N} 封邀请邮件已排队（每天最多 {N} 封，多的顺延）", r"; \1 invite emails queued (max \2/day, the rest roll over)"),
    (rf"{N} 封邀请邮件已重新排队", r"\1 invite emails re-queued"),
    (rf"{N} 封提醒已排队（每天最多 {N} 封，多的顺延）", r"\1 reminders queued (max \2/day, the rest roll over)"),
    (r"已给 (\S+) 加 \$([\d.]+)，余额 \$", r"Added $\2 for \1, balance $"),
    (r"已婉拒 (\S+) 的申请（应用里会显示「未批准」）", r"Declined \1's request (the app will show “Not approved”)"),
    (r"已批：给 (\S+) 加 \$([\d.]+)", r"Approved: $\2 for \1"),
    (rf"已婉拒 {N} 条申请", r"Declined \1 requests"),
    (rf"已批 {N} 条，每人加 \$([\d.]+)", r"Approved \1, $\2 each"),
    (rf"（{N} 条已处理过，跳过）", r" (\1 already handled, skipped)"),
    (rf"，{N} 封通知邮件已排队", r"; \1 notification emails queued"),
    (r"已邀请 ([^\s<>\x22]{1,80}@[^\s<>\x22]{1,120}?)(?=，|（|$|<|&)", r"Invited \1"),
    (r"已清掉 ([^\s<>\x22]{1,80}@[^\s<>\x22]{1,120}?)(?=$|<|&)", r"Removed \1"),
    (r"([^\s<>\x22]{1,80}@[^\s<>\x22]{1,120}?) 不在被拦名单", r"\1 is not on the blocked list"),
    (rf"{N} 次(?=<)", r"\1×"),
    (r"共 \$\{p\.n\} 人", r"People: ${p.n}"),
    (r"([\d,]+) token(?!s)", r"\1 tokens"),
    (rf"（记账的 {N}%）", r" (\1% of metered)"),
    (rf"{N} 天(?=</button>)", r"\1d"),
    (rf"{N} 天点了付费的人", r"Pay clickers (\1 days)"),
    (r"已开通 ([^\s<>\x22]{1,80}@[^\s<>\x22]{1,120}?)：加 \$([\d.]+)", r"Activated \1: +$\2"),
]

PHRASES = {
    # 状态 / 标签（admin._STATUS、bi.LABELS / JOB_LABELS / REJECT_LABELS、漏斗）
    "就绪": "Ready", "休眠": "Asleep", "未开通": "Not provisioned", "开通中": "Provisioning", "开通失败": "Provisioning failed",
    "删除中": "Deleting", "已回收（闲置，数据在卷上）": "Reclaimed (idle, data kept on volume)",
    "指挥中心": "Command Center", "首次引导页": "Setup page", "上传简历": "Upload resume",
    "填目标薪资与红线": "Fill pay target & red lines", "跳过引导": "Skip setup", "新机会": "New Leads",
    "改搜索偏好": "Edit search prefs", "立即搜岗": "Search now", "目标公司重搜": "Rescan target companies",
    "批准机会进作战室": "Approve lead into War Room", "拒掉机会": "Reject lead", "改后批准": "Amend & approve",
    "手动贴机会": "Paste a lead", "作战室": "War Room", "更新进展": "Update progress", "归档": "Archive",
    "公司档案": "Company file", "公司尽调": "Company research", "匹配评估": "Fit assessment", "面试 brief": "Interview brief",
    "brief 列表": "Brief list", "参谋部": "Playbook", "弹药库": "Arsenal", "编辑弹药库": "Edit arsenal",
    "定制简历": "Tailor resume", "简历评估": "Resume review", "简历对话修改": "Resume chat edit", "offer 对比": "Offer comparison",
    "薪酬调研": "Comp research", "练兵场": "Drill", "设置": "Settings", "导出数据": "Export data",
    "地点不对": "Location", "级别不对": "Seniority", "岗位方向不对": "Role", "不想去这家公司": "Company",
    "其他 / 不说原因": "Other / none",
    "夜间搜岗": "Nightly sourcing", "晨报": "Morning report", "日记草稿": "Diary draft", "周报": "Weekly report",
    "邮件扫描": "Email scan", "日历盯面试": "Calendar watch", "面试录音转写": "Interview transcription", "Notion 同步": "Notion sync",
    "定时：": "Scheduled: ", "未标注（引擎升级前的调用）": "Untagged (calls before engine upgrade)",
    "来过（被拦 / 获邀 / 注册）": "Came by (blocked / invited / signed up)", "同意隐私说明": "Accepted privacy notice",
    "打开过应用": "Opened the app", "完成首次引导（传简历 / 填基本信息 / 跳过）": "Finished setup (resume / basics / skip)",
    "看过新机会": "Viewed New Leads", "用上 AI": "Used AI", "批准第一条机会进作战室": "Approved first lead into War Room",
    # KPI / 卡片标题与说明
    "后台 · joblander": "Admin · joblander", "后台": "Admin", "用户": "Users", "今天花费": "Spent today",
    "累计花费": "Total spent", "本月花费（未设预算上限）": "This month (no budget cap)", "24 小时 AI 失败": "AI failures (24h)",
    "机器在线（其余休眠）": "Machines up (rest asleep)", "额度申请待批": "Credit requests pending", "被拦待处理": "Blocked, pending",
    "余额 < $": "Balance < $", "用户增长": "User growth", "转化漏斗": "Funnel", "每日活跃": "Daily active",
    "每日 token 与花费": "Daily tokens & spend", "功能使用": "Feature usage", "新用户回访": "New-user retention",
    "用户分布": "Where users are", "用户从哪来的": "Where users came from", "额度申请": "Credit requests",
    "额度发放": "Credit grants", "最近反馈": "Recent feedback", "按功能花费": "Spend by feature", "按模型": "By model",
    "否决原因": "Reject reasons", "按国家 · 岗位为什么被拒": "By country · why leads get rejected",
    "AI 调用失败": "AI call failures", "被拦的登录": "Blocked sign-ins", "已邀请、还没登录的人": "Invited, not signed in yet",
    "悬停或点按看明细": "hover or tap for details", "按用过的人数排序": "sorted by users",
    "引擎带来的功能标签": "feature tags from the engine", "按最近活跃排序": "sorted by last active",
    "标红": "in red", "余额低于 $": "balance under $",
    "累计 · 含被拦与已邀请": "Cumulative · incl. blocked and invited",
    "已注册 + 被拦 + 已邀请未登录": "Signed up + blocked + invited, not signed in",
    "按注册日 · 只算用户自己打开（夜扫等定时作业不算）· 「—」= 还没到时间":
        "By signup day · only counts the user opening it themselves (scheduled jobs excluded) · “—” = not yet due",
    "上游限流 / 额度 / 网络 · 首次出现会邮件告警": "Upstream rate limits / credit / network · first occurrence emails an alert",
    "用户在「否决」时选的原因；批量否决不计。国家取自此人最近一次登录的 IP。":
        "Reasons users picked when rejecting; bulk rejects not counted. Country is from their latest sign-in IP.",
    "登录（含被拦）时记一次，只记最初的来源：utm_source · utm_campaign，没有就记来源网站域名。":
        "Recorded once at sign-in (incl. blocked), first source only: utm_source · utm_campaign, else the referring domain. ",
    "记录来源这个功能上线前就来过的人不在表里。": "People who came before source tracking launched aren't listed.",
    "用户在应用里写的用途与反馈 · 批准即发额度并邮件通知 · 勾选可批量，Shift 连选":
        "What users wrote in the app · approving grants credit and emails them · tick to batch, Shift for ranges",
    "邀请会给对方发邮件（排队慢慢发）· 勾选可批量，Shift 连选":
        "Inviting emails them (queued, sent gradually) · tick to batch, Shift for ranges",
    "这里只有账户汇总与用量元数据，不含任何用户空间里的内容。":
        "Only account totals and usage metadata here — nothing from inside anyone's space.",
    "✉ = 已进每日汇总邮件": "✉ = included in the daily digest",
    "更早的人按「走到后一步、前面都算走过」补齐": "earlier users are backfilled (reaching a step counts all earlier ones)",
    "使用记录还没有数据：用户机器升级到新版后开始采集": "No usage data yet: collected once users' machines are upgraded",
    "还没有否决原因记录：用户机器升级到新版后开始采集": "No reject reasons yet: collected once users' machines are upgraded",
    "圈的面积 = 该城市人数 · 滚轮或按钮缩放，拖动平移": "Circle area = people in that city · scroll or buttons to zoom, drag to pan",
    "地点取自最近一次登录 / 当天首次访问的 IP，": "location from the IP of the latest sign-in / first visit of the day, ",
    "离线库推算，城市级精度只能参考 · IP Geolocation by": "offline database; city level is approximate · IP Geolocation by",
    "给用户的信按每日上限慢慢发，多的顺延": "User emails go out under a daily cap; the rest roll over",
    # 表头 / 按钮 / 空状态
    "谁": "Who", "人": "Users", "搜": "Search", "调用": "Calls", "返回": "Back", "缩小": "Zoom out", "放大": "Zoom in",
    "复位": "Reset", "美元": "USD", "次数": "Count", "日期": "Date", "不批": "Decline", "来过": "Came by", "来源": "Source",
    "机器": "Machine", "功能": "Feature", "步骤": "Step", "选中": "Select", "类型": "Kind", "城市": "City", "从未": "never",
    "刚刚": "just now", "注册": "Signed up", "合计": "Total", "清掉": "Remove", "占比": "Share", "余额": "Balance",
    "花费": "Spend", "邀请": "Invite", "每次": "Per call", "语言": "Lang", "模型": "Model", "状态": "Status",
    "批准": "Approve", "地区": "Region", "尝试": "Attempts", "最近": "Last", "人数": "People", "邮箱": "Email",
    "已注册": "Signed up", "注册日": "Signup day", "未同意": "Not accepted", "搜邮箱": "Search email", "加额度": "Add credit",
    "平均耗时": "Avg latency", "写了什么": "Message", "次日回来": "Back next day", "每人美元": "USD each",
    "最近活跃": "Last active", "涉及用户": "Users hit", "停在这步": "Stuck here", "隐私同意": "Privacy consent",
    "全选本页": "Select page", "用过的人": "Users", "免费试用": "Free trial", "最近一次": "Latest", "较上一步": "vs. prev",
    "切换深浅色": "Toggle theme", "不批选中的": "Decline selected", "邮件未发出": "Email not sent",
    "省 / 州": "State / province", "已邀请未登录": "Invited, not signed in", "邀请选中的人": "Invite selected",
    "全选本页待批": "Select pending on page", "地图加载中…": "Loading map…", "已选全部 ": "Selected all ", "已选 ": "Selected ",
    "清掉选中的人": "Remove selected", "国家 / 地区": "Country / region", "被拦 / 待登录": "Blocked / pending",
    "调用 7天/累计": "Calls 7d / total", "花费 7天/累计": "Spend 7d / total", "输出 token": "Output tokens",
    "输入 token": "Input tokens", "输出 ": "Output ", "输入 ": "Input ", "花费（右轴）": "Spend (right axis)",
    "新用户（当天注册）": "New (signed up that day)", "老用户（当天用过）": "Returning (used that day)",
    "新用户 ": "New ", "老用户 ": "Returning ", "合计活跃 ": "Total active ",
    "每人这么多，批准选中的": "Approve selected, this much each", "用户所在城市分布图": "Map of users by city",
    "地图脚本没加载出来——看下面的表": "Map script failed to load — see the table below",
    "世界地图数据没加载出来——看下面的表": "World map data failed to load — see the table below",
    "还没有带地点的记录：用户下次登录或访问后出现": "No located records yet: they appear after users' next sign-in or visit",
    "邀请于 ": "Invited ", "已花 $": "spent $", "已批 $": "Approved $", "未批准": "Not approved",
    "邀请过的人都已登录": "Everyone invited has signed in", "还没有反馈": "No feedback yet", "还没有用户": "No users yet",
    "没有匹配的用户": "No matching users", "没有匹配的人": "No matches", "没有被拦的人": "Nobody blocked",
    "没有额度申请": "No credit requests", "没有发放记录": "No grants yet", "还没有来源记录": "No sources yet",
    "还没有使用记录": "No usage yet", "还没有地点记录": "No locations yet", "直接访问 / 未知": "Direct / unknown",
    "未知（内网 / 查不到）": "Unknown (private / not found)", "未知": "Unknown", "截图": "Screenshot",
    "清除": "Clear", "旧版": "old", "· 最高 $": "· max $", "邮件 待发 ": "Mail · queued ", "邮件 24 小时已发 ": "Mail · 24h sent ",
    "24 小时已发 ": "24h sent ", "（已满，顺延）": " (full, rolling over)", " · 放弃 ": " · gave up ",
    "搜邮箱（用户 / 名单 / 申请）": "Search email (users / list / requests)",
    "已注册 ": "Signed up ", "被拦待处理 ": "Blocked, pending ", "已邀请未登录 ": "Invited, not signed in ",
    "累计 ": "Total ", "花费 $": "Spend $", "· 余额 ": "· balance ",
    # 成本对账（gw/recon.py）
    # 付费
    "付费人数（累计）": "Paying users (total)", "付费次数（累计）": "Payments (total)", "天点了付费的人": "-day pay clickers",
    "点了之后付了": "Clicked → paid", "验证付费意愿 · 点了没付 ≠ 没人点": "willingness to pay · clicked-but-didn’t-pay ≠ nobody clicked",
    "邮箱或参考号 jl-…": "Email or reference jl-…", "邮箱或参考号": "Email or reference", "确认收款并开通": "Confirm payment & activate",
    "参考号": "Reference", "点了几次": "Clicks", "已付": "Paid", "未付": "Not paid", "开通": "Activate",
    "还没有人点过付费": "Nobody has clicked pay yet", "还没有付费记录": "No payments yet", "点了付费": "Pay clicks",
    "已开通": "Activated", "备注": "Note", "付费入口已开启：": "Pay button is live: ", " 一次 · 开通加 $": " per payment · activation adds $",
    "付费入口未开启（配 PAY_URL / PAY_PRICE / PAY_CREDIT_USD 后才在应用里出现）":
        "Pay button is off (set PAY_URL / PAY_PRICE / PAY_CREDIT_USD to show it in the app)",
    " · 收到 Stripe 的付款通知后，按邮箱或付款记录里的参考号（client_reference_id）开通；开通会加额度并发信":
        " · after Stripe’s payment email, activate by email or the payment’s reference (client_reference_id); activation adds credit and emails them",
    "没开通：找不到这个人（邮箱或参考号不对），或额度不在 0–100 之间":
        "Not activated: no such user (check the email or reference), or the amount isn’t 0–100",
    "已开通 ": "Activated ", "付费": "Pay", " 额度": " credit", "时间": "Time", "额度": "Credit",
    # 交互图
    "累计 · 含被拦与已邀请": "Cumulative · incl. blocked and invited", "新用户 + 老用户": "new + returning users",
    "按我们的计量": "by our metering", "当天用过的人": "Active that day", "当天注册": "Signed up that day",
    "这天没有记录": "Nothing recorded that day", "关闭": "Close", "当天新来": "New that day", "失败": "Failed",
    "AI 失败": "AI failures", "拖选一段放大 · 双击还原 · 点某天看明细": "Drag to zoom · double-click to reset · click a day for details",
    # 分区（导航 / 小标题 / 数字分组）
    "待处理": "To do", "增长": "Growth", "使用": "Usage", "成本": "Cost", "运行": "Health",
    "额度申请 · 被拦的登录 · 待登录的邀请 · 反馈": "credit requests · blocked sign-ins · pending invites · feedback",
    "增长与留存": "Growth & retention", "人从哪来、走到哪一步、回不回来": "where people come from, how far they get, whether they return",
    "产品使用": "Product usage", "用了什么、推荐哪里不准": "what gets used, where recommendations miss",
    "计费按我们自己的计量；OpenAI 实际口径只作对照": "billing uses our own metering; OpenAI actuals are for comparison only",
    "在这里加额度": "add credit here", "运行状况": "Health",
    "OpenAI 实际 · 7 天": "OpenAI actual · 7 days", "OpenAI 实际 · 本月": "OpenAI actual · this month",
    "成本对账": "Cost reconciliation", "我们记的账 vs OpenAI 账单 · 按 UTC 日": "our metering vs the OpenAI bill · by UTC day",
    "日期（UTC）": "Date (UTC)", "我们记账": "Our metering", "按我们价目重算": "OpenAI tokens × our prices",
    "OpenAI 实际": "OpenAI actual", "差（实际 − 记账）": "Gap (actual − ours)", "合计（不含今天）": "Total (excl. today)",
    " · 今天，未完": " · today, partial", "调用 · 我们": "Calls · ours", "输入 · 我们": "Input · ours",
    "其中缓存 · 我们": "Cached · ours", "输出 · 我们": "Output · ours",
    "（花费最多的那个；设 OPENAI_PROJECT_ID 可指定）": " (the biggest spender; set OPENAI_PROJECT_ID to pick one)",
    "对的是 OpenAI 项目「": "Compared against OpenAI project “", "」": "”",
    "同组织其他项目：": "Other projects in the org: ", "OpenAI 账单分项：": "OpenAI line items: ",
    "不在 OpenAI 账单里，没算进「我们记账」": "isn't on the OpenAI bill and is excluded from “Our metering”",
    "搜索（Tavily）": "Search (Tavily) ",
    " 次流式调用在用量到达前断开：OpenAI 照收，我们没记到钱": " streamed calls dropped before usage arrived: OpenAI still charges, we recorded nothing",
    "价目表里没有、没法重算的模型：": "Models missing from our price table (not recalculated): ",
    "账单拉取于 ": "Bill fetched ", "；最近一次拉取失败：": "; last fetch failed: ",
    " · OpenAI 账单有几小时延迟，今天的数会偏少": " · the OpenAI bill lags a few hours, so today reads low",
    "还没有 OpenAI 账单数据": "No OpenAI bill data yet", "（上次拉取失败：": " (last fetch failed: ",
    "：在 Secret Manager 的 openai-admin-key 放入只读 Admin key，计量服务每 6 小时拉一次 30 天的账单。":
        ": put a read-only Admin key in the openai-admin-key secret; the meter pulls the last 30 days every 6 hours.",
    "（无项目）": "(no project)", "（其他）": "(other)",
    # back(...) 提示
    "邮箱不对": "Invalid email", "，邮件已排队发送": "; email queued", "（没配发信，记得自己告诉对方）": " (mail not configured — tell them yourself)",
    "没勾选任何人": "Nobody selected", "没有要重发的（或没配发信）": "Nothing to resend (or mail not configured)",
    "没有要提醒的人（或没配发信）": "Nobody to remind (or mail not configured)",
    "没加：金额须在 0–100 之间，且对方已登录过": "Not added: amount must be 0–100 and the user must have signed in",
    "申请编号或金额不对": "Bad request id or amount", "没批：金额须在 0–100 之间": "Not approved: amount must be 0–100",
    "这条申请已处理过或不存在": "This request was already handled or doesn't exist", "没勾选任何申请": "No requests selected",
}

COUNTRIES = {
    "AD": "Andorra", "AE": "United Arab Emirates", "AF": "Afghanistan", "AL": "Albania", "AM": "Armenia",
    "AO": "Angola", "AR": "Argentina", "AT": "Austria", "AU": "Australia", "AZ": "Azerbaijan",
    "BA": "Bosnia and Herzegovina", "BB": "Barbados", "BD": "Bangladesh", "BE": "Belgium", "BF": "Burkina Faso",
    "BG": "Bulgaria", "BH": "Bahrain", "BI": "Burundi", "BJ": "Benin", "BN": "Brunei", "BO": "Bolivia",
    "BR": "Brazil", "BS": "Bahamas", "BT": "Bhutan", "BW": "Botswana", "BY": "Belarus", "BZ": "Belize",
    "CA": "Canada", "CD": "Democratic Republic of the Congo", "CF": "Central African Republic", "CG": "Congo",
    "CH": "Switzerland", "CI": "Ivory Coast", "CL": "Chile", "CM": "Cameroon", "CN": "China", "CO": "Colombia",
    "CR": "Costa Rica", "CU": "Cuba", "CV": "Cape Verde", "CY": "Cyprus", "CZ": "Czechia", "DE": "Germany",
    "DJ": "Djibouti", "DK": "Denmark", "DM": "Dominica", "DO": "Dominican Republic", "DZ": "Algeria", "EC": "Ecuador",
    "EE": "Estonia", "EG": "Egypt", "ER": "Eritrea", "ES": "Spain", "ET": "Ethiopia", "FI": "Finland", "FJ": "Fiji",
    "FM": "Micronesia", "FR": "France", "GA": "Gabon", "GB": "United Kingdom", "GD": "Grenada", "GE": "Georgia",
    "GH": "Ghana", "GM": "Gambia", "GN": "Guinea", "GQ": "Equatorial Guinea", "GR": "Greece", "GT": "Guatemala",
    "GW": "Guinea-Bissau", "GY": "Guyana", "HK": "Hong Kong", "HN": "Honduras", "HR": "Croatia", "HT": "Haiti",
    "HU": "Hungary", "ID": "Indonesia", "IE": "Ireland", "IL": "Israel", "IN": "India", "IQ": "Iraq", "IR": "Iran",
    "IS": "Iceland", "IT": "Italy", "JM": "Jamaica", "JO": "Jordan", "JP": "Japan", "KE": "Kenya", "KG": "Kyrgyzstan",
    "KH": "Cambodia", "KI": "Kiribati", "KM": "Comoros", "KN": "Saint Kitts and Nevis", "KP": "North Korea",
    "KR": "South Korea", "KW": "Kuwait", "KZ": "Kazakhstan", "LA": "Laos", "LB": "Lebanon", "LC": "Saint Lucia",
    "LI": "Liechtenstein", "LK": "Sri Lanka", "LR": "Liberia", "LS": "Lesotho", "LT": "Lithuania", "LU": "Luxembourg",
    "LV": "Latvia", "LY": "Libya", "MA": "Morocco", "MC": "Monaco", "MD": "Moldova", "ME": "Montenegro",
    "MG": "Madagascar", "MH": "Marshall Islands", "MK": "North Macedonia", "ML": "Mali", "MM": "Myanmar",
    "MN": "Mongolia", "MO": "Macau", "MR": "Mauritania", "MT": "Malta", "MU": "Mauritius", "MV": "Maldives",
    "MW": "Malawi", "MX": "Mexico", "MY": "Malaysia", "MZ": "Mozambique", "NA": "Namibia", "NE": "Niger",
    "NG": "Nigeria", "NI": "Nicaragua", "NL": "Netherlands", "NO": "Norway", "NP": "Nepal", "NR": "Nauru",
    "NZ": "New Zealand", "OM": "Oman", "PA": "Panama", "PE": "Peru", "PG": "Papua New Guinea", "PH": "Philippines",
    "PK": "Pakistan", "PL": "Poland", "PR": "Puerto Rico", "PS": "Palestine", "PT": "Portugal", "PW": "Palau",
    "PY": "Paraguay", "QA": "Qatar", "RO": "Romania", "RS": "Serbia", "RU": "Russia", "RW": "Rwanda",
    "SA": "Saudi Arabia", "SB": "Solomon Islands", "SC": "Seychelles", "SD": "Sudan", "SE": "Sweden",
    "SG": "Singapore", "SI": "Slovenia", "SK": "Slovakia", "SL": "Sierra Leone", "SM": "San Marino", "SN": "Senegal",
    "SO": "Somalia", "SR": "Suriname", "SS": "South Sudan", "ST": "Sao Tome and Principe", "SV": "El Salvador",
    "SY": "Syria", "SZ": "Eswatini", "TD": "Chad", "TG": "Togo", "TH": "Thailand", "TJ": "Tajikistan",
    "TL": "Timor-Leste", "TM": "Turkmenistan", "TN": "Tunisia", "TO": "Tonga", "TR": "Turkey",
    "TT": "Trinidad and Tobago", "TV": "Tuvalu", "TW": "Taiwan", "TZ": "Tanzania", "UA": "Ukraine", "UG": "Uganda",
    "US": "United States", "UY": "Uruguay", "UZ": "Uzbekistan", "VA": "Vatican City",
    "VC": "Saint Vincent and the Grenadines", "VE": "Venezuela", "VN": "Vietnam", "VU": "Vanuatu", "WS": "Samoa",
    "XK": "Kosovo", "YE": "Yemen", "ZA": "South Africa", "ZM": "Zambia", "ZW": "Zimbabwe",
}

_RULES = [(re.compile(p), r) for p, r in RULES]
# 撇号一律用 ’：有些文案在脚本的单引号字符串里（如地图的 msg('…')），直撇号会把整段脚本弄成语法错误
_PHRASES = sorted(((zh, en.replace("'", "’")) for zh, en in PHRASES.items()), key=lambda kv: -len(kv[0]))
_USER = re.compile(r'<td class="fb">.*?</td>', re.S)       # 用户写的内容：原样保留


def country(code: str, zh_name: str) -> str:
    return COUNTRIES.get(code or "", zh_name)


_DATA = re.compile(r'<script type="application/json"[^>]*>.*?</script>', re.S)   # 图表数据：只做短语替换


def _phrases(s: str) -> str:
    for zh, en in _PHRASES:
        s = s.replace(zh, en)
    return s


def translate(html: str) -> str:
    kept: list[str] = []

    def stash(m: re.Match) -> str:
        kept.append(m.group(0).replace('alt="截图"', 'alt="Screenshot"'))
        return f"\x00{len(kept) - 1}\x00"

    def stash_data(m: re.Match) -> str:
        # 一大段没有空格的 JSON：句式规则里的 \S+ 之类在上面会回溯到天荒地老，只换短语（线性）
        kept.append(_phrases(m.group(0)))
        return f"\x00{len(kept) - 1}\x00"
    html = _USER.sub(stash, html)
    html = _DATA.sub(stash_data, html)
    for pat, rep in _RULES:
        html = pat.sub(rep, html)
    for zh, en in _PHRASES:
        html = html.replace(zh, en)
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m[1])], html).replace('<html lang="zh-CN"', '<html lang="en"')

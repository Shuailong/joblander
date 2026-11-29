"""更新日志（公开）：新功能、重要改进、服务状态。/_gw/news（= /_gw/changelog）列出全部；
登录页卡片顶部与应用顶部横幅显示最新一条（SHOW_DAYS 天内）。

加一条：在 NEWS 最前面插入，部署网关即可。正文是可信的 HTML（只有运营者写），可以用 <b> 与链接。
kind：new（新功能）· better（改进）· status（服务状态）。tone 定圆点颜色：ok 绿 · warn 橙 · info 灰；notice（绿）= 已解决但人人该知道的事，应用里像 warn 一样每页置顶，关掉才消失。
只写用户感知得到的变化，用用户的话说；后台、运维、内部重构不写。
"""

from __future__ import annotations

from datetime import date

SHOW_DAYS = 14

KINDS = {"new": ("新功能", "New"), "better": ("改进", "Improved"), "status": ("服务状态", "Status")}

NEWS = [
    {"date": "2026-11-25", "kind": "status", "tone": "notice",
     "zh": ("AI 功能已恢复；现在也可以自带 OpenAI key",
            "11 月初起，平台用来调用 OpenAI 的密钥过期了，夜间搜岗、评分、尽调、定制简历等 AI 功能一直失败，"
            "而我没有及时发现——这是我的问题，抱歉。现在已换上新的密钥，所有 AI 功能恢复正常；这段时间失败的调用都没有扣额度。<br><br>"
            "<b>你的数据都在。</b><br><br>"
            "另外新增：<b>自带 OpenAI API key</b>（设置 › 账户）。填上你自己的 key，AI 调用记在你的 OpenAI 账户上，不扣 Joblander 额度。"
            "key 经 Google Cloud KMS 加密存放，网关本身解不开，页面只显示末 4 位。"),
     "en": ("AI is back — and you can now bring your own OpenAI key",
            "From early November, the key the platform uses to call OpenAI had expired, so nightly lead search, scoring, "
            "research and tailored resumes kept failing — and I didn't catch it in time. That's on me; sorry. A new key is in "
            "place and all AI features work again; failed calls during that time were not charged.<br><br>"
            "<b>Your data is safe.</b><br><br>"
            "Also new: <b>bring your own OpenAI API key</b> (Settings › Account). Add your own key and AI calls are billed to your "
            "OpenAI account instead of your Joblander credit. The key is encrypted with Google Cloud KMS, the web gateway itself "
            "can't decrypt it, and only the last 4 characters are ever shown.")},
    {"date": "2026-10-22", "kind": "status", "tone": "ok",
     "zh": ("服务已恢复（10-22 晚间短暂中断）",
            "新加坡时间 10 月 22 日 23:31 到 23:44，我们在调整服务器配置（降低运行成本，好让 Joblander 能长期免费 / 低价用下去），"
            "数据库重启比预期慢，这 13 分钟里登录后的页面打不开。现在已经恢复正常。<br><br>"
            "<b>你的数据都在，没有丢失。</b>之后再遇到类似维护，页面会显示说明并自动恢复，不会再是报错页。抱歉打扰。"),
     "en": ("Back to normal (brief outage on 22 Oct)",
            "From 11:31 to 11:44 pm on 22 Oct (Singapore time) we were adjusting our server setup to cut running costs, so "
            "Joblander can stay free or cheap for the long run. The database restart took longer than expected, so pages "
            "after sign-in didn't load for those 13 minutes. Everything is back to normal.<br><br><b>Your data is safe — "
            "nothing was lost.</b> If maintenance like this happens again, you'll see a note that recovers on its own instead "
            "of an error page. Sorry for the interruption.")},
    {"date": "2026-10-17", "kind": "better", "tone": "ok",
     "zh": ("搬到了新的服务器",
            "Joblander 今晚从原来的服务器搬到了 Google Cloud（仍在新加坡）。原来每个人一台独立机器，用户一多就碰到了容量上限，"
            "有几位朋友因此没能开通——搬过来以后不再有这个限制，也更稳定。<br><br>"
            "<b>你什么都不用做</b>：账号、简历、战绩库、作战室、生成过的所有文件都已原样搬过来，逐个文件核对过；登录状态也保留着。"
            "每个账户的数据仍然单独隔离、单独加密。隐私说明随之更新（列出了新的处理方与存放方式），下次打开时会请你过目确认。"),
     "en": ("We've moved to new servers",
            "Tonight Joblander moved from its old servers to Google Cloud (still in Singapore). We used to run one machine per "
            "person, which hit a capacity limit as more of you joined — a few people couldn't get set up because of it. "
            "That limit is gone now, and things are more reliable.<br><br>"
            "<b>Nothing for you to do</b>: your account, resume, Arsenal, War Room and every file you generated came across "
            "as is, checked file by file, and you stay signed in. Each account's data is still isolated and encrypted on its "
            "own. The privacy notice is updated to match (new processors and storage); you'll be asked to review it next time.")},
    {"date": "2026-10-17", "kind": "new", "tone": "ok",
     "zh": ("按你所在的地区找岗位",
            "Joblander 最初是按新加坡做的，现在按你所在的地区来：<br>"
            "· 你的地点偏好里没有新加坡，就不再搜 MyCareersFuture（它只有新加坡的岗位）；<br>"
            "· 没填地点时，LinkedIn 按你所在的国家搜，而不是默认新加坡；<br>"
            "· 新加坡的市场薪资参考只在新加坡市场显示，不再给别的地区看新加坡的数字；<br>"
            "· 目标薪资与 Offer 对比默认用你所在国家的币种，新增印度卢比、加元、马币等。<br><br>"
            "想调整地点，到「新机会 › 搜索偏好」改就行，填写的地点永远优先。"),
     "en": ("Job search that fits where you are",
            "Joblander started out built for Singapore. It now adapts to where you are:<br>"
            "· If Singapore isn't in your preferred locations, we no longer search MyCareersFuture (it only lists Singapore jobs).<br>"
            "· With no location set, LinkedIn searches your country instead of defaulting to Singapore.<br>"
            "· Singapore salary benchmarks only show for the Singapore market.<br>"
            "· Target pay and offer comparison default to your country's currency; INR, CAD, MYR and more are now supported.<br><br>"
            "To change locations, edit New Leads › Search preferences — what you enter always wins.")},
    {"date": "2026-10-16", "kind": "better", "tone": "info",
     "zh": ("否决机会时可以说一句为什么",
            "点「否决」会让你一键选原因：地点不对、级别不对、岗位方向不对、不想去这家公司。"
            "这些原因帮我们看清推荐哪里不准——比如最早的一批反馈全是「地点不对」，于是有了上面那条地区适配。"
            "也可以选「其他」直接跳过。"),
     "en": ("Tell us why when you reject a lead",
            "Rejecting a lead now asks for a one-click reason: wrong location, wrong seniority, wrong kind of role, "
            "or a company you don't want. It shows us where recommendations miss — the first batch was all "
            "“wrong location”, which led to the regional update above. Pick “Other” to skip.")},
    {"date": "2026-10-15", "kind": "status", "tone": "ok",
     "zh": ("AI 服务已恢复",
            "10 月 15 日凌晨 2:35 到上午 9:40 前后（新加坡时间），平台的 OpenAI 账户余额用完，所有 AI 功能——"
            "夜间搜岗、定制简历、公司尽调、面试 brief 等——都调用失败，界面上可能显示为「AI 服务繁忙」。"
            "账户已充值，服务恢复正常。<br><br>"
            "<b>这段时间失败的调用没有扣你的额度。</b>今天凌晨的夜间搜岗没跑成，今晚会照常运行；"
            "急着看新机会，可以在「新机会」里点「立即搜」。之后遇到同类情况，应用会直接说明原因，不再反复重试。"
            "抱歉耽误了你的时间。"),
     "en": ("AI is back to normal",
            "From about 2:35 to 9:40 am on 15 Oct (Singapore time), the platform's OpenAI account ran out of credit, "
            "so every AI feature — nightly lead search, resume tailoring, company research, interview briefs — failed, "
            "and the app may have said the AI service was busy. The account has been topped up and everything works again."
            "<br><br><b>Failed calls during that window were not charged to your credit.</b> Last night's lead search "
            "didn't run; it will run as usual tonight, or click “Search now” on New Leads if you need it sooner. "
            "If this ever happens again, the app will say so directly instead of retrying. Sorry for the trouble.")},
    {"date": "2026-10-12", "kind": "new", "tone": "info",
     "zh": ("额度不够时可以在应用里申请",
            "AI 额度快用完时，在「设置 › 账户」或额度用完的提示条里写几句你在用它做什么，就能申请追加；批准后会发邮件告诉你。"),
     "en": ("Request more AI credit in the app",
            "Running low? Write a few lines on what you're using it for in Settings › Account (or the out-of-credit banner) "
            "to ask for more. You'll get an email once it's approved.")},
    {"date": "2026-10-07", "kind": "better", "tone": "info",
     "zh": ("手机上更好用",
            "主导航移到底部标签栏，作战室看板一屏一列、表格变卡片；可以「添加到主屏幕」当 App 用。"),
     "en": ("Better on your phone",
            "Main navigation moved to a bottom tab bar, the War Room board shows one column per screen and tables become "
            "cards. Add it to your home screen to use it like an app.")},
    {"date": "2026-10-06", "kind": "new", "tone": "info",
     "zh": ("目标公司定向搜索",
            "在「搜索偏好」里列出你想去的公司，Joblander 直接读它们招聘页上的在招岗位（Greenhouse / Lever / Ashby），"
            "按你的地点和方向初筛后再打分，每晚只看新挂出来的。"),
     "en": ("Track the companies you want",
            "List your dream companies in Search preferences and Joblander reads their careers pages directly "
            "(Greenhouse / Lever / Ashby), screens by your location and direction, scores the matches, and checks for "
            "new postings every night.")},
    {"date": "2026-10-05", "kind": "new", "tone": "info",
     "zh": ("你的数据你做主",
            "新增隐私说明；设置里可以随时导出全部数据，或彻底删除账户（立即销毁你的空间）。另外新增深色模式。"),
     "en": ("Your data, your call",
            "A full privacy notice; export all your data or delete your account for good (your space is destroyed "
            "immediately) from Settings anytime. Plus a dark mode.")},
    {"date": "2026-10-04", "kind": "new", "tone": "info",
     "zh": ("云端内测版上线",
            "Google 登录、上传一份旧简历，就能用上：自动搭好战绩库、猜好搜索偏好并跑完第一轮搜岗；"
            "每晚自动搜 LinkedIn 新岗位并打匹配分；界面与 AI 输出支持英文。"),
     "en": ("Hosted beta is live",
            "Sign in with Google and upload an old resume: Joblander builds your achievement bank, guesses your search "
            "preferences and runs the first search for you; it searches LinkedIn every night and scores each new role; "
            "the interface and AI output work in English.")},
]


def latest(today: date | None = None) -> dict | None:
    """登录页与应用横幅要显示的那一条：最新一条，且在 SHOW_DAYS 天内。"""
    if not NEWS:
        return None
    n = NEWS[0]
    age = ((today or date.today()) - date.fromisoformat(n["date"])).days
    return n if 0 <= age <= SHOW_DAYS else None

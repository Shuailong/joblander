"""公告：登录页卡片顶部显示最新一条（SHOW_DAYS 天内），/_gw/news 列出全部。

加一条：在 NEWS 最前面插入，部署网关即可。正文是可信的 HTML（只有运营者写），可以用 <b> 与链接。
tone：ok（恢复 / 好消息，绿点）· warn（故障进行中，橙点）· info（一般更新，灰点）。
"""

from __future__ import annotations

from datetime import date

SHOW_DAYS = 14

NEWS = [
    {"date": "2026-10-15", "tone": "ok",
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
]


def latest(today: date | None = None) -> dict | None:
    """登录页要显示的那一条：最新一条，且在 SHOW_DAYS 天内。"""
    if not NEWS:
        return None
    n = NEWS[0]
    age = ((today or date.today()) - date.fromisoformat(n["date"])).days
    return n if 0 <= age <= SHOW_DAYS else None

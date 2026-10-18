"""后台「成本对账」卡片：我们计量记的账 vs OpenAI 账单（计量服务拉来存在 kv 的那份，见 gw/openai_bill.py）。

三个数一起看，差在哪一目了然：
- 我们记账：计量按 usage 记的（全价，不扣缓存折扣；搜索按次计的不算，那不是 OpenAI 的钱）
- 按我们价目重算：OpenAI 自己数的 token × 我们的价目表 —— 和「我们记账」差得多 = 有调用没记到（如流中途断开）
- OpenAI 实际：账单上的钱 —— 和「重算」差得多 = 价目表不对，或缓存折扣（缓存的输入按约一成收）
按 UTC 自然日对（OpenAI 的桶这么切）；账单有几小时延迟，最近一天偏少是正常的。
"""

from __future__ import annotations

import html
import json
from collections import defaultdict

from gw.openai_bill import utc_day

SHOW_DAYS = 14


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def price_key(model: str, prices: dict) -> str | None:
    """OpenAI 账单里的模型名可能带日期后缀（gpt-x-2026-09-01），按最长前缀对回价目表。"""
    hits = [k for k in prices if model == k or model.startswith(k + "-")]
    return max(hits, key=len) if hits else None


def _usd(v: float) -> str:
    return f"-${-v:.2f}" if v < 0 else f"${v:.2f}"


def _diff(actual: float, ours: float) -> str:
    d = actual - ours
    pct = f" ({d / ours * 100:+.0f}%)" if ours >= 0.01 else ""
    cls = ' class="n bad"' if ours >= 0.5 and abs(d) / ours > 0.1 else ' class="n"'
    return f"<td{cls}>{'+' if d >= 0 else '-'}${abs(d):.2f}{pct}</td>"


def load(raw: str | None) -> dict:
    try:
        bill = json.loads(raw) if raw else {}
    except ValueError:
        bill = {}
    return bill if isinstance(bill, dict) else {}


def pick_project(bill: dict, project: str) -> tuple[str, dict[str, float]]:
    """对哪个 OpenAI 项目：配了就用配的，否则取花费最多的。返回（项目 id，各项目花费）。"""
    by_proj: dict[str, float] = defaultdict(float)
    for c in bill.get("costs") or []:
        by_proj[c["project"]] += c["usd"]
    names = bill.get("projects") or {}
    pid = project if project in by_proj or project in names else max(by_proj, key=by_proj.get, default="")
    return pid, by_proj


def actual_by_day(raw: str | None, project: str) -> dict[str, float] | None:
    """OpenAI 实际花费（选中的项目）按 UTC 日；没有账单数据返回 None。"""
    bill = load(raw)
    if not bill.get("costs"):
        return None
    pid, _ = pick_project(bill, project)
    out: dict[str, float] = defaultdict(float)
    for c in bill["costs"]:
        if c["project"] == pid:
            out[c["day"]] += c["usd"]
    return out


def render(raw: str | None, usage: list[dict], prices: dict, project: str, now: float, fmt_time) -> str:
    bill = load(raw)
    if not bill.get("costs") and not bill.get("usage"):
        why = f"（上次拉取失败：{_e(bill['error'])}）" if bill.get("error") else ""
        return ('<p class="empty">还没有 OpenAI 账单数据' + why + '：在 Secret Manager 的 openai-admin-key 放入只读 Admin key，'
                '计量服务每 6 小时拉一次 30 天的账单。</p>')

    names = bill.get("projects") or {}
    pid, by_proj = pick_project(bill, project)
    pname = names.get(pid) or pid or "（无项目）"

    start_day = utc_day(bill["start"])
    today = utc_day(now)
    ours: dict[str, list] = defaultdict(lambda: [0.0, 0])               # 天 → 花费 / 调用
    ours_m: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0, 0])      # 模型 → 调用 / 输入 / 缓存 / 输出 / 缓存已知的调用
    no_usage = search_usd = 0.0
    for u in usage:
        d = utc_day(u["at"])
        if d < start_day:
            continue
        if u["model"].startswith("search:"):
            search_usd += u["cost_usd"]
            continue
        if u.get("note") == "no_usage":
            no_usage += 1
        ours[d][0] += u["cost_usd"]; ours[d][1] += 1
        m = ours_m[u["model"]]
        m[0] += 1; m[1] += u["prompt_tokens"]; m[3] += u["completion_tokens"]
        if u.get("cached_tokens") is not None:
            m[2] += u["cached_tokens"]; m[4] += 1

    actual: dict[str, float] = defaultdict(float)
    items: dict[str, float] = defaultdict(float)
    for c in bill["costs"]:
        if c["project"] == pid:
            actual[c["day"]] += c["usd"]; items[c["line_item"]] += c["usd"]
    recalc: dict[str, float] = defaultdict(float)
    unpriced: set[str] = set()
    theirs_m: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0])       # 模型（对回价目表的名字）→ 请求 / 输入 / 缓存 / 输出
    for r in bill["usage"]:
        if r["project"] != pid:
            continue
        k = price_key(r["model"], prices)
        if k:
            recalc[r["day"]] += (r["input"] * prices[k]["input"] + r["output"] * prices[k]["output"]) / 1e6
        else:
            unpriced.add(r["model"])
        t = theirs_m[k or r["model"]]
        t[0] += r["requests"]; t[1] += r["input"]; t[2] += r["cached"]; t[3] += r["output"]

    # ---- 按天 ----
    days = sorted({*ours, *actual, *recalc}, reverse=True)
    rows = []
    for d in days[:SHOW_DAYS]:
        o, a, rc = ours[d][0], actual.get(d, 0.0), recalc.get(d, 0.0)
        rows.append(f'<tr><td class="dim">{d[5:]}{" · 今天，未完" if d == today else ""}</td>'
                    f'<td class="n">{_usd(o)}</td><td class="n">{_usd(rc)}</td><td class="n">{_usd(a)}</td>{_diff(a, o)}</tr>')
    done = [d for d in days if d != today]
    to, ta, tr = (sum(ours[d][0] for d in done), sum(actual.get(d, 0) for d in done), sum(recalc.get(d, 0) for d in done))
    day_html = ('<table><tr><th>日期（UTC）</th><th class="n">我们记账</th><th class="n">按我们价目重算</th>'
                '<th class="n">OpenAI 实际</th><th class="n">差（实际 − 记账）</th></tr>' + "".join(rows) +
                f'<tr class="tot"><td>合计（不含今天）</td><td class="n">{_usd(to)}</td><td class="n">{_usd(tr)}</td>'
                f'<td class="n">{_usd(ta)}</td>{_diff(ta, to)}</tr></table>')

    # ---- 按模型 token ----
    keys = sorted({*ours_m, *theirs_m}, key=lambda k: -(ours_m.get(k, [0, 0])[1] + theirs_m.get(k, [0, 0])[1]))
    mrows = []
    for k in keys:
        o, t = ours_m.get(k, [0] * 5), theirs_m.get(k, [0] * 4)
        cached = f"{o[2]:,}" if o[4] else "—"
        mrows.append(f'<tr><td>{_e(k)}</td><td class="n">{o[0]:,}</td><td class="n">{t[0]:,}</td>'
                     f'<td class="n">{o[1]:,}</td><td class="n">{t[1]:,}</td>'
                     f'<td class="n">{cached}</td><td class="n">{t[2]:,}</td>'
                     f'<td class="n">{o[3]:,}</td><td class="n">{t[3]:,}</td></tr>')
    model_html = ('<table><tr><th>模型</th><th class="n">调用 · 我们</th><th class="n">OpenAI</th>'
                  '<th class="n">输入 · 我们</th><th class="n">OpenAI</th><th class="n">其中缓存 · 我们</th><th class="n">OpenAI</th>'
                  '<th class="n">输出 · 我们</th><th class="n">OpenAI</th></tr>' + "".join(mrows) + '</table>')

    top = sorted(items.items(), key=lambda kv: -kv[1])[:8]
    item_html = " · ".join(f"{_e(k or '（其他）')} {_usd(v)}" for k, v in top)
    others = " · ".join(f"{_e(names.get(p) or p or '（无项目）')} {_usd(v)}" for p, v in sorted(by_proj.items(), key=lambda kv: -kv[1])
                        if p != pid and v >= 0.01)
    notes = [f'对的是 OpenAI 项目「{_e(pname)}」' + ("（花费最多的那个；设 OPENAI_PROJECT_ID 可指定）" if pid != project else "")]
    if others:
        notes.append(f"同组织其他项目：{others}")
    if item_html:
        notes.append(f"OpenAI 账单分项：{item_html}")
    if search_usd:
        notes.append(f"搜索（Tavily）{_usd(search_usd)} 不在 OpenAI 账单里，没算进「我们记账」")
    if no_usage:
        notes.append(f"{int(no_usage)} 次流式调用在用量到达前断开：OpenAI 照收，我们没记到钱")
    if unpriced:
        notes.append("价目表里没有、没法重算的模型：" + "、".join(_e(m) for m in sorted(unpriced)))
    notes.append(f"账单拉取于 {fmt_time(bill.get('at'))}" + (f"；最近一次拉取失败：{_e(bill['error'])}" if bill.get("error") else "")
                 + " · OpenAI 账单有几小时延迟，今天的数会偏少")
    return (day_html + '<div style="height:12px"></div>' + model_html +
            "".join(f'<p class="foot">{n}</p>' for n in notes))

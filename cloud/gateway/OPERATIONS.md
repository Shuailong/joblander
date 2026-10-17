# 云端版运维手册

给运营者自己看的速查。所有管理命令都在网关机器上跑，统一前缀：

```bash
GW='fly ssh console -a joblander-gw -C'
$GW "python -m gw.cli"            # 不带参数 = 打印命令列表
```

## 管理后台

**https://app.ailayoff.me/_gw/admin**（应用里：侧栏左下角账户菜单 →「管理后台」，或「设置 → 账户」）。只有 `ADMIN_EMAILS` 里的账号能打开，其他人看到 404。

一页看完：用户数、7 天活跃、今天 / 7 天 / 累计花费、30 天每日花费图、**用户分布**（世界地图 + 国家 / 城市排行）、每个用户的状态与余额与地区与最近活跃、被拦名单、待登录的邀请、按模型用量、最近反馈、额度发放记录。可以直接点：**邀请**（发邮件）、**清掉**被拦记录、给用户**加额度**（单次 ≤ $100）、批 / 不批额度申请。

- **本月花费 / 预算**：顶部 KPI；没设 `MONTHLY_BUDGET_USD` 时标黄提示「未设预算上限」。
- **按功能花费**：每个功能（路由模板，或 `定时：…` 的夜扫 / 晨报等）的调用数、人数、花费、占比、每次成本、平均耗时；
  表下是每人 30 天花费的中位数 / P90 / P99 / 最高。「未标注」= 引擎升级前的调用，升级后会越来越少。
- **来源**：每个人第一次登录（含被拦）时从哪来——`utm_source · utm_campaign`，没有就是来源网站域名。官网会把访客的外站来源
  （`ref_host`）和 utm 参数转带到去 app 的链接上。发帖时给链接加 `?utm_source=reddit&utm_campaign=xxx` 就能分清每个渠道。
- **分页与搜索**：长表每页 50 条；右上角搜邮箱会同时筛用户、被拦名单、额度申请与待登录邀请。操作完回到原来那页。
- **批量**：被拦名单与额度申请都能勾选（表头全选本页、Shift 连选），一次邀请 / 清掉，或按同一金额批准 / 不批。
- **邮件排队**：所有给用户的信（邀请——后台与 `gw.cli invite` 都算、额度已批、余额提醒）先进库里的发信队列（`mail_queue` 表，重启不丢），网关每封间隔 0.6 秒按顺序发，**最近 24 小时最多 `MAIL_DAILY_LIMIT` 封**（默认 90，给每日汇总与告警留余量），多的自动顺延。Resend 回 429「额度用完」就停一小时再试，不算失败；其他失败重试 5 次后放弃。标题旁显示「待发 · 24 小时已发 x/上限 · 放弃」。放弃的邀请在「邀请」卡片标「邮件未发出」，点「重发」即可。
- **地点**：登录（含被拦的）和每天首次访问时记 IP，用镜像里的 DB-IP Lite 离线库推算国家 / 城市（不外发 IP）；后台只显示打码的 IP。库在 `docker build` 时下载（`gw/geo.py fetch`），每次重建镜像都会拉当月版本；下载失败构建就失败。

只展示账户汇总与用量元数据，看不到用户空间里的内容。销毁数据（`reset`）、换镜像（`upgrade`）这类重操作仍只走命令行。

## 内测用户管理

### 谁能进

Google 登录后，网关按顺序检查，满足任一条就放行：

1. 在 `ADMIN_EMAILS` 里（管理员，免邀请）
2. 在邀请名单里
3. 以前登录过（已有账户）

都不满足 → 显示「还在内测」，同时记进**被拦名单**。同一人反复尝试只累加次数。**当场不发任何信**（人一多就撞 Resend 的发送上限）：新的被拦申请、额度申请、反馈每天 `DIGEST_AT`（默认 09:00，网关时区）汇总成**一封**发到 `FEEDBACK_TO`，没有新内容就不发；发送失败下次会把这段时间一起带上。

首次放行会送 `FREE_CREDIT_USD`（默认 $2）AI 额度，并开一台独立机器。

### 发给用户本人的邮件

配了 `MAIL_FROM`（已在 Resend 验证过的域名）才发；没配就只通知管理员。回复都到 `FEEDBACK_TO`。

| 什么时候 | 发什么 |
|---|---|
| `invite` 时（命令行或后台，含批量） | 「内测已开通」+ 登录按钮（`--quiet` 不发） |
| 后台批准额度申请（含批量） | 「AI 额度已追加」 |
| 余额首次跌破 `LOW_BALANCE_USD`（默认 $0.5） | 「额度快用完了」，`grant` 后重新武装 |

语言按对方界面（被拦时 / 最近一次登录时）；不知道就中英都放。

### 常用命令

| 要做什么 | 命令 |
|---|---|
| 邀请（可多个，空格隔开；会邮件通知对方） | `$GW "python -m gw.cli invite a@x.com b@y.com"` |
| 邀请但不发邮件 | `$GW "python -m gw.cli invite a@x.com --quiet"` |
| 看谁被拦了 | `$GW "python -m gw.cli blocked"` |
| 清掉不认识的被拦记录 | `$GW "python -m gw.cli dismiss a@x.com"` |
| 移出邀请名单 | `$GW "python -m gw.cli uninvite a@x.com"` |
| 看所有用户（状态、余额、已用） | `$GW "python -m gw.cli users"` |
| 加额度（对方须已登录过） | `$GW "python -m gw.cli grant a@x.com 5 朋友内测"` |
| 看最近反馈 | `$GW "python -m gw.cli feedback 20"` |
| 销毁某人机器与数据（**不可恢复**） | `$GW "python -m gw.cli reset a@x.com"` |

要点：

- **邀请后对方直接登录即可**：配了 `MAIL_FROM` 会自动发邮件告诉对方；没配就自己说一声。`invite` 会顺手把此人从被拦名单清掉。
- **`uninvite` 不会踢掉已开通的人**：登录过就有账户，账户在就能进。要让人彻底出去，用 `reset`（销毁数据但保留账户与额度）或让对方在设置页「删除账户」。
- **`grant` 之前对方必须登录过一次**：账户是第一次登录时建的。

## 部署

### 只改了网关（`cloud/gateway/`）

```bash
cd cloud/gateway && fly deploy -a joblander-gw --ha=false
```

用户机器不受影响，不用 upgrade。

### 改了引擎（`joblander/`，用户机器跑的那部分）

vN 取比上一次大一的数字（截至 2026-10-17 线上是 v29）：

```bash
fly deploy --build-only --push -c deploy/fly.users.toml --image-label vN .
fly secrets set -a joblander-gw --stage USER_IMAGE=registry.fly.io/joblander-users:vN   # 新用户用新镜像
(cd cloud/gateway && fly deploy -a joblander-gw --ha=false)                              # 让 secret 生效
$GW "python -m gw.cli upgrade registry.fly.io/joblander-users:vN"                       # 老用户换镜像
```

数据在卷上，换镜像不丢。

### 官网（`site/`）

推到 `main` 即自动发布（Vercel）。**不要**用 `vercel --prod`，会弄丢访问统计。发布后确认 `https://ailayoff.me/_vercel/insights/script.js` 返回 200。

## 公告与更新日志（登录页「news」入口、/_gw/changelog）

故障恢复、新功能、用户感知得到的重要改进时发一条（`kind`：new / better / status；后台与运维改动不写）：在 `cloud/gateway/gw/news.py` 的 `NEWS` 最前面插一条（日期、`tone`：ok / warn / info、中英标题与正文），
然后只部署网关。登录卡片顶部显示最新一条（14 天后自动不再显示），`/_gw/news` 列出全部。

## 回收闲置机器（Fly 账户有机器数上限）

每个用户独占一台机器 + 一块卷；Fly 账户的机器数有上限（2026-10-16 撞上过：约 100 台，新用户开通 422 `machine limit`）。
网关每小时自动回收：注册满 `RECLAIM_IDLE_DAYS`（默认 7）天且这么久没自己打开过，或注册满 `RECLAIM_GHOST_DAYS`（默认 3）天、
一次 AI 都没用过、这么久没来过——**只删机器、留卷**，状态记为 `released`。人回来时网关按原卷重新开通（等待页写「欢迎回来」，
约半分钟到一分钟），数据不动；回收期间他的夜扫 / 晨报不跑。两个变量设 0 = 不回收。管理员永不回收。

```bash
$GW "python -m gw.cli reclaim --dry-run"        # 先看会回收谁
$GW "python -m gw.cli reclaim"                  # 立即回收（不等每小时那轮）
$GW "python -m gw.cli mail-ready a@x.com ..."   # 开通失败（如撞上限）的人：改回可重试 + 发「现在可以用了」
```

撞上限时连 `fly deploy` 网关都会失败（更新机器也算），先回收腾出名额再部署。

## 配置（网关 secrets）

用 `fly secrets set -a joblander-gw KEY=...` 设置，`fly secrets list -a joblander-gw` 只看名字不看值。

| 名字 | 作用 |
|---|---|
| `ADMIN_EMAILS` | 管理员（逗号分隔），免邀请 |
| `FEEDBACK_TO` | 每日汇总与 AI 告警的收件人；不设则用第一个管理员 |
| `MAIL_DAILY_LIMIT` | 最近 24 小时最多给用户发几封信，默认 90（Resend 免费档每天 100）；升级套餐后调大 |
| `DIGEST_AT` | 每日汇总几点发，默认 `09:00`（网关时区）；设空 = 不发 |
| `RESEND_API_KEY` | 发邮件用；不设则不发信（记录照存，用命令查） |
| `MAIL_FROM` | 发件人，如 `joblander <hello@ailayoff.me>`；域名须在 Resend 验证过。不设 = 不给用户发信 |
| `RECLAIM_IDLE_DAYS` / `RECLAIM_GHOST_DAYS` | 回收闲置机器的天数，默认 7 / 3；0 = 不回收（见上节） |
| `MONTHLY_BUDGET_USD` | 全平台每月 AI + 搜索预算（美元，按网关时区的自然月）。到 70% / 90% 各邮件告警一次，到 100% **所有人**的 AI 与搜索暂停（引擎提示「平台本月预算已用完」），调大或下月自动恢复。默认 0 = 不设上限 |
| `LOW_BALANCE_USD` | 额度提醒线，默认 0.5 |
| `FREE_CREDIT_USD` | 新用户赠送额度，默认 2 |
| `USER_IMAGE` | 新用户机器用的镜像 |
| `USER_MEMORY_MB` | 用户机器内存，默认 1024 |
| `IDLE_MINUTES` | 用户机器闲置多少分钟后挂起，默认 15；设 `0` = 关掉休眠、机器常开 |
| `WAKE_AT` | 定时叫醒挂起的机器，默认 `02:35,08:20,21:35,sun 20:05`（夜扫 / 晨报 / 日记 / 周报之后，网关时区） |
| `OPENAI_API_KEY` / `TAVILY_API_KEY` | 上游 key（只在网关，用户机器拿到的是计量子 key） |
| `MODEL_PRICES` | 计费单价 JSON |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` / `SESSION_SECRET` / `PUBLIC_HOST` | 登录与会话 |

## 排障

- **看日志**：`fly logs -a joblander-gw`。访问日志只有「方法 / 类别 / 状态码 / 耗时 / IP」，不含路径与内容（隐私承诺，别改回去）。
  `GET /auth/ 200`（几百毫秒）通常就是有人被拦或登录失败；正常登录是 `302`。
- **某个用户卡在开通**：`users` 看状态与报错；必要时 `reset` 让其下次登录重新开通。
- **备份**：用户卷由 Fly 每天自动快照，保留 5 天。
- **AI 调用失败**：后台「24 小时 AI 失败」与「AI 调用失败」表按状态码 / 类型汇总；同类错误首次出现会邮件告警（3 小时一封）。
  `rate_limit_exceeded` = OpenAI 限流（引擎会自动退避重试，频繁出现就升 OpenAI 的 usage tier）；
  `insufficient_quota` = OpenAI 账户没钱了，去 platform.openai.com 充值。
- **所有人都提示「平台本月 AI 预算已用完」**：`MONTHLY_BUDGET_USD` 到顶了（会收到 100% 告警邮件）。先看后台「按功能花费」
  是不是某个功能 / 某个人异常；确认正常就 `fly secrets set -a joblander-gw MONTHLY_BUDGET_USD=<更大的数>`（网关重启后 1 分钟内生效）。
- **闲置休眠**：网关每分钟检查一次，闲置超过 `IDLE_MINUTES` 且引擎 `/api/busy` 说没在跑任务的机器会被挂起（每轮最多 3 台），
  有请求或到 `WAKE_AT` 的点再启动（挂起的恢复约几百毫秒，部署新镜像后的第一次是冷启动，慢几秒）。
  后台「机器在线」看当前几台醒着，用户表里「休眠」= 正在睡。日志里 `put N idle machine(s) to sleep` /
  `scheduled wake` 是它在干活。怀疑它出问题：`fly secrets set -a joblander-gw IDLE_MINUTES=0` 立刻回到常开，
  已挂起的机器有人访问时会被叫醒。

## 发信域名（Resend）

`ailayoff.me` 的 DNS 在 GoDaddy。Resend 后台 Domains → Add Domain 填 `ailayoff.me`，把它给的几条记录（`resend._domainkey` 的 DKIM TXT、`send` 子域的 MX 与 SPF TXT，可选 `_dmarc`）原样加到 GoDaddy，等 Resend 显示 Verified，再 `fly secrets set -a joblander-gw MAIL_FROM="joblander <hello@ailayoff.me>"`（会自动重启生效）。
没验证就设 `MAIL_FROM`，发给别人的信会被 Resend 拒（不影响登录，只是收不到）。

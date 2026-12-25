# Accio 国内版（`accio-cn`）账号自动注册使用手册（给 Agent / 接手人）

> 目的：让下一次接手的 AI 或人**不改代码、不踩旧坑**地把 Accio 国内版账号注册进本机 Agent2API 网关。
> 本文记录的是 2026-11-24 ~ 2026-12-04 多轮真实注册实测的结论。**先读完「六、重大已知坑」再跑批量。**

---

## 一、它做什么 & 落点

链路：**自建域名随机邮箱 → Cloudflare Email Routing 转发到 QQ 邮箱 → Accio 官网邮箱验证码登录 → OAuth 回调本机网关 → 账号入库核对**。

脚本正式落点：**`scripts/accio-cn/`**（从 `.tmp-accio/` 复制并固定路径；`.tmp-accio/` 是历史工作目录，里面有大量一次性逆向/诊断脚本，**不要**把那里的 `smoke_add_*.py` 当注册脚本——它们只是往网关导入已有 `pluginSecret` 凭据）。

| 文件（均在 `scripts/accio-cn/`） | 职责 |
|---|---|
| `accio_batch.py` | **批量注册主入口**：生成/读取邮箱 → 逐个登录 → 失败分类重试 → 积分验收 → 后缀/根域黑名单 + 熔断 |
| `accio_login.py` | **单账号核心**：`login_one()` 可被导入；也可 CLI 单跑一个邮箱 |
| `slider_auto.py` | 阿里滑块（baxia + NoCaptcha `nc_1`）自动识别与拟人轨迹拖动，被 `accio_login.py` 自动调用 |
| `domain_probe.py` | 后缀体检（DNS MX / 台账成败 / CF 投递日志 / 发码探针 / 积分查询聚合），产出黑名单 |
| `cf_mail.py` | **可选** Cloudflare Email Routing 配置工具（域名已配好转发时完全用不到） |
| `rescue_accounts.py` | 按台账 `email ↔ accountId` 映射重登旧账号（同日重登常被上游拒，见坑 2） |

输入清单默认：**仓库根目录 `邮箱地址.txt`**（每行一个可用邮箱后缀域名，支持空行和 `#` 注释；当前约 765 个，用户会更新）。

---

## 二、前置条件

1. **本机网关正在运行**，且已安装并启用 `accio-cn` 的 WASM 插件（本机正式版默认 `http://127.0.0.1:3065`）。
   - 注意区分 `AGENTS.md` 的「本地冒烟隔离」规则：那条规则约束的是**拉起开发版网关进程**；本套脚本**不拉起任何网关进程**，它通过面板 API 往**已在运行的网关**里添加账号（默认就是 `3065`）。如需往别的网关加，用 `--base` 指定。
2. **邮箱后缀已能收信**：随机地址 `xxx@后缀` 的邮件会经 Cloudflare Email Routing 转发到指定 QQ 邮箱（默认 `2954904082@qq.com`）。
3. **Python 依赖**（Python 3.10+，已在本机装过）：
   ```powershell
   pip install playwright ddddocr opencv-python numpy pillow
   python -m playwright install chromium
   ```
   （HTTP 与 IMAP 只用标准库；`ddddocr`/`opencv` 是给拼图型滑块兜底用的，Accio 当前的 nc 滑轨不依赖缺口识别。）

### 环境变量

| 变量 | 必需 | 说明 |
|---|---|---|
| `PANEL_PASSWORD` | 是（或用 `--password`） | 网关面板 `admin` 密码，用于 `POST /api/panel/login` 换 `accessToken`。**不要写进命令行历史或提交进仓库** |
| `IMAP_USER` / `IMAP_PASS` | 是 | 收码 QQ 邮箱地址与 IMAP 授权码（仅环境变量读取，**不入库**）。本机原值保存在未入库的 `.tmp-accio/accio_login.py` 里可参考 |
| `CF_API_TOKEN` | 否 | **默认批量不需要**。只有用 `--setup` / `--cf-check` / `cf_mail.py` 改 Cloudflare 配置时才要（权限：Zone→Email Routing Rules Edit、Zone→DNS Edit、Account→Email Routing Addresses Edit） |

---

## 三、快速开始（PowerShell，仓库根目录执行）

```powershell
$env:PANEL_PASSWORD = "<面板 admin 密码>"
$env:IMAP_USER = "<收码 QQ 邮箱>"
$env:IMAP_PASS = "<QQ IMAP 授权码>"

# 1) 批量注册 5 个（无头全自动 + 避开黑名单后缀 + 闭环积分验收）
python scripts/accio-cn/accio_batch.py --suffixes-file --count 5 --headless --exclude-file

# 2) 只预览会生成哪些邮箱（不登录、不需要密码）
python scripts/accio-cn/accio_batch.py --suffixes-file --count 10 --dry-run

# 3) 指定单个邮箱注册
python scripts/accio-cn/accio_login.py --email foo@me.lgyu.cloud

# 4) 用现成邮箱清单注册 / 重跑失败邮箱
python scripts/accio-cn/accio_batch.py --emails-file failed.txt --headless --exclude-file

# 5) 有头保险模式（滑块自动失败时人工拖一下兜底）—— 去掉 --headless 即可
python scripts/accio-cn/accio_batch.py --suffixes-file --count 5 --exclude-file
```

### 常用参数（`accio_batch.py`）

| 参数 | 默认 | 说明 |
|---|---|---|
| `--suffixes-file [路径]` | 仓库根 `邮箱地址.txt` | 从后缀清单跨域名轮转随机生成邮箱（不带值用默认路径） |
| `--domain example.com` | — | 只在单个域名下生成随机邮箱（与 `--suffixes-file` / `--emails-file` 三选一） |
| `--emails-file list.txt` | — | 每行一个完整邮箱地址，直接按清单跑 |
| `--count N` | 1 | 生成邮箱个数 |
| `--headless` | 关（headful） | 无头模式；滑块自动失败时无人工兜底。建议加 |
| `--manual-slider` | 关 | 禁用滑块自动化，纯人工拖动（调试用） |
| `--max-retries` | 2 | 每个邮箱最多重试次数（即最多尝试 `1 + 2 = 3` 次） |
| `--retry-wait` / `--busy-wait` | 60 / 180 秒 | 一般失败重试间隔 / `#360` 上游繁忙重试间隔 |
| `--gap` | 20 秒 | 相邻账号间隔（防风控） |
| `--verify-wait` | 180 秒 | 入库后等多少秒再查积分验收；**`0` = 关闭积分验收（见坑 1，当前推荐视情况关闭）** |
| `--no-blacklist` | 关 | 失败只记台账，不拉黑后缀 |
| `--root-threshold` | 3 | 同根域累计几个后缀被拉黑后整域拉黑（`0` 关闭） |
| `--circuit-breaker` | 3 | 连续几个邮箱失败即熔断退出（`0` 关闭） |
| `--exclude-file [路径]` | `bad-domains.txt` | 排除黑名单后缀；不带值默认读脚本同目录的 `bad-domains.txt` |
| `--redo-done` | 关 | 台账里已成功过的邮箱也重跑（默认跳过） |

---

## 四、注册链路内部细节（改代码前必读）

### 4.1 网关 HTTP 段（`accio_login.py`）

1. `POST /api/panel/login` `{username:"admin", password}` → `data.accessToken`（批量全程复用同一 token）。
2. `GET /api/session/login/methods?provider=accio-cn` → 校验 `methodIndex == 0` 为 `oauth`（0=网页登录，1=手工凭据，2=导入）。
3. `POST /api/session/login/start` `{provider:"accio-cn", methodIndex:0, mode:"external", locale:"zh-CN"}` → `data.authUrl`、`data.state`、`data.timeoutMs`（当前 **15 分钟 = 900000ms**，运行时以返回值为准）。
   - `state` **一次性且会过期**，用完或超时再回调会显示「登录流程已过期」，必须重新 `login/start`。
4. 登录前后调 `GET /api/accounts` 过滤 `provider == "accio-cn"` 对比基线。

### 4.2 浏览器段（Playwright，全新 `browser.new_context`）

每次启动新 Chromium + 新 context（零历史 cookie，避免「已登录现有账户」记忆页串号），带反指纹参数（`--disable-blink-features=AutomationControlled`、覆盖 `navigator.webdriver` 等，**不加这些阿里滑块即使拖对也判失败**）。

页面步骤：
1. 若出现 `.to-login`（「使用另一个账户 登录」里只有「登录」可点）→ 点击。
2. 若存在「邮箱登录」按钮 → 点击切到邮箱视图（**默认常停在「手机号登录」tab**，切 tab 失败时用 `el.click()` DOM 兜底）。
3. 勾协议复选框：**用 `click()`，不能用 `check()`**（`check()` 在此页必抛错）；每次进视图都要重勾。
4. 填邮箱（优先 `get_by_placeholder("输入电子邮箱")`，先 `fill("")` 再填）。
5. 点「登 录」发码，记录 `sent_at = time.time()`（**取码新鲜度以点登录时刻为准**，不是流程发起时刻）。
6. 等验证码输入态 `_handle_slider`：若出现 `.baxia-dialog` → 调 `slider_auto.solve_slider()` 自动拖；自动失败且非 headless 时提示人工兜底。只以「验证码输入态出现」为完成信号。
7. IMAP 取码 → 填入「输入验证码」→ 点「继 续」。
8. 等跳回 `/auth/callback-accio` 并按 URL/正文分类；**最终以账号库核对为准**（新增 `id`，或已有账号 `updatedAt >= started_ms` 均算入库成功——同一邮箱重复登录只更新不新增）。

### 4.3 滑块实测要点（`slider_auto.py`）

- Accio 用的是 **baxia 弹窗 + 阿里 NoCaptcha 滑轨**（iframe `id=baxia-dialog-content`，src 含 `_____tmd_____/punish`），**不是拼图缺口图**：把手 `#nc_1_n1z` 拖到轨道 `#nc_1_n1t` 最右即可。
- 把手初始 `display:none`，`_wait_nc_ready()` 轮询等它可见再拖。
- **坐标大坑**：Playwright 对 iframe 内元素 `bounding_box()` 返回的**已经是主页面坐标**，不能再加 `frame_element()` 偏移，否则鼠标点在 `.baxia-dialog-mask` 遮罩上、把手纹丝不动。`_frame_local()` 用 `getBoundingClientRect` 交叉校验处理。
- 轨迹：easeOutCubic 加速 → 过冲 6~14px → 回拉 → 末端微抖，0.7~1.3 秒完成。实测自动通过率很高（常一次过）。
- 成功后 iframe 导航或消失，正文变成 `exparams` 脚本即视为通过。

### 4.4 IMAP 取码规则

- 连 `imap.qq.com:993`；**`LOGIN` 之前必须先发 `ID ("name" "zc" "version" "1.0")`**（QQ 强制要求）。
- 每次扫**最近 40 封**（收件箱繁忙时只扫 8 封会漏信）。
- 同时核对 `To / Delivered-To / X-Original-To / Cc` 包含目标邮箱——**该 QQ 邮箱混收多个域名转发，不核对收件人会拿错码**。
- 只认 `Date >= sent_at - 60s` 的邮件；主题匹配 `(\d{6}) is your ACCIO verification code`（兜底 `\b\d{6}\b`）。
- 邮件实际投递可能比 `Date` 头晚 1~9 分钟（个别域名转发慢），取码轮询受 `FLOW_TIMEOUT_MS` 约束。

---

## 五、失败分类、黑名单与台账

### 失败分类（`LoginFailure.category`）

| category | 触发 | 处置 |
|---|---|---|
| `account_abnormal` | 页面 `#311` 账号异常 | 该邮箱拉黑不再重试，换下一个 |
| `upstream_busy` | 页面 `#360` / 服务暂时不可用 | 等 `--busy-wait`（180s）重试同邮箱 |
| `flow_expired` | state 过期/已用，或超过 `timeoutMs` | 重试（会重新 `login/start` 拿新 state） |
| `gateway_retry` | 回调页「登录未完成」（常见原因 `invalid_code`） | 重试同邮箱 |
| `no_callback` | 提交验证码后 Accio 停在登录页不跳回网关 | 重试；**重试耗尽（默认 3 次）→ 拉黑该后缀** |
| `not_saved` / `other` / `exception` | 回调正常但账号库没变 / 其它异常 | 按 `--max-retries` 重试 |

### 黑名单与熔断（写文件位置 = 脚本所在目录 `scripts/accio-cn/`）

- 后缀拉黑 → 追加写 `bad-domains.txt`（去重），本轮队列剩余同后缀邮箱立即跳过，下轮启动也自动排除（同时排除其末两段根域匹配项）。
- 根域升级：同一根域累计 ≥ `--root-threshold`（默认 3）个后缀被拉黑 → 把**根域本身**写进 `bad-domains.txt`，该根域下所有子域一并排除。
- 熔断：连续 `--circuit-breaker`（默认 3）个邮箱失败 → 立即停止本轮，剩余队列在台账记 `aborted_circuit_breaker`。**看到熔断说明疑似出口 IP/设备级限流，不要硬跑**。
- 台账：`batch-results.jsonl`（JSON Lines，每条含 `ts`、`email`、`ok`、`category`、`accountIds`、`error` 等）。已成功邮箱默认跳过；黑名单只增不删，**撤回误判要手工编辑 `bad-domains.txt`**。
- 积分验收防误伤（已内置）：`accio_refresh_unconfirmed` / 「续期结果尚未确认」、网关 HTTP 报错（重试 3 次仍失败）、`404 账号不存在`（验收中途账号被删）全部判为 `unknown`，**绝不拉黑后缀**。

---

## 六、重大已知坑（2026-12 实测结论，务必先看）

### 坑 1（最重要）：积分查询报 `accio_refresh_unconfirmed` ≠ 号废 / 域名风控

- 现象：查积分报 `Accio 上次续期结果尚未确认，不能重复使用同一刷新凭据`（HTTP 409，`code=accio_refresh_unconfirmed`）。
- 网关日志（`GET /api/logs` → `category=account, action=usage.query`）显示：请求 `GET https://phoenix-gw.alibaba.com/api/entitlement/quota` 实际返回 **HTTP 200**，插件是在拿到数据之后才抛 409 的 —— 这是**插件「一次性刷新凭据」stamp 状态管理的缺陷**，不是凭据失效。
- 网关规则：`desktop-tauri/src-tauri/server/src/server/core/usage_query/run.rs` 对 `accio-cn` **任何**积分查询失败（红字）都会**自动把账号 `enabled` 置为 `false`**，且 Accio 推荐积分（`quotaSources` 中 `id=referral`）剩余为 0 也会自动禁用。
- 后果：**只要积分验收或面板自动余额查询触发一次这种报错，新入库的号就被网关自动禁用**（12-04 实测：账号明明 200 读到配额，仍被反复自动禁用）。
- 应对：
  - 想稳定保留账号，跑批量时考虑 `--verify-wait 0`（不做自动积分验收），并在面板里关闭/拉长 accio-cn 的自动余额查询，否则号会被自动禁用；
  - **不要**把 `accio_refresh_unconfirmed` 当成后缀被风控去拉黑域名（`accio_batch.py` 已修复，但 `domain_probe.py usage` 的 L5 聚合是基于快照报错统计的，解读结果时要注意区分这个 code）；
  - 插件版本截至记录时为 `0.1.1`（当时已是最新），后续若插件更新修复了此问题，可重新开启积分验收（先把旧 `unknown` 条目忽略即可）。

### 坑 2：同一邮箱「首次登录」与「二次登录」待遇完全不同

- 新邮箱首次登录通过率高；**已登录过的邮箱当天重登，经常验证码提交后不跳回调（`no_callback`）**。
- 12-03 19:30 实测：同一时间同一 IP，新邮箱能登，4 个旧邮箱重登 4/4 `no_callback`。12-04 对一个 9 分钟前刚建的新号立刻重登也 `no_callback`。
- 结论：`rescue_accounts.py` 重登救号在**同日**基本无效，隔天冷却后才可能有效；别反复重登烧验证码。

### 坑 3：出口 IP 限流会全局拖垮成功率

- 一天内从同一出口 IP 连续注册 20+ 个号后，会出现：登录全 `no_callback`、所有账号（含之前验收通过的）集体报 `accio_refresh_unconfirmed`。
- 换出口 IP 后新号立即恢复（实测换 IP 后一轮 3/5 双通过）。注意：**浏览器和网关两边都要走到新 IP**（网关积分查询/刷新直连本机出口）。
- 所以脚本有熔断；触发熔断后先换 IP 或等数小时~1 天冷却，别继续刷。

### 坑 4：Cloudflare 转发只配了根域 ≠ 子域能收信

- CF 官方限制：**catch-all 只对根域生效**；子域（如 `me.lgyu.cloud`）收信必须有子域自己的 MX/SPF 记录 + 逐地址 literal 规则。
- 12-03 DNS 体检发现后缀清单里大量子域**没有 MX 记录**（当时 765 个里 618 个无 MX，记录在 `dns-broken.txt`）。无 MX 的子域在「点登录发码」后表现为**永远等不到邮件直到超时**。
- 因此跑之前最好确认后缀可收信，或剔除无 MX 的子域。相关文件 `dns-broken.txt` 只是 DNS 缺配置清单，**不是**风控黑名单。
- 若域名没配好转发，可用 `cf_mail.py`（需 `CF_API_TOKEN`）或 `accio_batch.py --setup` / `--cf-check` 补配：
  - 根域：`enable_routing`（写 MX/SPF/DKIM + 启用）→ `ensure_destination`（QQ 邮箱是目的地址，**首次需人工去 QQ 邮箱点 Cloudflare 验证邮件里的链接**，账号级只需验证一次）→ `set_catch_all`。
  - 子域：写子域 MX/SPF + `add_literal_rule` 逐地址建规则。注意 CF 每 zone 最多 30 个 Email Routing 域名、每域名 200 条规则的配额限制。

### 坑 5：其他操作细节

- **跑批量时不要在面板手动删除刚建的账号**：积分验收按 `accountId` 查，删了会 404（虽然代码已判 `unknown` 不拉黑，但这条号就白登了）。
- **滑块窗口尺寸**：固定 `--window-size=1440,900` + `viewport 1440×900`（`--start-maximized` 会导致下方大片灰底）。
- **不要用内置浏览器/固定 context 连登多个号**：HttpOnly cookie 清不掉会累积登录记忆；脚本每次 `launch` 新浏览器就是为此。

---

## 七、辅助工具速查

### `domain_probe.py`（后缀体检）

```powershell
python scripts/accio-cn/domain_probe.py dns                        # 全量 MX/SPF 解析（并发 nslookup 223.5.5.5，约 5 分钟）
python scripts/accio-cn/domain_probe.py ledger                     # 聚合 batch-results.jsonl 成败率
python scripts/accio-cn/domain_probe.py usage --refresh            # 对现有账号真实查积分并按后缀聚合（注意坑 1 的 409 误报）
python scripts/accio-cn/domain_probe.py cf --hours 48              # CF 投递活动日志（需 CF_API_TOKEN，区分垃圾邮件丢弃/拒收）
python scripts/accio-cn/domain_probe.py send --sample-per-root 1   # 抽样真实发码探针（消耗发码额度，需 PANEL_PASSWORD）
```

产出：`domain-health.jsonl`（证据）、`bad-domains.txt`（风控黑名单，只增不删）、`dns-broken.txt`（DNS 缺配置，单独存放）。注意 `write_bad_domains()` 合并时不会删已有条目；要清理黑名单请直接编辑文件。

### `cf_mail.py`（Cloudflare 配置，可独立用）

子命令：`status` / `setup` / `setup-suffixes` / `gen`（纯本地生成，无需 token）/ `rule` / `verify-dest`。各子命令参数见文件内 `--help`。

---

## 八、安全与仓库卫生

- `PANEL_PASSWORD`、`IMAP_PASS`（QQ 授权码）、`CF_API_TOKEN` **不要写进文档、提交信息或代码里**；`accio_login.py` 只从环境变量读取 `IMAP_USER` / `IMAP_PASS`。
- 运行态文件 `batch-results.jsonl`、`bad-domains.txt` 含个人邮箱与域名记录，已保留在本地但**不入库**（克隆后首次运行会自动生成/按需添加）。
- 跑完检查没有遗留后台 Python/Chromium 进程（`accio_batch.py` 正常结束会自行 `browser.close()`；中途强杀可能留 chromium 进程，可在任务管理器确认）。
- 本功能是给网关注册账号的运维脚本，**不涉及改版本号、发版或推送分支**；如需提交代码请按 `AGENTS.md` 与 `release-flow` 规范先经用户确认。

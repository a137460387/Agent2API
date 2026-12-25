#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Accio 国内版(accio-cn)邮箱登录自动化 —— Python 版。

【证据边界 / 重要】
  - 本脚本【整体未实测】。它是从本会话"实测跑通"的 Node 版(accio-login.mjs)逐段移植：
      * HTTP 段(面板登录 / 核实登录方式 / 发起登录 / 账号库核对)：逻辑与实测一致。
      * IMAP 取码(先发 ID、强制核对收件人)：逻辑与实测一致，但改用标准库 imaplib,
        imaplib 的协议解析细节与手搓 TLS 不同 →【待验证】。
      * 浏览器段：选择器与动作顺序与实测一致,但以 Python + Playwright 运行这一形态未实测 →【待验证】。
  - 滑块验证(阿里人机)无法自动化：检测到就暂停,人工拖完回车继续。
  - 成功判据只认网关账号库新增,不认页面"登录成功"文案(实测该文案在失败时也出现过)。

依赖:
  pip install playwright
  python -m playwright install chromium
  (HTTP / IMAP 仅用标准库 urllib / imaplib / email,无需额外装)

用法:
  python accio_login.py --email hesi@tw.kext.fun --password <面板密码>
  可选: --base http://127.0.0.1:3065  --headless(默认 headful,滑块需人工)
  面板密码用环境变量 PANEL_PASSWORD；收码邮箱与授权码用 IMAP_USER / IMAP_PASS（必填，不入库）。
"""

import argparse
import email
import imaplib
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

# Windows 控制台默认 GBK，⚠/✅ 等字符会炸；统一改 UTF-8 输出
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

# ───────────────────────── 配置 ─────────────────────────
PROVIDER = "accio-cn"
METHOD_INDEX = 0                     # 0=网页登录(oauth)，由 login/methods 核实
FLOW_TIMEOUT_MS = 900_000            # state 有效期(毫秒)。运行时以 login/start 返回的 timeoutMs 覆盖

IMAP_HOST = "imap.qq.com"
IMAP_PORT = 993
# QQ 邮箱同时接收多个自建域名的转发邮件 → 取码时强制核对 To 字段 == 目标邮箱
IMAP_USER = os.environ.get("IMAP_USER", "")
IMAP_PASS = os.environ.get("IMAP_PASS", "")


def log(msg):
    print(f"[accio {time.strftime('%H:%M:%S')}] {msg}", flush=True)


class LoginFailure(RuntimeError):
    """登录失败（可被批量编排 accio_batch.py 捕获分类）。

    category:
      account_abnormal   #311，换账号
      upstream_busy      #360，稍后重试同账号
      flow_expired       state 过期/已用，重新发起
      gateway_retry      回调「登录未完成」Retry 类
      no_callback        Accio 未跳回网关（验证码被拒/上游会话异常）
      not_saved          回调正常但账号库无变化
      other              其余（网络/页面结构/取码超时等）
    """

    def __init__(self, msg, category="other"):
        super().__init__(msg)
        self.category = category


def fail(msg, category="other"):
    raise LoginFailure(msg, category)


# ───────────────────────── 网关 HTTP(标准库 urllib) ─────────────────────────
def api(base, method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        fail(f"{method} {path} HTTP {e.code}: {text[:300]}")
    except urllib.error.URLError as e:
        fail(f"{method} {path} 连接失败: {e}")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        fail(f"{method} {path} 返回非 JSON: {text[:300]}")


def panel_login(base, password):
    r = api(base, "POST", "/api/panel/login", {"username": "admin", "password": password})
    token = (r or {}).get("data", {}).get("accessToken")
    if not token:
        fail("面板登录失败,未拿到 accessToken")
    return token


def accio_accounts(base, token):
    r = api(base, "GET", "/api/accounts", None, token)
    return [a for a in (r or {}).get("data", {}).get("accounts", []) if a.get("provider") == PROVIDER]


# ───────────────────────── IMAP 取码(标准库 imaplib) ─────────────────────────
# QQ 要求 LOGIN 前先发 ID 命令,否则后续命令被拒。imaplib 默认不认识 ID,需注册到允许状态。
imaplib.Commands["ID"] = ("NONAUTH", "AUTH", "SELECTED")


def _imap_send_id(M):
    # 发送 ID ("name" "zc" "version" "1.0")。失败不致命,但 QQ 通常必需。
    try:
        M._simple_command("ID", '("name" "zc" "version" "1.0")')
        M._untagged_response("OK", [], "ID")
    except Exception as e:  # noqa: BLE001
        log(f"⚠ 发送 IMAP ID 命令异常(继续尝试): {e}")


def fetch_code_for(expect_recipient, started_at, tries=180, interval_s=3):
    """轮询收件箱,返回 To 含 expect_recipient 且在本轮发起后到达的最新验证码。

    注意:部分域名转发延迟较大(实测 yeah.lghui.xyz 约 9 分钟)。tries*interval_s 要够长,
    但 assert_not_expired 会在 state 超 5 分钟时先退出 —— 若该域名延迟 > 5 分钟,
    本次流程注定取不到码,需换延迟更小的邮箱或由上游缩短转发延迟。
    """
    # 只认本轮 login/start 之后到达的邮件,过滤掉上一轮的旧码(留 60s 容差应对时钟/时区偏差)
    after_ts = started_at - 60
    for _ in range(tries):
        code = _imap_scan_once(expect_recipient, after_ts)
        if code:
            return code
        assert_not_expired(started_at)
        time.sleep(interval_s)
    fail(f"超时未取到 {expect_recipient} 的验证码")


def _imap_scan_once(expect_recipient, after_ts=0):
    if not IMAP_USER or not IMAP_PASS:
        fail("缺少 IMAP_USER / IMAP_PASS 环境变量（收码 QQ 邮箱与授权码）")
    M = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        _imap_send_id(M)                       # LOGIN 前先发 ID
        M.login(IMAP_USER, IMAP_PASS)
        M.select("INBOX")
        typ, data = M.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return None
        nums = data[0].split()
        if not nums:
            return None
        lo = nums[-40] if len(nums) >= 40 else nums[0]
        hi = nums[-1]
        typ, fetched = M.fetch(
            b"%s:%s" % (lo, hi),
            "(BODY.PEEK[HEADER.FIELDS (DATE SUBJECT TO DELIVERED-TO X-ORIGINAL-TO CC)])",
        )
        if typ != "OK":
            return None
        best = None
        for item in fetched:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            msg = email.message_from_bytes(item[1])
            subject = str(msg.get("Subject", ""))
            recips = " | ".join(str(msg.get(h, "")) for h in
                                ("To", "Delivered-To", "X-Original-To", "Cc")).lower()
            if expect_recipient.lower() not in recips:
                continue
            # 只认本轮发起后到达的邮件,过滤旧码
            if after_ts:
                mail_ts = _parse_mail_ts(msg.get("Date", ""))
                if mail_ts is not None and mail_ts < after_ts:
                    continue
            m = (re.search(r"(\d{6})\s+is your ACCIO verification code", subject, re.I)
                 or re.search(r"\b(\d{6})\b", subject))
            if m:
                best = m.group(1)              # FETCH 升序,保留最后(最新)匹配
        return best
    finally:
        try:
            M.logout()
        except Exception:  # noqa: BLE001
            pass


def _parse_mail_ts(date_str):
    """解析邮件 Date 头为 epoch 秒;失败返回 None(即不参与时间过滤)。"""
    if not date_str:
        return None
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(date_str)
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


# ───────────────────────── 浏览器段(Playwright) ─────────────────────────
def browser_login(auth_url, target_email, started_at, headless, auto_slider=True):
    from playwright.sync_api import sync_playwright  # 延迟导入,无浏览器段需求时不强依赖

    with sync_playwright() as p:
        # 反自动化检测:阿里滑块会识别 Playwright 的自动化指纹(navigator.webdriver 等),
        # 识别后即使人工拖对也判失败。下面尽量抹掉这些痕迹。
        #【待验证】阿里风控维度多,单抹这些未必够,能否过以实测为准。
        browser = p.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--no-sandbox",
                "--window-size=1440,900",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},   # 固定视口,避免窗口与页面尺寸不一致露出灰底
            locale="zh-CN",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"),
        )
        # 在任何页面脚本运行前注入,覆盖自动化相关属性
        context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.chrome={runtime:{}};"
            "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});"
            "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
        )
        page = context.new_page()
        page.set_default_timeout(8000)   # 页面卡顿时快速失败并走兜底,而不是长时间挂住
        try:
            page.goto(auth_url, wait_until="domcontentloaded")

            # (a) 记忆页:点"使用另一个账户 登录"(.to-login)。这行只有"登录"可点,只能用 class
            if page.locator(".to-login").count():
                page.locator(".to-login").click()
                page.wait_for_timeout(500)

            # (b) 切邮箱登录视图(常默认已是;按钮存在才点)
            email_tab = page.get_by_role("button", name="邮箱登录")
            if email_tab.count():
                try:
                    email_tab.click(timeout=4000)
                except Exception:  # noqa: BLE001
                    pass

            # (c) 勾协议复选框——必须,用 click 不用 check(实测 check 在此页会抛错);每次进视图都要重勾
            agree = page.get_by_role("checkbox")
            if agree.count():
                _click(page, agree)

            # (d) 填邮箱(先清空再填)。页面可能有多个 textbox,按占位符挑邮箱框
            _fill_textbox(page, target_email, prefer_placeholder="输入电子邮箱")

            # (e) 点"登 录"触发发码
            _click(page, page.get_by_role("button", name="登 录"))
            sent_at = time.time()          # 以"点登录"时刻作为验证码新鲜度基准
            banner = _report_banner(page, "发码后")
            if banner:
                if "#311" in banner:
                    fail(banner, "account_abnormal")
                if "#360" in banner:
                    fail(banner, "upstream_busy")
                fail(banner)

            # (f) 等验证码输入态(无滑块则很快;有滑块先自动拖,失败回落人工)
            _handle_slider(page, headless, auto=auto_slider)
            assert_not_expired(started_at)

            # (h) IMAP 取码(强制核对收件人 + 只认 sent_at 之后到达的),填入
            code = fetch_code_for(target_email, sent_at)
            log(f"取到验证码 {code}")
            _fill_textbox(page, code, prefer_placeholder="输入验证码")

            # (i) 点"继 续"提交
            _click(page, page.get_by_role("button", name="继 续"))

            # (j) 等回调,记录并按结果分类
            try:
                page.wait_for_url(re.compile(r"/auth/callback-accio"), timeout=25000)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(1500)
            outcome = _log_outcome(page)
            if outcome != "callback_ok":
                fail(f"浏览器段结果：{outcome}", outcome)
        finally:
            browser.close()


def _fill_textbox(page, value, prefer_placeholder=None):
    """页面文本框可能不止一个。优先按占位符定位;否则取唯一可见的 textbox。"""
    if prefer_placeholder:
        loc = page.get_by_placeholder(prefer_placeholder)
        if loc.count() >= 1:
            target = loc.first if loc.count() > 1 else loc
            target.fill("")
            target.fill(value)
            return
    loc = page.get_by_role("textbox")
    n = loc.count()
    if n == 0:
        fail(f"未找到可输入文本框(placeholder={prefer_placeholder})")
    if n == 1:
        loc.fill("")
        loc.fill(value)
        return
    for i in range(n):
        cand = loc.nth(i)
        try:
            if cand.is_visible():
                cand.fill("")
                cand.fill(value)
                return
        except Exception:  # noqa: BLE001
            continue
    fail("存在多个文本框且没有可用的可见项")


# 页面上会出现的提示语 → 处置建议。第三个字段=是否应终止当前流程
BANNER_PATTERNS = (
    (re.compile(r"#\s*311"), "账号异常(#311)，应换账号", True),
    (re.compile(r"#\s*360|服务暂时不可用"), "上游服务暂时不可用(#360)，稍后重试同账号", True),
    (re.compile(r"验证失败"), "滑块验证失败，可在弹窗点框体重试后重拖", False),
    (re.compile(r"发送失败"), "验证码发送失败", True),
)


def _report_banner(page, stage):
    """读取页面正文,发现已知错误提示就记录。返回命中的提示或 None。"""
    try:
        body = page.locator("body").inner_text()
    except Exception:  # noqa: BLE001
        return None
    for pattern, desc, _fatal in BANNER_PATTERNS:
        if pattern.search(body):
            log(f"⚠ {stage}检测到：{desc}")
            return desc
    return None


def _log_outcome(page):
    """提交后按 URL / 正文给结论并返回分类(最终仍以账号库核对为准)。

    返回: callback_ok / flow_expired / gateway_retry / no_callback /
          account_abnormal / upstream_busy
    """
    url = page.url
    try:
        title = page.title()
    except Exception:  # noqa: BLE001
        title = ""
    body = ""
    try:
        body = page.locator("body").inner_text()
    except Exception:  # noqa: BLE001
        pass
    log(f"回调地址 {url}")
    log(f"页面标题 {title}")
    if body:
        log(f"页面正文 {body.strip()[:300]!r}")
    outcome = "callback_ok"
    if "/auth/callback-accio" in url and "登录成功" in body:
        log("结果：回调成功（以账号库核对为准）")
    elif "登录流程已过期" in body:
        log("结果：state 已过期或已使用 —— 需重新发起")
        outcome = "flow_expired"
    elif "登录未完成" in body:
        m = re.search(r"状态：(.+)", body)
        detail = f" | {m.group(1).strip()}" if m else ""
        log(f"结果：网关拒绝回调（Retry 类，可重试）{detail}")
        outcome = "gateway_retry"
    elif "/auth/callback-accio" not in url:
        log("结果：Accio 未跳回网关回调（多见于验证码被拒或上游会话异常）")
        outcome = "no_callback"
    m = re.search(r"#(\d{3})", body)
    if m:
        code3 = m.group(1)
        hint = ("(账号异常,应换账号)" if code3 == "311"
                else "(服务暂时不可用,稍后重试同账号)" if code3 == "360" else "")
        log(f"⚠ 页面出现错误码 #{code3} {hint}")
        if code3 == "311":
            outcome = "account_abnormal"
        elif code3 == "360":
            outcome = "upstream_busy"
    return outcome


def _click(page, locator):
    """实测该页 locator.click() 对部分按钮会超时,但元素正常。超时则用 DOM 派发点击兜底。"""
    try:
        locator.click(timeout=4000)
    except Exception:  # noqa: BLE001
        log("常规点击超时,改用 DOM 派发点击")
        locator.evaluate("el => el.click()")
    page.wait_for_timeout(1500)


def _handle_slider(page, headless, wait_s=600, auto=True):
    """点"登录"后统一在此等验证码输入态出现。

    自动化优先（2026-12-03）：检测到滑块 iframe/把手 → slider_auto.solve_slider
    自动识别缺口+拟人轨迹拖动（最多 4 次）；自动失败且 headful 时回落人工拖动。
    只以"验证码输入态出现"为唯一完成信号。
    """
    code_prompt = page.get_by_text("请输入发送至此邮箱的验证码", exact=False)
    hinted = False
    fail_hinted = False
    auto_tried = False
    start = time.time()
    deadline = start + wait_s
    last_beat = start
    while time.time() < deadline:
        if code_prompt.count():
            return
        # 检测到 baxia 弹窗 / 滑块把手 → 先试自动（只试一轮，失败交人工兜底）
        has_captcha = _slider_handle_visible(page)
        if not auto_tried and has_captcha:
            auto_tried = True
            if auto:
                log("检测到滑块，尝试自动识别+拟人拖动…")
                try:
                    import slider_auto
                    if slider_auto.solve_slider(page):
                        # 成功后等验证码输入态
                        page.wait_for_timeout(1500)
                        continue
                except Exception as e:  # noqa: BLE001
                    log(f"⚠ 滑块自动化失败: {e}")
            if headless:
                fail("无头模式滑块自动失败且无法人工兜底", "other")
            log("⚠ 请人工在 chromium 窗口拖动滑块兜底…")
            hinted = True
        if not hinted and has_captcha and not auto:
            log("⚠ 出现阿里滑块验证，请在 chromium 窗口手动拖动完成…")
            if headless:
                fail("无头模式无法人工拖滑块,请去掉 --headless 重跑")
            hinted = True
        # 滑块拖错会显示"验证失败"，提示可点框体重试(不自动点击,避免误触)
        if not fail_hinted:
            try:
                if page.get_by_text("验证失败", exact=False).count():
                    log("⚠ 滑块提示验证失败：点弹窗内框体可重试后再拖一次")
                    fail_hinted = True
            except Exception:  # noqa: BLE001
                pass
        # 心跳:每 20 秒报告一次仍在等待,避免看起来像卡死
        if time.time() - last_beat >= 20:
            waited = int(time.time() - start)
            log(f"…仍在等待验证码输入态（已等 {waited}s / 上限 {wait_s}s）")
            last_beat = time.time()
        page.wait_for_timeout(1500)
    waited = int(time.time() - start)
    fail(f"等待验证码输入态超时({waited}s):滑块未完成或页面异常")


def _slider_handle_visible(page):
    """baxia 弹窗出现即算（nc 滑轨初始隐藏，由 solve_slider 内部等就绪）。"""
    try:
        dlg = page.locator(".baxia-dialog")
        if dlg.count() and dlg.first.is_visible():
            return True
        import slider_auto
        scope, _, _ = slider_auto._find_captcha_scope(page)
        return scope is not None
    except Exception:  # noqa: BLE001
        return False


# ───────────────────────── 工具 ─────────────────────────
def assert_not_expired(started_at):
    if (time.time() - started_at) * 1000 > FLOW_TIMEOUT_MS:
        fail(f"登录流程已超过 {FLOW_TIMEOUT_MS // 60000} 分钟,state 失效,请重新发起", "flow_expired")


# ───────────────────────── 单账号完整流程(可被批量编排导入) ─────────────────────────
def login_one(email, password, base="http://127.0.0.1:3065", headless=False, token=None, auto_slider=True):
    """跑一遍 §2~§5 全流程。成功返回 {added:[...], updated:[...]}；失败抛 LoginFailure(带 category)。

    token 可复用（批量场景避免反复面板登录）；不传则用 password 现登。
    auto_slider=True 时滑块自动识别+拖动，失败回落人工（headful）。
    """
    if not token:
        if not password:
            fail("缺少面板密码：--password 或环境变量 PANEL_PASSWORD")
        token = panel_login(base, password)
        log("面板登录成功")

    methods = api(base, "GET", f"/api/session/login/methods?provider={PROVIDER}", None, token)
    m0 = next((m for m in methods.get("data", {}).get("methods", [])
               if m.get("methodIndex") == METHOD_INDEX), None)
    if not m0 or m0.get("type") != "oauth":
        fail(f"methodIndex {METHOD_INDEX} 不是 oauth(实际:{m0 and m0.get('type')})")
    log(f"登录方式已核实：[{METHOD_INDEX}] {m0.get('label')} ({m0.get('type')})")

    start = api(base, "POST", "/api/session/login/start",
                {"provider": PROVIDER, "methodIndex": METHOD_INDEX, "mode": "external", "locale": "zh-CN"},
                token)
    d = start.get("data", {})
    auth_url, state = d.get("authUrl"), d.get("state")
    if not auth_url or not state:
        fail("login/start 未返回 authUrl/state")
    started_at = time.time()
    # 以网关返回的 timeoutMs 为准(后端可调，当前 15 分钟)，不写死
    global FLOW_TIMEOUT_MS
    if isinstance(d.get("timeoutMs"), (int, float)) and d["timeoutMs"] > 0:
        FLOW_TIMEOUT_MS = int(d["timeoutMs"])
    log(f"登录流程已发起 state={state} (state 有效期 {FLOW_TIMEOUT_MS // 60000} 分钟)")

    before = accio_accounts(base, token)
    before_map = {a.get("id"): (a.get("updatedAt") or a.get("addedAt") or 0) for a in before}
    log(f"登录前 accio-cn 账号数={len(before)}")

    browser_login(auth_url, email, started_at, headless, auto_slider=auto_slider)

    time.sleep(1.5)
    after = accio_accounts(base, token)
    started_ms = started_at * 1000
    added = [a for a in after if a.get("id") not in before_map]
    # 已存在账号重新登录不会新增,但 updatedAt 会刷新 —— 一并算成功
    updated = [a for a in after
               if a.get("id") in before_map and (a.get("updatedAt") or 0) >= started_ms]
    if not added and not updated:
        fail(f"账号库未变化(前{len(before)}/后{len(after)},无新增且无本轮更新)。登录未成功入库。", "not_saved")
    if added:
        log("✅ 登录成功,新增账号:")
        for a in added:
            log(f"   {a.get('id')}  {a.get('displayName') or a.get('name')}")
    if updated:
        log("✅ 登录成功,本轮更新的已有账号:")
        for a in updated:
            log(f"   {a.get('id')}  {a.get('displayName') or a.get('name')}")
    return {"added": added, "updated": updated}


# ───────────────────────── CLI ─────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", required=True, help="目标登录邮箱(需转发到上述 QQ 邮箱)")
    ap.add_argument("--password", default=os.environ.get("PANEL_PASSWORD", ""), help="面板 admin 密码")
    ap.add_argument("--base", default="http://127.0.0.1:3065", help="网关地址")
    ap.add_argument("--headless", action="store_true", help="无头模式(滑块自动失败时无人工兜底)")
    ap.add_argument("--manual-slider", action="store_true", help="禁用滑块自动化，纯人工拖动")
    args = ap.parse_args()

    try:
        login_one(args.email, args.password, args.base, args.headless,
                  auto_slider=not args.manual_slider)
    except LoginFailure as e:
        print(f"[accio] x ({e.category}) {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()

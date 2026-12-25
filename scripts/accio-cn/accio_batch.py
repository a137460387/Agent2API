#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Accio 国内版(accio-cn)批量添加账号 —— 自建域名邮箱 → QQ 转发取码 → 网关入库。

前提：后缀清单里的域名**已在 Cloudflare 配好真实可用的转发**（任意本地部分 → QQ 邮箱），
     所以默认路径完全不碰 CF、不需要 CF_API_TOKEN。

编排链路（复用已实测的 accio_login.login_one，本编排层未实测）：
  1. 邮箱来源三选一：
       --suffixes-file [路径]  后缀清单（默认 D:\\code\\Ai\\Agent2API\\邮箱地址.txt），
                               跨后缀轮转随机生成 --count 个邮箱（分散风控面）
       --domain example.com    单域名随机生成
       --emails-file list.txt  现成邮箱清单（重跑失败用）
  2. 逐个 login_one：面板登录复用 token → login/start → Playwright(headful) →
     人工拖滑块(如弹) → IMAP 按收件人+时间过滤取码 → 提交 → 账号库核对
  3. 失败分类处置：
       account_abnormal(#311)  → 该邮箱拉黑，不再重试
       upstream_busy(#360)     → 同邮箱稍后重试（默认等 180s）
       flow_expired / gateway_retry / no_callback / not_saved / other → 同邮箱重试
     超过 --max-retries 记 failed，继续下一个
  4. ★ 闭环风控验收（默认开）：入库成功 → 等 --verify-wait 秒（默认 180）→
     触发积分查询 → 轮询快照：
       查到读数   → 有效成功
       查询失败   → 号废 = 后缀被风控 → 追加 bad-domains.txt 拉黑，
                    本轮队列里同后缀的后续邮箱直接跳过
       超时无结论 → 不拉黑，记台账留待 domain_probe.py usage 复查
     同一邮箱连续 no_callback（验证码被拒）重试耗尽 → 也拉黑后缀
     网关接口报错 / 账号被删（404）→ 只判 unknown，不误伤后缀
  5. ★ 根域级升级拉黑：同根域累计 ≥ --root-threshold 个后缀被拉黑（默认 3）
     → 整域写进黑名单，该域下所有子域一并排除（风控常打在根域而非单子域）
  6. 台账落盘 batch-results.jsonl（每邮箱一行，含结果与账号 id），已成功邮箱默认跳过

可选 CF 管理（仅当有域名还没配转发时才用，需 CF_API_TOKEN）：
  --setup      对清单根域启用 Email Routing + catch-all + 验证 QQ 目的地址
  --cf-check   登录前逐域名核对/补建转发规则（子域 literal 规则）

用法（PowerShell）：
  $env:PANEL_PASSWORD="<面板密码>"
  # 日常批量（滑块弹出时人工拖一下）——不需要 CF token
  python accio_batch.py --suffixes-file --count 10
  # 只看会生成哪些邮箱
  python accio_batch.py --suffixes-file --count 10 --dry-run
  # 重跑失败邮箱
  python accio_batch.py --emails-file failed.txt

依赖：pip install playwright && python -m playwright install chromium
注意：headful 必须可见窗口，阿里滑块弹出时需人工拖动；每个账号间默认歇 20s 防风控。
IMAP 取码必须配置 IMAP_USER / IMAP_PASS 环境变量（收码 QQ 邮箱与授权码）。
"""

import argparse
import json
import os
import sys
import time

# Windows 控制台默认 GBK，⚠/✅/━ 等字符会炸；统一改 UTF-8 输出
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import accio_login as al  # noqa: E402
from cf_mail import CfClient, CfError, gen_addresses, gen_from_suffixes, load_suffixes  # noqa: E402

RESULT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "batch-results.jsonl")
DEFAULT_SUFFIXES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "邮箱地址.txt")
BAD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bad-domains.txt")

# 失败分类 → 是否值得重试同一邮箱
RETRYABLE = {"upstream_busy", "flow_expired", "gateway_retry", "no_callback", "not_saved", "other"}


def log(msg):
    print(f"[batch {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def record(entry):
    entry["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(RESULT_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_done_emails():
    """台账里已成功的邮箱不再重复跑（重复登录只更新不新增，浪费滑块）。"""
    done = set()
    if os.path.exists(RESULT_FILE):
        with open(RESULT_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    if e.get("ok"):
                        done.add((e.get("email") or "").lower())
                except json.JSONDecodeError:
                    continue
    return done


def load_bad_domains(path):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            return {ln.strip().lower() for ln in f if ln.strip() and not ln.startswith("#")}
    return set()


def blacklist_domain(domain, reason, email_addr="", account_ids=None):
    """积分查询失败 / 验证码连续被拒 → 后缀拉黑（追加 bad-domains.txt，去重）。"""
    existing = load_bad_domains(BAD_FILE)
    if domain.lower() not in existing:
        with open(BAD_FILE, "a", encoding="utf-8") as f:
            f.write(domain.lower() + "\n")
    record({"email": email_addr, "ok": False, "category": "usage_blacklisted",
            "domain": domain, "accountIds": account_ids or [], "error": reason,
            "blacklisted": True})
    log(f"⛔ 后缀 {domain} 已拉黑（{reason[:90]}）")


def root_of(domain):
    return ".".join(domain.split(".")[-2:])


def count_root_blacklisted(root, bad_set):
    """统计某根域下（含根域自身）已拉黑的条目数。"""
    return sum(1 for e in bad_set if e == root or e.endswith("." + root))


def escalate_root_blacklist(root, threshold, reason, bad_set):
    """同根域累计 ≥ threshold 个后缀被拉黑 → 整域拉黑（幂等，只增不删）。

    根域被写进 bad-domains.txt 后，批量队列里的 `根域末两段` 匹配会自动排除
    该域下所有子域（见 main 里的排除逻辑），避免继续在同一条风控链路上浪费重试。
    """
    if threshold <= 0 or not root or root.count(".") < 1:
        return False
    if root in bad_set:
        return False
    n = count_root_blacklisted(root, bad_set)
    if n < threshold:
        return False
    with open(BAD_FILE, "a", encoding="utf-8") as f:
        f.write(root + "\n")
    bad_set.add(root)
    record({"ok": False, "category": "root_blacklisted", "domain": root,
            "root": root, "suffixes": n,
            "error": f"{n} 个子域已拉黑（≥{threshold}）→ 整域拉黑；触发原因：{reason}",
            "blacklisted": True})
    log(f"⛔ 根域 {root} 已有 {n} 个子域被拉黑 ≥ 阈值 {threshold} → **整域拉黑**")
    return True


# 插件/凭据状态类错误：不是上游对该账号/域名的风控结论，绝不能用它拉黑后缀。
# 依据 2026-12-03 18:40 诊断：13/13 个 accio-cn 账号同时报
# `accio_refresh_unconfirmed`（含此前验收通过的号）→ 系统性状态错误。
PLUGIN_STATE_ERRORS = ("续期结果尚未确认", "accio_refresh_unconfirmed",
                       "desktop_refresh_unconfirmed")


def is_plugin_state_error(*texts):
    blob = " ".join(str(t) for t in texts if t)
    return any(token in blob for token in PLUGIN_STATE_ERRORS)


def verify_usage(base, token, account_id, wait_s=180, poll_s=20):
    """入库后风控验收：等 wait_s 让上游额度落定 → 触发积分查询 → 轮询快照拿结论。

    返回 (verdict, detail)：
      ok       查到读数（usage 非空且无 error）
      failed   查询失败（红字）→ 调用方拉黑后缀
      unknown  超时/网关不可达，无结论（**不拉黑**，记台账待复查）

    注意：网关接口自身报错 ≠ 上游风控。触发与快照都先重试，仍失败只判 unknown，
    避免网关抖动把好后缀误拉黑。
    """
    log(f"…入库后等待 {wait_s}s 再查积分（风控验收）")
    time.sleep(wait_s)

    triggered = False
    for attempt in range(3):
        try:
            al.api(base, "GET", f"/api/accounts/usage?id={account_id}", None, token)
            triggered = True
            break
        except al.LoginFailure as e:
            msg = str(e)
            # 账号被手动删除/替换 → 404「账号不存在」：不是风控，不判坏
            if "404" in msg and ("不存在" in msg or "not found" in msg.lower()):
                return "unknown", "账号已被删除（验收中断，不判坏后缀）"
            log(f"  触发积分查询失败（{attempt + 1}/3）：{e}")
            time.sleep(5)
    if not triggered:
        return "unknown", "网关查询接口不可用，未拉到积分结果"

    deadline = time.time() + 150
    snap_errors = 0
    while time.time() < deadline:
        time.sleep(poll_s)
        try:
            snap = al.api(base, "GET", "/api/accounts/usage/snapshot", None, token)
            snap_errors = 0
        except al.LoginFailure:
            snap_errors += 1
            if snap_errors >= 3:
                return "unknown", "网关快照接口连续不可用"
            continue
        data = (snap or {}).get("data") or {}
        rec = next((r for r in data.get("results") or [] if r.get("id") == account_id), None)
        qry = next((q for q in data.get("queries") or [] if q.get("id") == account_id), None)
        if rec:
            if rec.get("error"):
                if is_plugin_state_error(rec.get("error"), rec.get("code")):
                    return "unknown", f"插件续期状态错误（不判坏）：{str(rec['error'])[:80]}"
                return "failed", str(rec["error"])
            if rec.get("usage"):
                return "ok", "积分读数正常"
        if qry:
            if qry.get("status") == "failed" and qry.get("error"):
                if is_plugin_state_error(qry.get("error"), qry.get("code")):
                    return "unknown", f"插件续期状态错误（不判坏）：{str(qry['error'])[:80]}"
                return "failed", str(qry["error"])
            if qry.get("status") in ("running", "pending", "queued"):
                continue
        # 无记录也无进行中任务 → 再触发一次（可能上一发被合并/取消）
        try:
            al.api(base, "GET", f"/api/accounts/usage?id={account_id}", None, token)
        except al.LoginFailure:
            pass
    return "unknown", "超时无结论"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--domain", help="单个 CF 自建域名，随机生成邮箱")
    src.add_argument("--suffixes-file", nargs="?", const=DEFAULT_SUFFIXES,
                     help=f"后缀清单（每行一个域名，跨后缀轮转生成；不带值默认 {DEFAULT_SUFFIXES}）")
    src.add_argument("--emails-file", help="邮箱清单文件，每行一个（重跑失败用）")
    ap.add_argument("--count", type=int, default=1, help="生成个数（--domain / --suffixes-file 模式）")
    ap.add_argument("--prefix-length", type=int, default=4, help="随机本地部分长度")
    ap.add_argument("--forward-to", default=al.IMAP_USER, help="转发目的 QQ 邮箱（默认=IMAP_USER）")
    ap.add_argument("--setup", action="store_true", help="先执行 CF setup（启用路由+验证目的地址+catch-all/子域DNS）；后缀已配好转发时不需要")
    ap.add_argument("--cf-check", action="store_true", help="登录前逐域名核对/补建 CF 转发规则（默认后缀已真实可用，不动 CF）")
    ap.add_argument("--wait-verify", type=int, default=300, help="--setup 时等人工点验证邮件的秒数")
    ap.add_argument("--password", default=os.environ.get("PANEL_PASSWORD", ""), help="面板 admin 密码")
    ap.add_argument("--base", default="http://127.0.0.1:3065", help="网关地址")
    ap.add_argument("--max-retries", type=int, default=2, help="每邮箱最多重试次数")
    ap.add_argument("--retry-wait", type=int, default=60, help="一般失败重试间隔秒")
    ap.add_argument("--busy-wait", type=int, default=180, help="#360 上游繁忙重试间隔秒")
    ap.add_argument("--gap", type=int, default=20, help="账号之间的间隔秒（防风控）")
    ap.add_argument("--redo-done", action="store_true", help="台账里已成功的邮箱也重跑")
    ap.add_argument("--dry-run", action="store_true", help="只生成并打印邮箱清单，不登录")
    ap.add_argument("--headless", action="store_true", help="无头模式（滑块全自动，失败无人工兜底）")
    ap.add_argument("--manual-slider", action="store_true", help="禁用滑块自动化，纯人工拖动")
    ap.add_argument("--exclude-file", nargs="?", const=BAD_FILE,
                    help="排除域名清单（每行一个后缀；不带值默认 bad-domains.txt，由 domain_probe.py 生成）")
    ap.add_argument("--verify-wait", type=int, default=180,
                    help="入库后等多少秒再查积分做风控验收（0=关闭验收）")
    ap.add_argument("--no-blacklist", action="store_true",
                    help="积分失败只记台账，不拉黑后缀")
    ap.add_argument("--root-threshold", type=int, default=3,
                    help="同根域累计多少个后缀被拉黑后整域拉黑（默认 3，0=关闭）")
    ap.add_argument("--circuit-breaker", type=int, default=3,
                    help="连续多少个邮箱失败即熔断退出（默认 3，疑似 IP/设备级限流时止损；0=关闭）")
    args = ap.parse_args()

    if not args.password and not args.dry_run:
        log("x 缺少面板密码：--password 或环境变量 PANEL_PASSWORD")
        sys.exit(2)

    # ── 1. 生成/读取邮箱清单 ────────────────────────────
    # 默认路径：后缀清单里的域名已在 CF 配好真实可用的转发 → 完全不需要 CF token。
    # 只有 --setup / --cf-check 才操作 CF。
    cf = None
    if args.setup or args.cf_check:
        try:
            cf = CfClient()
        except CfError:
            log("x --setup/--cf-check 需要 CF_API_TOKEN 环境变量")
            sys.exit(2)

    if args.emails_file:
        with open(args.emails_file, encoding="utf-8-sig") as f:
            emails = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    elif args.suffixes_file:
        suffixes = load_suffixes(args.suffixes_file)
        log(f"后缀清单 {args.suffixes_file}：{len(suffixes)} 个域名")
        if args.setup and cf:
            cf.ensure_destination(args.forward_to, args.wait_verify)
            # 只对清单里出现的根域做 zone 级 setup（子域 DNS/规则在登录循环里按需补）
            touched = sorted({".".join(d.split(".")[-2:]) for d in suffixes})
            failed = []
            for i, d in enumerate(touched, 1):
                try:
                    log(f"━━ setup [{i}/{len(touched)}] {d} ━━")
                    cf.setup(d, args.forward_to, 0)
                except CfError as e:
                    log(f"✗ {d}: {e}")
                    failed.append(d)
            if failed:
                log(f"⚠ {len(failed)} 个根域 setup 失败：{failed}（这些域名的邮箱可能收不到信）")
        emails = gen_from_suffixes(suffixes, args.count, args.prefix_length)
    else:
        if args.setup and cf:
            try:
                cf.setup(args.domain, args.forward_to, args.wait_verify)
            except CfError as e:
                log(f"x CF setup 失败: {e}")
                sys.exit(2)
        emails = gen_addresses(args.domain, args.count, args.prefix_length)

    done = set() if args.redo_done else load_done_emails()
    queue = [e for e in emails if e.lower() not in done]
    skipped = len(emails) - len(queue)
    # 排除已判坏的后缀（domain_probe.py / 闭环拉黑产出）；运行中动态追加即时生效
    bad = load_bad_domains(args.exclude_file)
    if bad:
        before_n = len(queue)
        queue = [e for e in queue if e.split("@", 1)[1].lower() not in bad
                 and ".".join(e.split("@", 1)[1].lower().split(".")[-2:]) not in bad]
        if before_n != len(queue):
            log(f"排除坏后缀 {before_n - len(queue)} 个邮箱（{args.exclude_file}）")
    log(f"本轮队列 {len(queue)} 个邮箱（跳过已成功 {skipped} 个）")
    for e in queue:
        log(f"  {e}")
    if args.dry_run:
        return
    if not queue:
        log("没有要跑的邮箱，结束")
        return

    # ── 2. 面板 token 复用 ──────────────────────────────
    token = al.panel_login(args.base, args.password)
    log("面板登录成功（token 全程复用）")

    ok_n = fail_n = blacklisted_n = 0
    consecutive_fail = 0        # 熔断计数：连续失败多少个邮箱
    breaker_tripped = False
    apex_checked = set()   # 根域 catch-all 只核对一次（仅 --setup/--cf-check 时）
    dns_ready = set()      # 子域 MX/SPF 只备一次（仅 --setup/--cf-check 时）
    cf_manage = args.setup or args.cf_check   # 默认后缀已配好转发，不动 CF
    idx = 0
    while queue:
        email_addr = queue.pop(0)
        idx += 1
        domain = email_addr.split("@", 1)[1].lower()
        # 动态黑名单：前面账号验收拉黑的后缀，本轮后续同后缀邮箱直接跳过
        if domain in bad or ".".join(domain.split(".")[-2:]) in bad:
            log(f"━━ [{idx}] {email_addr} ━━ ⛔ 后缀已拉黑，跳过")
            record({"email": email_addr, "ok": False, "category": "skipped_blacklisted", "domain": domain})
            continue
        log(f"━━ [{idx}] {email_addr} ━━")
        # 收信保障（可选）：根域靠 catch-all；子域必须有 literal 规则。
        # 用户清单里的后缀默认已在 CF 配好真实可用的转发 → 默认跳过，直接登录。
        if cf and cf_manage:
            try:
                zid = cf.zone_id(domain)
                roots = [n for n, z in cf._zone_cache.items() if z == zid]
                apex = min(roots, key=len) if roots else domain
                if domain == apex:
                    if apex not in apex_checked:
                        cf.ensure_address_route(email_addr, args.forward_to)
                        apex_checked.add(apex)
                else:
                    if domain not in dns_ready:
                        cf.ensure_dns(domain)
                        dns_ready.add(domain)
                    cf.add_literal_rule(domain, email_addr, args.forward_to)
            except CfError as e:
                log(f"⚠ CF 备规则失败（若已手工配置可忽略，继续登录）: {e}")

        attempt = 0
        saved_ids = None
        last_verdict = None
        while True:
            attempt += 1
            try:
                result = al.login_one(email_addr, args.password, args.base,
                                      headless=args.headless, token=token,
                                      auto_slider=not args.manual_slider)
                ids = [a.get("id") for a in result["added"] + result["updated"]]
                record({"email": email_addr, "ok": True, "attempt": attempt, "accountIds": ids})
                log(f"✅ {email_addr} 入库 accountIds={ids}")
                ok_n += 1
                saved_ids = ids
                break
            except al.LoginFailure as e:
                cat = e.category
                log(f"✗ {email_addr} 第{attempt}次失败 [{cat}]: {e}")
                if cat == "account_abnormal":
                    record({"email": email_addr, "ok": False, "attempt": attempt,
                            "category": cat, "error": str(e)})
                    log(f"#{idx} #311 账号异常 → 拉黑该邮箱，换下一个")
                    fail_n += 1
                    break
                if cat not in RETRYABLE or attempt > args.max_retries:
                    record({"email": email_addr, "ok": False, "attempt": attempt,
                            "category": cat, "error": str(e)})
                    fail_n += 1
                    # 闭环：同一邮箱反复 no_callback（验证码被拒/上游会话异常）
                    # 多为后缀级风控 → 拉黑后缀，避免同后缀继续浪费
                    if cat == "no_callback" and attempt > args.max_retries and not args.no_blacklist:
                        blacklist_domain(domain, f"连续{attempt}次 no_callback（验证码被拒/未跳回调）", email_addr)
                        bad.add(domain)
                        blacklisted_n += 1
                        if escalate_root_blacklist(root_of(domain), args.root_threshold,
                                                   "验证码连续被拒", bad):
                            blacklisted_n += 1
                    break
                wait = args.busy_wait if cat == "upstream_busy" else args.retry_wait
                log(f"…{wait}s 后重试同一邮箱（{attempt}/{args.max_retries}）")
                time.sleep(wait)
            except Exception as e:  # noqa: BLE001  Playwright/网络等意外
                log(f"✗ {email_addr} 意外异常: {type(e).__name__}: {e}")
                record({"email": email_addr, "ok": False, "attempt": attempt,
                        "category": "exception", "error": f"{type(e).__name__}: {e}"})
                fail_n += 1
                break
        # ── 闭环风控验收：入库 → 等几分钟 → 查积分 → 失败拉黑后缀 ──
        if saved_ids and args.verify_wait > 0:
            verdict, detail = verify_usage(args.base, token, saved_ids[0], wait_s=args.verify_wait)
            last_verdict = verdict
            record({"email": email_addr, "ok": verdict == "ok", "category": f"usage_{verdict}",
                    "accountIds": saved_ids, "error": None if verdict == "ok" else detail,
                    "verify": True})
            if verdict == "ok":
                log(f"✅ {email_addr} 积分验收通过：{detail}")
            elif verdict == "failed":
                fail_n += 1
                ok_n -= 1   # 入库但号废，不算有效成功
                if not args.no_blacklist:
                    blacklist_domain(domain, detail, email_addr, saved_ids)
                    bad.add(domain)
                    blacklisted_n += 1
                    if escalate_root_blacklist(root_of(domain), args.root_threshold,
                                               "积分查询失败", bad):
                        blacklisted_n += 1
                else:
                    log(f"⚠ {email_addr} 积分查询失败（--no-blacklist 不拉黑）：{detail[:100]}")
            else:
                log(f"⚠ {email_addr} 积分验收无结论（不拉黑，留待 domain_probe.py usage 复查）：{detail}")
        # ── 熔断：连续失败达阈值 → 疑似 IP/设备级限流，立即停手 ──
        # 计入口径：登录失败，或入库后积分验收失败（unknown 不算失败）
        email_ok = bool(saved_ids) and (args.verify_wait <= 0 or last_verdict == "ok")
        if email_ok:
            consecutive_fail = 0
        else:
            consecutive_fail += 1
        if args.circuit_breaker and consecutive_fail >= args.circuit_breaker and queue:
            breaker_tripped = True
            log(f"⛔ 连续 {consecutive_fail} 个邮箱失败 → 熔断退出（--circuit-breaker {args.circuit_breaker}）")
            log("   疑似 IP/设备级限流或上游整体风控：继续跑只会白白消耗后缀并污染黑名单。")
            log("   建议：等待冷却（数小时~1 天）或更换出口 IP（浏览器与网关都要换）后再跑。")
            for e in queue:
                record({"email": e, "ok": False, "category": "aborted_circuit_breaker"})
            queue.clear()
        if queue:
            log(f"…账号间隔 {args.gap}s")
            time.sleep(args.gap)

    log(f"━━ 本轮完成：有效成功 {ok_n} / 失败 {fail_n} / 拉黑后缀 {blacklisted_n} / 跳过 {skipped}"
        + ("（熔断中止）" if breaker_tripped else "") + f"；台账 {RESULT_FILE}")
    if fail_n:
        log("失败邮箱可从台账筛出重跑：")
        log('  python -c "import json;print(\'\\n\'.join(json.loads(l)[\'email\'] for l in open(r\'%s\',encoding=\'utf-8\') if not json.loads(l)[\'ok\'] and json.loads(l).get(\'category\')!=\'account_abnormal\'))" > failed.txt' % RESULT_FILE)
        sys.exit(1)


if __name__ == "__main__":
    main()
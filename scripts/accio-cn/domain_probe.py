#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
邮箱后缀域名风控体检 —— 三层探测，从便宜到贵：

  L1 dns     纯本地 DNS 查 MX/SPF（2106 个域名几分钟扫完，零上游接触）
             → 找出「解析已坏/被停用」的域名（CF 停用路由会撤 MX；注册商 clientHold 会 NXDOMAIN）
  L2 ledger  聚合 batch-results.jsonl 台账，按后缀统计历史成败率
             → 找出「实测失败集中」的域名（#311 / 取码超时 / 未回调）
  L3 cf      Cloudflare Email Routing 活动日志（GraphQL emailRoutingAdaptive）
             → 看真实投递状态：forwarded / dropped / spam / errorDetail，
               能区分「Accio 没发信」「CF 判垃圾丢弃」「QQ 拒收」
  L4 send    真实发码探针（可选，--send-probe）：对抽样域名走 Accio 登录页触发发码，
             只观察「发送成功/失败/#311/#360」与邮件是否到达，不提交验证码。
             每个域名消耗一次上游发码额度，默认抽样 每根域 1 个子域。
  L5 usage   ★ 用户口径的风控判据：已入库账号「查询积分失败」= 号已废 = 后缀被风控。
             读网关 /api/accounts + /api/accounts/usage/snapshot，按邮箱后缀聚合
             积分查询失败率；也可 --refresh 先逐账号触发一次真实查询再判定。

用法：
  python domain_probe.py dns                          # L1 全量 DNS 体检
  python domain_probe.py ledger                       # L2 台账聚合
  python domain_probe.py cf --hours 48                # L3 CF 投递日志（需 CF_API_TOKEN）
  python domain_probe.py send --sample-per-root 1     # L4 发码探针（需 PANEL_PASSWORD）
  python domain_probe.py usage [--refresh]            # L5 积分失败判风控（需 PANEL_PASSWORD）
  python domain_probe.py all --sample-per-root 1      # 全层

输出：domain-health.jsonl + 控制台摘要；bad-domains.txt 可直接喂给批量脚本排除。
"""

import argparse
import concurrent.futures as cfut
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections import defaultdict

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DEFAULT_SUFFIXES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "邮箱地址.txt")
RESULT_FILE = os.path.join(HERE, "batch-results.jsonl")
HEALTH_FILE = os.path.join(HERE, "domain-health.jsonl")
BAD_FILE = os.path.join(HERE, "bad-domains.txt")


def log(msg):
    print(f"[probe {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_suffixes(path):
    with open(path, encoding="utf-8-sig") as f:
        return [ln.strip().lower() for ln in f
                if ln.strip() and not ln.strip().startswith("#") and "." in ln.strip()]


def root_of(domain):
    return ".".join(domain.split(".")[-2:])


_LEDGER_MAP = None


def ledger_email_by_id():
    """批量台账里 email ↔ accountIds 的映射（网关公开形态不带邮箱时回退用）。"""
    global _LEDGER_MAP
    if _LEDGER_MAP is not None:
        return _LEDGER_MAP
    _LEDGER_MAP = {}
    if os.path.exists(RESULT_FILE):
        with open(RESULT_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("ok") and e.get("email"):
                    for aid in e.get("accountIds") or []:
                        _LEDGER_MAP[aid] = e["email"].lower()
    return _LEDGER_MAP


# ───────────────────────── L1: DNS MX/SPF ─────────────────────────
def _nslookup(domain, qtype, server=None):
    cmd = ["nslookup", "-type=" + qtype, domain]
    if server:
        cmd.append(server)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=12,
                             encoding="utf-8", errors="replace").stdout
    except Exception:  # noqa: BLE001
        return None
    return out


def dns_check(domain):
    """返回 {mx_ok, mx_hosts, spf_ok, verdict}。用公共 DNS 避免本地缓存污染。"""
    res = {"domain": domain, "layer": "dns"}
    out = _nslookup(domain, "MX", "223.5.5.5")
    if out is None:
        res.update(verdict="dns_timeout", mx_ok=False)
        return res
    if "NXDOMAIN" in out or "can't find" in out.lower() or "Non-existent domain" in out:
        res.update(verdict="nxdomain", mx_ok=False)
        return res
    mx_hosts = re.findall(r"mail exchanger\s*=\s*(\S+)", out, re.I)
    # 中文系统输出「邮件交换器」
    mx_hosts += re.findall(r"邮件交换器.*?=\s*(\S+)", out)
    res["mx_hosts"] = mx_hosts
    res["mx_ok"] = any("cloudflare" in h.lower() or "mx.cloudflare.net" in h.lower() for h in mx_hosts)
    if not mx_hosts:
        res["verdict"] = "no_mx"
    elif not res["mx_ok"]:
        res["verdict"] = "mx_not_cloudflare"   # 可能换了邮件服务商，不一定是坏
    else:
        txt = _nslookup(domain, "TXT", "223.5.5.5") or ""
        res["spf_ok"] = "v=spf1" in txt.lower()
        res["verdict"] = "ok" if res["spf_ok"] else "mx_ok_no_spf"
    return res


def run_dns(suffixes, workers=24):
    log(f"L1 DNS 体检 {len(suffixes)} 个域名（并发 {workers}，公共 DNS 223.5.5.5）…")
    results = []
    with cfut.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(dns_check, d): d for d in suffixes}
        done = 0
        for fut in cfut.as_completed(futs):
            r = fut.result()
            results.append(r)
            done += 1
            if done % 200 == 0:
                log(f"  …{done}/{len(suffixes)}")
    bad = [r for r in results if r["verdict"] not in ("ok",)]
    by_verdict = defaultdict(list)
    for r in results:
        by_verdict[r["verdict"]].append(r["domain"])
    log("L1 结果汇总：")
    for v, ds in sorted(by_verdict.items(), key=lambda kv: -len(kv[1])):
        log(f"  {v}: {len(ds)}")
    # 按根域聚合坏消息
    bad_roots = defaultdict(int)
    for r in bad:
        if r["verdict"] in ("nxdomain", "no_mx", "dns_timeout"):
            bad_roots[root_of(r["domain"])] += 1
    if bad_roots:
        log("硬故障集中的根域（疑似整域被停/风控）：")
        for rt, n in sorted(bad_roots.items(), key=lambda kv: -kv[1])[:20]:
            log(f"  {rt}: {n} 个子域无 MX/NXDOMAIN")
    _save_health(results)
    return results


# ───────────────────────── L2: 台账聚合 ─────────────────────────
def run_ledger():
    if not os.path.exists(RESULT_FILE):
        log("L2 无台账文件，跳过")
        return []
    stats = defaultdict(lambda: {"ok": 0, "fail": 0, "cats": defaultdict(int)})
    with open(RESULT_FILE, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            dom = (e.get("email") or "").split("@")[-1].lower()
            if not dom:
                continue
            s = stats[dom]
            if e.get("ok"):
                s["ok"] += 1
            else:
                s["fail"] += 1
                s["cats"][e.get("category") or "?"] += 1
    results = []
    for dom, s in stats.items():
        total = s["ok"] + s["fail"]
        rate = s["fail"] / total if total else 0
        verdict = "ledger_bad" if (total >= 2 and rate >= 0.75) else ("ledger_warn" if rate >= 0.5 else "ledger_ok")
        results.append({"domain": dom, "layer": "ledger", "ok": s["ok"], "fail": s["fail"],
                        "fail_rate": round(rate, 2), "cats": dict(s["cats"]), "verdict": verdict})
    results.sort(key=lambda r: -r["fail_rate"])
    log(f"L2 台账覆盖 {len(results)} 个域名：")
    for r in results:
        if r["verdict"] != "ledger_ok":
            log(f"  {r['domain']}: 失败率 {r['fail_rate']:.0%} ({r['fail']}/{r['ok']+r['fail']}) {r['cats']}")
    _save_health(results)
    return results


# ───────────────────────── L3: CF 活动日志 ─────────────────────────
CF_GQL = """
query($zoneTag:String!,$geq:Time!,$leq:Time!){
  viewer{ zones(filter:{zoneTag:$zoneTag}){
    emailRoutingAdaptive(filter:{datetime_geq:$geq,datetime_leq:$leq},limit:200,orderBy:[datetime_DESC]){
      datetime to subject status action errorDetail isSpam
    }
  }}
}
"""


def run_cf(hours):
    from cf_mail import CfClient, CfError
    try:
        cf = CfClient()
    except CfError as e:
        log(f"L3 需要 CF_API_TOKEN：{e}")
        return []
    suffixes = load_suffixes(DEFAULT_SUFFIXES)
    roots = sorted({root_of(d) for d in suffixes})
    now = time.time()
    variables_time = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    results = []
    for i, rt in enumerate(roots, 1):
        try:
            zid = cf.zone_id(rt)
        except CfError as e:
            log(f"  {rt}: zone 不可见（{e}）")
            continue
        body = {"query": CF_GQL, "variables": {
            "zoneTag": zid, "geq": variables_time(now - hours * 3600), "leq": variables_time(now)}}
        try:
            data = cf.call("POST", "/graphql", body)
        except CfError as e:
            log(f"  {rt}: GraphQL 失败 {e}")
            continue
        events = (((data or {}).get("viewer") or {}).get("zones") or [{}])[0].get("emailRoutingAdaptive") or []
        agg = defaultdict(lambda: defaultdict(int))
        for ev in events:
            to = (ev.get("to") or "").lower()
            dom = to.split("@")[-1]
            key = ev.get("status") or "?"
            agg[dom][key] += 1
            if ev.get("isSpam"):
                agg[dom]["spam"] += 1
            if ev.get("errorDetail"):
                agg[dom]["err:" + str(ev["errorDetail"])[:60]] += 1
        for dom, counts in agg.items():
            bad_n = sum(v for k, v in counts.items() if k not in ("forwarded", "delivered", "accepted"))
            verdict = "cf_delivery_bad" if bad_n and bad_n >= sum(counts.values()) * 0.5 else "cf_ok"
            results.append({"domain": dom, "layer": "cf", "counts": dict(counts), "verdict": verdict})
        log(f"  [{i}/{len(roots)}] {rt}: {len(events)} 条事件")
    for r in results:
        if r["verdict"] != "cf_ok":
            log(f"  ⚠ {r['domain']}: {r['counts']}")
    _save_health(results)
    return results


# ───────────────────────── L4: 发码探针 ─────────────────────────
def run_send_probe(sample_per_root, password, base):
    """对抽样域名真实触发 Accio 发码，观察页面反馈与邮件到达（不提交验证码）。"""
    import accio_login as al
    from playwright.sync_api import sync_playwright
    suffixes = load_suffixes(DEFAULT_SUFFIXES)
    by_root = defaultdict(list)
    for d in suffixes:
        by_root[root_of(d)].append(d)
    targets = []
    for rt, ds in sorted(by_root.items()):
        # 优先挑子域（用户主要用子域），每根域抽 sample_per_root 个
        subs = [d for d in ds if d != rt] or ds
        targets.extend(subs[:sample_per_root])
    log(f"L4 发码探针：{len(targets)} 个域名（每根域 {sample_per_root} 个）")
    token = al.panel_login(base, password)
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=[
            "--disable-blink-features=AutomationControlled", "--disable-infobars",
            "--no-sandbox", "--window-size=1440,900"])
        for idx, dom in enumerate(targets, 1):
            addr = f"probe{int(time.time()) % 10000}@{dom}"
            r = {"domain": dom, "layer": "send", "probe_addr": addr}
            try:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN",
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                    "window.chrome={runtime:{}};"
                    "Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});"
                    "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});")
                page = ctx.new_page()
                page.set_default_timeout(8000)
                start = al.api(base, "POST", "/api/session/login/start",
                               {"provider": "accio-cn", "methodIndex": 0, "mode": "external", "locale": "zh-CN"}, token)
                d = start["data"]
                sent_at = time.time()
                page.goto(d["authUrl"], wait_until="domcontentloaded")
                if page.locator(".to-login").count():
                    page.locator(".to-login").click()
                    page.wait_for_timeout(500)
                tab = page.get_by_role("button", name="邮箱登录")
                if tab.count():
                    try:
                        tab.click(timeout=4000)
                    except Exception:  # noqa: BLE001
                        tab.evaluate("el => el.click()")
                    page.wait_for_timeout(600)
                agree = page.get_by_role("checkbox")
                if agree.count():
                    al._click(page, agree)
                al._fill_textbox(page, addr, prefer_placeholder="输入电子邮箱")
                al._click(page, page.get_by_role("button", name="登 录"))
                # 滑块出现就自动过（headless 下失败即记录）
                try:
                    al._handle_slider(page, headless=True, wait_s=90)
                    r["slider"] = "passed_or_absent"
                except al.LoginFailure as e:
                    r["slider"] = f"failed:{e.category}"
                body = page.locator("body").inner_text()
                m = re.search(r"#(\d{3})", body)
                if m:
                    r["upstream_code"] = "#" + m.group(1)
                if "发送失败" in body:
                    r["send"] = "rejected"
                elif "请输入发送至此邮箱的验证码" in body or "输入验证码" in body:
                    r["send"] = "accepted"
                else:
                    r["send"] = "unknown"
                # 等邮件（最多 150s；只查这一封）
                if r.get("send") == "accepted":
                    deadline = time.time() + 150
                    arrived = False
                    while time.time() < deadline:
                        code = al._imap_scan_once(addr, sent_at - 60)
                        if code:
                            arrived = True
                            break
                        time.sleep(6)
                    r["mail_arrived"] = arrived
                ctx.close()
            except Exception as e:  # noqa: BLE001
                r["error"] = f"{type(e).__name__}: {str(e)[:150]}"
            # 判定
            if r.get("upstream_code") == "#311":
                r["verdict"] = "send_account_abnormal"
            elif r.get("send") == "rejected":
                r["verdict"] = "send_rejected"
            elif r.get("send") == "accepted" and r.get("mail_arrived") is False:
                r["verdict"] = "mail_lost"          # 上游收了但信没到 → 转发链路/域名信誉问题
            elif r.get("send") == "accepted" and r.get("mail_arrived"):
                r["verdict"] = "send_ok"
            else:
                r["verdict"] = "send_unknown"
            results.append(r)
            log(f"  [{idx}/{len(targets)}] {dom}: {r['verdict']} {r.get('upstream_code','')} slider={r.get('slider','')}")
            time.sleep(3)
        browser.close()
    _save_health(results)
    return results


# ───────────────────────── L5: 积分查询失败判风控（用户口径）─────────────────────────
def run_usage(password, base, refresh=False):
    """已入库 accio-cn 账号按后缀聚合积分查询结果。

    判据（与网关运营口径一致，见 core/usage_query/run.rs）：
      查询失败（红字）→ 号已废 → 该后缀被风控。
    数据来源：GET /api/accounts（拿邮箱）+ GET /api/accounts/usage/snapshot（拿最近读数）。
    --refresh 时先对每个账号 GET /api/accounts/usage?id=… 触发真实查询再读快照。
    """
    import accio_login as al
    token = al.panel_login(base, password)
    accs = al.api(base, "GET", "/api/accounts", None, token)
    rows = [a for a in (accs or {}).get("data", {}).get("accounts", []) if a.get("provider") == "accio-cn"]
    log(f"L5 accio-cn 已入库账号 {len(rows)} 个")
    if not rows:
        return []

    def email_of(a):
        for k in ("email", "name", "displayName", "account", "identifier"):
            v = a.get(k)
            if isinstance(v, str) and "@" in v:
                return v.lower()
        pub = a.get("public") or {}
        for k in ("email", "name", "identifier"):
            v = pub.get(k)
            if isinstance(v, str) and "@" in v:
                return v.lower()
        # 网关公开形态可能不带邮箱 → 回退批量台账（email ↔ accountIds）
        return ledger_email_by_id().get(a.get("id"), "")

    if refresh:
        # 实测：GET ?id= 是异步落任务，需等几秒让结果写进快照
        for i, a in enumerate(rows, 1):
            aid = a.get("id")
            try:
                al.api(base, "GET", f"/api/accounts/usage?id={aid}", None, token)
            except al.LoginFailure as e:
                log(f"  刷新 {aid[:24]}… 失败: {e}")
            if i % 10 == 0:
                log(f"  …刷新 {i}/{len(rows)}")
            time.sleep(0.5)
        log("  等待查询任务落盘（8s）…")
        time.sleep(8)

    snap = al.api(base, "GET", "/api/accounts/usage/snapshot", None, token)
    # 实测形状：data.results = [{id, error, usage, lastSuccessAt, …}]（全 provider 混排）
    data = (snap or {}).get("data") or {}
    by_id = {}
    for r in data.get("results") or []:
        if isinstance(r, dict) and r.get("id"):
            by_id[r["id"]] = r
    # queries 里是进行中/最近失败任务，补充 error 信息
    for q in data.get("queries") or []:
        if isinstance(q, dict) and q.get("id") and q.get("error"):
            by_id.setdefault(q["id"], {})
            by_id[q["id"]].setdefault("error", q["error"])

    stats = defaultdict(lambda: {"total": 0, "fail": 0, "ok": 0, "unknown": 0, "errors": defaultdict(int), "addrs": []})
    results = []
    for a in rows:
        addr = email_of(a)
        dom = addr.split("@")[-1] if addr else f"(未知邮箱:{(a.get('name') or a.get('id',''))[:20]})"
        s = stats[dom]
        s["total"] += 1
        if addr:
            s["addrs"].append(addr)
        rec = by_id.get(a.get("id")) or {}
        err = rec.get("error") or (rec.get("lastResult") or {}).get("error")
        usage = rec.get("usage") or rec.get("lastUsage")
        # 风控判据细分：续期凭据被上游作废（登录态失效）也是号废的一种
        if err:
            s["fail"] += 1
            s["errors"][str(err)[:80]] += 1
            verdict = "usage_failed"
        elif usage:
            s["ok"] += 1
            verdict = "usage_ok"
        else:
            s["unknown"] += 1
            verdict = "usage_unknown"
        results.append({"domain": dom, "layer": "usage", "account": a.get("id"),
                        "email": addr, "name": a.get("name"), "enabled": a.get("enabled"),
                        "error": err, "verdict": verdict})
    log("L5 按后缀聚合（失败=风控嫌疑）：")
    dom_results = []
    for dom, s in sorted(stats.items(), key=lambda kv: -kv[1]["fail"]):
        judged = s["fail"] + s["ok"]
        rate = s["fail"] / judged if judged else 0
        verdict = ("usage_bad" if judged and rate >= 0.75 else
                   "usage_warn" if judged and rate >= 0.5 else
                   "usage_ok" if judged else "usage_unknown")
        dom_results.append({"domain": dom, "layer": "usage_agg", "total": s["total"],
                            "fail": s["fail"], "ok": s["ok"], "unknown": s["unknown"],
                            "fail_rate": round(rate, 2), "errors": dict(s["errors"]),
                            "verdict": verdict})
        mark = "⚠" if verdict in ("usage_bad", "usage_warn") else " "
        log(f" {mark} {dom}: 失败 {s['fail']} / 成功 {s['ok']} / 未查 {s['unknown']}"
            + (f" 错误样例: {list(s['errors'])[:2]}" if s["errors"] else ""))
    _save_health(results)
    _save_health(dom_results)
    return dom_results


# ───────────────────────── 汇总输出 ─────────────────────────
def _save_health(results):
    with open(HEALTH_FILE, "a", encoding="utf-8") as f:
        for r in results:
            r["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_bad_domains():
    """把各层判坏的域名汇总成 bad-domains.txt（批量脚本可用来排除）。

    注意：DNS 层 no_mx/mx_ok_no_spf 是「收信配置缺失」不是上游风控，
    单独写 dns-broken.txt，不混进风控黑名单（避免误杀可修复的后缀）。
    保留已有条目（闭环拉黑是追加式的，这里只增不删）。
    """
    bad = set()
    dns_broken = set()
    hard = {"ledger_bad", "cf_delivery_bad", "send_rejected", "send_account_abnormal",
            "mail_lost", "usage_bad"}
    dns_hard = {"nxdomain", "no_mx", "dns_timeout"}
    if os.path.exists(HEALTH_FILE):
        with open(HEALTH_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                v = r.get("verdict")
                dom = r.get("domain") or ""
                if "(" in dom or not dom or "." not in dom:
                    continue   # 未知邮箱占位行不进黑名单
                if v in hard:
                    bad.add(dom)
                elif v in dns_hard or v == "mx_ok_no_spf":
                    dns_broken.add(dom)
    # 合并已有黑名单（只增不删）
    bad |= load_bad_existing(BAD_FILE)
    with open(BAD_FILE, "w", encoding="utf-8") as f:
        for d in sorted(bad):
            f.write(d + "\n")
    dns_file = os.path.join(HERE, "dns-broken.txt")
    with open(dns_file, "w", encoding="utf-8") as f:
        for d in sorted(dns_broken):
            f.write(d + "\n")
    log(f"风控黑名单 {len(bad)} 个 → {BAD_FILE}；DNS 缺配置 {len(dns_broken)} 个 → {dns_file}")


def load_bad_existing(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            return {ln.strip().lower() for ln in f if ln.strip() and not ln.startswith("#")}
    return set()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("layer", choices=["dns", "ledger", "cf", "send", "usage", "all"])
    ap.add_argument("--suffixes-file", default=DEFAULT_SUFFIXES)
    ap.add_argument("--hours", type=int, default=48, help="cf：回看小时数")
    ap.add_argument("--sample-per-root", type=int, default=1, help="send：每根域抽几个子域")
    ap.add_argument("--refresh", action="store_true", help="usage：先逐账号触发真实积分查询再判定")
    ap.add_argument("--password", default=os.environ.get("PANEL_PASSWORD", ""))
    ap.add_argument("--base", default="http://127.0.0.1:3065")
    ap.add_argument("--workers", type=int, default=24)
    args = ap.parse_args()

    suffixes = load_suffixes(args.suffixes_file)
    if args.layer in ("dns", "all"):
        run_dns(suffixes, args.workers)
    if args.layer in ("ledger", "all"):
        run_ledger()
    if args.layer in ("cf", "all"):
        run_cf(args.hours)
    if args.layer in ("send", "all"):
        if not args.password:
            log("x send 层需要 PANEL_PASSWORD")
            sys.exit(2)
        run_send_probe(args.sample_per_root, args.password, args.base)
    if args.layer in ("usage", "all"):
        if not args.password:
            log("x usage 层需要 PANEL_PASSWORD")
            sys.exit(2)
        run_usage(args.password, args.base, args.refresh)
    write_bad_domains()


if __name__ == "__main__":
    main()
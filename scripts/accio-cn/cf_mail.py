#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cloudflare Email Routing 管理 —— 自建域名邮箱 → QQ 邮箱转发。

【证据边界】
  - REST 端点形状核对自 Cloudflare 官方 API 文档（2026-12，Email Routing）：
      GET/PUT  /zones/{zone_id}/email/routing                    设置（enabled/status）
      GET/POST /zones/{zone_id}/email/routing/dns                所需 MX/SPF/DKIM 记录（POST=写入）
      GET/PUT  /zones/{zone_id}/email/routing/rules/catch_all    catch-all 规则
      GET/POST /zones/{zone_id}/email/routing/rules              具名规则（literal to）
      GET/POST /accounts/{account_id}/email/routing/addresses    目的地址（verified 为空=未验证）
  - 本脚本【整体未实测】（无 CF token 时无法跑真实请求）。首次使用先跑 `status` 子命令核对。
  - 已知限制（官方文档）：catch-all 只作用于**根域**；子域（如 me.example.com）必须
    逐地址建具名规则 + 子域自己的 MX/SPF 记录。默认走根域 catch-all，最省事。

依赖：仅标准库。

用法（token 用环境变量 CF_API_TOKEN，勿写进命令行历史）：
  python cf_mail.py status   --domain example.com
  python cf_mail.py setup    --domain example.com --forward-to 123456@qq.com
  python cf_mail.py gen      --domain example.com --count 5 [--prefix-length 4]
  python cf_mail.py rule     --domain example.com --address foo@example.com --forward-to 123456@qq.com
  python cf_mail.py verify-dest --forward-to 123456@qq.com   # 添加目的地址并等待人工点验证邮件

API Token 权限要求：Zone → Email Routing Rules → Edit；Zone → DNS → Edit；
Account → Email Routing Addresses → Edit（目的地址是账号级）。
"""

import argparse
import json
import os
import random
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Windows 控制台默认 GBK，⚠/✅/━ 等字符会炸；统一改 UTF-8 输出
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

CF_BASE = "https://api.cloudflare.com/client/v4"


def log(msg):
    print(f"[cf-mail {time.strftime('%H:%M:%S')}] {msg}", flush=True)


class CfError(RuntimeError):
    def __init__(self, msg, errors=None):
        super().__init__(msg)
        self.errors = errors or []


class CfClient:
    def __init__(self, token=None):
        self.token = token or os.environ.get("CF_API_TOKEN", "")
        if not self.token:
            raise CfError("缺少 CF_API_TOKEN 环境变量（Zone:Email Routing+DNS Edit, Account:Email Routing Addresses Edit）")
        self._zone_cache = {}
        self._account_id = None

    def call(self, method, path, body=None, params=None):
        url = CF_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                raise CfError(f"{method} {path} HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise CfError(f"{method} {path} 连接失败: {e}") from None
        if not payload.get("success"):
            errs = payload.get("errors") or []
            brief = "; ".join(f"[{x.get('code')}] {x.get('message')}" for x in errs)[:400]
            raise CfError(f"{method} {path} 失败: {brief}", errs)
        return payload.get("result")

    # ── zone / account 定位 ─────────────────────────────
    def zone_id(self, domain):
        """按域名找 zone。子域自动回退到已注册的根 zone。"""
        if domain in self._zone_cache:
            return self._zone_cache[domain]
        candidates = [domain]
        parts = domain.split(".")
        for i in range(1, len(parts) - 1):
            candidates.append(".".join(parts[i:]))
        for name in candidates:
            result = self.call("GET", "/zones", params={"name": name})
            if result:
                zid = result[0]["id"]
                self._zone_cache[domain] = zid
                self._zone_cache.setdefault(result[0]["name"], zid)
                if name != domain:
                    log(f"域名 {domain} 归属 zone {name}")
                return zid
        raise CfError(f"账号下找不到 {domain} 对应的 zone（候选: {candidates}）")

    def account_id(self):
        if self._account_id:
            return self._account_id
        result = self.call("GET", "/accounts")
        if not result:
            raise CfError("token 看不到任何 account（需要 Account 级读取权限）")
        if len(result) > 1:
            wanted = os.environ.get("CF_ACCOUNT_ID", "")
            hit = next((a for a in result if a["id"] == wanted), None)
            if not hit:
                raise CfError(f"token 可见 {len(result)} 个 account，请用 CF_ACCOUNT_ID 指定")
            result = [hit]
        self._account_id = result[0]["id"]
        return self._account_id

    # ── Email Routing 设置 / DNS ────────────────────────
    def routing_settings(self, domain):
        return self.call("GET", f"/zones/{self.zone_id(domain)}/email/routing")

    def ensure_dns(self, domain):
        """写入 Email Routing 所需 MX/SPF/DKIM 记录（幂等，已存在会报 already exists，忽略）。

        根域：直接用官方 GET /email/routing/dns 返回的记录。
        子域：官方接口只给根域记录 → 把 name 里的根域替换成子域后写入
              （与面板「Settings > Subdomains」添加子域时 Cloudflare 自动加的记录同构；
               此推导路径未实测，写完用 status/dig 核对）。
        """
        zid = self.zone_id(domain)
        zone_name = next((n for n, z in self._zone_cache.items() if z == zid and "." in n), None)
        # _zone_cache 里可能同时有子域和根域名，取最短的那个作为根
        roots = [n for n, z in self._zone_cache.items() if z == zid]
        zone_name = min(roots, key=len) if roots else domain
        records = self.call("GET", f"/zones/{zid}/email/routing/dns")
        created = 0
        for rec in records or []:
            body = {k: rec[k] for k in ("type", "name", "content", "ttl") if k in rec}
            if "priority" in rec:
                body["priority"] = rec["priority"]
            if domain != zone_name:
                name = body.get("name") or ""
                if name == zone_name:
                    body["name"] = domain
                elif name.endswith("." + zone_name):
                    body["name"] = name[: -len(zone_name)] + domain
                # content 不动：MX 指向 route*.mx.cloudflare.net、SPF 是 include 机制，均与域名无关
            try:
                self.call("POST", f"/zones/{zid}/dns_records", body)
                created += 1
            except CfError as e:
                # 81057/81053: 记录已存在/重复 —— 幂等视为成功
                if any(x.get("code") in (81057, 81053, 81058) for x in e.errors) or "already exist" in str(e).lower():
                    continue
                raise
        log(f"DNS 记录就绪（{domain}：新写 {created} 条，其余已存在）")

    def enable_routing(self, domain):
        zid = self.zone_id(domain)
        roots = [n for n, z in self._zone_cache.items() if z == zid]
        apex = min(roots, key=len) if roots else domain
        settings = self.routing_settings(domain)
        if settings.get("status") != "ready" or not settings.get("enabled"):
            # zone 级启用（一个 zone 只需一次；子域共享 zone 的 routing 开关）
            self.ensure_dns(apex)
            result = self.call("PUT", f"/zones/{zid}/email/routing", {"enabled": True, "skip_wizard": True})
            log(f"zone Email Routing 启用: status={result.get('status')}")
            if result.get("status") not in ("ready", None):
                log(f"⚠ status={result.get('status')}，DNS 可能尚未生效（通常 5~15 分钟），稍后用 status 复查")
        else:
            log(f"zone Email Routing 已就绪")
        # 子域还要自己的 MX/SPF 记录（catch-all 不覆盖子域，但 DNS 必须先有）
        if domain != apex:
            self.ensure_dns(domain)
        return settings

    # ── 目的地址（账号级，需人工点验证邮件）──────────────
    def find_destination(self, email):
        result = self.call("GET", f"/accounts/{self.account_id()}/email/routing/addresses")
        return next((a for a in result or [] if (a.get("email") or "").lower() == email.lower()), None)

    def ensure_destination(self, email, wait_verify_s=0):
        """确保目的地址存在且已验证。未验证时提示去 QQ 邮箱点验证链接。"""
        dest = self.find_destination(email)
        if not dest:
            dest = self.call("POST", f"/accounts/{self.account_id()}/email/routing/addresses", {"email": email})
            log(f"已添加目的地址 {email}，Cloudflare 已发验证邮件 → 请到该邮箱点「Verify email address」")
        if dest.get("verified"):
            log(f"目的地址 {email} 已验证 ✓")
            return dest
        deadline = time.time() + wait_verify_s
        while time.time() < deadline:
            time.sleep(10)
            dest = self.find_destination(email)
            if dest and dest.get("verified"):
                log(f"目的地址 {email} 已验证 ✓")
                return dest
            log(f"…等待 {email} 验证（剩余 {int(deadline - time.time())}s）")
        raise CfError(f"目的地址 {email} 未验证：去邮箱点 Cloudflare 验证链接后重跑（或加 --wait-verify 秒数）")

    # ── catch-all / 具名规则 ────────────────────────────
    def get_catch_all(self, domain):
        return self.call("GET", f"/zones/{self.zone_id(domain)}/email/routing/rules/catch_all")

    def set_catch_all(self, domain, forward_to):
        """根域 catch-all：任意本地部分 → forward_to。这就是「随机邮箱不用建规则」的关键。"""
        body = {
            "name": "accio-batch catch-all",
            "enabled": True,
            "matchers": [{"type": "all"}],
            "actions": [{"type": "forward", "value": [forward_to]}],
        }
        result = self.call("PUT", f"/zones/{self.zone_id(domain)}/email/routing/rules/catch_all", body)
        log(f"{domain} catch-all → {forward_to} 已启用 ✓")
        return result

    def add_literal_rule(self, domain, address, forward_to):
        """子域场景：逐地址建 literal 规则（catch-all 不覆盖子域）。同地址已有规则则跳过。"""
        zid = self.zone_id(domain)
        rules = self.call("GET", f"/zones/{zid}/email/routing/rules")
        for r in rules or []:
            for m in r.get("matchers") or []:
                if m.get("type") == "literal" and (m.get("value") or "").lower() == address.lower():
                    log(f"规则已存在: {address}（enabled={r.get('enabled')}）")
                    return r
        body = {
            "name": f"accio {address}",
            "enabled": True,
            "matchers": [{"type": "literal", "field": "to", "value": address}],
            "actions": [{"type": "forward", "value": [forward_to]}],
        }
        result = self.call("POST", f"/zones/{zid}/email/routing/rules", body)
        log(f"规则已建: {address} → {forward_to}")
        return result

    # ── 一键 setup / 随机邮箱 ───────────────────────────
    def setup(self, domain, forward_to, wait_verify_s=0):
        """根域 → catch-all；子域 → 只备 DNS（收信地址须逐个 add_literal_rule）。"""
        self.enable_routing(domain)
        self.ensure_destination(forward_to, wait_verify_s)
        zid = self.zone_id(domain)
        roots = [n for n, z in self._zone_cache.items() if z == zid]
        apex = min(roots, key=len) if roots else domain
        if domain == apex:
            self.set_catch_all(domain, forward_to)
            log(f"✅ setup 完成：*@{domain} 的邮件都会转发到 {forward_to}")
        else:
            log(f"✅ 子域 {domain} DNS/目的地址就绪；catch-all 不覆盖子域，"
                f"每个收件地址需 literal 规则（accio_batch 会自动建）")

    def ensure_address_route(self, address, forward_to):
        """确保任意地址可收信：根域靠 catch-all（核对一次），子域建 literal 规则。"""
        domain = address.split("@", 1)[1]
        zid = self.zone_id(domain)
        roots = [n for n, z in self._zone_cache.items() if z == zid]
        apex = min(roots, key=len) if roots else domain
        if domain == apex:
            ca = self.get_catch_all(domain)
            actions = ca.get("actions") or []
            ok = (ca.get("enabled") and any(
                a.get("type") == "forward" and forward_to.lower() in
                [v.lower() for v in (a.get("value") or [])] for a in actions))
            if not ok:
                self.set_catch_all(domain, forward_to)
            return
        self.add_literal_rule(domain, address, forward_to)


def gen_addresses(domain, count, prefix_length=4):
    """生成随机本地部分。catch-all 模式下无需任何 API 调用即可收信（纯本地函数）。"""
    alphabet = string.ascii_lowercase
    out, seen = [], set()
    while len(out) < count:
        local = "".join(random.choice(alphabet) for _ in range(prefix_length))
        if local in seen:
            continue
        seen.add(local)
        out.append(f"{local}@{domain}")
    return out


def load_suffixes(path):
    """读邮箱后缀清单（每行一个域名，忽略空行与 # 注释）。"""
    with open(path, encoding="utf-8-sig") as f:
        return [ln.strip().lower() for ln in f
                if ln.strip() and not ln.strip().startswith("#") and "." in ln.strip()]


def gen_from_suffixes(suffixes, count, prefix_length=4, shuffle=True):
    """跨后缀轮转生成 count 个随机邮箱（分散风控面：同域名连发容易触发上游限制）。"""
    pool = list(suffixes)
    if shuffle:
        random.shuffle(pool)
    out, seen = [], set()
    i = 0
    guard = 0
    while len(out) < count and guard < count * 50 + 1000:
        guard += 1
        domain = pool[i % len(pool)]
        i += 1
        local = "".join(random.choice(string.ascii_lowercase) for _ in range(prefix_length))
        addr = f"{local}@{domain}"
        if addr in seen:
            continue
        seen.add(addr)
        out.append(addr)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["status", "setup", "gen", "rule", "verify-dest", "setup-suffixes"])
    ap.add_argument("--domain", help="自建域名（根域或子域）")
    ap.add_argument("--suffixes-file", help="setup-suffixes/gen：后缀清单文件（每行一个域名）")
    ap.add_argument("--forward-to", help="转发目的 QQ 邮箱")
    ap.add_argument("--address", help="rule 子命令：完整收件地址")
    ap.add_argument("--count", type=int, default=1, help="gen：生成个数")
    ap.add_argument("--prefix-length", type=int, default=4, help="gen：本地部分长度")
    ap.add_argument("--wait-verify", type=int, default=0, help="setup/verify-dest：等待人工点验证邮件的秒数")
    args = ap.parse_args()

    try:
        if args.command == "gen":
            # 纯本地生成，不需要 token
            if args.suffixes_file:
                suffixes = load_suffixes(args.suffixes_file)
                for addr in gen_from_suffixes(suffixes, args.count, args.prefix_length):
                    print(addr)
            elif args.domain:
                for addr in gen_addresses(args.domain, args.count, args.prefix_length):
                    print(addr)
            else:
                raise CfError("gen 需要 --domain 或 --suffixes-file")
            return
        cf = CfClient()
        if args.command == "status":
            if not args.domain:
                raise CfError("status 需要 --domain")
            s = cf.routing_settings(args.domain)
            ca = cf.get_catch_all(args.domain)
            print(json.dumps({"settings": s, "catch_all": ca}, ensure_ascii=False, indent=2))
        elif args.command == "setup":
            if not args.domain or not args.forward_to:
                raise CfError("setup 需要 --domain 与 --forward-to")
            cf.setup(args.domain, args.forward_to, args.wait_verify)
        elif args.command == "setup-suffixes":
            if not args.suffixes_file or not args.forward_to:
                raise CfError("setup-suffixes 需要 --suffixes-file 与 --forward-to")
            suffixes = load_suffixes(args.suffixes_file)
            log(f"共 {len(suffixes)} 个后缀，逐个确保 DNS/路由就绪（目的地址只验证一次）")
            cf.ensure_destination(args.forward_to, args.wait_verify)
            failed = []
            for i, d in enumerate(suffixes, 1):
                try:
                    log(f"━━ [{i}/{len(suffixes)}] {d} ━━")
                    cf.enable_routing(d)
                    zid = cf.zone_id(d)
                    roots = [n for n, z in cf._zone_cache.items() if z == zid]
                    apex = min(roots, key=len) if roots else d
                    if d == apex:
                        cf.set_catch_all(d, args.forward_to)
                except CfError as e:
                    log(f"✗ {d}: {e}")
                    failed.append(d)
            log(f"━━ setup-suffixes 完成：成功 {len(suffixes) - len(failed)} / 失败 {len(failed)}")
            if failed:
                print("失败后缀（可存成文件重跑）：")
                for d in failed:
                    print(d)
                sys.exit(1)
        elif args.command == "rule":
            if not args.domain or not args.address or not args.forward_to:
                raise CfError("rule 需要 --domain --address --forward-to")
            cf.ensure_destination(args.forward_to, args.wait_verify)
            cf.add_literal_rule(args.domain, args.address, args.forward_to)
        elif args.command == "verify-dest":
            if not args.forward_to:
                raise CfError("verify-dest 需要 --forward-to")
            cf.ensure_destination(args.forward_to, args.wait_verify or 300)
    except CfError as e:
        print(f"[cf-mail] x {e}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
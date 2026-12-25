#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
救回被 `accio_refresh_unconfirmed` 卡死的旧账号。

原理：
  插件的刷新凭据是**一次性**的。上次续期请求发出后结果未被确认，插件就把该账号
  标成「未确认」，之后永久拒绝再刷新（409 accio_refresh_unconfirmed）。
  对同一邮箱重新走一次网页登录 → 换到一套全新凭据与新的 refresh stamp → 状态解除。

流程（每个账号）：
  1. 用台账里登记的邮箱重新登录（login_one，复用面板 token）
  2. 立刻查一次积分：能出读数 → 凭证有效
  3. PATCH /api/accounts/{id} {"enabled": true} 重新启用
  4. 写台账（category=rescued / rescue_failed）

用法：
  python rescue_accounts.py                 # 救所有「有邮箱映射且卡住」的账号
  python rescue_accounts.py --dry-run       # 只列出计划
  python rescue_accounts.py --emails-file e.txt   # 只救指定邮箱
"""

import argparse
import json
import os
import sys
import time

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import accio_login as al  # noqa: E402
import accio_batch as b  # noqa: E402

STUCK_TOKEN = "续期结果尚未确认"


def log(msg):
    print(f"[rescue {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def email_map():
    """台账里 accountId → email（成功入库与账号更新都记 accountIds）。"""
    m = {}
    if os.path.exists(b.RESULT_FILE):
        with open(b.RESULT_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                email = (e.get("email") or "").lower()
                if not email:
                    continue
                for aid in e.get("accountIds") or []:
                    m.setdefault(aid, email)
    return m


def usage_error(base, token):
    """返回 {accountId: error_or_None}（None 表示有读数）。"""
    snap = al.api(base, "GET", "/api/accounts/usage/snapshot", None, token)["data"]
    out = {}
    for r in snap.get("results") or []:
        out[r.get("id")] = None if (r.get("usage") and not r.get("error")) else (r.get("error") or "无读数")
    return out


def enable_account(base, token, aid):
    return al.api(base, "PATCH", f"/api/accounts/{aid}", {"enabled": True}, token)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--emails-file", help="只救这些邮箱（每行一个）")
    ap.add_argument("--base", default="http://127.0.0.1:3065")
    ap.add_argument("--password", default=os.environ.get("PANEL_PASSWORD", ""))
    ap.add_argument("--verify-wait", type=int, default=20, help="登录后等多少秒再查积分")
    args = ap.parse_args()

    if not args.password:
        log("x 需要 PANEL_PASSWORD")
        sys.exit(2)

    token = al.panel_login(args.base, args.password)
    accs = [a for a in al.api(args.base, "GET", "/api/accounts", None, token)["data"]["accounts"]
            if a.get("provider") == "accio-cn"]
    emap = email_map()
    errs = usage_error(args.base, token)

    targets, unknown = [], []
    only = None
    if args.emails_file:
        with open(args.emails_file, encoding="utf-8-sig") as f:
            only = {ln.strip().lower() for ln in f if ln.strip()}

    for a in accs:
        aid = a.get("id")
        email = emap.get(aid, "")
        err = errs.get(aid)
        stuck = (err is None and False) or (isinstance(err, str) and STUCK_TOKEN in err)
        if not stuck and a.get("enabled"):
            continue
        if not stuck:
            continue
        if not email:
            unknown.append(a)
            continue
        if only and email not in only:
            continue
        targets.append((aid, email, a.get("name")))

    log(f"待救账号 {len(targets)} 个（有邮箱映射且卡在续期状态）")
    for aid, email, name in targets:
        log(f"  {name}  {email}  {aid[:34]}…")
    if unknown:
        log(f"⚠ {len(unknown)} 个账号**台账里没有邮箱映射**，需人工确认邮箱：")
        for a in unknown:
            log(f"    {a.get('name')}  {a.get('id')[:34]}…")
    if args.dry_run or not targets:
        return

    ok = fail = 0
    for i, (aid, email, name) in enumerate(targets, 1):
        log(f"━━ [{i}/{len(targets)}] 救 {email}（{name}）━━")
        try:
            res = al.login_one(email, args.password, args.base, headless=True, token=token)
            ids = [a.get("id") for a in res["added"] + res["updated"]]
            log(f"  重新登录成功，账号 {ids}")
            target_id = aid if aid in ids else (ids[0] if ids else aid)
            time.sleep(args.verify_wait)
            al.api(args.base, "GET", f"/api/accounts/usage?id={target_id}", None, token)
            time.sleep(8)
            e2 = usage_error(args.base, token).get(target_id)
            if e2 is None:
                enable_account(args.base, token, target_id)
                b.record({"email": email, "ok": True, "category": "rescued",
                          "accountIds": [target_id]})
                log(f"  ✅ 救回：积分正常，已重新启用")
                ok += 1
            else:
                b.record({"email": email, "ok": False, "category": "rescue_failed",
                          "accountIds": [target_id], "error": str(e2)[:160]})
                log(f"  ✗ 仍未恢复：{str(e2)[:100]}")
                fail += 1
        except al.LoginFailure as e:
            b.record({"email": email, "ok": False, "category": "rescue_login_failed",
                      "error": str(e)[:160]})
            log(f"  ✗ 重新登录失败 [{e.category}]：{e}")
            fail += 1
        except Exception as e:  # noqa: BLE001
            log(f"  ✗ 异常 {type(e).__name__}: {e}")
            fail += 1
        if i < len(targets):
            time.sleep(15)

    log(f"━━ 结束：救回 {ok} / 失败 {fail} / 无邮箱映射 {len(unknown)}")


if __name__ == "__main__":
    main()

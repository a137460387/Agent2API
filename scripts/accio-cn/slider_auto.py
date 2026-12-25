#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
阿里滑块人机验证 —— 自动识别缺口 + 拟人轨迹拖动（Playwright 同步 API）。

【证据边界】本模块整体未实测。策略基于公开资料与 ddddocr 官方 README：
  - 缺口定位：优先 ddddocr.slide_match（有独立小图时）；否则对背景截图做
    OpenCV 边缘/模板分析找缺口 x。两条路都失败时抛 SliderError，上层回落人工。
  - 轨迹：加速→匀速→减速 + 末端过冲回拉 + 随机 y 抖动，鼠标事件由
    Playwright mouse API 派发（带真实 isTrusted 事件链）。
  - 阿里风控是多维的（指纹/TLS/行为），轨迹过了不代表必过；失败自动重试
    （点框体刷新）N 次，仍失败抛错交上层。

依赖：pip install ddddocr opencv-python numpy pillow playwright
"""

import io
import math
import random
import time

try:
    import ddddocr  # noqa: F401
    _HAS_DDDD = True
except Exception:  # noqa: BLE001
    _HAS_DDDD = False

try:
    import cv2
    import numpy as np
    _HAS_CV2 = True
except Exception:  # noqa: BLE001
    _HAS_CV2 = False


class SliderError(RuntimeError):
    pass


def _log(msg):
    print(f"[slider {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ───────────────────────── 缺口定位 ─────────────────────────
def find_gap_x(bg_bytes, piece_bytes=None):
    """返回缺口左边缘在背景图中的 x 像素。优先 ddddocr，其次 OpenCV。"""
    if _HAS_DDDD and piece_bytes:
        try:
            det = ddddocr.DdddOcr(det=False, ocr=False, show_ad=False)
            res = det.slide_match(piece_bytes, bg_bytes, simple_target=True)
            x = res.get("target", [0])[0]
            if x > 0:
                _log(f"ddddocr slide_match 缺口 x={x}")
                return int(x)
        except Exception as e:  # noqa: BLE001
            _log(f"ddddocr 匹配失败，转 OpenCV: {e}")
    if not _HAS_CV2:
        raise SliderError("缺少 opencv-python/numpy，且 ddddocr 匹配不可用")
    return _cv2_gap_x(bg_bytes)


def _cv2_gap_x(bg_bytes):
    """OpenCV 通用缺口检测：灰度→高斯模糊→Canny→按列统计竖直边缘密度。

    缺口是一个明显的矩形阴影区，左右两条竖边会在列投影上形成尖峰；
    跳过最左侧 ~15%（初始滑块位置）后取最强峰的左沿。
    """
    arr = np.frombuffer(bg_bytes, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise SliderError("背景图解码失败")
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 60, 180)
    col = edges.sum(axis=0).astype(np.float64)
    # 平滑列投影
    k = np.ones(3) / 3
    col = np.convolve(col, k, mode="same")
    lo = int(w * 0.18)          # 初始滑块占位区右侧才开始找
    hi = int(w * 0.95)
    seg = col[lo:hi]
    if seg.size == 0 or seg.max() <= 0:
        raise SliderError("列投影无有效边缘")
    # 找显著峰：阈值取 max 的 0.55，取第一个超阈值列作为缺口左沿
    thresh = seg.max() * 0.55
    idxs = np.where(seg >= thresh)[0]
    if idxs.size == 0:
        raise SliderError("未找到缺口边缘峰")
    x = lo + int(idxs[0])
    _log(f"OpenCV 列投影缺口 x={x} (w={w})")
    return x


# ───────────────────────── 拟人轨迹 ─────────────────────────
def human_track(distance):
    """生成 [(dx, dy, dt_ms)] 位移序列：ease-out 加速段 + 过冲 + 回拉 + 微抖。"""
    distance = float(distance)
    overshoot = distance + random.uniform(6, 14)
    steps = []
    t = 0.0
    # 主段：先快后慢（easeOutCubic），总时长 0.7~1.3s
    duration = random.uniform(0.7, 1.3)
    n = random.randint(28, 42)
    prev = 0.0
    for i in range(1, n + 1):
        p = i / n
        eased = 1 - (1 - p) ** 3
        cur = overshoot * eased
        dx = cur - prev
        prev = cur
        dy = random.uniform(-1.6, 1.6)
        dt = duration / n * random.uniform(0.6, 1.5)
        steps.append((dx, dy, dt))
        t += dt
    # 回拉过冲
    back = prev - distance
    nb = random.randint(4, 8)
    prev_b = 0.0
    for i in range(1, nb + 1):
        p = i / nb
        cur = back * (1 - (1 - p) ** 2)
        steps.append((-(cur - prev_b), random.uniform(-0.8, 0.8),
                      random.uniform(0.02, 0.06)))
        prev_b = cur
    # 末端停顿微调
    steps.append((random.uniform(-0.5, 0.5), 0.0, random.uniform(0.08, 0.2)))
    return steps


def drag_slider(page, handle_box, distance_px):
    """按住滑块把手，按拟人轨迹拖 distance_px 像素后松开。"""
    sx = handle_box["x"] + handle_box["width"] / 2 + random.uniform(-3, 3)
    sy = handle_box["y"] + handle_box["height"] / 2 + random.uniform(-2, 2)
    page.mouse.move(sx, sy, steps=random.randint(4, 8))
    page.wait_for_timeout(random.randint(80, 220))
    page.mouse.down()
    page.wait_for_timeout(random.randint(60, 160))
    x, y = sx, sy
    for dx, dy, dt in human_track(distance_px):
        x += dx
        y += dy
        page.mouse.move(x, y)
        page.wait_for_timeout(max(1, int(dt * 1000)))
    page.wait_for_timeout(random.randint(120, 320))
    page.mouse.up()


def _hit_test(page, x, y):
    """诊断：该坐标最顶层元素是什么（是否被遮罩挡住）。"""
    try:
        return page.evaluate("""([x, y]) => {
            const el = document.elementFromPoint(x, y);
            if (!el) return 'null';
            return el.tagName + '#' + (el.id||'') + '.' + (typeof el.className==='string'?el.className:'');
        }""", [x, y])
    except Exception as e:  # noqa: BLE001
        return f"err:{e}"


# ───────────────────────── 主入口 ─────────────────────────
# 实测（2026-12-03 slider-recon）：Accio 用的是 baxia 弹窗 + 阿里 NoCaptcha nc_1 滑轨，
# iframe src 含 _____tmd_____/punish。两种形态：
#   A. nc 滑轨（#nc_1_n1z 把手 + #nc_1__scale_text 轨道）——拖到最右即可，无缺口图
#   B. 拼图缺口（背景图+小图）——需要识别缺口 x
_BG_SELECTORS = [
    "#aliyunCaptcha-img", "#aliyunCaptcha-sliding-body img",
    ".aliyunCaptcha-img img", "img.nc_bg", "#nc_1_bg",
    ".captcha-bg img", ".slide-bg img",
]
_PIECE_SELECTORS = [
    "#aliyunCaptcha-sliding-slider img", ".aliyunCaptcha-piece img",
    "img.nc_scale_text", ".captcha-piece img", ".slide-piece img",
]
_HANDLE_SELECTORS = [
    "#nc_1_n1z", ".nc_iconfont.btn_slide", ".btn_slide",
    "#aliyunCaptcha-sliding-slider", ".aliyunCaptcha-slider",
    ".captcha-slider-btn", ".slide-btn", '[class*="slider"][class*="btn"]',
    '[class*="sliding"][class*="handle"]',
]
_TRACK_SELECTORS = ["#nc_1_n1t", ".nc_scale", "#nc_1_wrapper", ".nc_wrapper"]


def _first_visible(scope, selectors):
    for sel in selectors:
        loc = scope.locator(sel)
        try:
            for i in range(min(loc.count(), 3)):
                cand = loc.nth(i)
                if cand.is_visible():
                    return cand, sel
        except Exception:  # noqa: BLE001
            continue
    return None, None


def _find_captcha_scope(page):
    """滑块可能在主页面或 iframe。返回 (scope, frame_offset_x, frame_offset_y)。

    优先 baxia punish iframe（src 含 _____tmd_____/punish 或 id=baxia-dialog-content）。
    nc 滑轨初始 display:none，要等 loading 结束才可见 → 由调用方轮询。
    """
    # 1) baxia iframe 优先
    for fr in page.frames:
        if fr == page.main_frame:
            continue
        if "_____tmd_____" in fr.url or "punish" in fr.url or "captcha" in fr.url:
            try:
                el = fr.frame_element()
                box = el.bounding_box()
                if box and box["width"] > 50:
                    return fr, box["x"], box["y"]
            except Exception:  # noqa: BLE001
                continue
    # 2) 主页面直接有把手
    hit, _ = _first_visible(page, _HANDLE_SELECTORS)
    if hit:
        return page, 0.0, 0.0
    # 3) 其它 iframe
    for fr in page.frames:
        if fr == page.main_frame:
            continue
        try:
            hit, _ = _first_visible(fr, _HANDLE_SELECTORS)
            if hit:
                el = fr.frame_element()
                box = el.bounding_box()
                return fr, (box["x"] if box else 0.0), (box["y"] if box else 0.0)
        except Exception:  # noqa: BLE001
            continue
    return None, 0.0, 0.0


def _wait_nc_ready(page, timeout_s=20):
    """等 baxia iframe 里 nc 滑轨从 loading 变为可见。返回 (frame, ox, oy) 或 None。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for fr in page.frames:
            if fr == page.main_frame:
                continue
            if "_____tmd_____" not in fr.url and "punish" not in fr.url:
                continue
            try:
                handle = fr.locator("#nc_1_n1z, .btn_slide")
                if handle.count() and handle.first.is_visible():
                    el = fr.frame_element()
                    box = el.bounding_box()
                    return fr, (box["x"] if box else 0.0), (box["y"] if box else 0.0)
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(700)
    return None


def _frame_local(locator, fallback):
    """locator.bounding_box() 对 iframe 内元素已返回**主页面坐标**（实测），
    而 frame_element().bounding_box() 也是主页面坐标 → 不能再加偏移。
    用 evaluate getBoundingClientRect 拿 frame 本地坐标做交叉校验：
    若 bounding_box ≈ local + fallback，说明已含偏移，直接用；否则加上。"""
    try:
        local = locator.evaluate("el => { const r = el.getBoundingClientRect(); return {x:r.x,y:r.y,width:r.width,height:r.height}; }")
        bb = locator.bounding_box()
        if bb and local:
            # bb 已经等于 local+frame偏移 → 主页面坐标
            if abs(bb["x"] - (local["x"] + fallback["x"])) < 4 and abs(bb["y"] - (local["y"] + fallback["y"])) < 4:
                return bb
            # bb 就是 frame 本地坐标 → 补偏移
            return {"x": bb["x"] + fallback["x"], "y": bb["y"] + fallback["y"],
                    "width": bb["width"], "height": bb["height"]}
    except Exception:  # noqa: BLE001
        pass
    bb = locator.bounding_box()
    return bb


def _solve_nc_slider(page, fr, ox, oy, max_attempts=4):
    """阿里 NoCaptcha：把 #nc_1_n1z 从轨道左端拖到最右（无缺口图，纯行为验证）。"""
    import os
    dbg_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slider-debug")
    os.makedirs(dbg_dir, exist_ok=True)
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            handle = fr.locator("#nc_1_n1z, .btn_slide").first
            track = None
            for sel in _TRACK_SELECTORS:
                loc = fr.locator(sel)
                if loc.count() and loc.first.is_visible():
                    track = loc.first
                    break
            hbox = _frame_local(handle, {"x": ox, "y": oy})
            tbox = _frame_local(track, {"x": ox, "y": oy}) if track else None
            if not hbox:
                raise SliderError("nc 把手无 bounding_box")
            if tbox:
                distance = tbox["x"] + tbox["width"] - hbox["x"] - hbox["width"] / 2 - random.uniform(0, 3)
            else:
                distance = 300 - hbox["width"]  # nc 默认轨宽约 300
            if distance < 30:
                raise SliderError(f"nc 拖动距离异常 {distance:.0f}px")
            _log(f"nc 第{attempt}次：distance={distance:.0f}px handle_page=({hbox['x']:.0f},{hbox['y']:.0f})")
            cx, cy = hbox["x"] + hbox["width"] / 2, hbox["y"] + hbox["height"] / 2
            _log(f"命中测试({cx:.0f},{cy:.0f}): {_hit_test(page, cx, cy)}")
            drag_slider(page, hbox, distance)
            page.wait_for_timeout(2500)
            # 取证：截图 + iframe 全文 + 把手位置
            try:
                page.screenshot(path=os.path.join(dbg_dir, f"nc-after-{attempt}.png"))
                txt = fr.locator("body").inner_text()
                h2 = handle.bounding_box()
                cls2 = handle.get_attribute("class") or ""
                _log(f"nc 拖后状态: handle_x={h2['x'] if h2 else 'gone'} class={cls2!r} text={txt.strip()[:120]!r}")
                with open(os.path.join(dbg_dir, f"nc-state-{attempt}.txt"), "w", encoding="utf-8") as f:
                    f.write(txt)
            except Exception as e:  # noqa: BLE001
                txt = ""
                _log(f"取证失败: {e}")
            dialog = page.locator(".baxia-dialog")
            dialog_gone = dialog.count() == 0 or not dialog.first.is_visible()
            if dialog_gone or "验证通过" in txt:
                _log("✅ nc 滑块自动通过")
                return True
            # 把手已移到轨道右端且 class 含成功态 → 也算过
            try:
                cls_now = handle.get_attribute("class") or ""
                if "nc_iconfont" in cls_now and ("btn_ok" in cls_now or "success" in cls_now):
                    _log("✅ nc 把手成功态")
                    return True
            except Exception:  # noqa: BLE001
                pass
            if "失败" in txt or "重试" in txt or "error" in txt.lower():
                _log(f"nc 第{attempt}次被判失败，等待重置后重试")
                last_err = SliderError("nc 风控判定失败")
                page.wait_for_timeout(1500)
                continue
            last_err = SliderError("nc 拖动后未确认通过")
            page.wait_for_timeout(1200)
        except SliderError as e:
            last_err = e
            _log(f"nc 第{attempt}次异常: {e}")
            page.wait_for_timeout(1200)
    raise last_err or SliderError("nc 滑块自动尝试全部失败")


def solve_slider(page, max_attempts=4):
    """尝试自动过滑块。成功返回 True；识别不了/多次失败抛 SliderError。

    形态 A（Accio 实测）：baxia + nc 滑轨 → 拖到最右。
    形态 B：拼图缺口 → ddddocr/OpenCV 定位后拖到缺口。
    """
    if not (_HAS_DDDD or _HAS_CV2):
        raise SliderError("未安装 ddddocr / opencv-python，无法自动识别缺口")
    # 形态 A：等 nc 滑轨就绪
    nc = _wait_nc_ready(page, timeout_s=20)
    if nc:
        return _solve_nc_slider(page, *nc, max_attempts=max_attempts)
    # 形态 B：拼图
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            scope, ox, oy = _find_captcha_scope(page)
            if scope is None:
                raise SliderError("页面上找不到滑块把手（可能已通过或结构变化）")
            handle, hsel = _first_visible(scope, _HANDLE_SELECTORS)
            hbox = _frame_local(handle, {"x": ox, "y": oy}) if scope != page else handle.bounding_box()
            if not hbox:
                raise SliderError("滑块把手无 bounding_box")

            bg_el, _ = _first_visible(scope, _BG_SELECTORS)
            if bg_el:
                bg_box = _frame_local(bg_el, {"x": ox, "y": oy}) if scope != page else bg_el.bounding_box()
                bg_bytes = bg_el.screenshot()
            else:
                bg_box = {"x": hbox["x"], "y": max(0, hbox["y"] - 200),
                          "width": max(hbox["width"] * 8, 300), "height": 180}
                clip = {"x": bg_box["x"], "y": bg_box["y"],
                        "width": bg_box["width"], "height": bg_box["height"]}
                bg_bytes = page.screenshot(clip=clip)
            piece_el, _ = _first_visible(scope, _PIECE_SELECTORS)
            piece_bytes = piece_el.screenshot() if piece_el else None

            gap_x = find_gap_x(bg_bytes, piece_bytes)
            scale = bg_box["width"] / max(1, _img_width(bg_bytes))
            gap_css = gap_x * scale
            distance = (bg_box["x"] + gap_css) - hbox["x"]
            if distance < 10:
                raise SliderError(f"拖动距离异常({distance:.1f}px)，定位可能错误")
            _log(f"第{attempt}次尝试：gap_x={gap_x} distance={distance:.1f}px handle={hsel}")
            drag_slider(page, hbox, distance)
            page.wait_for_timeout(1800)
            if _slider_gone(page, scope):
                _log("✅ 滑块自动通过")
                return True
            body_txt = ""
            try:
                body_txt = page.locator("body").inner_text()
            except Exception:  # noqa: BLE001
                pass
            if "验证失败" in body_txt or "请重试" in body_txt:
                _log(f"第{attempt}次被判失败，点框体刷新重试")
                _refresh_captcha(page, scope)
                last_err = SliderError("风控判定失败")
                continue
            _refresh_captcha(page, scope)
            last_err = SliderError("拖动后滑块未消失")
        except SliderError as e:
            last_err = e
            _log(f"第{attempt}次尝试异常: {e}")
            page.wait_for_timeout(1200)
    raise last_err or SliderError("滑块自动尝试全部失败")


def _img_width(img_bytes):
    if _HAS_CV2:
        arr = np.frombuffer(img_bytes, np.uint8)
        im = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if im is not None:
            return im.shape[1]
    try:
        from PIL import Image
        return Image.open(io.BytesIO(img_bytes)).width
    except Exception:  # noqa: BLE001
        return 0


def _slider_gone(page, scope):
    try:
        hit, _ = _first_visible(scope, _HANDLE_SELECTORS)
        if hit is None:
            return True
    except Exception:  # noqa: BLE001
        return True
    # iframe 整个消失也算
    try:
        if scope != page and not page.locator("iframe").count():
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _refresh_captcha(page, scope):
    """失败后点刷新按钮或框体重置。"""
    for sel in ('[class*="refresh"]', '[class*="retry"]', ".aliyunCaptcha-refresh",
                "#aliyunCaptcha-refresh"):
        try:
            loc = scope.locator(sel)
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=2000)
                page.wait_for_timeout(1000)
                return
        except Exception:  # noqa: BLE001
            continue
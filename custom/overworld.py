"""世界地图、抽屉传送与日常活动。"""
from __future__ import annotations

import cv2
import numpy as np
import re
import time
from maa.context import Context
from maa.controller import Controller
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from typing import Any, Optional
from custom.monument_entry import SelectEventCardAndOpenAct
from custom.monument_guard import GuardError, MonumentGuard, has_banner
from custom.runtime import (
    RuntimeHub,
    avoid_bottom_buttons,
    ctrl_long_press,
    parse_json_param,
    run_ocr_items,
)
from custom.screen_state import detect_world_map_ui, find_close_x_button, is_clean_overworld_image
from custom.vision_utils import ensure_720p, imread_utf8, imwrite_utf8, save_image_unicode


# ITEM-007（2026-12-11）：游戏冷启动后世界地图渲染尺度是旧基准的整 2.0 倍，
# 四张模板按当前默认缩放重新截取（scale=1.0 基准），点击偏移同步按旧值 ×2 重算。
# 若游戏再改缩放，靠 MAP_MATCH_SCALES 多尺度兜底 + 偏移按命中尺度等比缩放。
MAP_MATCH_SCALES: tuple[float, ...] = (1.0, 0.5, 0.75, 1.25, 1.5)


MAP_MATCH_THRESHOLD: float = 0.84


# 世界地图底部只有中下 X(≈359,1195) 与右下 ◇(≈559,1197) 两个圆按钮不可点；
# 左下方 (x<270) 是空地图，可一直点到底部边缘
PIN_CLICK_Y_MAX: int = 1040


PIN_LEFT_ZONE_X_MAX: int = 270


# 左下角空地图带的下界：实测再往下 (y>1160) 就会碰到任务/物品圆钮与十字键，
# 世界地图「旅行至此」点这里会误开面板，所以左下分区只允许点到 1160
PIN_LEFT_ZONE_Y_MAX: int = 1160


PIN_BOTTOM_BUTTONS: tuple[tuple[int, int, int], ...] = ((359, 1195, 95), (559, 1197, 95))


def pin_hits_bottom_button(x: int, y: int) -> bool:
    """落点是否压在底部 X / ◇ 圆按钮上（世界地图唯一的两处底部死区）。"""
    return any((x - cx) ** 2 + (y - cy) ** 2 <= r * r for cx, cy, r in PIN_BOTTOM_BUTTONS)


def pin_safe_rect(meta, y):
    rect = meta.get("pin_safe_rect")
    if rect and y > PIN_CLICK_Y_MAX:
        # 底部保留原来的左侧限制，不能把中部地图的横向范围沿用到底边。
        return rect[0], min(rect[1], 300), rect[2], rect[3]
    return rect


# ITEM-009 左侧地点抽屉：>` 展开，X 只关抽屉不关地图
DRAWER_TOGGLE_PT: tuple[int, int] = (41, 652)  # 避开公会旁压住箭头的传送门


DRAWER_CLOSE_PT: tuple[int, int] = (360, 1195)


DRAWER_LIST_ROI: tuple[int, int, int, int] = (0, 40, 360, 1140)  # x, y, w, h


# 游戏 bug：碑的冷却到点后抽屉仍常驻显示「1 分钟」，因此 0/1 分钟都当就绪，>=2 才算冷却中
DRAWER_READY_MAX_CD_MIN: int = 2


_DRAWER_CD_HOUR_RE = re.compile(r"(\d+)\s*(?:小时|时|h(?![a-z]))", re.IGNORECASE)


_DRAWER_CD_MIN_RE = re.compile(r"(\d+)\s*(?:分钟|分|m(?![a-z]))", re.IGNORECASE)


def parse_drawer_cd_minutes(text: str) -> Optional[int]:
    """解析抽屉行的冷却文本，返回总分钟数；一个时间片段都没有才返回 None。

    实测「不落者协议」只按比例减冷却，长冷却时抽屉显示「1 小时 50 分钟」这种小时+分钟组合。
    旧实现只认「分」，把小时段整段丢掉——1 小时 50 分钟被当成 50 分钟，「2 小时」整点更是
    连「分」字都没有，直接返回 None 被当成就绪，脚本就会硬去点还在冷却的碑。
    """
    raw = str(text or "")
    hours = _DRAWER_CD_HOUR_RE.search(raw)
    minutes = _DRAWER_CD_MIN_RE.search(raw)
    if hours is None and minutes is None:
        return None
    return int(hours.group(1) if hours else 0) * 60 + int(minutes.group(1) if minutes else 0)


def drawer_row_is_ready(cd_minutes: Optional[int]) -> bool:
    """冷却粗筛：游戏冷却到点后仍常驻显示「1 分钟」，所以只有 >=2 分钟才算在冷却。"""
    return cd_minutes is None or cd_minutes < DRAWER_READY_MAX_CD_MIN


def collect_drawer_cd(
    items: list[tuple[str, list[int], float]], name_y: float, radius: float = 70.0
) -> Optional[int]:
    """在抽屉 OCR 结果里按行收集冷却文本并解析成分钟（兼容整框 / 拆框 / 整点冷却）。"""
    near = [
        (b[0], t)
        for t, b, _ in items
        if ("时" in t or "分" in t)
        and re.search(r"\d", t)
        # 倒计时在碑名下方约 37px，上一座的倒计时在本行上方约 60px。
        and 0 < (b[1] + b[3] / 2) - name_y < radius
    ]
    if not near:
        return None
    near.sort(key=lambda p: p[0])
    merged = parse_drawer_cd_minutes("".join(t for _x, t in near))
    if merged is not None:
        return merged
    return next(
        (v for v in (parse_drawer_cd_minutes(t) for _x, t in near) if v is not None),
        None,
    )


def scale_click_offset(offset: tuple[int, int], scale: float) -> tuple[int, int]:
    """命中非 1.0 尺度时，把「相对模板左上角」的点击偏移按尺度等比例缩放。"""
    if abs(scale - 1.0) < 1e-9:
        return int(offset[0]), int(offset[1])
    return int(round(offset[0] * scale)), int(round(offset[1] * scale))


def match_map_template(
    image: np.ndarray,
    template: np.ndarray,
    scales: tuple[float, ...] = MAP_MATCH_SCALES,
) -> tuple[float, tuple[int, int], float]:
    """世界地图模板匹配：优先 scale=1.0，未命中再走多尺度兜底，返回 (score, (x, y), hit_scale)。"""
    best_score = -1.0
    best_loc = (0, 0)
    best_scale = 1.0
    for scale in scales:
        if abs(scale - 1.0) < 1e-9:
            cand = template
        else:
            w = int(round(template.shape[1] * scale))
            h = int(round(template.shape[0] * scale))
            if w < 8 or h < 8 or w >= image.shape[1] or h >= image.shape[0]:
                continue
            # 整倍缩放用最近邻，能复刻像素游戏的整倍渲染，分数远高于插值
            interp = cv2.INTER_NEAREST if abs(scale * 2 - round(scale * 2)) < 1e-9 and scale > 1 else cv2.INTER_CUBIC
            cand = cv2.resize(template, (w, h), interpolation=interp)
        if cand.shape[0] > image.shape[0] or cand.shape[1] > image.shape[1]:
            continue
        _mn, mx, _mnl, loc = cv2.minMaxLoc(cv2.matchTemplate(image, cand, cv2.TM_CCOEFF_NORMED))
        if mx > best_score:
            best_score = float(mx)
            best_loc = (int(loc[0]), int(loc[1]))
            best_scale = float(scale)
    return best_score, best_loc, best_scale


def match_drawer_target(image: np.ndarray, template: np.ndarray):
    """只在抽屉已定位时补查非整档缩放。缩略图用于估计，原图负责验收。"""
    hit = match_map_template(image, template, scales=(1.0,))
    if hit[0] >= MAP_MATCH_THRESHOLD:
        return hit
    hit = max(hit, match_map_template(image, template, scales=MAP_MATCH_SCALES[1:] +
                                      (0.4, 0.6, 2.0, 2.5, 3.0, 4.0)))
    if hit[0] >= MAP_MATCH_THRESHOLD:
        return hit
    small = cv2.resize(image, None, fx=.25, fy=.25, interpolation=cv2.INTER_AREA)
    # 每一档直接从原模板缩小，避免小字二次插值后左右漂移。
    _, (x, y), rough = match_map_template(small, template, tuple(i/400 for i in range(40,161,2)))
    zoom = 4 * rough
    x0, y0 = max(0, x*4-32), max(0, y*4-32)
    h,w = template.shape[:2]
    region = image[y0:y*4+round(h*zoom)+32, x0:x*4+round(w*zoom)+32]
    score, (dx,dy), scale = match_map_template(region, template,
                                               tuple(zoom+i/400 for i in range(-8,9)))
    return max(hit, (score, (x0+dx, y0+dy), scale))


# 世界地图模板名与实机校准的点击偏移、黄金视窗范围、末段微调步进及地图拖拽方向提示
MONUMENT_MAP_META: dict[str, dict[str, Any]] = {
    "瓦肯纪念碑": {
        "template": "map_vulcan.png",
        "click_offset": (264, 190),
        "candidate_offsets": [(264, 190), (264, 224), (192, 196)],
        "preferred_box": (95, 440, 200, 830),  # (min_x, max_x, min_y, max_y)
        "target_center": (260, 560),
        "final_taps": [],
        "min_map_x": 40,
        "pan_dir": (180, 760, 540, 760),  # 向右拖动镜头往西移
        "short_kw": "瓦肯",
        "smoke_slug": "vulcan",
    },
    "以斯拉纪念碑": {
        "template": "map_ezra.png",
        # 12 月 17 日标记的石门左上方空地，按模板左上角计算，旧落点留作备用。
        "click_offset": (24, 55),
        "candidate_offsets": [(24, 55), (-60, -60), (-20, 220), (-84, -40), (-40, -90)],
        # 实测该世界地图只能横向平移：横向把图标拉到左侧无按钮遮挡带
        "preferred_box": (130, 300, 220, 1040),
        "target_center": (280, 620),
        "pin_safe_rect": (80, 650, 240, 1250),
        "pin_y_range": (240, 1250),
        "final_taps": [(580, 620), (580, 960), (420, 920)],
        "min_map_x": 40,
        "pan_dir": (180, 760, 530, 760),
        "short_kw": "以斯拉",
        "smoke_slug": "ezra",
    },
    "索尔纪念碑": {
        "template": "map_thor.png",
        "click_offset": (310, 184),
        "candidate_offsets": [(310, 184), (310, 220), (236, 190)],
        "preferred_box": (90, 430, 200, 830),
        "target_center": (250, 560),
        "final_taps": [],
        "min_map_x": 40,
        "pan_dir": (560, 740, 180, 800),  # 向左拖动镜头往东移
        "short_kw": "索尔",
        "smoke_slug": "thor",
    },
    "狄蜜特纪念碑": {
        "template": "map_demeter.png",
        # ITEM-1：实机参考图 red_circle_center(172,1197) - 模板左上角(183,1083) = (-11,+114)，
        # 落在石门正下方可点空地（旧偏移 (125,-75) 往北偏约 126px，导致始终不弹「旅行至此」）
        # ITEM-007 实机标定：2.0x 下石门底沿下方 25px（模板高 170 的下缘外）才是可点空地，
        # (81,195) 实测可直接走到「狄蜜特纪念碑 / 点击进入」门前浮窗
        "click_offset": (81, 195),
        "candidate_offsets": [(81, 195), (81, 170), (60, 205), (-22, 228)],
        # 实机实测（2026-12-11）：该世界地图纵向拖拽完全无效（icon y 恒 1064，已在世界地图南缘），
        # 只能横向把图标拉进左侧无按钮遮挡带；落点 y 偏低是安全的，只要 x 避开底部 X(359,1195)/◇(555,1195)
        "preferred_box": (60, 240, 260, 1140),
        "target_center": (150, 700),
        "pin_safe_rect": (60, 300, 240, 1250),
        "pin_y_range": (240, 1250),
        "final_taps": [],
        "min_map_x": 35,
        "pan_dir": (560, 820, 190, 460),  # 向左上拖图：推至上界并移入左半区无遮挡带
        "alt_pan_dir": (190, 650, 560, 850),
        "short_kw": "狄蜜特",
        "smoke_slug": "demeter",
    },
}


def ctrl_drag_no_inertia(
    ctrl: Controller,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    steps: int = 12,
) -> None:
    """执行零惯性慢速拖拽（终点悬停 300ms 消除 Unity ScrollRect 惯性滚动）。"""
    ctrl.post_touch_down(int(x1), int(y1)).wait()
    for i in range(1, steps + 1):
        ix = int(x1 + (x2 - x1) * i / steps)
        iy = int(y1 + (y2 - y1) * i / steps)
        ctrl.post_touch_move(ix, iy).wait()
        time.sleep(0.025)
    time.sleep(0.30)
    ctrl.post_touch_up().wait()
    time.sleep(0.35)


def pick_grass_point_near(
    image: np.ndarray,
    target_x: int,
    target_y: int,
    radius: int = 130,
) -> tuple[int, int]:
    """在大地图目标方向附近挑选非水面的草地/地面点击点，避免点入河流/水塘不移动。"""
    img = ensure_720p(image)
    best_pt = (target_x, target_y)
    best_dist = 1e9
    for dy in range(-radius, radius + 1, 20):
        for dx in range(-radius, radius + 1, 20):
            px = max(90, min(600, target_x + dx))  # 避开左侧快捷图标与右侧 (660,860) 图层筛选按钮
            # 上界压到 940：室内右下「任务/图鉴/纪念碑/物品」与底部功能条绝不能被草地寻路点误触
            py = max(140, min(940, target_y + dy))
            b, g, r = (int(img[py, px, 0]), int(img[py, px, 1]), int(img[py, px, 2]))
            # 排除蓝色水域 (B > G + 15) 与深黑UI遮罩
            is_water = b > (g + 15)
            is_grass_or_sand = (g > 80 and g >= b) or (r > 130 and g > 110 and b < 110)
            if not is_water and is_grass_or_sand:
                dist = dx * dx + dy * dy
                if dist < best_dist:
                    best_dist = dist
                    best_pt = (px, py)
    return best_pt


def daily_slot_remaining(
    monument_name: Optional[str],
    timers: dict[str, Any],
    lifetime_s: float,
    now_ts: Optional[float] = None,
) -> float:
    """日常活动槽位的剩余窗口秒数（开启越早剩余越少）；未知开启时间返回 +inf 排到最后。"""
    if not monument_name:
        return float("inf")
    info = (timers.get("monuments", {}) or {}).get(monument_name, {}) or {}
    opened_at = float(info.get("opened_at", 0.0) or 0.0)
    if opened_at <= 0.0:
        return float("inf")
    now = float(now_ts if now_ts is not None else time.time())
    return max(0.0, (info.get("slot_until") or opened_at + float(lifetime_s)) - now)


def slot_deadline(items, name_y, button_y, now):
    """只读取本行碑名到继续按钮之间的「结束于」，为分钟取整额外留一分钟。"""
    for text, box, _ in items:
        if not name_y < box[1] < button_y or "结束于" not in text.replace(" ", ""):
            continue
        minutes = parse_drawer_cd_minutes(text)
        if minutes is not None and 0 <= minutes <= 120:
            return now + (minutes + 1) * 60
    return None


def pick_floating_tag_center(
    ocr_items: list[tuple[str, list[int], float]],
    short_kw: str,
) -> Optional[tuple[int, int]]:
    """从 OCR 结果里挑出「碑名 + 点击进入」成对出现的那块浮窗中心。

    碑名必须与「点击进入」在同一块浮窗里（上下 70px、左右 260px 内）：
    右侧日常活动挂件也会印别的碑名，只要两者都在全屏任意位置就算命中，
    会把「站在狄蜜特门前」误判成「已到瓦肯门前」。
    """
    if not short_kw:
        return None
    name_boxes = [b for t, b, _ in ocr_items if short_kw in t]
    if not name_boxes:
        return None
    for t, b, _ in ocr_items:
        if "点击进入" not in t:
            continue
        ex, ey = b[0] + b[2] / 2, b[1] + b[3] / 2
        for nb in name_boxes:
            nx, ny = nb[0] + nb[2] / 2, nb[1] + nb[3] / 2
            if abs(ny - ey) <= 70 and abs(nx - ex) <= 260:
                return (int(ex), int(ey))
    return None


class DailyBadgeOnOverworldReco(CustomRecognition):
    """大地图右侧「日常活动」悬浮圆标识别器（防乱点：仅在确认处于大地图且右侧存在活动圆标时命中）。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        img = ensure_720p(argv.image)
        if not is_clean_overworld_image(img, self.hub.templates_dir):
            return None

        # 检查右侧日常活动悬浮圆标区域 [580:715, 315:475]
        # 不同纪念碑对应不同配色圆标（如瓦肯红色火焰纹章、以斯拉蓝白像素星芒阵）+ 右下角数字角标
        patch = img[315:475, 580:715]
        b = patch[:, :, 0].astype(np.int32)
        g = patch[:, :, 1].astype(np.int32)
        r = patch[:, :, 2].astype(np.int32)
        red_emblem_px = int(np.count_nonzero((r > 135) & ((r - g) > 55) & ((r - b) > 55)))
        blue_emblem_px = int(np.count_nonzero((b > 165) & ((b - r) > 55)))

        ocr_sub = run_ocr_items(context, img, roi=(575, 315, 145, 175))
        has_badge_text = any(
            any(k in t for k in ("纪念", "瓦肯", "以斯拉", "索尔", "狄蜜特", "1", "2", "3", "4", "5"))
            for t, _, _ in ocr_sub
        )

        if red_emblem_px >= 60 or blue_emblem_px >= 120 or has_badge_text:
            return CustomRecognition.AnalyzeResult(
                box=(634, 370, 24, 24),
                detail={
                    "red_emblem_px": red_emblem_px,
                    "blue_emblem_px": blue_emblem_px,
                    "has_badge_text": has_badge_text,
                },
            )
        return None


# ==================== 自定义识别器 (Custom Recognitions) - 完毕 ====================


# ==================== 自定义动作 (Custom Actions) ====================


def resume_journey_point(context, img, template):
    """星光树等入口会改变按钮高度，仅在左侧菜单中定位。"""
    if template is not None:
        roi = img[400:660, 5:115]
        _, score, _, loc = cv2.minMaxLoc(cv2.matchTemplate(roi, template, cv2.TM_CCOEFF_NORMED))
        if score >= 0.68:
            return (5 + loc[0] + template.shape[1] // 2, 400 + loc[1] + template.shape[0] // 2)
    for t, b, _ in run_ocr_items(context, img, roi=(0, 400, 120, 270)):
        if "继续旅程" in t.replace(" ", ""):
            return (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
    return None


class TravelToMonumentAct(CustomAction):
    """阶段 1：利用世界地图「长按 旅行至此」自动寻路到指定纪念碑（含狄蜜特南行兜底与蓝色传送门触发容错）。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _fail_travel(
        self,
        monument_name: str,
        step: str,
        reason: str,
        img: Optional[np.ndarray] = None,
    ) -> bool:
        """统一记录寻路失败步骤、详细根因并落盘现场截图，严禁任何静默返回 False。"""
        slug = MONUMENT_MAP_META.get(monument_name, {}).get("smoke_slug", "unknown")
        shot_path = self.hub.project_root / "logs" / "smoke" / f"travel_fail_{slug}_{step}.png"
        if img is not None:
            save_image_unicode(shot_path, ensure_720p(img))
        print(
            f"[Travel 失败诊断] 纪念碑={monument_name} | 步骤={step} | 原因={reason} | 现场截图={shot_path}"
        )
        return False

    def _find_monument_floating_tag(
        self, context: Context, img: np.ndarray, monument_name: str
    ) -> Optional[tuple[int, int]]:
        """若画面同时出现纪念碑简称与「点击进入」头顶浮窗，返回「点击进入」文本框中心坐标 (cx, cy)。"""
        short_kw = MONUMENT_MAP_META[monument_name]["short_kw"]
        # ITEM-009：浮窗可能出现在屏幕任意位置（狄蜜特实测偏到右上角），
        # 原来只扫 x∈[50,700] y∈[30,690]，浮窗一靠边就漏读 -> 判成"没到门口"
        items = run_ocr_items(context, img, roi=(0, 0, 720, 1280))
        if any("世界副本已完成" in t.replace(" ", "") and b[1] < 118 for t, b, _ in items):
            guard = MonumentGuard(context.tasker.controller, self.hub,
                                  lambda im: run_ocr_items(context, im, roi=(0, 0, 720, 1280)))
            try:
                f = guard.clear_notices(guard.see(img))
                if not guard.world(f) or has_banner(f):
                    return None
                items = guard.items
            except GuardError as exc:
                self.hub.mark_fatal(str(exc))
                return None
        return pick_floating_tag_center(items, short_kw)

    def _is_at_monument(self, context: Context, img: np.ndarray, monument_name: str) -> bool:
        return self._find_monument_floating_tag(context, img, monument_name) is not None

    def _confirm_stationary_at_monument(
        self, context: Context, ctrl: Controller, img: np.ndarray, monument_name: str
    ) -> bool:
        """通过「点击进入」浮窗框的屏幕坐标稳定性确认角色已真正停稳在门前。

        优势：
        1. 彻底免疫瓦肯/索尔正门上方黑色拱门内的悬浮魔法石粒子动画（旧版像素 absdiff 因此误判未停稳而返回 False）；
        2. 彻底排除自动寻路途中穿过门前时的瞬时闪现（移动中 0.6s 浮窗框位移 >60px，停稳时位移 <=10px）。
        """
        pt_prev = self._find_monument_floating_tag(context, img, monument_name)
        if self.hub.session.fatal_reason:
            return False
        if pt_prev is None:
            # ITEM-007：以斯拉等碑的寻路终点落在门内，游戏会直接弹「进门双选项」而不再显示
            # 「点击进入」浮窗；这种画面同样是「已到门前」，不能按未到达处理
            if self._monument_entry_cards_open(context, img, monument_name):
                print(f"[Travel] 已到 {monument_name} 门前并弹出进门双选项（无浮窗）→ 视为到达。")
                return True
            return False
        for _ in range(4):
            if not self.hub.sleep(0.55):
                return False
            cur = ensure_720p(ctrl.post_screencap().wait().get())
            pt_cur = self._find_monument_floating_tag(context, cur, monument_name)
            if pt_cur is None:
                return False
            if abs(pt_cur[0] - pt_prev[0]) <= 12 and abs(pt_cur[1] - pt_prev[1]) <= 12:
                slug = MONUMENT_MAP_META.get(monument_name, {}).get("smoke_slug", "mon")
                save_image_unicode(
                    self.hub.project_root / "logs" / "smoke" / f"live_arrive_{slug}.png",
                    cur,
                )
                return True
            pt_prev = pt_cur
        return False

    def _monument_entry_cards_open(
        self, context: Context, img: np.ndarray, monument_name: str
    ) -> bool:
        """判断当前是否停在该纪念碑的「进门双选项」界面（粉色长按进入 + 碑名文字同时出现）。"""
        if SelectEventCardAndOpenAct.find_pink_enter_button(img) is None:
            return False
        short_kw = MONUMENT_MAP_META.get(monument_name, {}).get("short_kw", "")
        if not short_kw:
            return False
        items = run_ocr_items(context, ensure_720p(img), roi=(60, 150, 660, 520))
        return any(short_kw in text for text, _, _ in items)

    @staticmethod
    def _is_camera_panning_stopped(prev_img: np.ndarray, cur_img: np.ndarray) -> bool:
        """取屏幕四角外围地形块变化率的中位数判断大地图镜头是否已停止移动。
        即使正中上方有纪念碑拱门粒子或局部水波，其余三个边角地形静止时中位数仍接近 0，到达后 2s 内立即检出停稳。
        """
        p1 = ensure_720p(prev_img)
        p2 = ensure_720p(cur_img)
        patches = (
            (slice(200, 330), slice(105, 220)),
            (slice(230, 360), slice(500, 605)),
            (slice(730, 870), slice(105, 225)),
            (slice(730, 870), slice(495, 605)),
        )
        ratios: list[float] = []
        for ys, xs in patches:
            d = cv2.absdiff(p1[ys, xs], p2[ys, xs])
            ratios.append(float(np.count_nonzero(d > 14)) / float(max(1, d.size)))
        ratios.sort()
        median_ratio = 0.5 * (ratios[1] + ratios[2])
        return median_ratio < 0.008

    def _ensure_overworld(self, context: Context, ctrl: Controller) -> np.ndarray:
        """若当前打开了世界地图/日常活动/进门双选项等带底部 X 的界面，先关闭并等待大地图 HUD 淡入稳定。"""
        img = ctrl.post_screencap().wait().get()
        for _ in range(3):
            wm_ui = detect_world_map_ui(img, self.hub.templates_dir)
            close_pt = wm_ui["close_pt"] if wm_ui["is_open"] else find_close_x_button(img, self.hub.templates_dir)
            if close_pt is None:
                break
            ctrl.post_click(close_pt[0], close_pt[1]).wait()
            if not self.hub.sleep(1.15):
                break
            img = ctrl.post_screencap().wait().get()
        return img

    def _walk_south_from_thor_to_demeter(self, context: Context, ctrl: Controller) -> bool:
        """狄蜜特纪念碑确定性兜底：先通过世界地图精准就位正北方的「索尔纪念碑」，再向正南偏东分段点击直达狄蜜特门口。"""
        print("[Travel] 启用狄蜜特确定性南行兜底：先定位至「索尔纪念碑」，再向正南分段点击移动...")
        cur = self._ensure_overworld(context, ctrl)
        if not self._is_at_monument(context, cur, "索尔纪念碑"):
            ok_thor = self._travel_core(context, ctrl, "索尔纪念碑", allow_thor_fallback=False)
            if not ok_thor:
                last_im = ctrl.post_screencap().wait().get()
                return self._fail_travel(
                    "狄蜜特纪念碑", "thor_anchor_failed", "未能先抵达正北方锚点索尔纪念碑", last_im
                )

        # 从索尔纪念碑正门口向正南/南偏东分段点击草地推进（自动避开水塘与树林），每步检测狄蜜特浮窗
        south_waypoints = [
            (360, 960),
            (380, 980),
            (410, 980),
            (360, 980),
            (340, 980),
            (420, 960),
            (380, 960),
            (280, 940),
            (460, 940),
            (360, 820),
        ]
        cur = self._ensure_overworld(context, ctrl)
        for idx, (wx, wy) in enumerate(south_waypoints, start=1):
            if self.hub.should_stop():
                return False
            if self._confirm_stationary_at_monument(context, ctrl, cur, "狄蜜特纪念碑"):
                print(f"[Travel] 索尔正南分段移动第 {idx - 1} 步已精准抵达 狄蜜特纪念碑！")
                return True
            items = run_ocr_items(context, cur, roi=(80, 35, 560, 620))
            texts = [t for t, _, _ in items]
            if any("狄蜜特" in t for t in texts):
                # 已进入狄蜜特纪念碑地界，微调靠近拱门触发浮窗
                for ax, ay in [(420, 720), (360, 520), (520, 860), (260, 820)]:
                    gx, gy = pick_grass_point_near(cur, ax, ay, radius=90)
                    ctrl.post_click(gx, gy).wait()
                    if not self.hub.sleep(1.5):
                        return False
                    cur = ctrl.post_screencap().wait().get()
                    if self._confirm_stationary_at_monument(context, ctrl, cur, "狄蜜特纪念碑"):
                        print("[Travel] 索尔正南分段移动已进入狄蜜特浮窗区！")
                        return True
            gx, gy = pick_grass_point_near(cur, wx, wy, radius=120)
            print(f"[Travel] 索尔->狄蜜特南行分段步 {idx}/{len(south_waypoints)}: 点击 ({gx}, {gy})")
            ctrl.post_click(gx, gy).wait()
            if not self.hub.sleep(1.65):
                return False
            cur = ctrl.post_screencap().wait().get()

        if self._confirm_stationary_at_monument(context, ctrl, cur, "狄蜜特纪念碑"):
            return True
        return self._fail_travel(
            "狄蜜特纪念碑", "south_walk_exhausted", "索尔正南分段移动走完仍未检测到狄蜜特点击进入浮窗", cur
        )

    @staticmethod
    def _pan_view(ctrl: Controller, dx: int, dy: int) -> None:
        """把地图视点按 (dx, dy) 平移；单次拖拽超过 420px 会丢行程，分块执行（内容位移 = -视点位移）。

        起点必须贴着屏幕对侧边缘，否则 360±420 会被 [60,660] 钳制吃掉行程（007 实测栅格实际只走 300px，
        整张 4000px 宽的地图根本扫不到边）。
        """
        remain_x, remain_y = int(dx), int(dy)
        while abs(remain_x) > 0 or abs(remain_y) > 0:
            step_x = max(-420, min(420, remain_x))
            step_y = max(-420, min(420, remain_y))
            sx = 650 if step_x > 0 else (70 if step_x < 0 else 360)
            sy = 1000 if step_y > 0 else (180 if step_y < 0 else 700)
            ex = max(60, min(660, sx - step_x))
            ey = max(180, min(1000, sy - step_y))
            ctrl_drag_no_inertia(ctrl, sx, sy, ex, ey)
            remain_x -= step_x
            remain_y -= step_y

    def _find_drawer_row(
        self, context: Context, ctrl: Controller, short_kw: str
    ) -> Optional[tuple[str, list[int], Optional[int]]]:
        """在左侧地点抽屉里找目标纪念碑那一行，返回 (行文本, 文字框, 冷却分钟)。"""
        img = ensure_720p(ctrl.post_screencap().wait().get())
        items = run_ocr_items(context, img, roi=DRAWER_LIST_ROI)
        found_row = next((t for t, _, _ in items if short_kw in t and "纪念碑" in t), None)
        if found_row is None:
            ctrl.post_click(*DRAWER_TOGGLE_PT).wait()
            if not self.hub.sleep(1.0):
                return None
        for attempt in range(8):
            img = ensure_720p(ctrl.post_screencap().wait().get())
            items = run_ocr_items(context, img, roi=DRAWER_LIST_ROI)
            row = next(((t, b) for t, b, _ in items if short_kw in t and "纪念碑" in t), None)
            if row is not None:
                text, box = row
                name_y = box[1] + box[3] / 2
                if self.hub.session.is_live:
                    imwrite_utf8(self.hub.project_root / "logs" / "smoke" / f"live_drawer_{short_kw}.png", img)
                # 冷却时间可能是一整框「1 小时 50 分钟」，也可能被 OCR 拆成「1 小时」+「50 分钟」两框，
                # 整点冷却（「2 小时」）更是连「分」字都没有，所以按行收集再按 x 拼接后统一解析。
                return text, box, collect_drawer_cd(items, name_y)
            # 四座碑排在列表最底部（五座塔正上方），需要在列表区域内手指上划滚到底
            ctrl_drag_no_inertia(ctrl, 180, 1050, 180, 350)
            if not self.hub.sleep(0.65):
                return None
            print(f"[Drawer] 列表未看到「{short_kw}纪念碑」，上划第 {attempt + 1} 次...")
        return None

    def _jump_via_drawer(self, context: Context, ctrl: Controller, monument_name: str) -> bool:
        """用左侧地点抽屉直接跳到目标纪念碑（009 主路径）；冷却未到或找不到行则回落。"""
        meta = MONUMENT_MAP_META[monument_name]
        row = self._find_drawer_row(context, ctrl, meta["short_kw"])
        if self.hub.should_stop():
            return False
        if row is None:
            print(f"[Drawer] 未在抽屉里找到 {monument_name} 行，回落地图模板搜索")
            ctrl.post_click(*DRAWER_CLOSE_PT).wait()
            if not self.hub.sleep(0.8):
                return False
            return False
        text, box, cd = row
        if not drawer_row_is_ready(cd):
            print(f"[Drawer] {text} 冷却显示 {cd} 分钟（>=2 视为冷却中），本次跳过")
            self.hub.session.drawer_cooldown_hit = True
            if cd:
                self.hub.state.sync_remaining_from_game(monument_name, float(cd) * 60.0)
            ctrl.post_click(*DRAWER_CLOSE_PT).wait()
            if not self.hub.sleep(0.8):
                return False
            return False
        cx, cy = int(box[0] + box[2] / 2), int(box[1] + box[3] / 2)
        print(f"[Drawer] 命中「{text}」冷却显示={cd}分钟 -> 就绪，点击跳转 ({cx},{cy})")
        ctrl.post_click(cx, cy).wait()
        if not self.hub.sleep(1.9):
            return False
        # 跳转后抽屉可能已自动收起：只有确认抽屉还开着才点 X，
        # 否则这一下会点到地图的关闭 X 把整张地图关掉（009 首次实跑就是栽在这）
        after = ensure_720p(ctrl.post_screencap().wait().get())
        if self._drawer_is_open(context, after):
            print("[Drawer] 抽屉仍展开，点 X 收起")
            ctrl.post_click(*DRAWER_CLOSE_PT).wait()
            if not self.hub.sleep(1.0):
                return False
            after = ensure_720p(ctrl.post_screencap().wait().get())
        if not detect_world_map_ui(after, self.hub.templates_dir)["is_open"]:
            print("[Drawer] 跳转后世界地图已关闭，重新打开")
            ctrl.post_click(642, 1185).wait()
            if not self.hub.sleep(1.8):
                return False
        return True

    @staticmethod
    def _drawer_is_open(context: Context, img: np.ndarray) -> bool:
        """左侧地点抽屉是否展开：展开时左 360px 内会读到一长串地名。"""
        items = run_ocr_items(context, ensure_720p(img), roi=(0, 40, 360, 1150))
        names = [t for t, b, _ in items if len(t.strip()) >= 3 and b[1] > 60]
        return len(names) >= 5

    def _click_pin_after_drawer_jump(
        self,
        context: Context,
        ctrl: Controller,
        monument_name: str,
        tpl_btn: Optional[np.ndarray],
        tpl: Optional[np.ndarray] = None,
    ) -> tuple[bool, Optional[np.ndarray]]:
        """抽屉跳转后地图已聚焦该碑：直接复用 007 标定好的模板 + 偏移下图钉。"""
        last_shot: Optional[np.ndarray] = None
        meta = MONUMENT_MAP_META[monument_name]
        candidates: list[tuple[int, int]] = []

        # ITEM-009 修订：抽屉只负责把镜头瞬间飞到碑前（取代 30 次拖拽 + 96 格盲扫），
        # 落点一律复用 007 实机验通的「模板匹配 + 各碑专属偏移」，不再自己瞎猜石门下方 360px
        # （那个点会落进雪地障碍格，寻路原地反复弹「继续旅程」）。
        if tpl is not None:
            img = ensure_720p(ctrl.post_screencap().wait().get())
            last_shot = img
            score, loc, hit_scale = match_drawer_target(img, tpl)
            if self.hub.session.is_live:
                imwrite_utf8(self.hub.project_root / "logs" / "smoke" / f"live_map_{meta['template']}", img)
            if score >= MAP_MATCH_THRESHOLD:
                dx, dy = scale_click_offset(meta.get("click_offset") or (0, 0), hit_scale)
                cx = max(45, min(680, loc[0] + dx))
                cy = max(120, loc[1] + dy)
                safe_rect = pin_safe_rect(meta, cy)
                if safe_rect:
                    sx1, sx2, sy1, sy2 = safe_rect
                    cx, cy = max(sx1, min(sx2, cx)), max(sy1, min(sy2, cy))
                # 底部只有 X/◇ 两个圆按钮是死区；左下方是空地图，允许更低
                if cy > PIN_CLICK_Y_MAX and cx <= PIN_LEFT_ZONE_X_MAX:
                    cy = min(cy, PIN_LEFT_ZONE_Y_MAX)
                if cy > PIN_CLICK_Y_MAX and cx > PIN_LEFT_ZONE_X_MAX:
                    # 狄蜜特这类贴地图南缘的碑纵向推不动，只能水平把它拉进左下角空地
                    push = max(120, min(420, cx - 180))
                    print(
                        f"[Drawer] 落点 ({cx},{cy}) 在底部按钮带附近，水平左推 {push}px "
                        f"把碑移进左下角空地"
                    )
                    self._pan_view(ctrl, push, 0)
                    if not self.hub.sleep(0.7):
                        return False, last_shot
                    img = ensure_720p(ctrl.post_screencap().wait().get())
                    last_shot = img
                    score, loc, hit_scale = match_drawer_target(img, tpl)
                    if score < MAP_MATCH_THRESHOLD:
                        return False, last_shot
                    dx, dy = scale_click_offset(meta.get("click_offset") or (0, 0), hit_scale)
                    cx = max(45, min(680, loc[0] + dx))
                    cy = max(120, min(PIN_LEFT_ZONE_Y_MAX, loc[1] + dy))
                    safe_rect = pin_safe_rect(meta, cy)
                    if safe_rect:
                        sx1, sx2, sy1, sy2 = safe_rect
                        cx, cy = max(sx1, min(sx2, cx)), max(sy1, min(sy2, cy))
                    print(f"[Drawer] 推图后重匹配 score={score:.3f} -> 落点 ({cx},{cy})")
                cx, cy = avoid_bottom_buttons(cx, cy)
                print(
                    f"[Drawer] 跳转后复用 007 标定：{monument_name} score={score:.3f} "
                    f"scale={hit_scale:.2f} @ {loc} + 偏移 ({dx},{dy}) -> 落点 ({cx},{cy})"
                )
                candidates.append((cx, cy))
                for offset in meta.get("candidate_offsets", [])[1:]:
                    ox, oy = scale_click_offset(offset, hit_scale)
                    pt = loc[0] + ox, loc[1] + oy
                    if not (45 <= pt[0] <= 680 and 120 <= pt[1] <= PIN_LEFT_ZONE_Y_MAX):
                        continue
                    bounds = pin_safe_rect(meta, pt[1])
                    if bounds:
                        x1, x2, y1, y2 = bounds
                        if not (x1 <= pt[0] <= x2 and y1 <= pt[1] <= y2):
                            continue
                    if pt not in candidates and not pin_hits_bottom_button(*pt):
                        candidates.append(pt)
            else:
                # 诊断：看看这一屏是不是别的碑（抽屉列表惯性滑走会导致跳错碑）
                for other_name, other_meta in MONUMENT_MAP_META.items():
                    if other_name == monument_name:
                        continue
                    other_tpl = imread_utf8(self.hub.templates_dir / other_meta["template"])
                    if other_tpl is None or other_tpl.shape[0] > img.shape[0] or other_tpl.shape[1] > img.shape[1]:
                        continue
                    _mn, ov, _mnl, _ol = cv2.minMaxLoc(
                        cv2.matchTemplate(img, other_tpl, cv2.TM_CCOEFF_NORMED)
                    )
                    if ov >= MAP_MATCH_THRESHOLD:
                        print(
                            f"[Drawer] 跳转后画面是 {other_name}（score={ov:.3f}）而不是 {monument_name}，"
                            f"判定跳错碑"
                        )
                        last_shot = img
                        return False, last_shot
                print(f"[Drawer] 跳转后未匹配到 {monument_name}（best={score:.3f}）")
        # 任意空地也会弹「旅行至此」。未定位目标时交回抽屉重试，不能据此出发。
        for (x, y) in candidates:
            if self.hub.should_stop():
                return False, last_shot
            ctrl.post_click(x, y).wait()
            if not self.hub.sleep(0.6):
                return False, last_shot
            shot = ctrl.post_screencap().wait().get()
            last_shot = shot
            has_btn = False
            btn_pt = (363, 1056)
            b_val = 0.0
            if tpl_btn is not None:
                _, b_val, _, b_loc = cv2.minMaxLoc(
                    cv2.matchTemplate(shot, tpl_btn, cv2.TM_CCOEFF_NORMED)
                )
                if b_val >= 0.78:
                    has_btn = True
                    btn_pt = (
                        int(b_loc[0] + tpl_btn.shape[1] // 2),
                        int(b_loc[1] + tpl_btn.shape[0] // 2),
                    )
            if not has_btn:
                for t, b, _ in run_ocr_items(context, shot, roi=(120, 930, 480, 195)):
                    if "旅行至此" in t.replace(" ", ""):
                        btn_pt = (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
                        has_btn = True
                        break
            if not has_btn:
                print(f"[Drawer] 落点 ({x},{y}) 未弹「旅行至此」(score={b_val:.3f})，换下一个")
                continue
            print(f"[Drawer] 落点 ({x},{y}) 弹「旅行至此」，执行长按...")
            ctrl_long_press(ctrl, btn_pt[0], btn_pt[1], max(1850, self.hub.open_long_press_ms))
            if not self.hub.sleep(2.2):
                return False, shot
            return True, shot
        return False, last_shot

    def _grid_scan_for_map_pin(
        self,
        context: Context,
        ctrl: Controller,
        monument_name: str,
        tpl: np.ndarray,
        tpl_btn: Optional[np.ndarray],
        loc_x: int,
        loc_y: int,
    ) -> tuple[bool, Optional[np.ndarray]]:
        """定向横向拖拽没找到时的兜底：以 ◇ 锚点为中心做 ±1750×1250px 的栅格扫描。

        ITEM-008 实测（`logs/smoke/008/relative_offsets.json`）：站在任一座碑门前，
        另外三座都在同一条水平带上、水平距离 ≤1680px、纵向 0~500px 内，
        所以不必扫整张 8400×6700px 的地图，扫锚点周边 ±1750 即可覆盖碑群；
        旧实现推到西北角只盖到锚点以西，索尔/以斯拉在锚点以东时就永远扫不到。
        """
        meta = MONUMENT_MAP_META[monument_name]
        min_map_x = int(meta.get("min_map_x", 40))
        last_img: Optional[np.ndarray] = None
        step = 500
        cols, rows = 8, 6
        # 关键：前面 30 次定向拖拽已经把视角拖到别处，必须先点 ◇ 回到玩家锚点，
        # 否则下面的 ±1750 窗口整体偏移，目标就在窗口外（007/008 以斯拉连续失败的真正原因）
        ctrl.post_click(int(loc_x), int(loc_y)).wait()
        if not self.hub.sleep(0.8):
            return False, last_img
        # 再把视点推到锚点左上角 (-1750,-1250)，逐格向东 500、向南 500
        self._pan_view(ctrl, -1750, -1250)
        if not self.hub.sleep(0.6):
            return False, last_img
        for row in range(rows):
            for col in range(cols):
                if self.hub.should_stop():
                    return False, last_img
                img = ctrl.post_screencap().wait().get()
                last_img = img
                if not detect_world_map_ui(img, self.hub.templates_dir)["is_open"]:
                    print("[Travel] 栅格扫描途中世界地图关闭，结束兜底")
                    return False, last_img
                v, (mx, my), hit_scale = match_map_template(img, tpl)
                print(
                    f"[Travel] 栅格扫描 r{row}c{col}: "
                    f"best={v:.3f} @ ({mx},{my}) scale={hit_scale:.2f}"
                )
                if v >= MAP_MATCH_THRESHOLD and min_map_x <= mx <= 650:
                    ok, shot = self._try_click_pin_and_launch(
                        context, ctrl, monument_name, mx, my, v, tpl_btn, hit_scale
                    )
                    return ok, shot or last_img
                if col < cols - 1:
                    self._pan_view(ctrl, step, 0)
                    if not self.hub.sleep(0.35):
                        return False, last_img
            if row < rows - 1:
                self._pan_view(ctrl, -step * (cols - 1), step)
                if not self.hub.sleep(0.45):
                    return False, last_img
        return False, last_img

    def _try_click_pin_and_launch(
        self,
        context: Context,
        ctrl: Controller,
        monument_name: str,
        mx: int,
        my: int,
        max_v: float,
        tpl_btn: Optional[np.ndarray],
        hit_scale: float = 1.0,
    ) -> tuple[bool, Optional[np.ndarray]]:
        """在匹配到的纪念碑图标 (mx, my) 依次尝试候选图钉偏移点，弹出「旅行至此」后长按启动自动寻路。"""
        meta = MONUMENT_MAP_META[monument_name]
        offsets = meta.get("candidate_offsets") or [meta["click_offset"]]
        last_pin_screen: Optional[np.ndarray] = None

        for off_idx, raw_off in enumerate(offsets, start=1):
            dx, dy = scale_click_offset(raw_off, hit_scale)
            y_lo, y_hi = meta.get("pin_y_range", (120, 995))
            tx = max(45, min(680, mx + dx))
            ty = max(int(y_lo), min(int(y_hi), my + dy))
            safe_rect = pin_safe_rect(meta, ty)
            if safe_rect:
                sx1, sx2, sy1, sy2 = safe_rect
                clamped = (max(sx1, min(sx2, tx)), max(sy1, min(sy2, ty)))
                if clamped != (tx, ty):
                    print(
                        f"[Travel] 图钉落点 ({tx},{ty}) 超出安全点击区 {safe_rect}，收拢到 {clamped} 防压到底部按钮"
                    )
                tx, ty = avoid_bottom_buttons(*clamped)
            print(
                f"[Travel] 世界地图匹配到 {monument_name} (score={max_v:.3f} @ {mx},{my}, "
                f"scale={hit_scale:.2f})，尝试图钉偏移#{off_idx} {raw_off}->({dx},{dy}) -> 点击 ({tx},{ty})"
            )
            ctrl.post_click(int(tx), int(ty)).wait()
            if not self.hub.sleep(0.55):
                return False, last_pin_screen
            pin_screen = ctrl.post_screencap().wait().get()
            last_pin_screen = pin_screen

            has_btn = False
            btn_pt = (363, 1056)
            b_val = 0.0
            if tpl_btn is not None:
                _, b_val, _, b_loc = cv2.minMaxLoc(
                    cv2.matchTemplate(pin_screen, tpl_btn, cv2.TM_CCOEFF_NORMED)
                )
                if b_val >= 0.78:
                    has_btn = True
                    btn_pt = (
                        int(b_loc[0] + tpl_btn.shape[1] // 2),
                        int(b_loc[1] + tpl_btn.shape[0] // 2),
                    )
            if not has_btn:
                pin_items = run_ocr_items(context, pin_screen, roi=(150, 860, 420, 260))
                for t, b, _ in pin_items:
                    if "旅行至此" in t:
                        has_btn = True
                        btn_pt = (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
                        break

            if not has_btn:
                print(
                    f"[Travel] 偏移#{off_idx} 点击 ({tx},{ty}) 未弹出「旅行至此」(btn_score={b_val:.3f})，尝试下一候选点..."
                )
                continue

            lp_dur = max(1850, self.hub.open_long_press_ms)
            print(f"[Travel] 已弹出「旅行至此」({btn_pt[0]},{btn_pt[1]}, score={b_val:.3f})，执行长按 {lp_dur}ms...")
            if self.hub.session.is_live:
                save_image_unicode(
                    self.hub.project_root
                    / "logs"
                    / "smoke"
                    / f"live_pin_travel_here_{meta.get('smoke_slug', 'monument')}.png",
                    pin_screen,
                )
            ctrl_long_press(ctrl, btn_pt[0], btn_pt[1], lp_dur)
            if not self.hub.sleep(2.2):
                return False, last_pin_screen

            post_lp = ctrl.post_screencap().wait().get()
            if detect_world_map_ui(post_lp, self.hub.templates_dir)["is_open"]:
                still_has_btn = False
                if tpl_btn is not None:
                    _, b_val2, _, _ = cv2.minMaxLoc(
                        cv2.matchTemplate(post_lp, tpl_btn, cv2.TM_CCOEFF_NORMED)
                    )
                    still_has_btn = b_val2 >= 0.78
                if still_has_btn:
                    print("[Travel] 首轮长按后「旅行至此」仍在，补按 2100ms...")
                    ctrl_long_press(ctrl, btn_pt[0], btn_pt[1], 2100)
                    if not self.hub.sleep(2.0):
                        return False, last_pin_screen
                self._ensure_overworld(context, ctrl)
            return True, last_pin_screen

        return False, last_pin_screen

    def _travel_core(
        self,
        context: Context,
        ctrl: Controller,
        monument_name: str,
        allow_thor_fallback: bool = True,
    ) -> bool:
        if self.hub.should_stop():
            return False
        meta = MONUMENT_MAP_META[monument_name]
        short_kw = meta["short_kw"]

        cur = self._ensure_overworld(context, ctrl)
        if not is_clean_overworld_image(cur, self.hub.templates_dir):
            return self._fail_travel(
                monument_name,
                "not_clean_overworld",
                "当前并非干净大地图界面，防乱点护栏拒绝执行地图点击",
                cur,
            )

        if self._confirm_stationary_at_monument(context, ctrl, cur, monument_name):
            print(f"[Travel] 已位于 {monument_name} 门前。")
            return True
        if self.hub.session.fatal_reason:
            return False

        # 1. 点击右下角「地图」打开世界地图，并通过统一判定器轮询确认世界地图已打开
        ctrl.post_click(642, 1185).wait()
        wm_ui: dict[str, Any] = {"is_open": False, "locate_pt": (559, 1197)}
        map_check: Optional[np.ndarray] = None
        for _ in range(3):
            if not self.hub.sleep(0.75):
                return False
            map_check = ctrl.post_screencap().wait().get()
            wm_ui = detect_world_map_ui(map_check, self.hub.templates_dir)
            if not wm_ui["is_open"]:
                ocr_hint = [t for t, _, _ in run_ocr_items(context, map_check, roi=(20, 30, 680, 1080))]
                wm_ui = detect_world_map_ui(map_check, self.hub.templates_dir, ocr_hint)
            if wm_ui["is_open"]:
                break

        if not wm_ui["is_open"]:
            return self._fail_travel(
                monument_name,
                "open_world_map_failed",
                f"点击地图后未检测到世界地图 UI (x_score={wm_ui.get('x_score')}, locate_score={wm_ui.get('locate_score')})",
                map_check,
            )

        # 点击右侧「◇」定位按钮居中当前玩家视角
        loc_x, loc_y = wm_ui["locate_pt"] or (559, 1197)
        ctrl.post_click(int(loc_x), int(loc_y)).wait()
        if not self.hub.sleep(0.65):
            return False

        tpl_path = self.hub.templates_dir / meta["template"]
        tpl = imread_utf8(tpl_path)
        tpl_btn = imread_utf8(self.hub.templates_dir / "btn_travel_here.png")
        pin_launched = False
        pin_fail_reason = (
            f"世界地图拖拽 30 次、多尺度 {MAP_MATCH_SCALES} 均未匹配到纪念碑图标"
        )
        last_map_img: Optional[np.ndarray] = None

        # ITEM-009 主路径：左侧地点抽屉一键直达（点碑名 → 地图跳到碑前 → 石门下方点「旅行至此」）
        pin_launched_via_drawer = False
        self.hub.session.drawer_cooldown_hit = False
        for drawer_try in range(2):
            if not self._jump_via_drawer(context, ctrl, monument_name):
                if self.hub.session.drawer_cooldown_hit:
                    # 抽屉明说这碑还在冷却：直接放弃本次进碑，别再拿 8x12 栅格扫描白烧 2~4 分钟
                    print(
                        f"[Travel] {monument_name} 抽屉显示冷却中，本次不进图，直接回大地图等下一轮。"
                    )
                    return False
                break
            drawer_ok, drawer_shot = self._click_pin_after_drawer_jump(
                context, ctrl, monument_name, tpl_btn, tpl
            )
            if drawer_shot is not None:
                last_map_img = drawer_shot
            if drawer_ok:
                pin_launched = True
                pin_launched_via_drawer = True
                break
            if drawer_try == 0:
                # 列表有惯性，OCR 读完到点击之间可能滑走一格 -> 跳到别的碑上；重跳一次
                print("[Drawer] 第 1 次跳转未命中目标碑，重试一次...")
                if not self.hub.sleep(0.8):
                    return False
            else:
                print("[Drawer] 两次跳转都未命中，回落地图模板搜索")

        if tpl is not None and not pin_launched:
            min_map_x = int(meta.get("min_map_x", 40))
            pref_x1, pref_x2, pref_y1, pref_y2 = meta.get("preferred_box", (80, 500, 180, 920))
            tgt_cx, tgt_cy = meta.get("target_center", (280, 560))
            calibrations = 0
            vshifts = 0

            for pan_idx in range(30):
                if self.hub.should_stop():
                    return False
                m_img = ctrl.post_screencap().wait().get()
                last_map_img = m_img
                if not detect_world_map_ui(m_img, self.hub.templates_dir)["is_open"]:
                    pin_fail_reason = "拖拽途中世界地图意外关闭"
                    break

                max_v, (mx, my), hit_scale = match_map_template(m_img, tpl)
                if max_v >= MAP_MATCH_THRESHOLD and mx >= min_map_x and mx <= 650:
                    # 图钉落点若掉进底部按钮/操作带（狄蜜特贴地图南缘时常见），
                    # 先把地图纵向推上去再重新匹配，否则点下去是死区永远不会弹「旅行至此」
                    _pdx, _pdy = scale_click_offset(meta.get("click_offset") or (0, 0), hit_scale)
                    if my + _pdy > PIN_CLICK_Y_MAX and vshifts < 2:
                        vshifts += 1
                        shift = max(120, min(300, my + _pdy - PIN_CLICK_Y_MAX + 60))
                        print(
                            f"[Travel] {monument_name} 图钉落点 y={my + _pdy} 掉进底部操作带，"
                            f"纵向推图 {shift}px 后重试（第{vshifts}次）..."
                        )
                        ctrl_drag_no_inertia(ctrl, 360, 900, 360, 900 - shift)
                        continue

                    # 若图标不在黄金点击区（如狄蜜特需移到左侧无按钮遮挡带），先精准横向拖拽移入黄金区
                    if calibrations < 3 and not (pref_x1 <= mx <= pref_x2):
                        calibrations += 1
                        dx_drag = max(-340, min(340, int(tgt_cx - mx)))
                        dy_drag = 0  # 实测该世界地图纵向拖拽完全无效，不再浪费纵向校准
                        sx, sy = 360, 700
                        ex = max(90, min(630, sx + dx_drag))
                        ey = max(260, min(940, sy + dy_drag))
                        print(
                            f"[Travel] 调整 {monument_name} 地图视角(第{calibrations}次): 当前({mx},{my}) -> "
                            f"横向拖拽 ({sx},{sy})->({ex},{ey}) 移入黄金点击区..."
                        )
                        ctrl_drag_no_inertia(ctrl, sx, sy, ex, ey)
                        continue

                    pin_launched, last_pin_shot = self._try_click_pin_and_launch(
                        context, ctrl, monument_name, mx, my, max_v, tpl_btn, hit_scale
                    )
                    if last_pin_shot is not None:
                        last_map_img = last_pin_shot
                    if not pin_launched:
                        pin_fail_reason = (
                            f"匹配到 {monument_name}({mx},{my}, score={max_v:.3f}, scale={hit_scale:.2f}) "
                            f"但所有候选偏移点击均未弹出「旅行至此」"
                        )
                    break

                pan = meta.get("pan_dir")
                if pan_idx == 12 and pan:
                    # 正向拖拽 3 次未找到（例如角色已在目标更外侧），点一次「◇」重新居中并反向搜索
                    ctrl.post_click(int(loc_x), int(loc_y)).wait()
                    if not self.hub.sleep(0.65):
                        return False
                if pan:
                    if pan_idx >= 12:
                        alt = meta.get("alt_pan_dir") or (pan[2], pan[3], pan[0], pan[1])
                        ctrl_drag_no_inertia(ctrl, alt[0], alt[1], alt[2], alt[3])
                    else:
                        ctrl_drag_no_inertia(ctrl, pan[0], pan[1], pan[2], pan[3])

        if not pin_launched and tpl is not None:
            print(f"[Travel] 定向拖拽未找到 {monument_name}，启用 3x4 栅格扫描兜底...")
            grid_ok, grid_shot = self._grid_scan_for_map_pin(
                context, ctrl, monument_name, tpl, tpl_btn, loc_x, loc_y
            )
            if grid_shot is not None:
                last_map_img = grid_shot
            if grid_ok:
                pin_launched = True
            else:
                pin_fail_reason = f"{pin_fail_reason}；10x10 全图栅格扫描仍未命中"

        self._ensure_overworld(context, ctrl)
        if not pin_launched:
            if monument_name == "狄蜜特纪念碑" and allow_thor_fallback:
                print(f"[Travel] 世界地图未直接触发狄蜜特寻路 ({pin_fail_reason})，自动切换索尔正南直走方案！")
                return self._walk_south_from_thor_to_demeter(context, ctrl)
            return self._fail_travel(monument_name, "pin_not_launched", pin_fail_reason, last_map_img)

        # 在大地图画面上等待自动寻路停稳（使用四角地形中位数变化率，免疫纪念碑拱门粒子动画）
        tpl_resume = imread_utf8(self.hub.templates_dir / "btn_resume_journey.png")
        prev_frame: Optional[np.ndarray] = None
        still_cnt = 0
        resumed_times = 0
        just_resumed = False
        for _ in range(55):
            if not self.hub.sleep(0.80):
                return False
            cur = ctrl.post_screencap().wait().get()
            if prev_frame is not None:
                if self._is_camera_panning_stopped(prev_frame, cur):
                    still_cnt += 1
                    if still_cnt >= 2:
                        if self._confirm_stationary_at_monument(context, ctrl, cur, monument_name):
                            print(f"[Travel] 自动寻路已精准停稳在 {monument_name}！")
                            return True
                        if just_resumed:
                            break
                        resume_pt = resume_journey_point(context, cur, tpl_resume)
                        if resumed_times < 3 and resume_pt:
                            resumed_times += 1
                            just_resumed = True
                            print(
                                f"[Travel] 检测到寻路中途暂停，点击左侧「继续旅程」接力 ({resumed_times})..."
                            )
                            ctrl.post_click(*resume_pt).wait()
                            still_cnt = 0
                            prev_frame = cur
                            if not self.hub.sleep(1.1):
                                return False
                            continue
                        break
                else:
                    still_cnt = 0
                    just_resumed = False
            prev_frame = cur

        # 执行末段微调步进（每一步前确认仍在大地图且未收到中断信号）
        cur = self._ensure_overworld(context, ctrl)
        tap_wait = float(meta.get("final_tap_wait", 1.55))
        for fx, fy in meta.get("final_taps", []):
            if self.hub.should_stop():
                return False
            # 先判到达再判「是否干净大地图」：走到门前时浮窗「点击进入」会让画面不再「干净」，
            # 旧顺序会把「已经到门口」误判成「离开大地图」而直接失败（实机踩过）
            if self._confirm_stationary_at_monument(context, ctrl, cur, monument_name):
                print(f"[Travel] 末段步进后已精准停稳在 {monument_name}！")
                return True
            if not is_clean_overworld_image(cur, self.hub.templates_dir):
                return self._fail_travel(monument_name, "final_taps_not_overworld", "末段步进时离开大地图界面", cur)
            ctrl.post_click(int(fx), int(fy)).wait()
            if not self.hub.sleep(tap_wait):
                return False
            cur = ctrl.post_screencap().wait().get()

        resume_prev: Optional[np.ndarray] = None
        resume_streak = 0
        for _ in range(5):
            if self.hub.should_stop():
                return False
            # 同上：补步阶段到达门口时浮窗存在会让 is_clean_overworld 为 False，必须先判到达
            if self._confirm_stationary_at_monument(context, ctrl, cur, monument_name):
                print(f"[Travel] 补步移动后已稳妥到达 {monument_name}！")
                return True
            if not is_clean_overworld_image(cur, self.hub.templates_dir):
                return self._fail_travel(monument_name, "step_search_not_overworld", "补步搜索时离开大地图界面", cur)
            # 寻路被游戏暂停时地图点击会被吞掉（角色原地不动），先把「继续旅程」按掉
            resume_pt = resume_journey_point(context, cur, tpl_resume)
            if resume_pt:
                # 死循环熔断：连按 2 次「继续旅程」画面几乎没变化 = 该落点不可达，立刻换兜底
                if resume_prev is not None:
                    diff = float(
                        np.abs(cur.astype(np.int16) - resume_prev.astype(np.int16)).mean()
                    )
                    resume_streak = resume_streak + 1 if diff < 0.8 else 1
                else:
                    resume_streak = 1
                print(
                    f"[Travel] 补步前检测到「继续旅程」(位置={resume_pt})，先接力寻路 "
                    f"(连续第 {resume_streak} 次)..."
                )
                if resume_streak >= 2:
                    return self._fail_travel(
                        monument_name,
                        "resume_loop_unreachable",
                        f"连按 {resume_streak} 次「继续旅程」画面无位移，判定该图钉落点不可达",
                        cur,
                    )
                resume_prev = cur.copy()
                ctrl.post_click(*resume_pt).wait()
                if not self.hub.sleep(1.6):
                    return False
                cur = ctrl.post_screencap().wait().get()
                if self._confirm_stationary_at_monument(context, ctrl, cur, monument_name):
                    print(f"[Travel] 接力后已到达 {monument_name} 门前！")
                    return True
            # ITEM-009：碑名浮窗可能出现在屏幕任何位置（抽屉跳转落点靠南时尤其），
            # 只扫左上 480×350 会漏读，于是误按「往南走」越走越远；改成全屏扫
            items = run_ocr_items(context, cur, roi=(0, 0, 720, 1280))
            texts = [t for t, _, _ in items]
            if any(short_kw in t for t in texts):
                gx, gy = pick_grass_point_near(cur, 360, 450)
            elif pin_launched_via_drawer:
                # 抽屉跳转的落点永远在石门正南（点的是地图上碑下方空地），
                # 差一两格时只该往北补，往南只会越走越远
                gx, gy = pick_grass_point_near(cur, 360, 560)
            else:
                gx, gy = pick_grass_point_near(cur, 360, 940)
            ctrl.post_click(gx, gy).wait()
            if not self.hub.sleep(1.45):
                return False
            cur = ctrl.post_screencap().wait().get()

        if self._confirm_stationary_at_monument(context, ctrl, cur, monument_name):
            return True

        if monument_name == "狄蜜特纪念碑" and allow_thor_fallback:
            print("[Travel] 狄蜜特世界地图寻路后未触发门前浮窗，自动切换索尔正南分段移动兜底！")
            return self._walk_south_from_thor_to_demeter(context, ctrl)

        return self._fail_travel(
            monument_name,
            "floating_tag_not_reached",
            f"寻路及末段补步完成后仍未检测到「{short_kw} / 点击进入」浮窗",
            cur,
        )

    def travel_to(self, context: Context, monument_name: str) -> bool:
        return self._travel_core(context, context.tasker.controller, monument_name, allow_thor_fallback=True)

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        param = parse_json_param(argv.custom_action_param)
        monument_name = param.get("monument") or self.hub.session.target_monument_to_open
        if not monument_name:
            monument_name = self.hub.monument_order[0]
        self.hub.session.target_monument_to_open = monument_name
        return self.travel_to(context, monument_name)


class EnterDailySlotAct(CustomAction):
    """阶段 2：在「日常活动」槽位界面点击绿色「继续」按钮（严格限制 x>=525 物理杜绝误触红色「移除」）。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ctrl.post_screencap().wait().get()

        # 识别左侧各槽位纪念碑名（y 坐标）与右侧安全区 (x >= 525) 内的「继续」按钮
        left_items = run_ocr_items(context, img, roi=(130, 140, 260, 920))
        right_btns = run_ocr_items(context, img, roi=(525, 160, 175, 920))

        continue_boxes: list[list[int]] = [
            b for t, b, _ in right_btns if "继续" in t and b[0] >= 525
        ]
        if not continue_boxes:
            print("[DailySlot] 未在右侧安全区 (x>=525) 检测到绿色「继续」按钮。")
            return False

        continue_boxes.sort(key=lambda b: b[1])

        # 将每个「继续」按钮与同槽位（上方 220px 内最近）的纪念碑名称配对，跳过本轮翻车纪念碑，
        # 再按「开启时间最早 = 剩余窗口最少」排序，优先清剩余时间最短的那一座。
        candidates: list[tuple[float, list[int], Optional[str], float]] = []
        now_ts = time.time()
        for cbox in continue_boxes:
            cy = cbox[1] + cbox[3] / 2.0
            matched_name: Optional[str] = None
            best_dy = 9999.0
            for t, lbox, _ in left_items:
                # 先在所有碑里匹配最近的名字，再过滤，防止把未选碑误配给上方的碑。
                for m in MONUMENT_MAP_META:
                    short = MONUMENT_MAP_META[m]["short_kw"]
                    if short in t:
                        dy = cy - lbox[1]
                        if 0 <= dy <= 260 and dy < best_dy:
                            best_dy = dy
                            matched_name = m
            if matched_name and matched_name not in self.hub.monument_order:
                continue
            if matched_name and self.hub.state.is_monument_done_or_skipped(matched_name):
                print(f"[DailySlot] 跳过本轮已标记翻车的槽位: {matched_name}")
                continue
            if (self.hub.state.entry_limit or self.hub.state.round_limit or self.hub.state.preferred_paths or
                    set(self.hub.monument_order) != set(MONUMENT_MAP_META)):
                if not self.hub.state.slot_allowed(matched_name):
                    continue
            if matched_name:
                deadline = slot_deadline(left_items, cy-best_dy, cy, now_ts)
                info = self.hub.state.timers["monuments"][matched_name]
                if deadline and info.get("opened_at"):
                    info["slot_until"] = deadline
                    self.hub.state.save_timers()
                    print(f"[DailySlot] {matched_name} 日常续打窗口最晚约 {time.strftime('%H:%M:%S', time.localtime(deadline))}")
            remaining = daily_slot_remaining(
                matched_name, self.hub.state.timers, self.hub.monument_lifetime_s, now_ts
            )
            candidates.append((remaining, cbox, matched_name, 0.0))

        if not candidates:
            return False

        candidates.sort(key=lambda c: c[0])
        remaining, chosen_box, chosen_monument, _opened_at = candidates[0]
        if len(candidates) > 1:
            summary = ", ".join(
                f"{c[2] or '未知'}={'未知' if c[0] == float('inf') else f'{int(c[0])}s'}" for c in candidates
            )
            print(f"[DailySlot] 剩余窗口最少优先: {summary} -> 选中 {chosen_monument}")

        cx = int(chosen_box[0] + chosen_box[2] / 2)
        cy = int(chosen_box[1] + chosen_box[3] / 2)
        # 二次物理硬断言：绝不允许点击 x < 525（红色「移除」在 x≈375~508）
        assert cx >= 525, f"安全断言拦截：禁止点击 x={cx} (<525)"

        self.hub.state.set_current_monument(chosen_monument)
        self.hub.begin_monument()

        print(f"[DailySlot] 点击槽位绿色「继续」({cx}, {cy}), 目标纪念碑={chosen_monument}")
        ctrl.post_click(cx, cy).wait()
        time.sleep(1.5)
        return True

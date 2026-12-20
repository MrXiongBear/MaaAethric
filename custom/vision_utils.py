"""核心计算机视觉与 OCR 规则解析模块。

包含经过 720x1280 实机截图校准的核心算法：
1. 战斗左半区召唤物独立红血条计数（自动剔除玩家红+蓝+紫三血条组）
2. 左下角十字方向键（上/下/左/右）亮白可通行 vs 暗灰不可通行双重校验
3. 纪念碑小地图绿边活动怪残留检测与聚类计数
4. 顶部「房间 X OF 12」特殊字体（I/l -> 1, O -> 0）鲁棒层数解析
5. 「砥砺前行」三选一宝箱 4 级优先级（钥匙 > 欧币 > 材料 > 中间兜底）判定与高亮框校验
6. 房间内真实位移校验（遮罩 HUD/方向键/角色后做相位相关 + 背景变化量）
7. 小地图玩家定位、离散石台连通图提取与石台级 BFS 最短路径规划
"""

from __future__ import annotations
from custom.rules import LEAVE_YES_ROI

from collections import deque
import re
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np


# 720x1280 标准坐标系常量
DPAD_ROIS: dict[str, tuple[int, int, int, int]] = {
    "up": (138, 965, 76, 52),
    "down": (138, 1188, 76, 52),
    "left": (40, 1063, 52, 76),
    "right": (260, 1063, 52, 76),
}

DPAD_CLICK_POINTS: dict[str, tuple[int, int]] = {
    "up": (176, 991),
    "down": (176, 1214),
    "left": (66, 1101),
    "right": (286, 1101),
}

CHEST_CLICK_POINTS: dict[str, tuple[int, int]] = {
    "left": (165, 600),
    "middle": (360, 600),
    "right": (555, 600),
}

# 无小地图指引时的默认遍历方向顺序（与 floor_navigator.DIR_ORDER 保持一致）
DIR_ORDER_DEFAULT: tuple[str, ...] = ("up", "left", "right", "down")

# 整层小地图面板 ROI (x, y, w, h)：实机 720x1280 校准，含四周石砖房间与怪物图标
MINIMAP_PANEL_ROI: tuple[int, int, int, int] = (40, 480, 640, 628)

# 小地图玩家头像模板（同一角色的 40x44 实机裁剪，位于其头部/上身）
MINIMAP_PLAYER_TEMPLATE = "minimap_player.png"
# 模板中心相对角色脚底中心的偏移，用于把模板命中点还原成角色站位
MINIMAP_PLAYER_OFFSET: tuple[int, int] = (-8, -2)
# 实机房间 11 出现 score=0.495 的低光/缩放偏差，阈值放宽到 0.45；
# 非小地图画面由 is_minimap_open() 先行拦截，避免低阈值在房间/大地图上误报玩家。
MINIMAP_PLAYER_MIN_SCORE = 0.45
# 同一只怪物被绿描边断开时产生的邻近碎片合并半径（px）。
# 009 实机量测（logs/smoke/009/measure_greendots2.py，28x28 膨胀口径下的合并前碎片质心）：
#   同怪碎片间距 35.6 / 37.6 / 37.7 / 44.4 px，两只真怪最近间距 116.4 / 144.0 / 148.5 / 171.1 px。
# 取 60 落在 44.4 与 116.4 之间：同怪必合、真怪绝不误合（最坏情况组质心最多朝邻怪漂 22px，仍余 34px）。
MINIMAP_MONSTER_MERGE_PX = 60

# 小地图石台连通图分割参数（720x1280 实机标定）
MINIMAP_PLATFORM_MIN_AREA = 3000
MINIMAP_WIDE_NECK_MIN_WIDTH = 225
MINIMAP_ADJ_MIN_OVERLAP_PX = 18
MINIMAP_ADJ_MAX_GAP_PX = 95
MINIMAP_BRIDGE_MAX_GAP_PX = 165

# 小地图已打开的判据：底部圆形关闭 X 按钮模板（实机标定，非小地图画面命中 ≤0.21）
MINIMAP_CLOSE_TEMPLATE = "minimap_close_x.png"
MINIMAP_CLOSE_ROI: tuple[int, int, int, int] = (280, 1110, 160, 150)
MINIMAP_CLOSE_MIN_SCORE = 0.75

# 「离开纪念碑」二次确认框的绿色「确认」按钮模板（实机标定，非该弹窗命中 ≤0.32）
LEAVE_CONFIRM_TEMPLATE = "leave_confirm_yes.png"
LEAVE_CONFIRM_ROI = LEAVE_YES_ROI
LEAVE_CONFIRM_MIN_SCORE = 0.70

# 房间内位移校验阈值（实机标定：真实跨格 mask_ratio≈0.53~0.74 / 撞墙静止≈0.014~0.029）
SHIFT_MIN_RATIO = 0.10
SHIFT_MIN_MAGNITUDE = 14.0
SHIFT_BIG_CHANGE_RATIO = 0.30
SHIFT_MIN_RESPONSE = 0.03

_SCENE_SHIFT_MASK: Optional[np.ndarray] = None


def ensure_720p(image: np.ndarray) -> np.ndarray:
    """将输入图像归一化为 720x1280（若带有桌面窗口标题栏则自动裁剪底部 1280 区域）。"""
    h, w = image.shape[:2]
    if w == 720 and h == 1280:
        return image
    if h > 1300 and 710 <= w <= 730:
        image = image[h - 1280 :, :]
    return cv2.resize(image, (720, 1280))


def save_image_unicode(path: Path | str, image: np.ndarray) -> bool:
    """兼容 Windows 中文/Unicode 路径的 PNG 无损落盘工具。"""
    return imwrite_utf8(path, image)


def count_left_summon_bars(image: np.ndarray) -> dict[str, Any]:
    """统计战斗画面左半区召唤物独立红血条数量（剔除玩家红+蓝+紫三血条组）。"""
    img = ensure_720p(image)
    # 纵向覆盖 y=340..905, 横向 x=0..370，防止最高站位召唤物红条被上边缘裁切
    y_off = 340
    roi = img[y_off:905, 0:370]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)

    # 红色血条掩码（严格限制 Hue<=12 / >=168 防止熔岩魔像身体橘红像素与下方红血条粘连）
    m1 = cv2.inRange(hsv, (0, 80, 100), (12, 255, 255))
    m2 = cv2.inRange(hsv, (168, 80, 100), (180, 255, 255))
    red_mask = cv2.bitwise_or(m1, m2)

    # 玩家专属蓝条（魔力）与紫条（护盾）掩码
    blue_mask = cv2.inRange(hsv, (95, 120, 120), (125, 255, 255))
    purple_mask = cv2.inRange(hsv, (126, 100, 100), (158, 255, 255))

    # 水平闭运算合并血条内部白字数字空隙
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 3))
    red_closed = cv2.morphologyEx(red_mask, cv2.MORPH_CLOSE, kernel)

    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(red_closed)
    raw_bars: list[tuple[int, int, int, int, int]] = []
    for i in range(1, num_labels):
        x, y, w, h, area = (
            int(stats[i, cv2.CC_STAT_LEFT]),
            int(stats[i, cv2.CC_STAT_TOP]),
            int(stats[i, cv2.CC_STAT_WIDTH]),
            int(stats[i, cv2.CC_STAT_HEIGHT]),
            int(stats[i, cv2.CC_STAT_AREA]),
        )
        fill_ratio = area / float(max(1, w * h))
        # 真血条高度稳定在 13~24px、矩形填充度高；可过滤角色火焰像素块(h~11, area~200)
        if w >= 26 and 13 <= h <= 24 and area >= 450 and fill_ratio >= 0.66:
            raw_bars.append((x, y, w, h, area))

    # 按 y 坐标排序并合并同一水平线被数字/光环截断的同条血条
    raw_bars.sort(key=lambda b: b[1])
    merged_bars: list[tuple[int, int, int, int]] = []
    for x, y, w, h, _ in raw_bars:
        if merged_bars:
            px, py, pw, ph = merged_bars[-1]
            # 同一 y 轴高度且水平范围属于同一血条宽度（<=130px）
            if abs((y + h / 2) - (py + ph / 2)) <= 8 and max(x + w, px + pw) - min(x, px) <= 130:
                nx = min(x, px)
                ny = min(y, py)
                nw = max(x + w, px + pw) - nx
                nh = max(y + h, py + ph) - ny
                merged_bars[-1] = (nx, ny, nw, nh)
                continue
        merged_bars.append((x, y, w, h))

    summon_boxes: list[tuple[int, int, int, int]] = []
    player_box: Optional[tuple[int, int, int, int]] = None

    roi_h, roi_w = roi.shape[:2]
    for x, y, w, h in merged_bars:
        bx1 = max(0, x - 25)
        bx2 = min(roi_w, x + w + 25)
        by1 = min(roi_h, y + 12)
        by2 = min(roi_h, y + 75)
        blue_cnt = int(np.count_nonzero(blue_mask[by1:by2, bx1:bx2]))
        purple_cnt = int(np.count_nonzero(purple_mask[by1:by2, bx1:bx2]))

        abs_box = (x, y + y_off, w, h)
        if blue_cnt > 110 or purple_cnt > 110:
            player_box = abs_box
        else:
            summon_boxes.append(abs_box)

    return {
        "summon_count": len(summon_boxes),
        "player_detected": player_box is not None,
        "summon_boxes": summon_boxes,
        "player_box": player_box,
    }


def render_summon_debug_image(image: np.ndarray, stats: dict[str, Any]) -> np.ndarray:
    """绘制召唤物红血条与玩家三血条检测可视化调试图（供实机战斗验证存档）。"""
    vis = ensure_720p(image).copy()
    # 标出左半区检测 ROI
    cv2.rectangle(vis, (2, 330), (375, 905), (0, 200, 255), 1)
    p_box = stats.get("player_box")
    if p_box is not None:
        px, py, pw, ph = p_box
        cv2.rectangle(vis, (px - 3, py - 3), (px + pw + 3, py + ph + 55), (255, 160, 0), 2)
        cv2.putText(
            vis,
            "PLAYER(3-BAR)",
            (max(4, px), max(25, py - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            (255, 180, 0),
            2,
        )
    for idx, (sx, sy, sw, sh) in enumerate(stats.get("summon_boxes", []), start=1):
        cv2.rectangle(vis, (sx - 3, sy - 3), (sx + sw + 3, sy + sh + 3), (0, 255, 0), 2)
        cv2.putText(
            vis,
            f"SUMMON #{idx}",
            (max(4, sx), max(25, sy - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            (0, 255, 0),
            2,
        )
    banner = (
        f"SUMMONS={stats.get('summon_count', 0)} | "
        f"PLAYER={stats.get('player_detected', False)}"
    )
    cv2.rectangle(vis, (10, 260), (430, 304), (20, 20, 20), -1)
    cv2.putText(vis, banner, (18, 290), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (0, 255, 128), 2)
    return vis


def detect_dpad_passable(
    image: np.ndarray,
    templates_dir: Optional[Path | str] = None,
) -> dict[str, bool]:
    """检测纪念碑房间左下角十字方向键 4 个箭头是否亮白（可通行）。

    结合高光像素计数与箭头形状模板匹配双重过滤，防止房间浅色地砖背景误触发。
    """
    img = ensure_720p(image)
    tpl_dir = Path(templates_dir) if templates_dir else None
    result: dict[str, bool] = {}

    for direction, (x, y, w, h) in DPAD_ROIS.items():
        patch = img[y : y + h, x : x + w]
        bright_mask = (patch[:, :, 0] > 185) & (patch[:, :, 1] > 175) & (patch[:, :, 2] > 185)
        bright_cnt = int(np.count_nonzero(bright_mask))
        is_passable = bright_cnt >= 600

        if is_passable and tpl_dir is not None:
            tpl_path = tpl_dir / f"dpad_{direction}.png"
            if tpl_path.exists():
                tpl = imread_utf8(tpl_path)
                if tpl is not None:
                    pad = 8
                    sx1, sy1 = max(0, x - pad), max(0, y - pad)
                    sx2, sy2 = min(720, x + w + pad), min(1280, y + h + pad)
                    search_area = img[sy1:sy2, sx1:sx2]
                    if (
                        search_area.shape[0] >= tpl.shape[0]
                        and search_area.shape[1] >= tpl.shape[1]
                    ):
                        res = cv2.matchTemplate(search_area, tpl, cv2.TM_CCOEFF_NORMED)
                        _, max_val, _, _ = cv2.minMaxLoc(res)
                        if max_val < 0.72:
                            is_passable = False

        result[direction] = is_passable

    return result


def detect_minimap_green_monsters(image: np.ndarray, *, full_panel=False) -> dict[str, Any]:
    """检测整层小地图界面中是否仍有带亮绿色描边的未打活动怪残留。"""
    img = ensure_720p(image)
    x0, y0, w0, h0 = 45, 480, 630, (653 if full_panel else 515)
    mm = img[y0 : y0 + h0, x0 : x0 + w0]

    b = mm[:, :, 0].astype(np.int32)
    g = mm[:, :, 1].astype(np.int32)
    r = mm[:, :, 2].astype(np.int32)

    green_edge = (g > 170) & ((g - r) > 80) & ((g - b) > 80)
    green_pixels = int(np.count_nonzero(green_edge))

    g_mask = (green_edge.astype(np.uint8)) * 255
    # 使用 28x28 椭圆核将同一只怪物四周的绿描边聚合成单个连通域
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (28, 28))
    dilated = cv2.dilate(g_mask, kernel)
    n_cc, _, stats, centroids = cv2.connectedComponentsWithStats(dilated)

    clusters: list[tuple[int, int]] = []
    for i in range(1, n_cc):
        if int(stats[i, cv2.CC_STAT_AREA]) >= 220:
            cx, cy = int(centroids[i][0]) + x0, int(centroids[i][1]) + y0
            clusters.append((cx, cy))

    # 合并同一只怪被描边缺口切开的邻近碎片，保证「怪物总数」与小地图图标数一致
    groups: list[list[tuple[int, int]]] = []
    for c in clusters:
        for grp in groups:
            gx = sum(p[0] for p in grp) / len(grp)
            gy = sum(p[1] for p in grp) / len(grp)
            if (gx - c[0]) ** 2 + (gy - c[1]) ** 2 <= MINIMAP_MONSTER_MERGE_PX**2:
                grp.append(c)
                break
        else:
            groups.append([c])
    clusters = [
        (int(round(sum(p[0] for p in grp) / len(grp))), int(round(sum(p[1] for p in grp) / len(grp))))
        for grp in groups
    ]

    has_remaining = (green_pixels >= 35) and (len(clusters) >= 1)
    return {
        "has_remaining": has_remaining,
        "green_pixels": green_pixels,
        "monster_count_est": len(clusters),
        "monster_centers": clusters,
    }


def parse_room_floor(texts: list[str]) -> Optional[tuple[int, int]]:
    """从顶部 OCR 文本列表中解析 (当前层数, 总层数)。

    兼容实机特殊衬线字体的常见误读：I/l/|/!/T -> 1、O -> 0（例如「房间 7 OF 12」被
    OCR 读成「房间7OFT2」），并在总层数与当前层数自相矛盾时按纪念碑固定 12 层纠正。
    """
    for raw in texts:
        cleaned = raw.strip().upper().replace(" ", "")
        if "房间" not in cleaned and "OF" not in cleaned and "0F" not in cleaned:
            continue
        # 剥离「房间」前缀
        idx = cleaned.find("房间")
        sub = cleaned[idx + 2 :] if idx >= 0 else cleaned
        # 统一把 0F 还原为 OF 以作为分隔符
        sub = sub.replace("0F", "OF")
        if "OF" not in sub:
            continue
        left, right = sub.split("OF", 1)

        def _norm_digits(s: str) -> Optional[int]:
            trans = (
                s.replace("I", "1")
                .replace("L", "1")
                .replace("|", "1")
                .replace("!", "1")
                .replace("O", "0")
                .replace("T", "1")
                .replace("Q", "0")
            )
            m = re.search(r"\d+", trans)
            if not m:
                return None
            # 「012」这类左侧补零读数按十进制还原
            return int(m.group(0).lstrip("0") or "0")

        cur_f = _norm_digits(left.replace("Ⅱ", "11"))
        tot_f = _norm_digits(right)
        if cur_f is None:
            continue
        if tot_f is None or not (1 <= tot_f <= 30) or tot_f < cur_f:
            # 总层数被读残（如 "OFT2"->2）时按纪念碑固定 12 层纠正
            tot_f = 12 if 1 <= cur_f <= 12 else tot_f
        if 1 <= cur_f <= 30 and tot_f is not None and 1 <= tot_f <= 30:
            return (cur_f, tot_f)
    return None


def select_best_chest(
    ocr_items: list[tuple[str, list[int] | tuple[int, int, int, int], float]],
    priority_keywords: Optional[list[str]] = None,
    *, offset_y: int = 0,
) -> dict[str, Any]:
    """根据「砥砺前行」左/中/右三个宝箱上方标题 OCR，优先华丽宝箱，再按以下顺序选择。

    优先级：
    1. 含「钥匙」
    2. 含「欧币」
    3. 含「材料」
    4. 以上均无 -> 直接选中间宝箱（middle）
    """
    priorities = ["华丽", *(priority_keywords if priority_keywords is not None else ["钥匙", "欧币", "材料"])]
    slots: dict[str, str] = {"left": "", "middle": "", "right": ""}

    for text, box, _score in ocr_items:
        x, y, w, h = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx = x + w / 2.0
        cy = y + h / 2.0
        # 宝箱标题位于 y ∈ [465, 575] 区间
        if not (465 <= cy - offset_y <= 575):
            continue
        if "宝箱" not in text and len(text.strip()) < 2:
            continue
        if cx < 255:
            slots["left"] += "".join(text.split())
        elif cx <= 465:
            slots["middle"] += "".join(text.split())
        else:
            slots["right"] += "".join(text.split())

    chosen_slot = "middle"
    matched_keyword = "兜底:中间"

    for kw in priorities:
        found = False
        for slot_name in ("left", "middle", "right"):
            if kw in slots[slot_name]:
                chosen_slot = slot_name
                matched_keyword = kw
                found = True
                break
        if found:
            break

    return {
        "slot": chosen_slot,
        "click_point": CHEST_CLICK_POINTS[chosen_slot],
        "matched_keyword": matched_keyword,
        "slot_titles": slots,
    }


def detect_selected_chest_slot(image: np.ndarray, offset_y: int = 0) -> str:
    """检测「砥砺前行」界面当前被高亮放大选中的宝箱槽位（left / middle / right）。

    被选中的宝箱标题变为亮白色（位于 y ∈ [495, 540]）且箱体边框高亮放大。
    """
    img = ensure_720p(image)
    ranges = {
        "left": (80, 245),
        "middle": (275, 445),
        "right": (475, 640),
    }
    best_slot = "left"
    best_score = -1
    for slot, (x1, x2) in ranges.items():
        # 检查标题区亮白像素 + 宝箱外框暖色高亮
        title_patch = img[495+offset_y:538+offset_y, x1:x2]
        white_cnt = int(
            np.count_nonzero(
                (title_patch[:, :, 0] > 200)
                & (title_patch[:, :, 1] > 200)
                & (title_patch[:, :, 2] > 200)
            )
        )
        box_patch = img[545+offset_y:705+offset_y, x1:x2]
        mean_v = float(np.mean(box_patch))
        score = white_cnt * 2 + mean_v
        if score > best_score:
            best_score = score
            best_slot = slot
    return best_slot


# ==================== 真实位移校验（NAV-1） ====================

_OPPOSITE_DIR: dict[str, str] = {
    "up": "down",
    "down": "up",
    "left": "right",
    "right": "left",
}


def imread_utf8(path: Path | str) -> Optional[np.ndarray]:
    """兼容 Windows 中文/Unicode 路径与空格的文件读取。

    `cv2.imread` 在中文路径下会**静默返回 None**（不抛异常），便携包一旦解压到
    `桌面`/`下载`/`D:\\游戏\\MaaAethric` 这类路径，全部模板匹配会瞬间失效。
    因此项目内禁止直接调用 cv2.imread / cv2.imwrite，统一走这里与 imwrite_utf8。
    """
    p = Path(path)
    if not p.exists():
        return None
    buf = np.fromfile(str(p), dtype=np.uint8)
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def imwrite_utf8(path: Path | str, image: np.ndarray) -> bool:
    """兼容 Windows 中文/Unicode 路径的图像落盘（cv2.imwrite 同样会静默失败）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(p.suffix or ".png", image)
    if not ok:
        return False
    buf.tofile(str(p))
    return True


def imread_unicode(path: Path | str) -> Optional[np.ndarray]:
    """兼容 Windows 中文/Unicode 路径与空格的文件读取（cv2.imread 在中文路径会静默失败）。"""
    return imread_utf8(path)


def build_scene_shift_mask() -> np.ndarray:
    """房间位移校验遮罩：1=参与比较的地形背景，0=固定 HUD / 方向键 / 角色自身区域。

    实机 720x1280 标定，排除项：
    - 顶部标题栏（房间 X OF 12 / 纪念碑名 / 右上小地图钮）
    - 底部 HUD（左下十字方向键、纪念碑/任务/图鉴/物品圆钮）
    - 左上头像 / 「离开」 / 「聊天」 图标列
    - 屏幕中央角色待机呼吸动画与点击波纹区
    """
    mask = np.zeros((1280, 720), np.uint8)
    mask[118:935, 24:700] = 1
    mask[118:340, 0:130] = 0
    mask[455:875, 230:520] = 0
    return mask


def scene_shift_mask() -> np.ndarray:
    """惰性构建并缓存位移校验遮罩。"""
    global _SCENE_SHIFT_MASK
    if _SCENE_SHIFT_MASK is None:
        _SCENE_SHIFT_MASK = build_scene_shift_mask()
    return _SCENE_SHIFT_MASK


def detect_background_shift(
    before: np.ndarray,
    after: np.ndarray,
    direction: Optional[str] = None,
) -> dict[str, Any]:
    """判断一次方向键点击后镜头是否真的平移了（真实跨格）还是撞墙原地未动。

    只统计遮罩后的地形背景：方向键高亮、角色呼吸动画、HUD 都被排除，
    因此「原地空转但整帧 diff 变大」不会再被误判为移动成功。

    判定：遮罩后有效背景变化率 >= SHIFT_MIN_RATIO 且（相位相关平移量 >=
    SHIFT_MIN_MAGNITUDE 或变化率 >= SHIFT_BIG_CHANGE_RATIO，后者覆盖整房间切换）。
    """
    a = ensure_720p(before)
    b = ensure_720p(after)
    if a.shape != b.shape:
        return {
            "moved": False,
            "reason": f"帧尺寸不一致 {a.shape} vs {b.shape}",
            "mask_ratio": 0.0,
            "raw_ratio": 0.0,
            "magnitude": 0.0,
            "response": 0.0,
            "axis_magnitude": 0.0,
        }

    mask = scene_shift_mask()
    diff = cv2.absdiff(a, b).max(axis=2)
    changed = (diff > 20) & (mask > 0)
    mask_pixels = int(np.count_nonzero(mask))
    mask_ratio = float(np.count_nonzero(changed)) / float(max(1, mask_pixels))
    raw_ratio = float(np.count_nonzero(diff > 20)) / float(diff.size)

    ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY).astype(np.float32)
    keep = mask > 0
    fill_a = float(ga[keep].mean())
    fill_b = float(gb[keep].mean())
    ma = np.where(keep, ga, fill_a).astype(np.float32)
    mb = np.where(keep, gb, fill_b).astype(np.float32)
    hann = cv2.createHanningWindow((720, 1280), cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(ma, mb, hann)
    magnitude = float(np.hypot(dx, dy))
    axis_magnitude = abs(dy) if direction in ("up", "down") else abs(dx)

    translated = magnitude >= SHIFT_MIN_MAGNITUDE and response >= SHIFT_MIN_RESPONSE
    big_change = mask_ratio >= SHIFT_BIG_CHANGE_RATIO
    moved = mask_ratio >= SHIFT_MIN_RATIO and (translated or big_change)
    if moved:
        reason = f"背景平移 mag={magnitude:.1f}px resp={response:.2f}"
    elif mask_ratio < SHIFT_MIN_RATIO:
        reason = f"遮罩后背景几乎静止 (mask_ratio={mask_ratio:.4f})"
    else:
        reason = f"变化率 {mask_ratio:.3f} 达标但无有效平移 (mag={magnitude:.1f}px resp={response:.2f})"

    return {
        "moved": moved,
        "reason": reason,
        "mask_ratio": mask_ratio,
        "raw_ratio": raw_ratio,
        "shift": (float(dx), float(dy)),
        "magnitude": magnitude,
        "axis_magnitude": float(axis_magnitude),
        "response": float(response),
    }


def render_shift_debug_image(
    before: np.ndarray,
    after: np.ndarray,
    direction: str,
    info: dict[str, Any],
) -> np.ndarray:
    """绘制位移校验调试图：遮罩区域描边 + 判定结论，供实机取证落盘。"""
    vis = ensure_720p(after).copy()
    mask = scene_shift_mask()
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(vis, contours, -1, (0, 200, 255), 2)
    diff = cv2.absdiff(ensure_720p(before), ensure_720p(after)).max(axis=2)
    heat = np.zeros_like(vis)
    heat[(diff > 20) & (mask > 0)] = (0, 0, 255)
    vis = cv2.addWeighted(vis, 1.0, heat, 0.45, 0)
    banner = (
        f"{direction}: moved={info['moved']} mask_ratio={info['mask_ratio']:.3f} "
        f"mag={info['magnitude']:.1f} resp={info['response']:.2f}"
    )
    cv2.rectangle(vis, (8, 268), (712, 312), (20, 20, 20), -1)
    cv2.putText(vis, banner, (16, 298), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (0, 255, 128), 2)
    return vis


# ==================== 小地图导航仪（NAV-2） ====================


def detect_minimap_player(
    image: np.ndarray,
    templates_dir: Optional[Path | str] = None,
    *, regular=False,
) -> dict[str, Any]:
    """在小地图面板内定位玩家头像，返回玩家站位坐标（面板像素坐标系）。"""
    img = ensure_720p(image)
    tpl = None
    if templates_dir is not None:
        tpl = imread_unicode(Path(templates_dir) / MINIMAP_PLAYER_TEMPLATE)
    if tpl is None:
        return {"player": None, "score": 0.0, "reason": f"缺少模板 {MINIMAP_PLAYER_TEMPLATE}"}

    # 先确认整层小地图真的打开（底部圆形 X），否则低阈值会在普通房间/大地图上误报玩家
    open_check = is_minimap_open(img, templates_dir)
    if not open_check["found"]:
        return {
            "player": None,
            "score": 0.0,
            "reason": f"非小地图画面 (关闭X命中={open_check['score']:.2f})，跳过玩家匹配",
        }

    x0, y0, w0, h0 = MINIMAP_PANEL_ROI
    panel = img[y0 : y0 + h0, x0 : x0 + w0]
    if panel.shape[0] < tpl.shape[0] or panel.shape[1] < tpl.shape[1]:
        return {"player": None, "score": 0.0, "reason": "小地图面板尺寸小于模板"}

    res = cv2.matchTemplate(panel, tpl, cv2.TM_CCOEFF_NORMED)
    if regular:
        # 半透明面板后方也能看到房间角色，归一化相似度可达 0.90。
        # 130 张回放中，暗影区域亮度第 95 百分位不超过 75，前景角色至少 189。
        th,tw = tpl.shape[:2]
        bright = cv2.boxFilter((panel>110).astype(np.float32),-1,(tw,th),anchor=(0,0))
        foreground = bright[:res.shape[0],:res.shape[1]].mean(axis=2) >= .05
        res[~foreground] = -1
    _, score, _, loc = cv2.minMaxLoc(res)
    if regular and score < .65:
        # 以斯拉 5、9 层怪物可能遮住角色上半身，石砖反而比头像更像。
        # 分别匹配脚部及带衣摆的下半身。仅当两者独立命中同一站位才改用脚部定位。
        def lower_body(rows):
            top = tpl.shape[0]-rows
            match = cv2.matchTemplate(panel[top:],tpl[top:],cv2.TM_CCOEFF_NORMED)
            match[~foreground] = -1
            _, value, _, point = cv2.minMaxLoc(match)
            return value,point
        feet,foot_xy = lower_body(14)
        lower,lower_xy = lower_body(19)
        if feet >= .74 and lower >= .76 and foot_xy == lower_xy:
            loc, score = foot_xy, min(feet,lower)
    if not player_score_accepted(float(score)):
        return {"player": None, "score": float(score), "reason": f"玩家模板命中过低 score={score:.3f}"}

    px = x0 + loc[0] + tpl.shape[1] // 2 + MINIMAP_PLAYER_OFFSET[0]
    py = y0 + loc[1] + tpl.shape[0] // 2 + MINIMAP_PLAYER_OFFSET[1]
    return {"player": (int(px), int(py)), "score": float(score), "reason": "ok"}


def player_score_accepted(score: float, threshold: float = MINIMAP_PLAYER_MIN_SCORE) -> bool:
    """玩家头像模板命中是否达标（阈值统一走 MINIMAP_PLAYER_MIN_SCORE，便于单测边界校验）。"""
    return float(score) >= float(threshold)


def compute_direction_priority(
    player_xy: tuple[int, int],
    target_xy: tuple[int, int],
) -> list[str]:
    """按「玩家 -> 目标」方位向量生成动态方向优先级（主轴优先，次轴次之）。"""
    dx = target_xy[0] - player_xy[0]
    dy = target_xy[1] - player_xy[1]
    horiz = "right" if dx >= 0 else "left"
    vert = "down" if dy >= 0 else "up"
    if abs(dx) >= abs(dy):
        return [horiz, vert, _OPPOSITE_DIR[vert], _OPPOSITE_DIR[horiz]]
    return [vert, horiz, _OPPOSITE_DIR[horiz], _OPPOSITE_DIR[vert]]


def find_template_in_roi(
    image: np.ndarray,
    templates_dir: Optional[Path | str],
    template_name: str,
    roi: tuple[int, int, int, int],
    threshold: float,
) -> dict[str, Any]:
    """在指定 ROI 内做单模板匹配，返回是否命中、得分与命中中心点。"""
    if templates_dir is None:
        return {"found": False, "score": 0.0, "pos": None, "reason": "未提供模板目录"}
    tpl = imread_unicode(Path(templates_dir) / template_name)
    if tpl is None:
        return {"found": False, "score": 0.0, "pos": None, "reason": f"缺少模板 {template_name}"}
    img = ensure_720p(image)
    x, y, w, h = roi
    area = img[y : y + h, x : x + w]
    if area.shape[0] < tpl.shape[0] or area.shape[1] < tpl.shape[1]:
        return {"found": False, "score": 0.0, "pos": None, "reason": "ROI 小于模板"}
    res = cv2.matchTemplate(area, tpl, cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(res)
    pos = (x + loc[0] + tpl.shape[1] // 2, y + loc[1] + tpl.shape[0] // 2)
    return {"found": float(score) >= threshold, "score": float(score), "pos": pos, "reason": "ok"}


def is_minimap_open(image: np.ndarray, templates_dir: Optional[Path | str] = None) -> dict[str, Any]:
    """判断整层小地图是否真的已打开（用底部圆形关闭 X 按钮做判据，避免误把大地图当小地图）。"""
    return find_template_in_roi(
        image, templates_dir, MINIMAP_CLOSE_TEMPLATE, MINIMAP_CLOSE_ROI, MINIMAP_CLOSE_MIN_SCORE
    )


def has_leave_confirm(image: np.ndarray, templates_dir: Optional[Path | str] = None) -> dict[str, Any]:
    """判断是否弹出了「离开纪念碑 / 你确定要离开该纪念碑吗？」二次确认框。"""
    return find_template_in_roi(
        image, templates_dir, LEAVE_CONFIRM_TEMPLATE, LEAVE_CONFIRM_ROI, LEAVE_CONFIRM_MIN_SCORE
    )


def detect_minimap_panel_bounds(image: np.ndarray) -> tuple[int, int, int, int]:
    """检测整层小地图半透明面板的实际内部有效框 (x, y, w, h)，自动截断面板底边框以下的暗色 HUD 圆钮。"""
    img = ensure_720p(image)
    x0, y0, w0, h0 = MINIMAP_PANEL_ROI
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)

    best_y = y0 + h0
    best_score = 0.0
    for y in range(945, min(1115, img.shape[0] - 3)):
        line = gray[y, 60:660]
        above = gray[y - 2, 60:660]
        below = gray[y + 2, 60:660]
        contrast = np.minimum(line - above, line - below)
        hit_ratio = float(np.mean(contrast >= 7.0))
        if hit_ratio >= 0.42:
            score = hit_ratio * float(np.percentile(contrast, 60))
            if score > best_score:
                best_score = score
                best_y = y

    return (x0 + 6, y0 + 6, w0 - 12, max(200, best_y - y0 - 12))


def _split_wide_neck_platform_mask(comp_mask: np.ndarray) -> list[np.ndarray]:
    """当左右两块独立石台因边缘窄颈轻微接触合并（宽度 >= 225px 且中部存在显著高度深谷）时沿窄颈切开。"""
    ys, xs = np.where(comp_mask > 0)
    if xs.size == 0:
        return []
    x1, x2 = int(xs.min()), int(xs.max())
    y1, y2 = int(ys.min()), int(ys.max())
    bw = x2 - x1 + 1

    if bw >= MINIMAP_WIDE_NECK_MIN_WIDTH:
        sub = comp_mask[y1 : y2 + 1, x1 : x2 + 1] > 0
        col_heights = sub.sum(axis=0).astype(np.float32)
        col_smooth = cv2.blur(col_heights.reshape(1, -1), (1, 7)).ravel()
        margin = int(bw * 0.22)
        if bw - 2 * margin > 20:
            mid_slice = col_smooth[margin : bw - margin]
            min_idx = int(np.argmin(mid_slice)) + margin
            valley = float(col_smooth[min_idx])
            left_peak = float(col_smooth[: min_idx - 10].max()) if min_idx > 10 else 0.0
            right_peak = float(col_smooth[min_idx + 10 :].max()) if (bw - min_idx) > 10 else 0.0
            if left_peak >= 80.0 and right_peak >= 80.0 and valley <= 0.58 * min(left_peak, right_peak):
                cut_x = x1 + min_idx
                m_left = comp_mask.copy()
                m_left[:, cut_x - 1 :] = 0
                m_right = comp_mask.copy()
                m_right[:, : cut_x + 2] = 0
                parts: list[np.ndarray] = []
                for part in (m_left, m_right):
                    if int(np.count_nonzero(part)) >= MINIMAP_PLATFORM_MIN_AREA:
                        parts.extend(_split_wide_neck_platform_mask(part))
                if len(parts) >= 2:
                    return parts

    return [comp_mask]


def bfs_platform_shortest_path(
    adjacency: dict[int, dict[str, int]],
    start_pid: Optional[int],
    target_pids: set[int],
    blocked_edges: Optional[set[tuple[int, str]]] = None,
    dir_order: tuple[str, ...] = DIR_ORDER_DEFAULT,
) -> tuple[Optional[int], list[int], list[str]]:
    """在石台连通图上执行 BFS，规划从 start_pid 到最近目标石台的最短跳转序列。

    返回 (命中的目标 platform_id, 经过的石台 ID 序列, 方向点击序列)。
    """
    if start_pid is None or not target_pids or start_pid not in adjacency:
        return None, [], []
    if start_pid in target_pids:
        return start_pid, [start_pid], []

    blocked = blocked_edges or set()
    order = tuple(dir_order) + tuple(d for d in DIR_ORDER_DEFAULT if d not in dir_order)
    queue: deque[tuple[int, list[int], list[str]]] = deque([(start_pid, [start_pid], [])])
    seen: set[int] = {start_pid}

    while queue:
        cur, pids, dirs = queue.popleft()
        nbrs = adjacency.get(cur, {})
        for d in order:
            if (cur, d) in blocked:
                continue
            nxt = nbrs.get(d)
            if nxt is None or nxt in seen:
                continue
            next_pids = pids + [nxt]
            next_dirs = dirs + [d]
            if nxt in target_pids:
                return nxt, next_pids, next_dirs
            seen.add(nxt)
            queue.append((nxt, next_pids, next_dirs))

    return None, [], []


def extract_minimap_platform_graph(
    image: np.ndarray,
    templates_dir: Optional[Path | str] = None,
    blocked_edges: Optional[set[tuple[int, str]]] = None,
    *,
    regular_policy=None,
    excluded_open_gates: Optional[list[tuple[int, int]]] = None,
) -> dict[str, Any]:
    """从小地图界面提取离散石台连通图、玩家/绿边怪石台映射及最短跳转 BFS 路径。

    步骤：
    1. 自动定界小地图半透明面板，基于暖棕石砖色域与高亮图标分割所有离散石台岛屿（典型 6~8 块）；
    2. 将玩家坐标映射到 player_platform_id，将全部绿边活动怪映射到各自的 monster_platform_id；
    3. 基于正交投影重叠与近邻间距构建四向石台邻接图（含多连通分量最近桥接与受阻边剔除）；
    4. 执行石台级 BFS 输出前往最近含绿边怪石台的最短跳转方向序列。
    """
    img = ensure_720p(image)
    px, py, pw, ph = detect_minimap_panel_bounds(img)
    roi = img[py : py + ph, px : px + pw]

    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    s, v = hsv[:, :, 1], hsv[:, :, 2]

    # 采样面板四角空白暗背景色作为自适应基准
    corners = np.concatenate(
        [
            roi[6:26, 6:26].reshape(-1, 3),
            roi[6:26, -26:-6].reshape(-1, 3),
            roi[-26:-6, 6:26].reshape(-1, 3),
            roi[-26:-6, -26:-6].reshape(-1, 3),
        ]
    )
    bg = np.median(corners, axis=0)

    # 暖棕石砖像素（兼顾阴影带暗砖） + 覆盖其上的玩家/怪物/宝箱高亮或高饱和像素
    warm_stone = ((r - b) >= 7) & (r >= int(bg[2] + 14)) & (g >= int(bg[1] + 10))
    bright_icon = (v >= 88) | ((s >= 75) & (v >= 50))
    raw_mask = ((warm_stone | bright_icon).astype(np.uint8)) * 255

    # 4x4 闭运算弥合石台内部 1~2px 砖缝，再填充石台内部拱门/怪物暗描边空洞
    closed = cv2.morphologyEx(raw_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (4, 4)))
    inv = cv2.bitwise_not(closed)
    nh, lh, sth, _ = cv2.connectedComponentsWithStats(inv)
    filled = closed.copy()
    for i in range(1, nh):
        hx, hy, hw, hh, harea = (
            int(sth[i, cv2.CC_STAT_LEFT]),
            int(sth[i, cv2.CC_STAT_TOP]),
            int(sth[i, cv2.CC_STAT_WIDTH]),
            int(sth[i, cv2.CC_STAT_HEIGHT]),
            int(sth[i, cv2.CC_STAT_AREA]),
        )
        if hx == 0 or hy == 0 or (hx + hw) >= pw or (hy + hh) >= ph:
            continue
        if harea <= 4000:
            filled[lh == i] = 255

    # 9x9 椭圆开运算滤除装饰碎浮石并剪断相邻石台边缘 1 块碎砖的偶然擦碰
    opened = cv2.morphologyEx(filled, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    n_cc, labels, stats, _ = cv2.connectedComponentsWithStats(opened)
    comp_masks: list[np.ndarray] = []
    for i in range(1, n_cc):
        if int(stats[i, cv2.CC_STAT_AREA]) < MINIMAP_PLATFORM_MIN_AREA:
            continue
        cm = ((labels == i).astype(np.uint8)) * 255
        comp_masks.extend(_split_wide_neck_platform_mask(cm))

    raw_platforms: list[dict[str, Any]] = []
    for cm in comp_masks:
        ys, xs = np.where(cm > 0)
        area = int(xs.size)
        if area < MINIMAP_PLATFORM_MIN_AREA:
            continue
        cx = int(round(float(xs.mean()))) + px
        cy = int(round(float(ys.mean()))) + py
        bx = int(xs.min()) + px
        by = int(ys.min()) + py
        bw = int(xs.max() - xs.min() + 1)
        bh = int(ys.max() - ys.min() + 1)
        raw_platforms.append(
            {
                "center": (cx, cy),
                "bbox": (bx, by, bw, bh),
                "area": area,
                "roi_mask": cm,
            }
        )

    # 按行带 (~115px) 从上到下、从左到右稳定编号 platform_id
    raw_platforms.sort(key=lambda item: (item["center"][1] // 115, item["center"][0]))
    platforms: list[dict[str, Any]] = []
    label_map = np.full((ph, pw), -1, dtype=np.int32)

    for pid, item in enumerate(raw_platforms):
        label_map[item["roi_mask"] > 0] = pid
        bx, by, bw, bh = item["bbox"]
        sub = img[by : by + bh, bx : bx + bw]
        sb, sg, sr = sub[:, :, 0].astype(np.int16), sub[:, :, 1].astype(np.int16), sub[:, :, 2].astype(np.int16)
        # 石拱门柱脚带有对称红花像素点（无怪空石台上 red_px 约 5~40，平地走廊为 0）
        red_arch_dots = int(np.count_nonzero((sr >= 110) & ((sr - sg) >= 35) & ((sr - sb) >= 35)))
        platforms.append(
            {
                "platform_id": pid,
                "center": item["center"],
                "bbox": item["bbox"],
                "area": item["area"],
                "has_arch_hint": 5 <= red_arch_dots <= 80,
            }
        )

    def _map_point_to_platform(pt: tuple[int, int]) -> Optional[int]:
        if not platforms:
            return None
        rx, ry = pt[0] - px, pt[1] - py
        if 0 <= rx < pw and 0 <= ry < ph and label_map[ry, rx] >= 0:
            return int(label_map[ry, rx])
        x1, x2 = max(0, rx - 16), min(pw, rx + 17)
        y1, y2 = max(0, ry - 16), min(ph, ry + 17)
        patch = label_map[y1:y2, x1:x2]
        valid = patch[patch >= 0]
        if valid.size > 0:
            vals, counts = np.unique(valid, return_counts=True)
            return int(vals[int(np.argmax(counts))])
        best_pid = 0
        best_cost = 1e18
        for pf in platforms:
            bx, by, bw, bh = pf["bbox"]
            dx = max(bx - pt[0], 0, pt[0] - (bx + bw))
            dy = max(by - pt[1], 0, pt[1] - (by + bh))
            cx, cy = pf["center"]
            cost = (dx * dx + dy * dy) * 100.0 + ((cx - pt[0]) ** 2 + (cy - pt[1]) ** 2) * 0.01
            if cost < best_cost:
                best_cost = cost
                best_pid = int(pf["platform_id"])
        return best_pid

    monsters_info = detect_minimap_green_monsters(img, full_panel=bool(regular_policy))
    player_info = detect_minimap_player(img, templates_dir, regular=bool(regular_policy))
    player_xy = player_info["player"]
    player_pid = _map_point_to_platform(player_xy) if player_xy is not None else None

    monsters_xy: list[tuple[int, int]] = list(monsters_info["monster_centers"])
    required_guard = None
    open_gates = []
    blocked_gates = []
    if regular_policy and player_xy is not None:
        from custom.regular import white_guardians, exits
        whites = white_guardians(img,player_xy,monsters_xy)
        if regular_policy == "all_monsters":
            monsters_xy.extend(whites)
        if not monsters_xy:
            open_gates, blocked_gates = exits(img,whites)
            # 修复记录（Antigravity / Gemini Helium, 2026-12-19）：
            # 瓦肯纪念碑第 3 层实机出现火盆拱门 P1 被 exits() 误判为空门，压制了 P0/P3 堵门守卫。
            # 这里按坐标排除已被实机核验确认无「开启之门」的假空门（跨重定位稳定，<=45px），
            # 当有效空门归零且仍有堵门守卫时，自动回退到原有的 required_guard 清剿流程。
            if excluded_open_gates:
                open_gates = [
                    pt
                    for pt in open_gates
                    if not any((pt[0] - ex) ** 2 + (pt[1] - ey) ** 2 <= 45 ** 2 for ex, ey in excluded_open_gates)
                ]
            if regular_policy == "minimap_green_monsters" and not open_gates and blocked_gates:
                required_guard = blocked_gates[0]
                monsters_xy.append(required_guard)
            if open_gates:
                gate_ids = {_map_point_to_platform(pt) for pt in open_gates}
                for platform in platforms:
                    platform["has_arch_hint"] = platform["platform_id"] in gate_ids
        monsters_info["has_remaining"] = bool(monsters_xy)
    monster_pids: list[int] = []
    platform_monsters: dict[int, list[tuple[int, int]]] = {}
    for mxy in monsters_xy:
        mpid = _map_point_to_platform(mxy)
        if mpid is not None:
            monster_pids.append(mpid)
            platform_monsters.setdefault(mpid, []).append(mxy)

    # 构建四向石台邻接图
    blocked = blocked_edges or set()
    adjacency: dict[int, dict[str, int]] = {pf["platform_id"]: {} for pf in platforms}
    edge_costs: dict[tuple[int, str], float] = {}

    def _try_add_edge(u: int, direction: str, v: int, cost: float) -> None:
        if (u, direction) in blocked:
            return
        if cost < edge_costs.get((u, direction), 1e18):
            edge_costs[(u, direction)] = cost
            adjacency[u][direction] = v

    for i in range(len(platforms)):
        xi, yi, wi, hi = platforms[i]["bbox"]
        cxi, cyi = platforms[i]["center"]
        for j in range(i + 1, len(platforms)):
            xj, yj, wj, hj = platforms[j]["bbox"]
            cxj, cyj = platforms[j]["center"]

            x_overlap = min(xi + wi, xj + wj) - max(xi, xj)
            y_overlap = min(yi + hi, yj + hj) - max(yi, yj)
            x_gap = max(0, -x_overlap)
            y_gap = max(0, -y_overlap)

            # 水平近邻：纵向投影重叠充足且横向间隙小，优先对齐正左右石台
            if y_overlap >= MINIMAP_ADJ_MIN_OVERLAP_PX and x_gap <= MINIMAP_ADJ_MAX_GAP_PX and abs(cxj - cxi) >= 45:
                cost = float(x_gap) + 0.70 * float(abs(cyj - cyi))
                if cxj > cxi:
                    _try_add_edge(i, "right", j, cost)
                    _try_add_edge(j, "left", i, cost)
                else:
                    _try_add_edge(i, "left", j, cost)
                    _try_add_edge(j, "right", i, cost)

            # 垂直近邻：横向投影重叠充足且纵向间隙小，优先对齐正上下石台
            if x_overlap >= MINIMAP_ADJ_MIN_OVERLAP_PX and y_gap <= MINIMAP_ADJ_MAX_GAP_PX and abs(cyj - cyi) >= 45:
                cost = float(y_gap) + 0.70 * float(abs(cxj - cxi))
                if cyj > cyi:
                    _try_add_edge(i, "down", j, cost)
                    _try_add_edge(j, "up", i, cost)
                else:
                    _try_add_edge(i, "up", j, cost)
                    _try_add_edge(j, "down", i, cost)

    # 第二级连通性桥接：若某斜角孤立石台无正交投影重叠，按最近外接框距离补齐桥接边
    if len(platforms) > 1:
        for _ in range(len(platforms)):
            comp_of: dict[int, int] = {}
            cid = 0
            for u in adjacency:
                if u in comp_of:
                    continue
                q: deque[int] = deque([u])
                comp_of[u] = cid
                while q:
                    cur = q.popleft()
                    for nxt in adjacency[cur].values():
                        if nxt not in comp_of:
                            comp_of[nxt] = cid
                            q.append(nxt)
                    for other, nbrs in adjacency.items():
                        if cur in nbrs.values() and other not in comp_of:
                            comp_of[other] = cid
                            q.append(other)
                cid += 1
            if cid <= 1:
                break

            best_pair: Optional[tuple[int, int]] = None
            best_dist = 1e18
            for i in range(len(platforms)):
                for j in range(i + 1, len(platforms)):
                    if comp_of.get(i) == comp_of.get(j):
                        continue
                    xi, yi, wi, hi = platforms[i]["bbox"]
                    xj, yj, wj, hj = platforms[j]["bbox"]
                    dx_g = max(0, max(xi, xj) - min(xi + wi, xj + wj))
                    dy_g = max(0, max(yi, yj) - min(yi + hi, yj + hj))
                    dist = float(np.hypot(dx_g, dy_g))
                    if dist < best_dist:
                        best_dist = dist
                        best_pair = (i, j)

            if best_pair is None or best_dist > MINIMAP_BRIDGE_MAX_GAP_PX:
                break
            u, v = best_pair
            dx = platforms[v]["center"][0] - platforms[u]["center"][0]
            dy = platforms[v]["center"][1] - platforms[u]["center"][1]
            cand_dirs = compute_direction_priority(platforms[u]["center"], platforms[v]["center"])
            bridged = False
            for d_uv in cand_dirs:
                d_vu = _OPPOSITE_DIR[d_uv]
                if d_uv not in adjacency[u] and (u, d_uv) not in blocked:
                    adjacency[u][d_uv] = v
                    bridged = True
                    if d_vu not in adjacency[v] and (v, d_vu) not in blocked:
                        adjacency[v][d_vu] = u
                    break
            if not bridged:
                break

    target_pid, bfs_pids, bfs_dirs = bfs_platform_shortest_path(
        adjacency=adjacency,
        start_pid=player_pid,
        target_pids=set(platform_monsters.keys()),
        blocked_edges=blocked,
    )

    return {
        "panel_rect": (px, py, pw, ph),
        "platforms": platforms,
        "platform_count": len(platforms),
        "adjacency": adjacency,
        "player": player_xy,
        "player_score": player_info["score"],
        "player_platform_id": player_pid,
        "monsters": monsters_xy,
        "required_guard": required_guard,
        "open_gates": open_gates,
        "blocked_gates": blocked_gates,
        "monster_count": len(monsters_xy),
        "monster_platform_ids": monster_pids,
        "platform_monsters": platform_monsters,
        "has_remaining": monsters_info["has_remaining"],
        "green_pixels": monsters_info["green_pixels"],
        "target_platform_id": target_pid,
        "bfs_path_pids": bfs_pids,
        "bfs_path_dirs": bfs_dirs,
    }


def parse_minimap_navigation(
    image: np.ndarray,
    templates_dir: Optional[Path | str] = None,
    blocked_edges: Optional[set[tuple[int, str]]] = None,
    *,
    regular_policy=None,
    excluded_open_gates: Optional[list[tuple[int, int]]] = None,
) -> dict[str, Any]:
    """解析小地图：离散石台连通图 + 玩家/绿边怪石台映射 + BFS 最短跳转路径 + 最近方位优先级。"""
    # 透传 excluded_open_gates（Antigravity / Gemini Helium, 2026-12-19），避免假空门反复压制堵门守卫。
    graph_info = extract_minimap_platform_graph(
        image,
        templates_dir,
        blocked_edges=blocked_edges,
        regular_policy=regular_policy,
        excluded_open_gates=excluded_open_gates,
    )
    monsters: list[tuple[int, int]] = graph_info["monsters"]
    player = graph_info["player"]

    nearest: Optional[tuple[int, int]] = None
    vector: Optional[tuple[int, int]] = None
    distance: Optional[float] = None
    priority: list[str] = list(DIR_ORDER_DEFAULT)
    if player is not None and monsters:
        nearest = min(monsters, key=lambda m: (m[0] - player[0]) ** 2 + (m[1] - player[1]) ** 2)
        vector = (nearest[0] - player[0], nearest[1] - player[1])
        distance = float(np.hypot(*vector))
        priority = compute_direction_priority(player, nearest)

    return {
        **graph_info,
        "nearest": nearest,
        "vector": vector,
        "distance": distance,
        "priority": priority,
    }


def render_minimap_navigation_debug(image: np.ndarray, nav: dict[str, Any]) -> np.ndarray:
    """绘制小地图石台连通图与 BFS 寻路调试图：石台框/编号、邻接边、玩家/绿边怪映射及最短跳转箭头链。"""
    vis = ensure_720p(image).copy()
    px, py, pw, ph = nav.get("panel_rect", MINIMAP_PANEL_ROI)
    cv2.rectangle(vis, (px, py), (px + pw, py + ph), (255, 190, 0), 2)

    platforms = nav.get("platforms", [])
    adjacency: dict[int, dict[str, int]] = nav.get("adjacency", {})
    centers: dict[int, tuple[int, int]] = {pf["platform_id"]: pf["center"] for pf in platforms}
    player_pid = nav.get("player_platform_id")
    plat_monsters: dict[int, list[tuple[int, int]]] = nav.get("platform_monsters", {})

    # 1. 绘制石台间四向邻接图连线
    drawn_pairs: set[tuple[int, int]] = set()
    for u, nbrs in adjacency.items():
        for _d, v in nbrs.items():
            pair = (min(u, v), max(u, v))
            if pair not in drawn_pairs and u in centers and v in centers:
                drawn_pairs.add(pair)
                cv2.line(vis, centers[u], centers[v], (175, 175, 175), 2)

    # 2. 绘制每块石台岛屿外接框、编号与质心
    for pf in platforms:
        pid = pf["platform_id"]
        bx, by, bw, bh = pf["bbox"]
        cx, cy = pf["center"]
        if pid == player_pid:
            color = (255, 0, 255)
        elif pid in plat_monsters:
            color = (0, 235, 0)
        else:
            color = (0, 200, 255)
        cv2.rectangle(vis, (bx, by), (bx + bw, by + bh), color, 2)
        cv2.circle(vis, (cx, cy), 4, color, -1)
        cv2.putText(
            vis,
            f"P{pid}",
            (bx + 5, by + 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.60,
            color,
            2,
        )

    # 3. 绘制 BFS 最短跳转路径箭头序列
    path_pids: list[int] = nav.get("bfs_path_pids", [])
    path_dirs: list[str] = nav.get("bfs_path_dirs", [])
    for k in range(len(path_pids) - 1):
        u, v = path_pids[k], path_pids[k + 1]
        if u in centers and v in centers:
            cv2.arrowedLine(vis, centers[u], centers[v], (0, 215, 255), 3, tipLength=0.22)
            mx = (centers[u][0] + centers[v][0]) // 2
            my = (centers[u][1] + centers[v][1]) // 2
            step_label = f"{k + 1}:{path_dirs[k]}" if k < len(path_dirs) else str(k + 1)
            cv2.putText(vis, step_label, (mx - 18, my - 6), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (0, 255, 255), 2)

    # 4. 绘制绿边活动怪与玩家精确位置
    for mx, my in nav.get("monsters", []):
        cv2.circle(vis, (mx, my), 12, (0, 255, 0), 2)
    player = nav.get("player")
    if player is not None:
        cv2.circle(vis, player, 15, (255, 0, 255), 2)
        cv2.putText(
            vis,
            f"PLAYER(P{player_pid})",
            (max(8, player[0] - 42), max(25, player[1] - 20)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            (255, 0, 255),
            2,
        )

    banner1 = (
        f"platforms={len(platforms)} player=P{player_pid}{player} | "
        f"monsters={nav.get('monster_count')}@{sorted(plat_monsters.keys())}"
    )
    banner2 = (
        f"BFS: P{player_pid}->P{nav.get('target_platform_id')} "
        f"pids={path_pids} dirs={path_dirs}"
    )
    cv2.rectangle(vis, (6, 236), (714, 302), (20, 20, 20), -1)
    cv2.putText(vis, banner1, (12, 262), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (0, 255, 128), 1)
    cv2.putText(vis, banner2, (12, 290), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (0, 225, 255), 1)
    return vis

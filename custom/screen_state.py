"""画面识别、楼层校验和退塔。"""
from __future__ import annotations

import cv2
import numpy as np
import time
from maa.context import Context
from maa.controller import Controller
from maa.custom_recognition import CustomRecognition
from pathlib import Path
from typing import Any, Callable, Optional
from custom.rules import DAILY_REWARD_TITLE, EVENT_MONUMENT_FLOORS, VICTORY_WORDS, ROOM_WORD, LEAVE_YES_ROI
from custom.modals import button_point, defeat_text, compact
from custom.runtime import RuntimeHub, parse_json_param, run_ocr_items
from custom.vision_utils import (
    ensure_720p,
    has_leave_confirm,
    imread_utf8,
    imwrite_utf8,
    parse_room_floor,
    save_image_unicode,
)


WORLD_MAP_KEYWORDS: tuple[str, ...] = (
    "旅行至此",
    "城镇",
    "地牢",
    "竞技场",
    "HOUSE",
    "纪念碑公会",
    "沙丘",
    "沙漠",
    "苏顿",
    "守望者之墓",
)


def _match_close_x_detail(
    image: np.ndarray, templates_dir: Path
) -> tuple[Optional[tuple[int, int]], float]:
    """使用圆钮内部核心区 (剔除外围四角地形/雪地背景透色影响) 匹配底部圆形 X 关闭按钮。"""
    img = ensure_720p(image)
    tpl_x = imread_utf8(templates_dir / "btn_close_x.png")
    if tpl_x is None:
        return None, 0.0

    # 收敛到底部中央圆钮带 [1110:1265, 290:430]，避免扫到两侧无关 UI
    x0, y0 = 290, 1110
    roi = img[y0:1265, x0:430]

    # 裁剪中心 56% 区域 (50x50 严格位于圆钮内部，四角零外部背景像素，实测雪地世界地图得分 0.9967)
    th, tw = tpl_x.shape[:2]
    iy1, iy2 = int(th * 0.22), int(th * 0.78)
    ix1, ix2 = int(tw * 0.22), int(tw * 0.78)
    inner_x = tpl_x[iy1:iy2, ix1:ix2]

    _, in_v, _, in_l = cv2.minMaxLoc(cv2.matchTemplate(roi, inner_x, cv2.TM_CCOEFF_NORMED))
    _, full_v, _, full_l = cv2.minMaxLoc(cv2.matchTemplate(roi, tpl_x, cv2.TM_CCOEFF_NORMED))

    if in_v >= 0.72:
        cx = x0 + in_l[0] + inner_x.shape[1] // 2
        cy = max(1190, y0 + in_l[1] + inner_x.shape[0] // 2)
        return (int(cx), int(cy)), float(in_v)
    if full_v >= 0.72:
        cx = x0 + full_l[0] + tw // 2
        cy = max(1190, y0 + full_l[1] + th // 2)
        return (int(cx), int(cy)), float(full_v)
    return None, float(max(in_v, full_v))


def find_close_x_button(image: np.ndarray, templates_dir: Path) -> Optional[tuple[int, int]]:
    """检测画面底部是否存在圆形 X 关闭按钮 (359, 1195 附近)，若存在返回点击中心。"""
    pt, _ = _match_close_x_detail(image, templates_dir)
    return pt


def has_leave_room_button(
    image: np.ndarray, templates_dir: Path | str, threshold: float = 0.72
) -> bool:
    """检测左上角纪念碑关卡专属「离开」圆钮是否存在（用于确认确实已进入关卡内部）。"""
    img = ensure_720p(image)
    tpl = imread_utf8(Path(templates_dir) / "btn_leave_room.png")
    if tpl is None:
        return False
    _, v, _, _ = cv2.minMaxLoc(cv2.matchTemplate(img[95:210, 5:110], tpl, cv2.TM_CCOEFF_NORMED))
    return v >= threshold


# v1.1.3 退塔二次确认框：模板 leave_confirm_yes.png 对弹窗版面绑得太死，实机 13 层退塔时
# 弹窗明明已经弹出却一次都没命中，脚本只会在被弹窗遮住的 (53,148) 上空点。补 OCR 兜底。
LEAVE_ROOM_BUTTON_PT: tuple[int, int] = (53, 148)


LEAVE_CONFIRM_TITLE_HINTS: tuple[str, ...] = ("离开纪念碑", "确定要离开", "离开该纪念碑")


LEAVE_CONFIRM_YES_HINTS: tuple[str, ...] = ("确认", "确定", "是")


LEAVE_CONFIRM_NO_HINTS: tuple[str, ...] = ("取消", "否", "返回")


LEAVE_CONFIRM_OCR_Y_MIN = LEAVE_YES_ROI[1]


def texts_hint_leave_confirm(texts: list[str]) -> bool:
    """纯文本判定：当前画面是否为退塔二次确认框（标题带「离开纪念碑」+ 确认/取消按钮）。"""
    cleaned = [t.strip() for t in texts]
    joined = " ".join(cleaned)
    if "纪念碑攻略完成" in joined:
        return False
    if not any(k in joined for k in LEAVE_CONFIRM_TITLE_HINTS):
        return False
    if any(k in joined for k in ("确认", "确定", "取消")):
        return True
    return any(t in ("是", "否", "好") for t in cleaned)


def find_leave_confirm_click_point(
    items: list[tuple[str, list[int], float]]
) -> Optional[tuple[int, int]]:
    """从全屏 OCR 结果里挑出退塔二次确认框的「确认」按钮中心点；找不到返回 None。

    只在画面确实带「离开纪念碑 / 确定要离开」标题时启用，且排除「取消 / 否 / 返回」，
    免得在通关结算页（同样有「离开纪念碑」按钮，但没有确认/取消按钮）上乱点。
    """
    if not texts_hint_leave_confirm([t for t, _, _ in items]):
        return None
    best: Optional[list[int]] = None
    for t, b, _ in items:
        txt = t.strip().replace(" ", "")
        if not txt or any(no in txt for no in LEAVE_CONFIRM_NO_HINTS):
            continue
        if txt.strip("!！。") not in LEAVE_CONFIRM_YES_HINTS:
            continue
        if b[1] < LEAVE_CONFIRM_OCR_Y_MIN:
            continue
        if best is None or b[0] > best[0]:
            best = b
    if best is None:
        return None
    return (int(best[0] + best[2] / 2), int(best[1] + best[3] / 2))


def find_map_locate_button(
    image: np.ndarray, templates_dir: Path
) -> tuple[Optional[tuple[int, int]], float]:
    """检测世界地图右下专属「◇」定位圆钮 (559, 1197 附近)，使用圆内无外角模板免疫背景透色。"""
    img = ensure_720p(image)
    tpl_loc = imread_utf8(templates_dir / "btn_map_locate.png")
    if tpl_loc is None:
        return None, 0.0
    x0, y0 = 495, 1125
    roi = img[y0:1265, x0:625]
    _, max_v, _, max_l = cv2.minMaxLoc(cv2.matchTemplate(roi, tpl_loc, cv2.TM_CCOEFF_NORMED))
    if max_v >= 0.72:
        cx = x0 + max_l[0] + tpl_loc.shape[1] // 2
        cy = y0 + max_l[1] + tpl_loc.shape[0] // 2
        return (int(cx), int(cy)), float(max_v)
    return None, float(max_v)


def detect_world_map_ui(
    image: np.ndarray,
    templates_dir: Path,
    ocr_texts: Optional[list[str]] = None,
) -> dict[str, Any]:
    """统一判定「世界地图是否已打开」（供 classify_screen_state / ScreenGuard / TravelToMonumentAct 共用）。

    联合底部圆内 X 按钮、右下圆内「◇」定位按钮、底部「旅行至此」按钮及世界地图地标 OCR 综合判定，
    彻底解决雪地/亮色地形透色导致单模板漏检的问题。
    """
    img = ensure_720p(image)
    texts = ocr_texts or []
    joined = " ".join(texts)

    # 排除其他同样带有底部 X 的非世界地图弹窗
    non_map_modals = (
        "日常活动",
        "槽位",
        "以默认模式进入",
        "砥砺前行",
        "房间攻略完成",
        "长按进入战斗",
        "击败头目以攻略",
        "结束于",
        "找到游戏部分数据和教学",
        "地图选项",
    )
    if any(k in joined for k in non_map_modals):
        return {
            "is_open": False,
            "sub_state": "excluded_modal",
            "close_pt": None,
            "locate_pt": None,
            "x_score": 0.0,
            "locate_score": 0.0,
        }

    close_pt, x_score = _match_close_x_detail(img, templates_dir)
    loc_pt, loc_score = find_map_locate_button(img, templates_dir)

    travel_score = 0.0
    tpl_travel = imread_utf8(templates_dir / "btn_travel_here.png")
    if tpl_travel is not None:
        _, tv, _, _ = cv2.minMaxLoc(
            cv2.matchTemplate(img[880:1140, 140:580], tpl_travel, cv2.TM_CCOEFF_NORMED)
        )
        travel_score = float(tv)

    has_landmark_ocr = any(k in joined for k in WORLD_MAP_KEYWORDS)
    is_open = False
    sub_state = "closed"

    if travel_score >= 0.78 or "旅行至此" in joined:
        is_open = True
        sub_state = "pin_selected"
    elif loc_score >= 0.72 and (close_pt is not None or x_score >= 0.60):
        is_open = True
        sub_state = "browsing"
    elif close_pt is not None and (loc_score >= 0.60 or has_landmark_ocr):
        is_open = True
        sub_state = "browsing_ocr"
    elif loc_score >= 0.78 and has_landmark_ocr:
        is_open = True
        sub_state = "browsing_loc"

    return {
        "is_open": is_open,
        "sub_state": sub_state,
        "close_pt": (close_pt or (359, 1195)) if is_open else close_pt,
        "locate_pt": (loc_pt or (559, 1197)) if is_open else loc_pt,
        "x_score": round(x_score, 4),
        "locate_score": round(loc_score, 4),
    }


def is_clean_overworld_image(image: np.ndarray, templates_dir: Path) -> bool:
    """防乱点核心校验：确认当前画面确实处于无遮挡的大地图界面（而非纪念碑房间、战斗或二级菜单）。"""
    img = ensure_720p(image)
    # 1. 不得存在底部圆形 X 弹窗
    if find_close_x_button(img, templates_dir) is not None:
        return False
    # 2. 左上角不得存在纪念碑房间内的「离开」按钮
    tpl_leave = imread_utf8(templates_dir / "btn_leave_room.png")
    if tpl_leave is not None:
        roi_lv = img[95:210, 5:110]
        _, lv_v, _, _ = cv2.minMaxLoc(cv2.matchTemplate(roi_lv, tpl_leave, cv2.TM_CCOEFF_NORMED))
        if lv_v >= 0.75:
            return False
    # 3. 右下角必须存在大地图「地图」圆钮
    tpl_map = imread_utf8(templates_dir / "btn_world_map.png")
    if tpl_map is not None:
        roi_mp = img[1110:1265, 575:715]
        _, mp_v, _, _ = cv2.minMaxLoc(cv2.matchTemplate(roi_mp, tpl_map, cv2.TM_CCOEFF_NORMED))
        return mp_v >= 0.70
    return False


PRESS_TO_FIGHT_HINT = "长按进入战斗"


def find_press_to_fight_button(
    context: Context, image: np.ndarray
) -> Optional[tuple[int, int, int, int]]:
    """全屏 OCR 定位通用「长按进入战斗」确认按钮（红色最终头目与绿色门之守护者共用，不绑死按钮颜色）。

    返回 (x, y, w, h)；未命中返回 None。大地图进门双选项弹窗的粉色「长按进入」不含「战斗」字样，不会被误命中。
    """
    items = run_ocr_items(context, image, roi=(0, 0, 720, 1280))
    norms = [t.replace(" ", "") for t, _, _ in items]

    # 1. 「长按进入战斗」整段命中：最可靠，红色最终头目与绿色门之守护者都走这条
    for t, b, _ in items:
        if PRESS_TO_FIGHT_HINT in t.replace(" ", ""):
            return (int(b[0]), int(b[1]), int(b[2]), int(b[3]))

    # 2. 大地图进门双选项弹窗（含「以默认模式进入」）不参与拆行兜底，避免误长按
    if any("以默认模式进入" in n for n in norms):
        return None

    # 3. 兜底：OCR 把按钮文字拆成「长按进入」+ 同行「战斗」两段
    fight_centers = [b[1] + b[3] / 2.0 for t, b, _ in items if "战斗" in t.replace(" ", "")]
    candidates: list[list[int]] = [
        b
        for t, b, _ in items
        if "长按进入" in t.replace(" ", "")
        and any(abs(b[1] + b[3] / 2.0 - cy) <= 80 for cy in fight_centers)
    ]
    if not candidates:
        return None
    best = max(candidates, key=lambda b: int(b[2]) * int(b[3]))
    return (int(best[0]), int(best[1]), int(best[2]), int(best[3]))


def texts_hint_press_to_fight(texts: list[str]) -> bool:
    """分类器用的纯文本判定：当前画面是否为「长按进入战斗」通用确认页。"""
    return any(PRESS_TO_FIGHT_HINT in t.replace(" ", "") for t in texts)


# 第 1 层独有的四条之路标签关键词（只有真正处在选路房间才会同时出现）
FLOOR1_PATH_KEYWORDS: tuple[str, ...] = ("之路", "野兽", "战士", "法师", "盗贼")


# 普通层 / 过层才有的地标标签：出现即说明不可能是第 1 层选路房间
NORMAL_FLOOR_MARKERS: tuple[str, ...] = ("镇守者", "开启之门")


def floor1_evidence(texts: list[str]) -> tuple[bool, bool]:
    """返回 (是否含之路标签, 是否含镇守者/开启之门等地标标签)。"""
    joined = " ".join(texts)
    has_path = any(k in joined for k in FLOOR1_PATH_KEYWORDS)
    has_normal_marker = any(k in joined for k in NORMAL_FLOOR_MARKERS)
    return has_path, has_normal_marker


def correct_room1_misread(cur_f: int, tot_f: int, texts: list[str], known_floor: int = 0) -> int:
    """纠正 OCR 把「房间 11 OF 12」漏读成「房间 1 OF 12」。

    只有「画面确实带之路标签且没有镇守者/开启之门」才允许判为第 1 层；
    否则优先用已知当前层（known_floor>=2）纠正，退而按「头目层-1」处理。
    ITEM-008：总层数不再写死 12（普通纪念碑是 13 层），一律按传入的 tot_f 推算。
    """
    if cur_f != 1 or tot_f < 2:
        return cur_f
    has_path, has_normal_marker = floor1_evidence(texts)
    if has_path and not has_normal_marker:
        return 1
    if known_floor >= 2:
        return known_floor
    if has_normal_marker:
        return max(2, tot_f - 1)
    return cur_f


# ===== 大跨度跳层防抖（v1.1.1，2026-12-12 实机日志）=====
# 某一帧把「房间 3 OF 12」读成 11，单调递增护栏会把已知层抬到 11；之后所有正常的 3 都被
# 判成「回退」拒掉，整座碑从此永久锁死在 11 层（实机在 3 层空转 5 分钟）。正常爬塔只会 +1，
# 因此向上跳 >= 3 层必须连续 2 帧同值且持续 0.8s 才采信；低读数也要连续 3 帧同值才认，
# 让被毒化的层号能在几秒内自愈，而不是锁死整局。
FLOOR_JUMP_DEBOUNCE_STEP: int = 3


FLOOR_JUMP_CONFIRM_FRAMES: int = 2


FLOOR_JUMP_CONFIRM_SEC: float = 0.8


FLOOR_REVERT_CONFIRM_FRAMES: int = 3


FLOOR_REVERT_CONFIRM_SEC: float = 1.5


def is_wrong_monument_mode(total_floors: int, expected_floors: int = EVENT_MONUMENT_FLOORS) -> bool:
    """进图后判定层数与当前模式是否相符（不等于 expected_floors 即判为进错模式）。

    双向校验：只用 `>` 在「13 层模式误进 12 层活动碑」时拦不住；层数读不出来（<=0）时放行，
    避免 OCR 抖动把正常进图误杀。
    """
    try:
        tot = int(total_floors)
    except (TypeError, ValueError):
        return False
    if tot <= 0:
        return False
    return tot != int(expected_floors)


def apply_monotonic_floor_guard(
    cur_f: int,
    tot_f: int,
    known_floor: int,
    jump_seen_frames: int = 0,
    jump_seen_secs: float = 0.0,
) -> tuple[int, bool]:
    """楼层单调递增护栏：同一座碑内不允许读回更小的层号（OCR 漏读会掉回 1 层导致空转）。

    返回 (采用层号, 是否触发护栏)。jump_seen_frames / jump_seen_secs 是「本帧这个读数已经
    连续出现多少帧、持续多少秒」，由 RuntimeHub.note_floor_reading() 提供；离线单测可直接传。
    v1.1.1：向上跳 >= 3 层与向下回退都要连续帧确认，单帧误读不再能改写已知层。
    """
    if known_floor < 2 or known_floor > tot_f:
        return cur_f, False
    if cur_f < known_floor:
        # 读数比已知层低：默认判漏读并保持已知层。只有同一低值连续多帧同值才认「真在低层」，
        # 否则一旦被单帧误读毒化，后面所有正确的层号都会被永久拒掉。1 层有「之路」证据兜底，
        # 这里不接管 1 层（避免把「掉回 1 层」的老问题放回来）。
        if (
            cur_f >= 2
            and jump_seen_frames >= FLOOR_REVERT_CONFIRM_FRAMES
            and jump_seen_secs >= FLOOR_REVERT_CONFIRM_SEC
        ):
            return cur_f, False
        return known_floor, True
    if cur_f - known_floor >= FLOOR_JUMP_DEBOUNCE_STEP:
        # 向上大跨度跳层：正常爬塔只会 +1，先按已知层保持，连续 2 帧同值才采信
        if (
            jump_seen_frames >= FLOOR_JUMP_CONFIRM_FRAMES
            and jump_seen_secs >= FLOOR_JUMP_CONFIRM_SEC
        ):
            return cur_f, False
        return known_floor, True
    return cur_f, False


def apply_total_floors_lock(tot_f: int, locked_total: int, known_floor: int) -> tuple[int, bool]:
    """总层数锁定：同一座碑内一旦确认了总层数，训练中途 OCR 再读成别的数字（13→12）不采信。"""
    if known_floor > 0 and locked_total >= 2 and tot_f != locked_total:
        return locked_total, True
    return tot_f, False


def classify_screen_state(
    image: np.ndarray,
    ocr_items: list[tuple[str, list[int], float]],
    templates_dir: Path,
) -> dict[str, Any]:
    """开机画面自检与运行时界面分类器。

    返回 {"screen": str, "sub_state": str, "floor": Optional[tuple[int,int]], "texts": list[str]}
    screen 取值：
      - "combat"         : 战斗指令界面 / 战斗胜利结算 / 战败界面
      - "monument_room"  : 已在纪念碑房间内 (1~12层 / 砥砺前行选箱 / 房间攻略完成 / 头目确认 / 纪念碑攻略完成 / 层内小地图)
      - "daily_modal"    : 日常活动槽位列表弹窗
      - "monument_modal" : 大地图点开纪念碑后的进门双选项弹窗
      - "world_map"      : 大地图打开的世界地图寻路界面
      - "other_modal"    : 图鉴 / 地图选项 / 任务 / 物品等非预期遮挡界面
      - "overworld"      : 干净的大地图主画面
      - "unknown"        : 无法识别的异常界面
    """
    img = ensure_720p(image)
    texts = [t.strip() for t, _, _ in ocr_items if t.strip()]
    joined = " ".join(texts)

    # 结算页透出的战斗面板不能优先，落败页也可能显示战利品。
    if defeat_text(joined):
        return {"screen": "combat", "sub_state": "defeat", "floor": None, "texts": texts}
    if ROOM_WORD in compact(joined):
        return {"screen": "monument_room", "sub_state": "room_complete", "floor": None, "texts": texts}
    if DAILY_REWARD_TITLE in compact(joined):
        pt = button_point("continue", ocr_items, img, None)
        if pt and "获得战利品" in compact(joined) and not any(k in joined for k in ("购买", "支付", "确认")):
            return {"screen": "daily_reward", "sub_state": "claimed", "floor": None,
                    "texts": texts, "close_pt": pt}
        return {"screen": "unknown", "sub_state": "daily_reward", "floor": None, "texts": texts}
    bottom_combat_hits = sum(
        1
        for t, b, _ in ocr_items
        if b[1] >= 890 and any(k in t for k in ("攻击", "法术", "逃跑", "堡垒"))
    )
    if bottom_combat_hits >= 2:
        return {"screen": "combat", "sub_state": "in_battle", "floor": None, "texts": texts}
    # 普通怪结算显示「胜利!」，门之守护者/头目结算显示「击倒头目!」，爆稀有红装/升级时标题替换为「已获苦难装备!」等但必带「获得战利品」
    if (
        any("获得战利品" in t for t in texts)
        or any(any(k in t for k in VICTORY_WORDS) for t in texts)
    ) and any(("获得战利品" in t or "继续" in t) for t in texts):
        return {"screen": "combat", "sub_state": "victory", "floor": None, "texts": texts}

    # 2. 日常活动槽位界面（需优先于层内小地图判断，因两者都含「结束于」和「房间」）
    if any("日常活动" in t for t in texts) or any("槽位" in t for t in texts):
        return {"screen": "daily_modal", "sub_state": "slots", "floor": None, "texts": texts}

    # 3. 关卡内「长按进入战斗」通用确认页（红色最终头目 / 绿色门之守护者同款，必须先于进门双选项判定）
    if texts_hint_press_to_fight(texts):
        return {"screen": "monument_room", "sub_state": "press_to_fight", "floor": None, "texts": texts}

    # 4. 纪念碑进门双选项弹窗（必须带「以默认模式进入」，或带「大纪念碑」且没有任何「长按进入」按钮）
    if any("以默认模式进入" in t for t in texts) or (
        any("大纪念碑" in t for t in texts)
        and not any("长按进入" in t for t in texts)
        and find_close_x_button(img, templates_dir) is not None
    ):
        return {"screen": "monument_modal", "sub_state": "entry_cards", "floor": None, "texts": texts}

    # 4.5 退塔二次确认框必须排在通关页之前：两者都带「离开纪念碑」字样，旧实现把弹窗
    # 误判成 monument_room:monument_complete，ScreenGuard 于是把它当成「已在关卡内」交回
    # 断点续打接管，退塔永远退不出去（v1.1.3 实机 13 层死循环的直接原因）。
    if texts_hint_leave_confirm(texts):
        return {"screen": "monument_room", "sub_state": "leave_confirm", "floor": None, "texts": texts}

    # 5. 纪念碑关卡内部（含各层房间、过层选箱、结算弹窗、层内小地图）
    if any("纪念碑攻略完成" in t or "离开纪念碑" in t for t in texts):
        return {"screen": "monument_room", "sub_state": "monument_complete", "floor": parse_room_floor([t for t,b,_ in ocr_items if b[1]<=160]), "texts": texts}
    if any("击败头目以攻略" in t for t in texts):
        return {"screen": "monument_room", "sub_state": "boss_confirm", "floor": parse_room_floor([t for t,b,_ in ocr_items if b[1]<=160]), "texts": texts}
    if any("砥砺前行" in t for t in texts):
        return {"screen": "monument_room", "sub_state": "chest_select", "floor": None, "texts": texts}

    top_texts = [t for t, b, _ in ocr_items if b[1] <= 160]
    parsed_floor = parse_room_floor(top_texts)
    # 层内小地图已打开（存在「结束于」+「房间 X」+ 底部关闭 X，且非日常活动）
    if (
        any("结束于" in t for t in texts)
        and any("房间" in t for t in texts)
        and find_close_x_button(img, templates_dir) is not None
    ):
        return {"screen": "monument_room", "sub_state": "minimap_open", "floor": parsed_floor, "texts": texts}

    if parsed_floor is not None:
        cur_f, tot_f = parsed_floor
        fixed = correct_room1_misread(cur_f, tot_f, texts)
        if fixed != cur_f:
            print(
                f"[ScreenDetector] OCR 读到「房间 {cur_f} OF {tot_f}」但画面无语之路标签、"
                f"含镇守者/开启之门等地标 -> 纠正为「房间 {fixed} OF {tot_f}」。"
            )
            parsed_floor = (fixed, tot_f)
        return {"screen": "monument_room", "sub_state": "active_floor", "floor": parsed_floor, "texts": texts}

    # 左上角离开按钮 + 右下纪念碑小地图按钮模板兜底
    tpl_leave = imread_utf8(templates_dir / "btn_leave_room.png")
    tpl_mm = imread_utf8(templates_dir / "btn_minimap.png")
    if tpl_leave is not None and tpl_mm is not None:
        _, lv_v, _, _ = cv2.minMaxLoc(cv2.matchTemplate(img[95:210, 5:110], tpl_leave, cv2.TM_CCOEFF_NORMED))
        _, mm_v, _, _ = cv2.minMaxLoc(cv2.matchTemplate(img[995:1140, 345:485], tpl_mm, cv2.TM_CCOEFF_NORMED))
        if lv_v >= 0.78 and mm_v >= 0.75:
            return {"screen": "monument_room", "sub_state": "active_floor_tpl", "floor": None, "texts": texts}

    # 5. 世界地图界面（统一走 detect_world_map_ui 联合底部圆内 X + 右侧 ◇ 定位圆钮 + 地标 OCR）与二级遮挡菜单
    if any(
        ("图鉴" in t and b[1] < 100) or "找到游戏部分数据和教学" in t or "地图选项" in t
        for t, b, _ in ocr_items
    ):
        return {"screen": "other_modal", "sub_state": "codex_or_options", "floor": None, "texts": texts}

    wm_ui = detect_world_map_ui(img, templates_dir, texts)
    if wm_ui["is_open"]:
        return {
            "screen": "world_map",
            "sub_state": wm_ui["sub_state"],
            "floor": None,
            "texts": texts,
            "close_pt": wm_ui["close_pt"],
            "locate_pt": wm_ui["locate_pt"],
        }

    # 6. 干净的大地图或其他带底部 X 的普通弹窗
    close_pt = find_close_x_button(img, templates_dir)
    if is_clean_overworld_image(img, templates_dir):
        return {"screen": "overworld", "sub_state": "clean", "floor": None, "texts": texts}
    if close_pt is not None:
        return {
            "screen": "other_modal",
            "sub_state": "modal_with_x",
            "floor": None,
            "texts": texts,
            "close_pt": close_pt,
        }

    if any("地图" == t for t, b, _ in ocr_items if b[1] > 1150) and any(
        ("任务" in t or "物品" in t) for t, b, _ in ocr_items if b[1] > 1150
    ):
        return {"screen": "overworld", "sub_state": "ocr_confirmed", "floor": None, "texts": texts}

    return {"screen": "unknown", "sub_state": "unrecognized", "floor": None, "texts": texts}


def is_active_combat_command_panel(
    image: np.ndarray,
    ocr_btns: list[tuple[str, list[int], float]],
    templates_dir: Optional[Path] = None,
) -> bool:
    """严格判定当前是否处于玩家回合的战斗 6 格指令面板。

    硬性约束：
    1. 严禁包含「物品」（大地图与纪念碑房间底部均有「物品」圆钮，曾导致房间 1 误触发空点 15 次逃跑）！
    2. 底部 y>=885 必须同时识别到至少 2 个不同的战斗专属指令词（从 攻击/法术/逃跑/堡垒 中命中 >=2 项），
       确保既不在房间/大地图误触发，也不在战斗入场动画或怪物行动回合抢跑检测！
    3. 左上角不得存在纪念碑房间内的「离开」圆钮。
    """
    img = ensure_720p(image)
    if templates_dir is not None:
        tpl_leave = imread_utf8(templates_dir / "btn_leave_room.png")
        if tpl_leave is not None:
            _, lv_v, _, _ = cv2.minMaxLoc(
                cv2.matchTemplate(img[95:210, 5:110], tpl_leave, cv2.TM_CCOEFF_NORMED)
            )
            if lv_v >= 0.75:
                return False

    combat_only_kws = ("攻击", "法术", "逃跑", "堡垒")
    matched_kws: set[str] = set()
    for t, b, _ in ocr_btns:
        if b[1] >= 885:
            for kw in combat_only_kws:
                if kw in t:
                    matched_kws.add(kw)
    return len(matched_kws) >= 2


class RoomFloorReco(CustomRecognition):
    """顶部「房间 X OF 12」楼层号解析与分流识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        param = parse_json_param(argv.custom_recognition_param)
        kind = param.get("kind", "any")
        if kind == "entry":
            # 新一次进塔：解绑上一座碑锁定的总层数，重新按本座实读值绑定
            self.hub.floor.total_floors = 0

        # 排除小地图/结算遮罩已打开时的半透明暗背景（检查左上「离开」文字仍明亮可见）
        top_items = run_ocr_items(context, argv.image, roi=(15, 25, 520, 180))
        texts = [t for t, _, _ in top_items]
        parsed = parse_room_floor(texts)
        wide_items = run_ocr_items(context, argv.image, roi=(20, 110, 680, 840))
        wide_texts = [t for t, _, _ in wide_items]
        has_path, has_marker = floor1_evidence(wide_texts)
        leave_visible = has_leave_room_button(argv.image, self.hub.templates_dir)
        # 第 1 层必有 4 条「X 之路」标签；普通层不会有。所以「读成第 1 层 + 没有之路标签 + 左上离开可见」
        # 一定是在 2~11 层的漏读（实测「房间IOF12」「房间1OF12」都会这样），按已知层兜底，绝不空转。
        suspicious_floor1 = (not has_path) and leave_visible
        # 普通碑第 11 层的两道竖线会漏成一个 1。仅在上一层结算已确认后消歧，
        # 不从一张模糊截图推断首层、末层或跨碑进度。
        if (kind != "entry" and suspicious_floor1 and self.hub.floor.continued_room
                and self.hub.floor.last_floor_num == 10 and self.hub.floor.total_floors == 13
                and (parsed == (1, 13) or (not parsed and "房间六OF13" in texts))):
            parsed = (11, 13)
            print("[Floor] 第 10 层已结算，结合楼层标题纠正为第 11 层。")
        if not parsed:
            if suspicious_floor1 and kind != "entry":
                tot_dyn = int(self.hub.floor.total_floors or self.hub.expected_floors)
                fallback_floor = max(2, min(tot_dyn - 1, self.hub.floor.last_floor_num or tot_dyn - 1))
                print(
                    f"[Floor] 楼层标题 OCR 无法解析（{texts}），但无「之路」标签且左上「离开」可见 "
                    f"-> 兜底判定为第 {fallback_floor} OF {tot_dyn} 层继续清怪。"
                )
                parsed = (fallback_floor, tot_dyn)
            else:
                return None

        # 若画面中心存在弹窗标题（「砥砺前行」「房间攻略完成」「纪念碑攻略完成」），不触发普通房间移动
        mid_items = run_ocr_items(context, argv.image, roi=(140, 220, 440, 260))
        mid_txt = " ".join(t for t, _, _ in mid_items)
        if any(k in mid_txt for k in ("砥砺前行", "房间攻略完成", "纪念碑攻略完成", "击败头目以攻略")):
            return None

        cur_f, tot_f = parsed
        # ITEM-008 总层数锁定：进塔首帧绑定总层数，之后 OCR 再读成别的数字不采信
        tot_f, tot_locked = apply_total_floors_lock(tot_f, int(self.hub.floor.total_floors or 0), self.hub.floor.last_floor_num)
        if tot_locked:
            print(
                f"[Floor] 总层数锁定：本帧 OCR 读到 OF {parsed[1]}，按已确认的 OF {tot_f} 处理"
            )

        # FIX-1：OCR 把「房间 11」漏读成「房间 1」（如「房间IOF12」「房间1OF12」）时按当帧证据纠正，
        # 避免误触发第 1 层选路节点；也不能只靠 hub.floor.last_floor_num（断点续打时它是 0）。
        if cur_f == 1 and tot_f >= 2:
            fixed = correct_room1_misread(cur_f, tot_f, wide_texts, self.hub.floor.last_floor_num)
            if fixed == cur_f and suspicious_floor1:
                fixed = max(2, min(tot_f - 1, self.hub.floor.last_floor_num or tot_f - 1))
            if fixed != cur_f:
                print(
                    f"[Floor] OCR 读到「房间 1 OF {tot_f}」（之路标签={has_path}、镇守者/开启之门={has_marker}、"
                    f"已知层={self.hub.floor.last_floor_num}）-> 纠正为「房间 {fixed} OF {tot_f}」，交由普通层清怪流程。"
                )
                cur_f = fixed

        # ITEM-008 单调递增护栏：同一座碑内 OCR 漏读掉回更小层号时，按已知层保持推进，杜绝回退第 1 层空转
        # v1.1.1：大跨度跳层与回退都要连续帧确认，单帧把 3 读成 11 不许改写已知层（否则整座碑锁死）
        jump_frames, jump_secs = self.hub.note_floor_reading(cur_f)
        guarded_f, guarded = apply_monotonic_floor_guard(
            cur_f, tot_f, self.hub.floor.last_floor_num, jump_frames, jump_secs
        )
        if guarded:
            direction = "回退" if cur_f < self.hub.floor.last_floor_num else "大跨度跳层"
            print(
                f"[Floor] 楼层号{direction}（读到 {cur_f}，已知 {self.hub.floor.last_floor_num}，总数 {tot_f}，"
                f"同值 {jump_frames} 帧 {jump_secs:.1f}s）-> 单调递增护栏保持第 {guarded_f} 层"
            )
            cur_f = guarded_f
        self.hub.sync_floor(cur_f, tot_f)
        # 房间实景能看见已开启的门时，不再追另一扇门的普通守卫。仍需两帧无活动怪。
        if (self.hub.regular_policy == "minimap_green_monsters" and not guarded
                and any("开启之门" in t for t in wide_texts)):
            self.hub.floor.exit_unlocked = True
        detail = {"current_floor": cur_f, "total_floors": tot_f}

        # 首次进塔确认：不写死只认「房间 1 OF 12」，续打/重进可能直接落在 2~12 层，
        # 只要确实在关卡内（左上角有「离开」圆钮）即视为进入成功。
        if kind == "entry":
            if not (1 <= cur_f <= tot_f):
                return None
            if not has_leave_room_button(argv.image, self.hub.templates_dir):
                print(f"[Floor] 解析到「房间 {cur_f} OF {tot_f}」但左上角无「离开」按钮，判定为误识别，跳过。")
                return None
            return CustomRecognition.AnalyzeResult(box=(260, 45, 200, 45), detail=detail)

        if kind == "floor_1" and cur_f != 1:
            return None
        if kind == "floor_1" and wide_texts is not None and not floor1_evidence(wide_texts)[0]:
            print("[Floor] 读到「房间 1 OF 12」但画面无任何之路标签，判定为 11 层误读，跳过第 1 层选路节点。")
            return None
        if kind == "normal" and not (2 <= cur_f < tot_f):
            return None
        if kind == "boss" and cur_f != tot_f:
            return None

        return CustomRecognition.AnalyzeResult(box=(260, 45, 200, 45), detail=detail)


def leave_confirm_point(img, hub, ocr_items=None):
    pt = find_leave_confirm_click_point(ocr_items(img)) if ocr_items is not None else None
    hit = has_leave_confirm(img, hub.templates_dir)
    if pt is None and hit["found"]:
        pt = hit["pos"]
    if pt is not None:
        print(f"[LeaveRoom] 确认位置={pt} 模板分数={hit['score']:.3f} 来源={'模板' if hit['found'] else 'OCR'}")
        if hub.session.is_live:
            imwrite_utf8(hub.project_root / "logs" / "smoke" / f"live_leave_confirm_{time.time_ns()}.png", img)
    return pt


def exit_monument_room(
    ctrl: Controller,
    hub: RuntimeHub,
    max_tries: int = 3,
    ocr_items: Optional[Callable[[np.ndarray], list[tuple[str, list[int], float]]]] = None,
) -> bool:
    """点左上「离开」+ 二次确认，直到真正离开纪念碑房间（阵亡兜底，杜绝卡在关卡内无限重进同一座碑）。

    v1.1.3：实机 13 层误进后连点三次「离开」全失败——「离开纪念碑」弹窗其实已经弹出，
    但 leave_confirm_yes.png 对版式绑得太死没命中，于是循环只是反复点被弹窗遮住的 (53,148)，
    一次「确认」都没点。模板未命中时改为 OCR 兜底：直接找画面上的「确认 / 确定」按钮点下去。
    `ocr_items` 是可选的「整图 → OCR 结果」回调，不传时只走模板（旧行为）。
    """
    for attempt in range(1, max_tries + 1):
        img = ensure_720p(ctrl.post_screencap().wait().get())
        if hub.should_stop():
            return False
        if is_clean_overworld_image(img, hub.templates_dir):
            hub.forget_floor_context()
            return True
        click_pt = leave_confirm_point(img, hub, ocr_items)
        if click_pt is None:
            if has_leave_room_button(img, hub.templates_dir):
                print(f"[LeaveRoom] 点击左上「离开」 (尝试 {attempt}/{max_tries})")
                ctrl.post_click(*LEAVE_ROOM_BUTTON_PT).wait()
            if not hub.sleep(0.9):
                return False
            after = ensure_720p(ctrl.post_screencap().wait().get())
            click_pt = leave_confirm_point(after, hub, ocr_items)
        if click_pt is not None:
            ctrl.post_click(*click_pt).wait()
            if not hub.sleep(1.2):
                return False

    final = ensure_720p(ctrl.post_screencap().wait().get())
    left = is_clean_overworld_image(final, hub.templates_dir)
    if left:
        hub.forget_floor_context()
        return True
    shot = hub.project_root / "logs" / "smoke" / "leave_room_failed.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    save_image_unicode(shot, final)
    print(f"[LeaveRoom] 连续 {max_tries} 次退塔后仍停留在纪念碑关卡内，现场截图已落盘: {shot}")
    return False


def exit_monument_room_or_abort(
    ctrl: Controller,
    hub: RuntimeHub,
    max_tries: int = 3,
    ocr_items: Optional[Callable[[np.ndarray], list[tuple[str, list[int], float]]]] = None,
) -> bool:
    """退塔；失败则保存现场截图并把停机原因写进 hub.session.fatal_reason，由主循环安全停机。

    v1.1.3：旧调用方全部忽略 exit_monument_room 的返回值，退塔失败照样落进 Phase 7，
    冷却一到又开同一座碑、又进同一个房间 → 整夜空转。退塔失败现在等于不可继续。
    """
    if exit_monument_room(ctrl, hub, max_tries=max_tries, ocr_items=ocr_items):
        return True
    reason = (
        f"退塔失败：连续 {max_tries} 次点击「离开」+ 二次确认后仍停留在纪念碑关卡内，"
        "已保存现场截图（logs/smoke/leave_room_failed.png）并安全停机，避免无限空转"
    )
    hub.mark_fatal(reason)
    print(f"[LeaveRoom][熔断停机] {reason}")
    return False

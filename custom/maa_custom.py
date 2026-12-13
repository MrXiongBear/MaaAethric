"""MaaFramework Python Custom Recognition & Custom Action 注册与实现模块。

将 7 阶段状态机的复杂视觉判定与状态持久化动作注册到 MaaFramework Resource 中，
供 resource/pipeline/*.json 任务流直接调度，同时也支持单模块离线截图单元测试。
"""

from __future__ import annotations

from collections import deque
import json
import math
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

import cv2
import numpy as np
from maa.context import Context
from maa.controller import Controller
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from maa.pipeline import JOCR, JRecognitionType
from maa.resource import Resource

from .floor_navigator import DIR_DELTAS, OPPOSITE_DIR, FloorNavigator
from .state_manager import StateManager
from .vision_utils import (
    CHEST_CLICK_POINTS,
    DPAD_CLICK_POINTS,
    LEAVE_CONFIRM_CLICK_POINT,
    count_left_summon_bars,
    detect_background_shift,
    detect_dpad_passable,
    detect_minimap_green_monsters,
    detect_selected_chest_slot,
    ensure_720p,
    has_leave_confirm,
    imread_utf8,
    imwrite_utf8,
    is_minimap_open,
    parse_minimap_navigation,
    parse_room_floor,
    render_minimap_navigation_debug,
    render_shift_debug_image,
    render_summon_debug_image,
    save_image_unicode,
    select_best_chest,
)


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

# ITEM-009 左侧地点抽屉：>` 展开，X 只关抽屉不关地图
DRAWER_TOGGLE_PT: tuple[int, int] = (28, 700)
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
        and abs((b[1] + b[3] / 2) - name_y) < radius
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
        # ITEM-1 实机结论（2026-12-11）：红圈 (-10,+110) 能弹「旅行至此」(score 0.986)，
        # 但自动寻路只停在石门左下雪地、差 1~2 格不触发「点击进入」→ 不直达门前；
        # 仍以实机验证可直达门前台阶的 (-30,-30) 为首选，红圈降为第 2 候选
        "click_offset": (-60, -60),
        "candidate_offsets": [(-60, -60), (-20, 220), (-84, -40), (-40, -90)],
        # 实测该世界地图只能横向平移：横向把图标拉到左侧无按钮遮挡带
        "preferred_box": (130, 300, 220, 1040),
        "target_center": (280, 620),
        "pin_safe_rect": (80, 300, 240, 1250),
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


class RuntimeHub:
    """跨识别器与动作节点的运行时状态中心。"""

    def __init__(self, project_root: Path | str, config: dict[str, Any]) -> None:
        self.project_root = Path(project_root)
        self.config = config
        self.templates_dir = self.project_root / "resource" / "image"

        mon_cfg = config.get("monument", {})
        combat_cfg = config.get("combat", {})
        exp_cfg = config.get("exploration", {})

        self.monument_order: list[str] = mon_cfg.get(
            "monument_order",
            ["瓦肯纪念碑", "以斯拉纪念碑", "索尔纪念碑", "狄蜜特纪念碑"],
        )
        self.four_paths: list[str] = mon_cfg.get(
            "four_paths",
            ["野兽之路", "战士之路", "法师之路", "盗贼之路"],
        )
        self.cooldown_seconds: int = int(mon_cfg.get("cooldown_seconds", 3600))
        # 模式层：层数与进门卡片策略由 config/modes/<mode_id>.json 提供（011 解耦），
        # 底座代码只认 hub.expected_floors / hub.entry_card，不认识任何具体玩法。
        mode_cfg = config.get("mode") or {}
        self.mode_id: str = str(config.get("mode_id") or mode_cfg.get("mode_id") or "event_monument_12f")
        self.expected_floors: int = int(mode_cfg.get("expected_floors", EVENT_MONUMENT_FLOORS))
        self.entry_card: str = str(mode_cfg.get("entry_card", "event_lower"))
        self.clear_policy: str = str(mode_cfg.get("clear_policy", "minimap_green_monsters"))
        self.monument_lifetime_s: int = int(mon_cfg.get("lifetime_seconds", 7200))
        self.open_long_press_ms: int = int(mon_cfg.get("open_long_press_ms", 1400))
        self.boss_long_press_ms: int = int(mon_cfg.get("boss_long_press_ms", 1400))

        self.min_summons: int = int(combat_cfg.get("min_summons", 3))
        self.max_rerolls: int = int(combat_cfg.get("max_rerolls", 15))
        # ITEM-2：默认关闭开局召唤物检测与 <3 逃跑重随，进战即循环打「堡垒 III」
        self.enable_summon_check: bool = bool(combat_cfg.get("enable_summon_check", False))
        self.skill_keyword: str = str(combat_cfg.get("skill_keyword", "堡垒"))
        fb_roi = combat_cfg.get("skill_fallback_roi", [108, 1020, 150, 95])
        self.skill_fallback_roi: tuple[int, int, int, int] = (
            int(fb_roi[0]),
            int(fb_roi[1]),
            int(fb_roi[2]),
            int(fb_roi[3]),
        )

        self.pickup_ground_chest: bool = bool(exp_cfg.get("pickup_ground_chest", False))
        self.max_floor_steps: int = int(exp_cfg.get("max_floor_steps", 90))
        self.floor_step_warn: int = int(exp_cfg.get("floor_step_warn", 45))
        self.max_no_progress_steps: int = int(exp_cfg.get("max_no_progress_steps", 6))
        # 单层小地图开图硬上限：超过即判定寻路失效，改走「门口可见就过层 / 否则退塔」，杜绝 153 次空转
        self.max_minimap_opens_per_floor: int = int(exp_cfg.get("max_minimap_opens_per_floor", 12))
        # 单层小地图开图计数：连续多少次开图既没击杀也没有效位移（这才是卡死信号，总数只做兜底）
        self.max_opens_without_progress: int = int(exp_cfg.get("max_opens_without_progress", 6))
        self.hard_minimap_opens_per_floor: int = int(exp_cfg.get("hard_minimap_opens_per_floor", 40))
        self.opens_without_progress: int = 0
        self.minimap_opens_this_floor: int = 0
        self.max_blocked_streak: int = int(exp_cfg.get("max_blocked_streak", 3))
        self.max_stagnant_steps: int = int(exp_cfg.get("max_stagnant_steps", 15))
        self.chest_ui_settle_ms: int = int(exp_cfg.get("chest_ui_settle_ms", 950))
        self.chest_priority: list[str] = list(
            exp_cfg.get("chest_priority", ["钥匙", "欧币", "材料"])
        )

        it_cfg = config.get("interaction", {})
        step_ms = it_cfg.get("step_jitter_ms", [20, 80])
        if not (isinstance(step_ms, (list, tuple)) and len(step_ms) == 2):
            step_ms = [20, 80]
        # 抖动参数先存起来，build_maa_engine 确认是实机控制器后才真正启用（离线单测永远不抖）
        self.jitter_settings: dict[str, Any] = {
            "enable": bool(it_cfg.get("enable_jitter", True)),
            "click_px": int(it_cfg.get("click_jitter_px", 6)),
            "long_press_ms": int(it_cfg.get("long_press_jitter_ms", 120)),
            "step_ms": (int(step_ms[0]), int(step_ms[1])),
        }

        self.state = StateManager(
            project_root=self.project_root,
            cooldown_seconds=self.cooldown_seconds,
            monument_order=self.monument_order,
            four_paths=self.four_paths,
        )
        self.navigator = FloorNavigator()

        # 实机 / 离线 Mock 控制器标记：由 build_maa_engine 在绑定后写入
        self.is_live: bool = True

        # 战斗与楼层瞬态
        self.in_battle_verified: bool = False
        self.battle_turn1_checked: bool = False
        # SPEED-1：本场唯一一次权威召唤物计数 + 「堡垒」按钮缓存坐标（后续回合直达，不再 OCR/数血条）
        self.verified_summon_count: int = -1
        self.skill_cached_box: Optional[tuple[int, int, int, int]] = None
        self.reroll_count: int = 0
        self.last_floor_num: int = 0
        # 大跨度跳层防抖记忆：同一楼层读数连续出现的帧数与首次出现时间（v1.1.1）
        self.floor_reading_value: int = 0
        self.floor_reading_frames: int = 0
        self.floor_reading_since: float = 0.0
        self.total_floors: int = int(mode_cfg.get("expected_floors", EVENT_MONUMENT_FLOORS))
        self.target_monument_to_open: Optional[str] = None
        # 记录当前格尝试点击却未进入战斗的远端标签位置，避免原地重复点击隔壁房间的标签
        self.ignored_far_tags_at_pos: dict[tuple[int, int], int] = {}
        # 同一屏幕坐标被当成怪物标签点过却进不了战斗的次数（半径 24px 容差内累计 ≥2 即本层拉黑，
        # 防止「X生命药水」这类物品名被反复误点）
        self.ignored_tag_points: dict[tuple[int, int], int] = {}
        # 小地图导航仪：朝最近绿边怪推进的动态方向优先级（None = 尚未定位）
        self.nav_priority: Optional[list[str]] = None
        self.last_success_dir: Optional[str] = None
        self.steps_since_battle: int = 0
        self.relocalize_pending: bool = True
        # 战后及时核图：刚打完怪、视野内已无合法怪标签时，直接开一次小地图核对残怪数，
        # 而不是先在房间里左右横跳等 steps_since_battle 涨到阈值（009 第 2 条）
        self.post_battle_check_pending: bool = False
        # 实机小地图原始帧转储序号：带绿边怪的帧按层落盘，供聚类半径回归量测
        self.minimap_frame_seq: int = 0
        # 长按进战：连续「技能栏未就绪」次数与熔断抑制截止时间戳（010）
        self.press_to_fight_not_ready_streak: int = 0
        self.press_to_fight_suppressed_until: float = 0.0
        # 熔断抑制时长按「8s → 16s → 32s → 60s」递进，避免卡在同一个确认页反复长按
        self.press_to_fight_suppress_sec: float = PRESS_TO_FIGHT_SUPPRESS_SEC
        # 长按后等技能栏的上限（秒）；离线 mock 下 wait_for_combat_panel 会立即返回
        self.press_to_fight_wait_s: float = 2.2
        # 双选项面板卡片落点的额外下移量（开启失败重试时由主循环临时设置）
        self.card_select_offset_px: int = 0
        # 本次旅行是否被抽屉判为「冷却中」（用于跳过 8x12 栅格扫描兜底）
        self.drawer_cooldown_hit: bool = False
        self.floor_step_overflow_handled: bool = False
        self.stagnant_relocalize_count: int = 0
        # 石台 BFS 连续给不出方向的次数（>=3 时退化为格子级探索，避免开图死循环）
        self.platform_no_path_count: int = 0
        self.floor_step_warned: bool = False
        # 幻影回弹检测：记录两步前的画面与最近 6 步帧序列，用于识别相机边界钳制回弹
        self.prev_step_frame: Optional[np.ndarray] = None
        self.prev_step_dir: Optional[str] = None
        self.recent_step_frames: deque[tuple[np.ndarray, str]] = deque(maxlen=6)
        self.floor_enter_ts: float = time.time()
        # 提速实测：按层累计各类等待耗时（供 FloorSummary 输出提速前后对比）
        self.wait_stats: dict[str, float] = {}
        # 紧急中断控制（Ctrl+C 或根目录 STOP.txt）
        self.stop_requested: bool = False
        self.stop_file: Path = self.project_root / "STOP.txt"
        # 不可恢复的硬错误原因（退塔失败等）：主循环检测到即以非零码安全停机，绝不继续下一轮空转
        self.fatal_reason: str = ""

    def should_stop(self) -> bool:
        """检查是否收到 Ctrl+C 中断请求或根目录存在 STOP.txt 停机文件。"""
        if self.stop_requested:
            return True
        if self.stop_file.exists():
            self.stop_requested = True
            return True
        return False

    def mark_fatal(self, reason: str) -> None:
        """记录不可恢复的停机原因（只保留第一条，主循环据此安全停机）。"""
        if not self.fatal_reason:
            self.fatal_reason = str(reason)

    def sleep(self, seconds: float) -> bool:
        """可中断睡眠：每 0.15s 轮询一次停机信号，若需停机立刻返回 False。"""
        end_t = time.time() + max(0.0, seconds)
        while time.time() < end_t:
            if self.should_stop():
                return False
            rem = end_t - time.time()
            time.sleep(min(0.15, max(0.01, rem)))
        return not self.should_stop()

    def add_wait(self, kind: str, seconds: float) -> None:
        """累计某一类等待耗时（步进/开图/进战/选箱），供 FloorSummary 输出实测提速数据。"""
        self.wait_stats[kind] = self.wait_stats.get(kind, 0.0) + max(0.0, float(seconds))

    def jitter_step_delay(self) -> None:
        """步骤间 20~80ms 的轻微随机微抖动，打散完全固定的点击节奏（不影响提速目标）。"""
        lo, hi = _STEP_JITTER_MS
        if _JITTER_ENABLED and hi > 0:
            self.sleep(_JITTER_RNG.uniform(lo, hi) / 1000.0)

    def tag_point_blacklisted(self, x: int, y: int, radius: int = 24) -> bool:
        """该屏幕坐标附近（默认 24px 容差，含相邻桶累加）是否已因「点了没进战」被拉黑。"""
        bx, by = int(x) // radius, int(y) // radius
        total = 0
        for gx in (bx - 1, bx, bx + 1):
            for gy in (by - 1, by, by + 1):
                total += self.ignored_tag_points.get((gx, gy), 0)
        return total >= 2

    def note_tag_point_miss(self, x: int, y: int, radius: int = 24) -> int:
        """记录一次「点这个坐标的标签没进战」，返回该点位累计次数。"""
        key = (int(x) // radius, int(y) // radius)
        self.ignored_tag_points[key] = self.ignored_tag_points.get(key, 0) + 1
        return self.ignored_tag_points[key]

    def apply_interaction_jitter(self, live: bool) -> None:
        """实机才启用点击/长按/步进抖动；离线单测保持零抖动，坐标断言不受随机影响。"""
        s = self.jitter_settings
        configure_interaction_jitter(
            enable=bool(s["enable"]) and bool(live),
            click_px=s["click_px"],
            long_press_ms=s["long_press_ms"],
            step_ms=s["step_ms"],
        )

    def format_wait_stats(self) -> str:
        if not self.wait_stats:
            return "无等待统计"
        return " / ".join(f"{k}={v:.1f}s" for k, v in self.wait_stats.items())

    def on_battle_escaped(self) -> None:
        """单次逃跑重进同一怪物时仅重置局内验证标记，保留 reroll_count 累加计数。"""
        self.in_battle_verified = False
        self.battle_turn1_checked = False

    def reset_battle_state(self) -> None:
        """战斗胜利、切换新格/新楼层或跳过纪念碑时彻底清零战斗与重随计数。"""
        self.in_battle_verified = False
        self.battle_turn1_checked = False
        self.verified_summon_count = -1
        self.reroll_count = 0
        self.press_to_fight_not_ready_streak = 0
        self.press_to_fight_suppress_sec = PRESS_TO_FIGHT_SUPPRESS_SEC

    def sync_floor(self, cur_floor: int, total_floors: int = 12) -> None:
        self.total_floors = total_floors
        if cur_floor != self.last_floor_num:
            now_ts = time.time()
            if self.last_floor_num > 0:
                elapsed = max(0.0, now_ts - self.floor_enter_ts)
                print(
                    f"[FloorSummary] 房间 {self.last_floor_num} OF {total_floors} 结束 -> "
                    f"本层实际移动步数={self.navigator.steps_taken} 步 | "
                    f"小地图定位={self.navigator.relocalizations} 次 | 用时={elapsed:.1f}s | "
                    f"分项等待={self.format_wait_stats()}"
                )
            print(f"[Floor] 检测到进入新楼层: 房间 {cur_floor} OF {total_floors}")
            self.last_floor_num = cur_floor
            self.floor_enter_ts = now_ts
            self.navigator.reset(cur_floor)
            self.ignored_far_tags_at_pos.clear()
            self.nav_priority = None
            self.last_success_dir = None
            self.steps_since_battle = 0
            self.relocalize_pending = True
            self.post_battle_check_pending = False
            self.floor_step_overflow_handled = False
            self.stagnant_relocalize_count = 0
            self.platform_no_path_count = 0
            self.floor_step_warned = False
            self.minimap_opens_this_floor = 0
            self.opens_without_progress = 0
            self.ignored_tag_points.clear()
            self.prev_step_frame = None
            self.prev_step_dir = None
            self.recent_step_frames.clear()
            self.reset_battle_state()
            self.wait_stats = {}

    def note_floor_reading(self, raw_floor: int) -> tuple[int, float]:
        """记录本帧原始楼层读数，返回（同一读数连续出现的帧数含本帧, 已持续秒数）。"""
        now = time.time()
        if int(raw_floor) != self.floor_reading_value:
            self.floor_reading_value = int(raw_floor)
            self.floor_reading_frames = 1
            self.floor_reading_since = now
        else:
            self.floor_reading_frames += 1
        return self.floor_reading_frames, max(0.0, now - self.floor_reading_since)

    def forget_floor_context(self) -> None:
        """退塔/开启新碑/翻车时清掉上一座碑的楼层记忆，防止跨碑残留把新碑锁在高层。"""
        self.last_floor_num = 0
        self.floor_reading_value = 0
        self.floor_reading_frames = 0
        self.floor_reading_since = 0.0


# ==================== 控制器与 OCR 辅助工具 ====================


def parse_json_param(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def run_ocr_items(
    context: Context,
    image: np.ndarray,
    roi: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> list[tuple[str, list[int], float]]:
    """通过 Context.run_recognition_direct 执行原生 OCR 并返回 [(text, [x,y,w,h], score), ...]。"""
    detail = context.run_recognition_direct(
        JRecognitionType.OCR,
        JOCR(roi=roi),
        image,
    )
    if not detail or not detail.all_results:
        return []
    out: list[tuple[str, list[int], float]] = []
    for r in detail.all_results:
        text = getattr(r, "text", "")
        box = getattr(r, "box", [0, 0, 0, 0])
        score = float(getattr(r, "score", 0.0))
        if text:
            out.append((text, list(box), score))
    return out


_JITTER_ENABLED: bool = False
_CLICK_JITTER_PX: int = 0
_LONG_PRESS_JITTER_MS: int = 0
_STEP_JITTER_MS: tuple[int, int] = (0, 0)
_JITTER_RNG = random.Random()


def configure_interaction_jitter(
    enable: bool,
    click_px: int = 6,
    long_press_ms: int = 120,
    step_ms: tuple[int, int] = (20, 80),
) -> None:
    """按 config.json 的 interaction 段落配置点击/长按/步进抖动幅度（关闭时全部归零，便于单测与回放）。"""
    global _JITTER_ENABLED, _CLICK_JITTER_PX, _LONG_PRESS_JITTER_MS, _STEP_JITTER_MS
    _JITTER_ENABLED = bool(enable)
    _CLICK_JITTER_PX = max(0, int(click_px)) if enable else 0
    _LONG_PRESS_JITTER_MS = max(0, int(long_press_ms)) if enable else 0
    _STEP_JITTER_MS = (max(0, int(step_ms[0])), max(0, int(step_ms[1]))) if enable else (0, 0)


def jitter_offset(limit: float) -> tuple[int, int]:
    """返回半径 limit 内的整数圆盘随机偏移（拒绝采样，保证 dx²+dy²<=limit²）；未启用时恒为 (0, 0)。"""
    if not _JITTER_ENABLED or limit <= 0:
        return 0, 0
    lim = int(limit)
    cap = lim * lim
    fallback = (0, 0)
    for _ in range(10):
        dx = _JITTER_RNG.randint(-lim, lim)
        dy = _JITTER_RNG.randint(-lim, lim)
        if dx * dx + dy * dy <= cap:
            if dx or dy:
                return dx, dy
            fallback = (0, 0)
    return fallback


def install_click_jitter(controller: Any) -> None:
    """在控制器唯一的 post_click 出口挂轻量随机抖动，无需改动 40 余处业务点击点。"""
    if getattr(controller, "_jitter_installed", False):
        return
    original = controller.post_click

    def post_click_jittered(x: Any, y: Any, *args: Any, **kwargs: Any) -> Any:
        dx, dy = jitter_offset(_CLICK_JITTER_PX)
        px = max(2, min(717, int(round(float(x))) + dx))
        py = max(2, min(1277, int(round(float(y))) + dy))
        return original(px, py, *args, **kwargs)

    controller.post_click = post_click_jittered  # type: ignore[method-assign]
    controller._jitter_installed = True


BOTTOM_BUTTON_AVOID: tuple[tuple[int, int, int], ...] = ((359, 1195, 62), (555, 1195, 62))


def avoid_bottom_buttons(x: int, y: int) -> tuple[int, int]:
    """世界地图底部 X 关闭钮与 ◇ 定位钮会吃掉地图点击：落点若落进圆内就横向推到圆外。"""
    for cx, cy, r in BOTTOM_BUTTON_AVOID:
        if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
            shifted = cx - r - 4 if x < cx else cx + r + 4
            print(f"[Travel] 图钉落点 ({x},{y}) 压在底部按钮 ({cx},{cy}) 上，横向推离到 x={shifted}")
            x = shifted
    return max(45, min(680, x)), y


def ctrl_long_press(ctrl: Controller, x: int, y: int, duration_ms: int = 1400) -> None:
    """在指定坐标执行长按（原地 Swipe 兼容 ADB 与 CustomController），时长带轻量随机浮动。"""
    if _JITTER_ENABLED and _LONG_PRESS_JITTER_MS > 0:
        duration_ms = max(600, int(duration_ms + _JITTER_RNG.uniform(-_LONG_PRESS_JITTER_MS, _LONG_PRESS_JITTER_MS)))
    ctrl.post_swipe(int(x), int(y), int(x), int(y), int(duration_ms)).wait()


def wait_for_combat_panel(
    context: Context,
    ctrl: Controller,
    hub: RuntimeHub,
    max_wait: float = 2.2,
    interval: float = 0.15,
) -> tuple[bool, np.ndarray]:
    """短轮询等待玩家回合「攻击/法术/逃跑/堡垒」指令面板出现，替代固定长睡。"""
    img = ensure_720p(ctrl.post_screencap().wait().get())
    btns = run_ocr_items(context, img, roi=(20, 885, 680, 390))
    if is_active_combat_command_panel(img, btns, hub.templates_dir):
        return True, img
    if not hub.is_live:
        return False, img
    t0 = time.time()
    while time.time() - t0 < max_wait:
        if not hub.sleep(interval):
            break
        img = ensure_720p(ctrl.post_screencap().wait().get())
        btns = run_ocr_items(context, img, roi=(20, 885, 680, 390))
        if is_active_combat_command_panel(img, btns, hub.templates_dir):
            return True, img
    return False, img


def wait_scene_steady(
    before_img: np.ndarray,
    ctrl: Controller,
    hub: RuntimeHub,
    interval: float = 0.15,
    min_wait: float = 0.25,
    max_wait: float = 0.85,
    steady_ratio: float = 0.02,
) -> np.ndarray:
    """短轮询等待镜头平移结束：连续两帧几乎一致即立刻返回。

    上限刻意压在 0.85s（旧实现固定等待 0.82s），保证任何情况下都不比旧版更慢，
    只是把「镜头早已停住」的常见情形提前到 0.30s 左右返回。
    """
    if not hub.is_live:
        return ensure_720p(ctrl.post_screencap().wait().get())
    t0 = time.time()
    prev = before_img
    img = before_img
    while True:
        if not hub.sleep(interval):
            return img
        img = ensure_720p(ctrl.post_screencap().wait().get())
        elapsed = time.time() - t0
        if elapsed >= min_wait:
            same_as_prev = detect_background_shift(prev, img)["mask_ratio"] < steady_ratio
            moved_from_before = detect_background_shift(before_img, img)["mask_ratio"] >= 0.05
            if same_as_prev and (moved_from_before or elapsed >= 0.9):
                return img
        prev = img
        if elapsed >= max_wait:
            return img


def wait_until(
    ctrl: Controller,
    hub: RuntimeHub,
    predicate,
    max_wait: float = 1.2,
    interval: float = 0.15,
) -> tuple[bool, np.ndarray]:
    """通用事件短轮询：按 0.15s 间隔取帧判断 predicate，命中立刻返回，超时返回最后一次结果。"""
    t0 = time.time()
    img = ensure_720p(ctrl.post_screencap().wait().get())
    if predicate(img):
        return True, img
    if not hub.is_live:
        return False, img
    while time.time() - t0 < max_wait:
        if not hub.sleep(interval):
            break
        img = ensure_720p(ctrl.post_screencap().wait().get())
        if predicate(img):
            return True, img
    return False, img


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
LEAVE_CONFIRM_OCR_Y_MIN: int = 560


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
        if not (txt in LEAVE_CONFIRM_YES_HINTS or "确认" in txt or "确定" in txt):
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
    return max(0.0, opened_at + float(lifetime_s) - now)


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


# 活动纪念碑模式固定 12 层；普通纪念碑是 13 层（ITEM-008 实机确认）
EVENT_MONUMENT_FLOORS: int = 12

# 长按进战的连续「技能栏未就绪」上限：超过即中止长按、退回房间重扫（010 稳定收口）。
# 009 run2 第 5 层实测连按 42 次、每次白等 2.45s，合计 103s 全部浪费。
PRESS_TO_FIGHT_MAX_NOT_READY: int = 3
# 熔断后抑制「长按进入战斗」识别器的时长（秒）：让战斗/胜利/房间节点接管画面
PRESS_TO_FIGHT_SUPPRESS_SEC: float = 8.0
# 双选项面板开启失败（如误进 13 层普通模式）后重试时，卡片落点下移的像素数
CARD_SELECT_RETRY_OFFSET_PX: int = 90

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


def apply_card_select_offset(card_y: int, attempt: int = 0, offset_px: int = 0) -> int:
    """双选项面板卡片落点：基准 y + 轮次微移 + 失败重试下移，并钳制在 [740, 990]。

    上限从 950 放到 990：开启失败最常见的原因是落点压在「默认模式」那张上面，
    090 重试下移需要真正落到更矮面板的活动卡上。
    """
    return min(990, max(740, int(card_y) + int(attempt) * 30 + int(offset_px)))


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


def monster_targets_within_one_hop(nav: Any) -> bool:
    """剩余绿边怪目标是否为空、或全在当前石台及一步可达的相邻石台上。

    用于「战后及时核图」：目标都在身边时，先开小地图核对权威残怪数，
    比在房间里左右上下盲扫便宜得多（一次开图约 2s，盲扫一轮要 3~8 步）。
    """
    remaining = getattr(nav, "monster_platforms", None)
    if not remaining:
        return True
    cur = getattr(nav, "current_platform_id", None)
    if cur is None:
        return False
    reach = {int(cur)}
    reach |= {int(v) for v in getattr(nav, "platform_graph", {}).get(cur, {}).values()}
    return {int(pid) for pid in remaining} <= reach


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

    # 1. 战斗及战斗结算界面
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
        or any(any(k in t for k in ("胜利", "击倒", "已获", "苦难", "等级提升")) for t in texts)
    ) and any(("获得战利品" in t or "继续" in t) for t in texts):
        return {"screen": "combat", "sub_state": "victory", "floor": None, "texts": texts}
    if any(any(k in t for k in ("战败", "被击败", "你倒下了", "阵亡", "败北")) for t in texts):
        return {"screen": "combat", "sub_state": "defeat", "floor": None, "texts": texts}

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
        return {"screen": "monument_room", "sub_state": "monument_complete", "floor": (12, 12), "texts": texts}
    if any("击败头目以攻略" in t for t in texts):
        return {"screen": "monument_room", "sub_state": "boss_confirm", "floor": (12, 12), "texts": texts}
    if any("房间攻略完成" in t for t in texts):
        return {"screen": "monument_room", "sub_state": "room_complete", "floor": None, "texts": texts}
    if any("砥砺前行" in t for t in texts):
        return {"screen": "monument_room", "sub_state": "chest_select", "floor": None, "texts": texts}

    top_texts = [t for t, b, _ in ocr_items if b[1] <= 160]
    parsed_floor = parse_room_floor(top_texts)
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

    # 层内小地图已打开（存在「结束于」+「房间 X」+ 底部关闭 X，且非日常活动）
    if (
        any("结束于" in t for t in texts)
        and any("房间" in t for t in texts)
        and find_close_x_button(img, templates_dir) is not None
    ):
        return {"screen": "monument_room", "sub_state": "minimap_open", "floor": None, "texts": texts}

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


class SummonCountReco(CustomRecognition):
    """战斗画面左半区召唤物独立红血条计数识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _wait_stable_bars(
        self,
        context: Context,
        ctrl: Controller,
        cur_img: np.ndarray,
        cur_btns: list[tuple[str, list[int], float]],
        max_wait: float = 0.9,
        interval: float = 0.15,
    ) -> tuple[Optional[np.ndarray], list[tuple[str, list[int], float]]]:
        """短轮询直到连续两次召唤物计数一致，返回稳定帧；期间若竞技面板消失则返回 (None, cur_btns)。"""
        t0 = time.time()
        prev_cnt = int(count_left_summon_bars(cur_img)["summon_count"])
        while time.time() - t0 < max_wait:
            if not self.hub.sleep(interval):
                break
            fresh = ensure_720p(ctrl.post_screencap().wait().get())
            fresh_btns = run_ocr_items(context, fresh, roi=(20, 885, 680, 390))
            if not is_active_combat_command_panel(fresh, fresh_btns, self.hub.templates_dir):
                return None, cur_btns
            cnt = int(count_left_summon_bars(fresh)["summon_count"])
            if cnt == prev_cnt:
                return fresh, fresh_btns
            prev_cnt = cnt
            cur_img, cur_btns = fresh, fresh_btns
        return cur_img, cur_btns

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        param = parse_json_param(argv.custom_recognition_param)
        mode = param.get("mode", "inspect")

        # ITEM-2 默认关闭召唤物检测：不数红血条、不逃跑重随，指令面板一出现就直接循环打「堡垒 III」
        if mode != "inspect" and not self.hub.enable_summon_check:
            quick_btns = run_ocr_items(context, argv.image, roi=(20, 885, 680, 390))
            if not is_active_combat_command_panel(argv.image, quick_btns, self.hub.templates_dir):
                return None
            if mode == "need_reroll":
                return None
            skill_box = self.hub.skill_cached_box or self.hub.skill_fallback_roi
            for t, b, _ in quick_btns:
                if self.hub.skill_keyword in t:
                    skill_box = (b[0], b[1], b[2], b[3])
                    break
            self.hub.in_battle_verified = True
            self.hub.battle_turn1_checked = True
            self.hub.skill_cached_box = tuple(int(v) for v in skill_box)
            return CustomRecognition.AnalyzeResult(
                box=self.hub.skill_cached_box,
                detail={"decision": "cast_fortress_no_summon_check", "summon_check": False},
            )

        # SPEED-1 快路径：本场已确认 >=3 且缓存了「堡垒」坐标后，后续回合不再重数红血条、不再全屏 OCR。
        # 仍保留一次底部指令条轻量校验，避免胜利结算/回到房间时对缓存坐标盲点造成空转。
        if mode == "ready_fight" and self.hub.in_battle_verified and self.hub.skill_cached_box is not None:
            quick_btns = run_ocr_items(context, argv.image, roi=(20, 885, 680, 390))
            if not is_active_combat_command_panel(argv.image, quick_btns, self.hub.templates_dir):
                return None
            return CustomRecognition.AnalyzeResult(
                box=self.hub.skill_cached_box,
                detail={
                    "decision": "cast_fortress_cached",
                    "summon_count": self.hub.verified_summon_count,
                    "cached": True,
                },
            )

        # 1. 严格校验玩家回合 6 格战斗指令面板已稳定弹出（彻底杜绝房间「物品」图标误触发与开场动画抢跑）
        ocr_btns = run_ocr_items(context, argv.image, roi=(20, 885, 680, 390))
        in_combat_menu = is_active_combat_command_panel(argv.image, ocr_btns, self.hub.templates_dir)
        if mode != "inspect" and not in_combat_menu:
            return None

        target_img = ensure_720p(argv.image)
        ctrl = context.tasker.controller
        is_live_adb = self.hub.is_live

        # 2. 实机新进战斗首回合：短轮询等红血条渲染稳定（连续两帧计数一致立刻采用），替代固定 0.6s 死等
        first_check_this_battle = (
            mode in ("need_reroll", "ready_fight")
            and not self.hub.in_battle_verified
            and not self.hub.battle_turn1_checked
        )
        if first_check_this_battle and is_live_adb:
            target_img, ocr_btns = self._wait_stable_bars(context, ctrl, target_img, ocr_btns)
            if target_img is None:
                return None

        stats = count_left_summon_bars(target_img)
        s_cnt = int(stats["summon_count"])

        if first_check_this_battle and is_live_adb:
            # 仅在确定要做出开打或逃跑决策前落盘首回合召唤物检测调试图
            vis = render_summon_debug_image(target_img, stats)
            dbg_path = self.hub.project_root / "logs" / "smoke" / "live_combat_summon_debug.png"
            save_image_unicode(dbg_path, vis)
            print(
                f"[Combat] 首回合召唤物实机检测: summon_count={s_cnt}, "
                f"player_detected={stats['player_detected']} "
                f"(要求>={self.hub.min_summons}, 已重随={self.hub.reroll_count}/{self.hub.max_rerolls}, "
                f"调试图={dbg_path})"
            )
            self.hub.verified_summon_count = s_cnt

        detail = {
            "summon_count": s_cnt,
            "player_detected": bool(stats["player_detected"]),
            "min_summons": self.hub.min_summons,
            "reroll_count": self.hub.reroll_count,
            "max_rerolls": self.hub.max_rerolls,
            "in_battle_verified": self.hub.in_battle_verified,
        }

        if mode == "inspect":
            return CustomRecognition.AnalyzeResult(box=(20, 330, 355, 575), detail=detail)

        if mode == "need_reroll":
            if (
                not self.hub.in_battle_verified
                and s_cnt < self.hub.min_summons
                and self.hub.reroll_count < self.hub.max_rerolls
            ):
                # 必须优先匹配真实「逃跑」按钮框
                escape_box: Optional[tuple[int, int, int, int]] = None
                for t, b, _ in ocr_btns:
                    if "逃跑" in t:
                        escape_box = (b[0], b[1], b[2], b[3])
                        break
                if escape_box is None:
                    escape_box = (35, 1155, 310, 100)
                self.hub.battle_turn1_checked = True
                detail["decision"] = "escape_reroll"
                return CustomRecognition.AnalyzeResult(box=escape_box, detail=detail)
            # ITEM-3：本帧已完成权威计数，标记首回合检测完成，
            # 避免紧随其后的 HandleCombatFight 再等一轮「血条稳定」并重复打印首回合检测
            self.hub.battle_turn1_checked = True
            self.hub.verified_summon_count = s_cnt
            return None

        if mode == "ready_fight":
            if (
                self.hub.in_battle_verified
                or s_cnt >= self.hub.min_summons
                or self.hub.reroll_count >= self.hub.max_rerolls
            ):
                if self.hub.reroll_count >= self.hub.max_rerolls and not self.hub.in_battle_verified:
                    print(
                        f"[Combat] 已达最大重随上限 ({self.hub.max_rerolls})，"
                        f"当前召唤物={s_cnt}，强制开打防死循环。"
                    )
                self.hub.in_battle_verified = True
                self.hub.battle_turn1_checked = True
                # 优先 OCR 匹配「堡垒」，否则使用第二排左侧固定 ROI 兜底
                skill_box = self.hub.skill_fallback_roi
                for t, b, _ in ocr_btns:
                    if self.hub.skill_keyword in t:
                        skill_box = (b[0], b[1], b[2], b[3])
                        break
                detail["decision"] = "cast_fortress"
                detail["skill_box"] = list(skill_box)
                self.hub.skill_cached_box = tuple(int(v) for v in skill_box)
                return CustomRecognition.AnalyzeResult(box=skill_box, detail=detail)
            return None

        return None


ROOM_SETTLED_HINTS: tuple[str, ...] = ("房间攻略完成", "获得战利品")
# 新版结算弹窗整体下移：「房间攻略完成」落在 y≈515、「获得战利品」y≈574（旧 ROI 只到 440 全漏），
# 底部绿色「继续」在 y≈1155（实测 live_chest_floor_02.png）。
ROOM_COMPLETE_TITLE_ROI: tuple[int, int, int, int] = (150, 210, 420, 440)
ROOM_COMPLETE_CONTINUE_ROI: tuple[int, int, int, int] = (140, 1080, 440, 180)
ROOM_COMPLETE_CONTINUE_FALLBACK: tuple[int, int] = (360, 1155)


def texts_hint_room_settled(texts: list[str]) -> bool:
    """纯文本判定：画面是否为「房间攻略完成 / 获得战利品」结算层。"""
    joined = " ".join(str(t or "") for t in texts)
    return any(k in joined for k in ROOM_SETTLED_HINTS)


def find_bottom_continue_point(
    items: list[tuple[str, list[int], float]]
) -> Optional[tuple[int, int]]:
    """在结算弹窗底部区找绿色「继续」按钮中心；命中不到返回 None（调用方用兜底坐标）。"""
    best: Optional[list[int]] = None
    for t, b, _ in items:
        if "继续" not in str(t).replace(" ", ""):
            continue
        if b[1] < ROOM_COMPLETE_CONTINUE_ROI[1]:
            continue
        if best is None or b[1] > best[1]:
            best = b
    if best is None:
        return None
    return (int(best[0] + best[2] / 2), int(best[1] + best[3] / 2))


class ChestPriorityReco(CustomRecognition):
    """「砥砺前行」过层三选一宝箱 4 级优先级识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        # 1. 先确认画面存在「砥砺前行」标题且不存在覆盖在上方的结算层。
        # v1.1.4：新版结算弹窗整体下移——「房间攻略完成 / 获得战利品」落在 y≈515/574，
        # 旧 ROI 只到 y=440 完全漏检，脚本会在结算页上重复选箱、点不中「继续」卡 41 秒。
        header_items = run_ocr_items(context, argv.image, roi=ROOM_COMPLETE_TITLE_ROI)
        header_txt = " ".join(t for t, _, _ in header_items)
        if "砥砺前行" not in header_txt or texts_hint_room_settled([header_txt]):
            return None

        # 2. OCR 识别左/中/右三个宝箱上方标题区；结算弹窗下这一区会读到「房间攻略完成 /
        #    获得战利品」，必须一并排除，绝不在结算页上重新选箱。
        title_items = run_ocr_items(context, argv.image, roi=(35, 460, 650, 125))
        if texts_hint_room_settled([t for t, _, _ in title_items]):
            print("[Chest] 画面已是「房间攻略完成」结算层（获得战利品），跳过宝箱选择。")
            return None
        choice = select_best_chest(title_items, self.hub.chest_priority)
        cx, cy = choice["click_point"]
        box = (cx - 55, cy - 55, 110, 110)
        return CustomRecognition.AnalyzeResult(box=box, detail=choice)


class MinimapMonsterReco(CustomRecognition):
    """纪念碑整层小地图绿边活动怪残留检测识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        param = parse_json_param(argv.custom_recognition_param)
        info = detect_minimap_green_monsters(argv.image)
        expect_clear = param.get("expect_clear", None)

        if expect_clear is True and info["has_remaining"]:
            return None
        if expect_clear is False and not info["has_remaining"]:
            return None

        return CustomRecognition.AnalyzeResult(box=(45, 480, 630, 515), detail=info)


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
            self.hub.total_floors = 0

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
        if not parsed:
            if suspicious_floor1:
                tot_dyn = int(self.hub.total_floors or EVENT_MONUMENT_FLOORS)
                fallback_floor = max(2, min(tot_dyn - 1, self.hub.last_floor_num or tot_dyn - 1))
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
        tot_f, tot_locked = apply_total_floors_lock(tot_f, int(self.hub.total_floors or 0), self.hub.last_floor_num)
        if tot_locked:
            print(
                f"[Floor] 总层数锁定：本帧 OCR 读到 OF {parsed[1]}，按已确认的 OF {tot_f} 处理"
            )

        # FIX-1：OCR 把「房间 11」漏读成「房间 1」（如「房间IOF12」「房间1OF12」）时按当帧证据纠正，
        # 避免误触发第 1 层选路节点；也不能只靠 hub.last_floor_num（断点续打时它是 0）。
        if cur_f == 1 and tot_f >= 2:
            fixed = correct_room1_misread(cur_f, tot_f, wide_texts, self.hub.last_floor_num)
            if fixed == cur_f and suspicious_floor1:
                fixed = max(2, min(tot_f - 1, self.hub.last_floor_num or tot_f - 1))
            if fixed != cur_f:
                print(
                    f"[Floor] OCR 读到「房间 1 OF {tot_f}」（之路标签={has_path}、镇守者/开启之门={has_marker}、"
                    f"已知层={self.hub.last_floor_num}）-> 纠正为「房间 {fixed} OF {tot_f}」，交由普通层清怪流程。"
                )
                cur_f = fixed

        # ITEM-008 单调递增护栏：同一座碑内 OCR 漏读掉回更小层号时，按已知层保持推进，杜绝回退第 1 层空转
        # v1.1.1：大跨度跳层与回退都要连续帧确认，单帧把 3 读成 11 不许改写已知层（否则整座碑锁死）
        jump_frames, jump_secs = self.hub.note_floor_reading(cur_f)
        guarded_f, guarded = apply_monotonic_floor_guard(
            cur_f, tot_f, self.hub.last_floor_num, jump_frames, jump_secs
        )
        if guarded:
            direction = "回退" if cur_f < self.hub.last_floor_num else "大跨度跳层"
            print(
                f"[Floor] 楼层号{direction}（读到 {cur_f}，已知 {self.hub.last_floor_num}，总数 {tot_f}，"
                f"同值 {jump_frames} 帧 {jump_secs:.1f}s）-> 单调递增护栏保持第 {guarded_f} 层"
            )
            cur_f = guarded_f
        self.hub.sync_floor(cur_f, tot_f)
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


class PressToFightReco(CustomRecognition):
    """通用「长按进入战斗」确认页识别器：全屏 OCR，不依赖按钮 ROI 与按钮颜色。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        if time.time() < self.hub.press_to_fight_suppressed_until:
            return None
        box = find_press_to_fight_button(context, argv.image)
        if box is None:
            return None
        return CustomRecognition.AnalyzeResult(
            box=box,
            detail={
                "center": [box[0] + box[2] // 2, box[1] + box[3] // 2],
                "long_press_ms": self.hub.boss_long_press_ms,
            },
        )


class DpadPassableReco(CustomRecognition):
    """左下角十字方向键亮暗（可通行方向）识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        passable = detect_dpad_passable(argv.image, self.hub.templates_dir)
        self.hub.navigator.update_passable(passable)
        nxt = self.hub.navigator.next_exploration_move()
        pt = DPAD_CLICK_POINTS.get(nxt, (176, 1101)) if nxt else (176, 1101)
        detail = {
            "passable": passable,
            "pos": list(self.hub.navigator.pos),
            "visited_count": len(self.hub.navigator.visited),
            "next_move": nxt,
        }
        return CustomRecognition.AnalyzeResult(
            box=(pt[0] - 25, pt[1] - 25, 50, 50),
            detail=detail,
        )


class MonsterTagReco(CustomRecognition):
    """普通层当前房间活动怪头顶黑底白框标签识别器（默认跳过「宝箱」与「开启之门」）。"""

    IGNORE_KEYWORDS = (
        "开启之门",
        "离开",
        "聊天",
        "任务",
        "图鉴",
        "纪念碑",
        "物品",
        "房间",
        "Monument",
        "野兽之路",
        "战士之路",
        "法师之路",
        "盗贼之路",
        "最终头目",
        # 小地图/结算界面淡出残影，绝不能被当成怪物标签点掉
        "结束于",
        "分钟",
        "获得战利品",
        "砥砺前行",
        # ITEM-4：「瓦肯纪念裤！」等纪念碑装备/门牌 OCR 误读曾被当成怪物名点掉，导致提前进门跳怪
        "纪念",
        "瓦肯",
        "以斯拉",
        "索尔",
        "狄蜜特",
        # 实测误点：物品/战利品/UI 文案被当成怪物标签连点（X生命药水 / 月咖三 等）
        "药水",
        "卷轴",
        "钥匙",
        "欧币",
        "材料",
        "代币",
        "装备",
        "武器",
        "护甲",
        "饰品",
        "生命",
        "魔力",
        "经验",
        "金币",
        "任务",
        "图鉴",
        "物品",
    )

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        img = ensure_720p(argv.image)
        # 纵向覆盖 y=110..950、横向 x=20..700，完整覆盖双联石台南侧与 L 形大石台右下角 (x≈545,y≈885) 的镇守者标签，
        # 同时下界停在 y=950 以上，物理避开 y>=965 的左下十字方向键与底部功能圆钮
        items = run_ocr_items(context, img, roi=(20, 110, 680, 840))
        candidates: list[tuple[float, str, list[int]]] = []

        for text, box, _sc in items:
            t = text.strip()
            if not t:
                continue
            if "开启之门" in t:
                self.hub.navigator.record_gate_here()
                continue
            if not is_monster_tag_text(t, self.hub.pickup_ground_chest):
                continue

            x, y, w, h = box
            cx, cy = x + w / 2.0, y + h / 2.0
            # 保护底线：绝不点击 y>935 的底部圆钮与十字方向键区
            if cy > 935:
                continue
            # 左侧 HUD 竖带（聊天/图鉴/星光树，x≈20~90, y≈110~400）实测会被 OCR 读成怪名，
            # 007 夜跑就因点到 (50,271) 打开面板导致无法退回大地图而熔断
            if cx < 95 and cy < 420:
                continue

            # 校验文字周围确实是黑底标签框（深色背景均值 < 80）
            px1, py1 = max(0, x - 8), max(0, y - 6)
            px2, py2 = min(720, x + w + 8), min(1280, y + h + 6)
            patch = img[py1:py2, px1:px2]
            gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
            dark_ratio = float(np.count_nonzero(gray < 60)) / float(max(1, gray.size))
            if dark_ratio < 0.35:
                continue

            # 距离角色中心 (360, 540) 越近的当前石台怪物优先级越高
            dist = abs(cx - 360.0) + abs(cy - 540.0)
            if self.hub.tag_point_blacklisted(int(cx), int(cy)):
                continue
            candidates.append((dist, t, box))

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0])
        _, best_txt, best_box = candidates[0]
        return CustomRecognition.AnalyzeResult(
            box=tuple(best_box),
            detail={"tag": best_txt, "box": best_box},
        )


def is_monster_tag_text(text: str, pickup_ground_chest: bool = False) -> bool:
    """活动怪黑底标签的纯文本谓词（供离线单测）：排除门/宝箱/纪念碑与 OCR 噪点。"""
    t = str(text).strip()
    if not t:
        return False
    if "开启之门" in t:
        return False
    if "宝箱" in t and not pickup_ground_chest:
        return False
    if any(kw in t for kw in MonsterTagReco.IGNORE_KEYWORDS):
        return False
    meaningful = re.sub(r"[\s\W_0-9]+", "", t)
    return len(meaningful) >= 2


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
        if not has_leave_room_button(img, hub.templates_dir):
            hub.forget_floor_context()
            return True
        print(
            f"[LeaveRoom] 仍在纪念碑房间内，点击左上「离开」{LEAVE_ROOM_BUTTON_PT} "
            f"退塔 (尝试 {attempt}/{max_tries})..."
        )
        ctrl.post_click(*LEAVE_ROOM_BUTTON_PT).wait()
        if not hub.sleep(0.9):
            return False

        after = ensure_720p(ctrl.post_screencap().wait().get())
        confirm = has_leave_confirm(after, hub.templates_dir)
        click_pt: Optional[tuple[int, int]] = None
        if confirm.get("found"):
            print(
                f"[LeaveRoom] 弹出「离开纪念碑」二次确认框 (模板 score={confirm['score']:.2f})，"
                f"点击「确认」{LEAVE_CONFIRM_CLICK_POINT}..."
            )
            click_pt = LEAVE_CONFIRM_CLICK_POINT
        elif ocr_items is not None:
            ocr_pt = find_leave_confirm_click_point(ocr_items(after))
            if ocr_pt is not None:
                print(
                    f"[LeaveRoom] 模板未命中 (score={float(confirm.get('score') or 0.0):.2f})，"
                    f"改由 OCR 兜底找到退塔确认按钮 {ocr_pt}，点击「确认」..."
                )
                click_pt = ocr_pt
            else:
                print(
                    f"[LeaveRoom] 模板与 OCR 均未找到退塔确认按钮 "
                    f"(score={float(confirm.get('score') or 0.0):.2f})，下一轮复检。"
                )
        if click_pt is not None:
            ctrl.post_click(*click_pt).wait()
            if not hub.sleep(1.2):
                return False

    final = ensure_720p(ctrl.post_screencap().wait().get())
    left = not has_leave_room_button(final, hub.templates_dir)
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
    """退塔；失败则保存现场截图并把停机原因写进 hub.fatal_reason，由主循环安全停机。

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


class DefeatScreenReco(CustomRecognition):
    """战斗意外阵亡/翻车界面识别器。"""

    DEFEAT_KEYWORDS = ("战败", "被击败", "你倒下了", "阵亡", "败北")

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        items = run_ocr_items(context, argv.image, roi=(100, 60, 520, 500))
        for t, box, _ in items:
            if any(k in t for k in self.DEFEAT_KEYWORDS):
                return CustomRecognition.AnalyzeResult(
                    box=tuple(box),
                    detail={"defeat_text": t},
                )
        return None


class VictoryScreenReco(CustomRecognition):
    """战斗结算页识别器。

    普通怪显示「胜利!」、门之守护者与头目显示「击倒头目！」、爆稀有装备/升级时标题变为「已获苦难装备！」等，
    但所有战斗胜利结算页均带有专属「获得战利品」区域与底部绿色「继续」按钮。
    """

    VICTORY_KEYWORDS = ("胜利", "击倒", "已获", "苦难", "等级提升")
    LOOT_KEYWORDS = ("获得战利品", "战利品", "继续")

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        items = run_ocr_items(context, argv.image, roi=(110, 60, 500, 460))
        texts = [t for t, _, _ in items]
        joined = " ".join(texts)
        has_loot_header = "获得战利品" in joined
        has_vic_title = any(k in joined for k in self.VICTORY_KEYWORDS)
        if not has_loot_header and not has_vic_title:
            return None

        btm_items = run_ocr_items(context, argv.image, roi=(160, 1060, 400, 180))
        btm_joined = " ".join(t for t, _, _ in btm_items)
        has_continue = "继续" in btm_joined or "继续" in joined

        if has_loot_header and (has_vic_title or has_continue):
            return CustomRecognition.AnalyzeResult(
                box=(160, 60, 400, 380),
                detail={"victory_text": joined[:60]},
            )
        if has_vic_title and (any(k in joined for k in self.LOOT_KEYWORDS) or has_continue):
            return CustomRecognition.AnalyzeResult(
                box=(160, 60, 400, 380),
                detail={"victory_text": joined[:60]},
            )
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
        if row is None:
            print(f"[Drawer] 未在抽屉里找到 {monument_name} 行，回落地图模板搜索")
            ctrl.post_click(*DRAWER_CLOSE_PT).wait()
            if not self.hub.sleep(0.8):
                return False
            return False
        text, box, cd = row
        if not drawer_row_is_ready(cd):
            print(f"[Drawer] {text} 冷却显示 {cd} 分钟（>=2 视为冷却中），本次跳过")
            self.hub.drawer_cooldown_hit = True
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
            score, loc, hit_scale = match_map_template(
                img, tpl, scales=MAP_MATCH_SCALES + (0.4, 0.5, 0.6, 2.0, 2.5, 3.0, 4.0)
            )
            if score >= MAP_MATCH_THRESHOLD:
                dx, dy = scale_click_offset(meta.get("click_offset") or (0, 0), hit_scale)
                cx = max(45, min(680, loc[0] + dx))
                cy = max(120, loc[1] + dy)
                safe_rect = meta.get("pin_safe_rect")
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
                    score, loc, hit_scale = match_map_template(img, tpl)
                    dx, dy = scale_click_offset(meta.get("click_offset") or (0, 0), hit_scale)
                    cx = max(45, min(680, loc[0] + dx))
                    cy = max(120, min(PIN_LEFT_ZONE_Y_MAX, loc[1] + dy))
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
        candidates += [
            (480, 1000),
            (480, 900),
            (360, 1000),
            (560, 950),
            (240, 1000),
            (600, 1040),
            (300, 900),
            (480, 1080),
        ]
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
        safe_rect = meta.get("pin_safe_rect")
        last_pin_screen: Optional[np.ndarray] = None

        for off_idx, raw_off in enumerate(offsets, start=1):
            dx, dy = scale_click_offset(raw_off, hit_scale)
            y_lo, y_hi = meta.get("pin_y_range", (120, 995))
            tx = max(45, min(680, mx + dx))
            ty = max(int(y_lo), min(int(y_hi), my + dy))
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
            if self.hub.is_live:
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
        self.hub.drawer_cooldown_hit = False
        for drawer_try in range(2):
            if not self._jump_via_drawer(context, ctrl, monument_name):
                if self.hub.drawer_cooldown_hit:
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
                        has_resume = False
                        if tpl_resume is not None:
                            roi_res = cur[405:510, 10:105]
                            _, rv, _, _ = cv2.minMaxLoc(
                                cv2.matchTemplate(roi_res, tpl_resume, cv2.TM_CCOEFF_NORMED)
                            )
                            has_resume = rv >= 0.68
                        if resumed_times < 3 and has_resume:
                            resumed_times += 1
                            just_resumed = True
                            print(
                                f"[Travel] 检测到寻路中途暂停，点击左侧「继续旅程」接力 ({resumed_times})..."
                            )
                            ctrl.post_click(55, 465).wait()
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
            if tpl_resume is not None:
                roi_res = cur[405:510, 10:105]
                if roi_res.shape[0] >= tpl_resume.shape[0] and roi_res.shape[1] >= tpl_resume.shape[1]:
                    _, rv, _, _ = cv2.minMaxLoc(
                        cv2.matchTemplate(roi_res, tpl_resume, cv2.TM_CCOEFF_NORMED)
                    )
                    if rv >= 0.68:
                        # 死循环熔断：连按 2 次「继续旅程」画面几乎没变化 = 该落点不可达，立刻换兜底
                        if resume_prev is not None:
                            diff = float(
                                np.abs(cur.astype(np.int16) - resume_prev.astype(np.int16)).mean()
                            )
                            resume_streak = resume_streak + 1 if diff < 0.8 else 1
                        else:
                            resume_streak = 1
                        print(
                            f"[Travel] 补步前检测到「继续旅程」(score={rv:.2f})，先接力寻路 "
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
                        ctrl.post_click(55, 465).wait()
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
        monument_name = param.get("monument") or self.hub.target_monument_to_open
        if not monument_name:
            monument_name = self.hub.monument_order[0]
        self.hub.target_monument_to_open = monument_name
        return self.travel_to(context, monument_name)


# v1.1.3 进门双选项「下卡」定位：固定回退点 (408, 880) 在面板整体下移 84px 的以斯拉排版里
# 会压进上卡（大纪念碑·默认模式），直接把人送进 13 层普通模式。改成两种实景证据优先、写死坐标退场。
LOWER_CARD_TEXT_KEYWORDS: tuple[str, ...] = ("SCRUUG", "FROSTFALLEN", "CHAPTER")
LOWER_CARD_TEXT_ROI: tuple[int, int, int, int] = (110, 430, 580, 620)
ENTER_BTN_ROI: tuple[int, int, int, int] = (100, 700, 605, 480)
LOWER_CARD_ABOVE_ENTER_BTN_PX: int = 130
LOWER_CARD_CLICK_X: int = 408
LOWER_CARD_Y_MIN: int = 430
LOWER_CARD_Y_MAX: int = 1160
# v1.1.4：ClickMonumentFloatingTag 的 post_delay 只有 300ms，弹窗顶部「大纪念碑」刚画出来
# 就会触发进门动作，此时下半截活动卡与「长按进入」还没渲染。这里等弹窗内容就绪再定位。
MODAL_READY_TIMEOUT_S: float = 2.5
MODAL_READY_POLL_S: float = 0.35
MODAL_READY_SETTLE_S: float = 0.25


def is_resume_button_text(text: str) -> bool:
    """是否为单卡「大纪念碑」面板的「继续」按钮文案（排除「继续旅程」）。"""
    txt = str(text or "").strip().replace(" ", "")
    return txt in ("继续", "继续进入") or (len(txt) <= 4 and txt.endswith("继续") and "旅程" not in txt)


def texts_hint_modal_ready(texts: list[str]) -> bool:
    """纯文本判定：进门弹窗是否已渲染出可用元素（只有标题「大纪念碑」不算就绪）。"""
    if any("默认模式" in t for t in texts):
        return True
    if any("长按进入" in t.replace(" ", "") for t in texts):
        return True
    return any(is_resume_button_text(t) for t in texts)


def find_lower_card_text_point(
    items: list[tuple[str, list[int], float]]
) -> Optional[tuple[int, int]]:
    """OCR 命中下方活动卡文案（SCRUUG / FROSTFALLEN / CHAPTER）时返回该行中心点。

    只认全大写标题行——实机卡名是「MONUMENT OF SCRUUG」「FROSTFALLEN: CHAPTER 7」这种排版，
    而卡内正文「Scruug has filled this monument…」含小写且只是叙述，点它等于盲点；
    多行命中时取最下面那行（下卡排在上卡之下），避免又落回上卡。
    """
    best: Optional[list[int]] = None
    best_cy = -1
    for t, b, _ in items:
        if not any(k in t.replace(" ", "").upper() for k in LOWER_CARD_TEXT_KEYWORDS):
            continue
        if any(ch.islower() for ch in t):
            continue
        cy = int(b[1] + b[3] / 2)
        if not (LOWER_CARD_Y_MIN <= cy <= LOWER_CARD_Y_MAX):
            continue
        if cy > best_cy:
            best, best_cy = b, cy
    if best is None:
        return None
    return (int(best[0] + best[2] / 2), int(best[1] + best[3] / 2))


def find_enter_button_point(items: list[tuple[str, list[int], float]]) -> Optional[tuple[int, int]]:
    """OCR 命中粉色「长按进入」按钮时返回按钮中心（不含战斗确认页的「长按进入战斗」）。"""
    for t, b, _ in items:
        txt = t.replace(" ", "")
        if "长按进入" in txt or ("长按" in txt and "战斗" not in txt):
            return (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
    return None


class SelectEventCardAndOpenAct(CustomAction):
    """阶段 1：在双选项界面按相对锚点定位选中下方活动卡片（不依赖黄框颜色、不写死活动名），
    并在全宽底部区域 (y=830..1160) 动态定位粉色「长按进入」按钮（兼容多行祝福偏移与免费/耗钥匙排版）。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def find_resume_button(self, context: Context, image: np.ndarray) -> Optional[tuple[int, int]]:
        """单卡「大纪念碑」面板的粉色「继续」按钮中心；找不到返回 None。

        该面板在碑的刷新窗口没走完时出现（无「长按进入」），按钮在屏幕中下部。
        """
        for t, b, _ in run_ocr_items(context, ensure_720p(image), roi=(100, 560, 605, 480)):
            if is_resume_button_text(t):
                return (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
        return None

    def _modal_ready(self, img: np.ndarray, items: list[tuple[str, list[int], float]]) -> bool:
        """弹窗当前帧是否已渲染就绪：下卡文案 /「默认模式」/「长按进入」/ 粉色按钮 /「继续」任一出现即可。"""
        if find_lower_card_text_point(items) is not None:
            return True
        if texts_hint_modal_ready([t for t, _, _ in items]):
            return True
        return self.find_pink_enter_button(img) is not None

    def _await_modal_ready(self, context: Context, ctrl: Controller) -> Optional[np.ndarray]:
        """等进门弹窗渲染完成，返回就绪后的稳定帧；超时/停机返回 None。

        实机 20:30:30 索尔、20:30:31 狄蜜特连续栽的就是这个竞态：弹窗顶部「大纪念碑」
        刚出现就触发本动作，下半截活动卡与「长按进入」还没画出来，v1.1.3 去掉盲点后
        首帧扫不到就直接判失败。现在最多等 MODAL_READY_TIMEOUT_S，每 MODAL_READY_POLL_S
        重截一帧，就绪后再稳 MODAL_READY_SETTLE_S 才正式定位。
        """
        deadline = time.time() + MODAL_READY_TIMEOUT_S
        while True:
            if self.hub.should_stop():
                return None
            img = ensure_720p(ctrl.post_screencap().wait().get())
            items = run_ocr_items(context, img, roi=(0, 0, 720, 1280))
            if self._modal_ready(img, items):
                if not self.hub.sleep(MODAL_READY_SETTLE_S):
                    return None
                return ensure_720p(ctrl.post_screencap().wait().get())
            if time.time() >= deadline:
                self._report_modal_not_ready(img, items)
                return None
            if not self.hub.sleep(MODAL_READY_POLL_S):
                return None

    def _report_modal_not_ready(
        self, img: np.ndarray, items: list[tuple[str, list[int], float]]
    ) -> None:
        """等满超时仍无可用元素：落盘最后一帧并打印该帧全部 OCR 文本（方便以后出现新文案时定位）。"""
        texts = [t for t, _, _ in items]
        shot = self.hub.project_root / "logs" / "smoke" / "live_modal_locate_failed.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        imwrite_utf8(shot, img)
        print(
            f"[OpenMonument] 等 {MODAL_READY_TIMEOUT_S:.1f}s 后进门弹窗仍未渲染出可用元素"
            f"（无下卡文案 /「默认模式」/「长按进入」/「继续」），放弃本次开启；现场截图: {shot}"
        )
        print(f"[OpenMonument] 该帧 OCR 全文 {len(texts)} 条: {texts}")

    def _enter_via_resume_button(
        self, context: Context, ctrl: Controller, img: np.ndarray
    ) -> Optional[bool]:
        """单卡「大纪念碑」面板走粉色「继续」进入。

        返回 True=已进入关卡、False=点完仍停在该面板、None=画面上没有「继续」按钮。
        """
        cont = self.find_resume_button(context, img)
        if cont is None:
            return None
        print(f"[OpenMonument] 单卡「大纪念碑」面板：点击「继续」({cont[0]}, {cont[1]}) 进入...")
        ctrl.post_click(cont[0], cont[1]).wait()
        if not self.hub.sleep(2.6):
            return False
        after = ensure_720p(ctrl.post_screencap().wait().get())
        top_items = run_ocr_items(context, after, roi=(15, 25, 520, 180))
        if parse_room_floor([t for t, _, _ in top_items]) is not None:
            return True
        modal_items = run_ocr_items(context, after, roi=(110, 440, 575, 360))
        still_modal = any(
            ("大纪念碑" in t or "刷新剩余" in t or "默认模式" in t) for t, _, _ in modal_items
        )
        if not still_modal and find_close_x_button(after, self.hub.templates_dir) is None:
            return True
        print("[OpenMonument] 点「继续」后仍停在单卡面板，转下一次尝试。")
        return False

    @staticmethod
    def find_pink_enter_button(image: np.ndarray) -> Optional[tuple[int, int]]:
        """色彩兜底：在底部区域 [830:1165, 130:695] 定位粉红渐变「长按进入」按钮中心。"""
        img = ensure_720p(image)
        y0, x0 = 830, 130
        roi = img[y0:1165, x0:695]
        b = roi[:, :, 0].astype(np.int32)
        g = roi[:, :, 1].astype(np.int32)
        r = roi[:, :, 2].astype(np.int32)
        pink_mask = ((r > 180) & (g >= 55) & (g <= 155) & (b >= 75) & (b <= 190) & ((r - g) >= 45)).astype(
            np.uint8
        ) * 255
        n_cc, _, stats, centroids = cv2.connectedComponentsWithStats(pink_mask)
        best_area = 0
        best_pt: Optional[tuple[int, int]] = None
        for i in range(1, n_cc):
            area = int(stats[i, cv2.CC_STAT_AREA])
            w = int(stats[i, cv2.CC_STAT_WIDTH])
            h = int(stats[i, cv2.CC_STAT_HEIGHT])
            if area >= 1500 and w >= 80 and h >= 35 and area > best_area:
                best_area = area
                best_pt = (int(centroids[i][0]) + x0, int(centroids[i][1]) + y0)
        return best_pt

    def _card_y_from_default_mode_anchor(self, context: Context, img: np.ndarray) -> Optional[int]:
        """「默认模式」锚点下方最近一行文字 +40px 作为卡片中心；锚点下方没有文字就返回 None。"""
        default_desc_y: Optional[int] = None
        below_candidates: list[int] = []
        for t, b, _ in run_ocr_items(context, img, roi=(110, 430, 580, 530)):
            cy = int(b[1] + b[3] / 2)
            if not t.strip():
                continue
            if "默认模式" in t and default_desc_y is None:
                default_desc_y = cy
            else:
                below_candidates.append(cy)
        if default_desc_y is None:
            return None
        below = [cy for cy in below_candidates if cy > default_desc_y + 25]
        return (min(below) + 40) if below else None

    def _compute_lower_card_center(
        self, context: Context, img: np.ndarray, attempt: int = 0
    ) -> Optional[tuple[int, int]]:
        """定位下方第 2 张「活动模式」卡片的点击点；四种手段全部失手时返回 None。

        v1.1.3：实机对比瓦肯与以斯拉的同款双选项面板，「长按进入」分别落在 y=978 与 y=1062
        （以斯拉的面板整体低 84px），旧的固定回退点 880 在以斯拉上刚好压进上卡
        「大纪念碑·以默认模式进入」，把人送进 13 层普通模式。改为只认实景证据：
          1) OCR 直接命中下卡文案（SCRUUG / FROSTFALLEN / CHAPTER）——最可靠；
          2) 用当前画面「长按进入」按钮的实时 y 向上反推 130px，面板整体下移也跟得上；
          3) 「默认模式」锚点下方确有文字时取最近一行再下移 40px；
          4) 都不成立就放弃本次点击（由 run() 关掉弹窗判失败），绝不再退到写死的 880。
        """
        card_y: Optional[int] = None

        by_text = find_lower_card_text_point(
            run_ocr_items(context, img, roi=LOWER_CARD_TEXT_ROI)
        )
        if by_text is not None:
            card_y = by_text[1]
        else:
            btn = find_enter_button_point(run_ocr_items(context, img, roi=ENTER_BTN_ROI))
            if btn is None:
                btn = self.find_pink_enter_button(img)
            if btn is not None:
                card_y = btn[1] - LOWER_CARD_ABOVE_ENTER_BTN_PX
            else:
                card_y = self._card_y_from_default_mode_anchor(context, img)
        if card_y is None:
            return None

        # 模式层 `entry_card`：event_lower=下方活动卡（v1.0 唯一实机验收过的策略）；
        # default_upper=上方「大纪念碑·以默认模式进入」那张（预留给 13 层普通模式类玩法），
        # 只做落点上移，未在实机上验收过，别在 12 层活动模式里打开。
        if self.hub.entry_card == "default_upper":
            card_y -= 140

        card_y = apply_card_select_offset(card_y, attempt, self.hub.card_select_offset_px)
        card_y = max(LOWER_CARD_Y_MIN, min(LOWER_CARD_Y_MAX, card_y))
        return (LOWER_CARD_CLICK_X, card_y)

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        lp_ms = max(1600, self.hub.open_long_press_ms)
        # v1.1.1：开启新碑前必须清掉上一座碑的楼层记忆（跨碑残留会把新碑第 3 层锁死成 11 层）
        self.hub.forget_floor_context()

        for attempt in range(2):
            if self.hub.should_stop():
                return False
            # 弹窗动画可能还没播完（顶部「大纪念碑」刚出现、下半截没渲染），先等就绪再定位
            img0 = self._await_modal_ready(context, ctrl)
            if img0 is None:
                if self.hub.should_stop():
                    return False
                break
            card_pt = self._compute_lower_card_center(context, img0, attempt)
            if card_pt is None:
                # 定位不到下卡有两种可能：单卡「大纪念碑」面板（本来就没有两张卡），
                # 或画面根本不在进门弹窗。前者走「继续」进入，后者绝不盲点固定坐标。
                entered = self._enter_via_resume_button(context, ctrl, img0)
                if entered is True:
                    return True
                if entered is False:
                    continue
                print(
                    "[OpenMonument] 定位不到下方活动卡（无活动卡文案、无「长按进入」、也无「继续」），"
                    "不再盲点固定坐标，放弃本次开启。"
                )
                break
            card_x, card_y = card_pt
            print(f"[OpenMonument] 点击选中下方活动卡片 ({card_x}, {card_y}) [attempt={attempt + 1}]...")
            ctrl.post_click(card_x, card_y).wait()
            if not self.hub.sleep(0.65):
                return False

            # 在全宽大高度底部区 [100, 820, 605, 345] (覆盖 y=820..1165, 兼容耗钥匙靠右与本阵营免费布局) 查找「长按进入」
            img = ensure_720p(ctrl.post_screencap().wait().get())
            # 调试截图只在实机跑时落盘：离线单测喂的是固定样本，写回 logs/smoke 会把样本本身覆盖掉
            if self.hub.is_live:
                smoke_dir = self.hub.project_root / "logs" / "smoke"
                smoke_dir.mkdir(parents=True, exist_ok=True)
                imwrite_utf8(smoke_dir / "live_modal_card_selected.png", img)
            btn_x: Optional[int] = None
            btn_y: Optional[int] = None
            items = run_ocr_items(context, img, roi=(100, 820, 605, 345))
            for t, b, _ in items:
                if "长按进入" in t or ("长按" in t and "战斗" not in t):
                    btn_x = int(b[0] + b[2] / 2)
                    btn_y = int(b[1] + b[3] / 2)
                    break

            if btn_x is None or btn_y is None:
                pink_pt = self.find_pink_enter_button(img)
                if pink_pt is not None:
                    btn_x, btn_y = pink_pt

            if btn_x is None or btn_y is None:
                # 变体 B：单卡「大纪念碑 <碑名> … 刷新剩余时间」面板用粉色「继续」进入。
                # 该变体在碑的刷新窗口没走完时出现（实测 18:02 狄蜜特：无长按进入按钮，
                # 只有「继续」，旧逻辑会对着空白处连按两次长按然后判失败）。
                entered = self._enter_via_resume_button(context, ctrl, img)
                if entered is True:
                    return True
                if entered is False:
                    continue
                btn_x, btn_y = 558, min(1065, card_y + 210)

            print(f"[OpenMonument] 对「长按进入」({btn_x}, {btn_y}) 执行长按 {lp_ms}ms...")
            ctrl_long_press(ctrl, btn_x, btn_y, lp_ms)
            # 实测进塔后房间标题要 ~2s 才渲染出来，1.6s 会误判「没进去」而多按一轮
            if not self.hub.sleep(2.6):
                return False

            # 检查是否已经成功离开双选项弹窗（进入房间加载或已出现房间 1 OF 12）
            after = ensure_720p(ctrl.post_screencap().wait().get())
            top_items = run_ocr_items(context, after, roi=(15, 25, 520, 180))
            if parse_room_floor([t for t, _, _ in top_items]) is not None:
                return True
            modal_items = run_ocr_items(context, after, roi=(110, 440, 575, 360))
            still_in_modal = any(("默认模式" in t or "大纪念碑" in t) for t, _, _ in modal_items)
            if not still_in_modal and find_close_x_button(after, self.hub.templates_dir) is None:
                return True

        # 两次尝试仍停留在进门弹窗（如无钥匙或服务器冷却未完），主动点底部 X 退回干净大地图！
        after = ensure_720p(ctrl.post_screencap().wait().get())
        close_pt = find_close_x_button(after, self.hub.templates_dir) or (360, 1185)
        print(
            f"[OpenMonument] 警告：两次尝试后仍停留在进门弹窗（可能无钥匙或服务器冷却未到），"
            f"主动点击关闭按钮 {close_pt} 退回大地图！"
        )
        ctrl.post_click(close_pt[0], close_pt[1]).wait()
        self.hub.sleep(0.85)
        return False


class RecordTimerAndLeaveAct(CustomAction):
    """阶段 1：确认进入纪念碑房间（任意楼层，可能是续打的 2~12 层）后立刻记录独立 1 小时计时器，
    不选四路直接点左上「离开」。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        m_name = self.hub.target_monument_to_open or self.hub.state.round_state.get("current_monument")

        # ITEM-008 进图后的模式校验：活动纪念碑固定 12 层，普通纪念碑 13 层。
        # 若这一步进了 >12 层的房间，说明双选项选到了「大纪念碑·以默认模式进入」，立即退塔并判本次开启失败，
        # 绝不在普通模式里耗一整轮（007 轮次 3 就因此在瓦肯 13 层里空转了两小时）。
        if is_wrong_monument_mode(self.hub.total_floors, self.hub.expected_floors):
            print(
                f"[ModeCheck] 误进普通纪念碑模式（房间 {self.hub.last_floor_num} OF {self.hub.total_floors}，"
                f"本模式应为 {self.hub.expected_floors} 层）→ 立即退塔，本次开启判失败并换下一座。"
            )
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "wrong_mode_entered.png",
                ensure_720p(ctrl.post_screencap().wait().get()),
            )
            exit_monument_room_or_abort(
                ctrl,
                self.hub,
                ocr_items=lambda im: run_ocr_items(context, im, roi=(0, 0, 720, 1280)),
            )
            if m_name:
                self.hub.state.mark_monument_failed(m_name)
            self.hub.forget_floor_context()
            return False

        if m_name:
            ts = self.hub.state.record_monument_opened(m_name)
            print(
                f"[Timer] {m_name} 已确认开启（房间 {self.hub.last_floor_num or 1} OF {self.hub.total_floors}），"
                f"独立 1 小时冷却计时启动 (ts={int(ts)})！"
            )
        smoke_dir = self.hub.project_root / "logs" / "smoke"
        smoke_dir.mkdir(parents=True, exist_ok=True)
        imwrite_utf8(
            smoke_dir / "live_room1_entered.png",
            ensure_720p(ctrl.post_screencap().wait().get()),
        )

        # 点击左上角「离开」按钮 (53, 148) 返回大地图（等待 1.5s 让大地图底部 HUD 圆钮淡入完毕）
        ctrl.post_click(53, 148).wait()
        if not self.hub.sleep(1.5):
            return False

        # 若弹出离开确认弹窗（如「离开」/「确定」/「继续」），自动确认返回大地图
        img = ctrl.post_screencap().wait().get()
        items = run_ocr_items(context, img, roi=(150, 450, 460, 500))
        for t, b, _ in items:
            if any(k in t for k in ("确定", "确认", "离开", "是")) and b[0] > 300:
                ctrl.post_click(int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)).wait()
                time.sleep(1.0)
                break
        return True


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
        failed_set = set(self.hub.state.round_state.get("failed_monuments", []))

        # 将每个「继续」按钮与同槽位（上方 220px 内最近）的纪念碑名称配对，跳过本轮翻车纪念碑，
        # 再按「开启时间最早 = 剩余窗口最少」排序，优先清剩余时间最短的那一座。
        candidates: list[tuple[float, list[int], Optional[str], float]] = []
        now_ts = time.time()
        for cbox in continue_boxes:
            cy = cbox[1] + cbox[3] / 2.0
            matched_name: Optional[str] = None
            best_dy = 9999.0
            for t, lbox, _ in left_items:
                for m in self.hub.monument_order:
                    short = MONUMENT_MAP_META[m]["short_kw"]
                    if short in t:
                        dy = cy - lbox[1]
                        if 0 <= dy <= 260 and dy < best_dy:
                            best_dy = dy
                            matched_name = m
            if matched_name and matched_name in failed_set:
                print(f"[DailySlot] 跳过本轮已标记翻车的槽位: {matched_name}")
                continue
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

        if chosen_monument:
            self.hub.state.set_current_monument(chosen_monument)
        self.hub.forget_floor_context()
        self.hub.reset_battle_state()

        print(f"[DailySlot] 点击槽位绿色「继续」({cx}, {cy}), 目标纪念碑={chosen_monument}")
        ctrl.post_click(cx, cy).wait()
        time.sleep(1.5)
        return True


class ChooseUniquePathAct(CustomAction):
    """阶段 2：在「房间 1 OF 12」中选择本轮未使用的不重复之路并进入第 2 层。"""

    PATH_MOVE_HINT: dict[str, tuple[str, ...]] = {
        "野兽之路": ("up", "left"),
        "战士之路": ("up", "right"),
        "法师之路": ("down", "left"),
        "盗贼之路": ("down", "right"),
    }

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ctrl.post_screencap().wait().get()

        items = run_ocr_items(context, img, roi=(0, 150, 720, 760))
        visible_map: dict[str, list[int]] = {}
        for t, b, _ in items:
            for p in self.hub.four_paths:
                if p in t:
                    visible_map[p] = b

        target_path = self.hub.state.pick_unused_path(list(visible_map.keys()))
        print(
            f"[FourPaths] 本轮已用路线={self.hub.state.round_state.get('used_paths', [])} -> "
            f"本次分配不重复路线: {target_path}"
        )

        for attempt in range(6):
            if self.hub.should_stop():
                return False
            if target_path in visible_map:
                b = visible_map[target_path]
                px, py = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                ctrl.post_click(px, py).wait()
                time.sleep(0.9)

                # 检查是否弹出路线确认框（「取消」/「继续」）或已弹出「房间攻略完成」
                chk = ctrl.post_screencap().wait().get()
                c_items = run_ocr_items(context, chk, roi=(120, 260, 520, 960))
                for ct, cb, _ in c_items:
                    if "继续" in ct and cb[0] >= 280:
                        ctrl.post_click(int(cb[0] + cb[2] / 2), int(cb[1] + cb[3] / 2)).wait()
                        self.hub.state.mark_path_used(target_path)
                        time.sleep(1.0)
                        # 若紧接着弹出「房间攻略完成」底部继续，一并点掉
                        chk2 = ctrl.post_screencap().wait().get()
                        c2_items = run_ocr_items(context, chk2, roi=(140, 1050, 440, 180))
                        for ct2, cb2, _ in c2_items:
                            if "继续" in ct2:
                                ctrl.post_click(
                                    int(cb2[0] + cb2[2] / 2), int(cb2[1] + cb2[3] / 2)
                                ).wait()
                                time.sleep(1.0)
                                break
                        return True

            # 若需靠近目标传送门，按该路所在象限的亮白方向键移动一步后再点
            passable = detect_dpad_passable(img, self.hub.templates_dir)
            moved = False
            for d in self.PATH_MOVE_HINT.get(target_path, ("up", "right", "left", "down")):
                if passable.get(d, False):
                    dx_pt, dy_pt = DPAD_CLICK_POINTS[d]
                    ctrl.post_click(dx_pt, dy_pt).wait()
                    time.sleep(0.85)
                    moved = True
                    break
            if not moved:
                for d, ok in passable.items():
                    if ok:
                        dx_pt, dy_pt = DPAD_CLICK_POINTS[d]
                        ctrl.post_click(dx_pt, dy_pt).wait()
                        time.sleep(0.85)
                        break

            img = ctrl.post_screencap().wait().get()
            items = run_ocr_items(context, img, roi=(0, 150, 720, 760))
            visible_map.clear()
            for t, b, _ in items:
                for p in self.hub.four_paths:
                    if p in t:
                        visible_map[p] = b

        return False


class ExploreNormalFloorAct(CustomAction):
    """阶段 3：普通层（房间 2 ~ 11）单步闭环动作：打怪 -> 十字键 BFS -> 小地图绿怪 0 残留校验 -> 开启之门。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _open_minimap(self, ctrl: Controller) -> tuple[bool, np.ndarray]:
        """点击右下「纪念碑」开图并确认真的打开了，返回 (是否打开, 小地图帧)。"""
        ctrl.post_click(415, 1068).wait()
        found, mm_img = wait_until(
            ctrl,
            self.hub,
            lambda im: is_minimap_open(im, self.hub.templates_dir)["found"],
            max_wait=1.2,
            interval=0.15,
        )
        return found, mm_img

    def _close_minimap(self, ctrl: Controller) -> np.ndarray:
        """点击底部圆形 X 关闭小地图，返回关闭后的实时画面。"""
        ctrl.post_click(360, 1185).wait()
        _, img = wait_until(
            ctrl,
            self.hub,
            lambda im: not is_minimap_open(im, self.hub.templates_dir)["found"],
            max_wait=1.0,
            interval=0.15,
        )
        return img

    def _stable_minimap_parse(self, ctrl: Controller, first_img: np.ndarray) -> tuple[dict[str, Any], np.ndarray]:
        """小地图面板淡入期间解析会少台（实测首帧只出 2 台、真实 8 台），连采几帧取台数最多且定位有效的一次。"""
        best = parse_minimap_navigation(first_img, self.hub.templates_dir)
        best_img = first_img
        prev_count = len(best.get("platforms", [])) if best.get("player") is not None else -1
        for _ in range(2):
            if prev_count >= 0 and len(best.get("platforms", [])) >= 6:
                break
            if not self.hub.sleep(0.18):
                break
            img = ctrl.post_screencap().wait().get()
            info = parse_minimap_navigation(img, self.hub.templates_dir)
            cnt = len(info.get("platforms", []))
            if info.get("player") is not None and cnt > len(best.get("platforms", [])):
                best, best_img = info, img
            if cnt == prev_count and info.get("player") is not None:
                break
            prev_count = cnt
        return best, best_img

    def _relocalize_minimap(
        self,
        ctrl: Controller,
        context: Optional[Context] = None,
        confirm_zero: bool = True,
    ) -> np.ndarray:
        """打开整层小地图：提取离散石台连通图 + 权威 player_platform_id + 石台级 BFS 最短路径，随后关闭。"""
        print("[Minimap] 打开整层小地图提取石台连通图与权威玩家位置...")
        t_mm = time.time()
        opened, mm_img = self._open_minimap(ctrl)
        if not opened:
            print("[Minimap] 未能确认小地图已打开（关闭 X 按钮未命中），本步跳过重定位。")
            self.hub.relocalize_pending = False
            self.hub.steps_since_battle = 0
            return mm_img

        nav = self.hub.navigator
        nav_info, mm_img = self._stable_minimap_parse(ctrl, mm_img)
        # 带绿边怪的小地图原帧按层转储：009 聚类半径回归量测的实机样本来源
        if self.hub.is_live and nav_info.get("monster_count", 0) >= 1:
            self.hub.minimap_frame_seq += 1
            save_image_unicode(
                self.hub.project_root
                / "logs"
                / "smoke"
                / "009"
                / (
                    f"mm_floor{self.hub.last_floor_num:02d}"
                    f"_{self.hub.minimap_frame_seq:02d}_mon{nav_info['monster_count']}.png"
                ),
                mm_img,
            )
        after_img = self._close_minimap(ctrl)
        # 关图后 HUD 还在淡入，四条方向键可能同时被判暗灰（实测会把所有方向都判成不可走 →
        # next_platform_move 返回 None → 又去开图，形成「开图↔关图」死循环）。这里等到至少一个方向亮白再交回寻路。
        for _ in range(6):
            if any(detect_dpad_passable(after_img, self.hub.templates_dir).values()):
                break
            if not self.hub.sleep(0.15):
                break
            after_img = ctrl.post_screencap().wait().get()

        # 当前画面是否还有怪标签（关图后的实时帧）：用于「0 怪 vs 队列非空」的仲裁
        room_has_monster_tag = False
        if self.hub.is_live and context is not None:
            for t, _b, _s in run_ocr_items(context, after_img, roi=(20, 110, 680, 840)):
                if is_monster_tag_text(t, self.hub.pickup_ground_chest):
                    room_has_monster_tag = True
                    break
        self.hub.minimap_opens_this_floor += 1
        self.hub.opens_without_progress += 1
        nav.sync_from_minimap_graph(
            nav_info,
            force_rebuild=nav.take_force_rebuild(),
            room_has_monster_tag=room_has_monster_tag,
        )
        if nav.take_pingpong_verify():
            print("[Minimap] 已按乒乓封边请求完成小地图核对，按权威站位重新规划（不再沿封死的反方向兜底）")

        # 用对齐后的当前石台 BFS 计划渲染可视化调试图
        vis_img = render_minimap_navigation_debug(mm_img, nav_info)
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_minimap_nav.png", vis_img
        )
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_platform_graph.png", vis_img
        )
        if self.hub.is_live and self.hub.last_floor_num > 0 and nav.relocalizations == 1:
            floor_dbg = (
                self.hub.project_root
                / "logs"
                / "smoke"
                / f"live_floor_{self.hub.last_floor_num:02d}_platform_graph.png"
            )
            save_image_unicode(floor_dbg, vis_img)
        self.hub.add_wait("开图往返", time.time() - t_mm)

        if nav_info["player"] is None:
            print(
                f"[Minimap] 未定位到玩家头像 (score={nav_info['player_score']:.3f})，"
                f"保持原探索顺序；绿边怪={nav_info['monster_count']}"
            )
        else:
            self.hub.nav_priority = nav_info["priority"]
            dist = nav_info["distance"] or 0.0
            print(
                f"[Minimap][PlatformGraph] 石台数={len(nav.platforms)} "
                f"权威玩家=P{nav.current_platform_id}{nav_info['player']} "
                f"绿边怪={nav_info['monster_count']}@{sorted(nav.monster_platforms.keys())} "
                f"最近={nav_info['nearest']}({dist:.0f}px) | "
                f"BFS目标=P{nav.planned_target_pid} 路径={nav.planned_pids} 跳转={nav.planned_dirs}"
            )
            if nav.minimap_verified_clear:
                print("[Minimap][PlatformGraph] 小地图已确认 0 绿边怪残留，切换为 BFS 直奔「开启之门」！")
        self.hub.steps_since_battle = 0
        self.hub.relocalize_pending = False
        self.hub.post_battle_check_pending = False
        nav.blocked_streak = 0
        # 清层需要连续 2 帧可信零绿边。首帧已是 0 怪且内存队列已空时就地补第 2 帧：
        # 否则下一步会退到「朝目标方位跨出一步」的兜底，在房间里来回横跳 8 步才又开图
        # （2026-12-12 实机 009 run1：P4↔P5 反向横跳 8 步 = 一次石台乒乓连环封锁）。
        if (
            confirm_zero
            and not nav.minimap_verified_clear
            and not nav.monster_platforms
            and nav.zero_parse_streak >= 1
            and nav_info["player"] is not None
        ):
            print("[Minimap] 首帧解析已是 0 绿边怪，就地再开一次小地图拿第 2 帧确认清层（避免退化成横跳）...")
            return self._relocalize_minimap(ctrl, context, confirm_zero=False)
        return after_img

    def _need_relocalize(self) -> bool:
        """仅在开局/打怪后多步未遇怪/连续撞墙卡住时重新开小地图，绝不每步都开关。"""
        if self.hub.relocalize_pending:
            return True
        # 乒乓封边会把可能唯一的通路一起锁掉：先开一次小地图核对权威站位，
        # 别让格级兜底沿着刚封死的反方向继续往回跳（实机封边后又连跳 5 次）。
        if self.hub.navigator.pingpong_verify_pending:
            return True
        if self.hub.navigator.blocked_streak >= self.hub.max_blocked_streak:
            return True
        if self.hub.navigator.steps_since_new_cell >= self.hub.max_stagnant_steps:
            return True
        return self.hub.steps_since_battle >= self.hub.max_no_progress_steps

    def _should_verify_after_battle(self, nav: Any, tag_res: Any) -> bool:
        """刚打完怪且视野内没有合法怪标签时，是否该立刻开小地图核对残怪（而不是先横跳）。"""
        if not self.hub.post_battle_check_pending:
            return False
        if nav.minimap_verified_clear or not nav.has_platform_graph():
            return False
        if tag_res is not None:
            return False
        return monster_targets_within_one_hop(nav)

    def _post_battle_verify(self, ctrl: Controller, context: Optional[Context] = None) -> np.ndarray:
        """战后及时核图：开小地图核对权威残怪数（首帧已是 0 怪时由开图流程自动补第 2 帧）。"""
        self.hub.post_battle_check_pending = False
        print(
            "[Explore][PlatformGraph] 战后视野内无怪标签，直接开小地图核对残怪数"
            f"（内存队列={sorted(self.hub.navigator.monster_platforms.keys())}，不再先横跳）..."
        )
        return self._relocalize_minimap(ctrl, context)

    def _handle_stagnation(self, ctrl: Controller, img: np.ndarray) -> Optional[bool]:
        """长时间没有任何新格子被探索到：先重定位，连续两次仍无进展则按步数熔断安全处置。"""
        if self.hub.navigator.steps_since_new_cell < self.hub.max_stagnant_steps:
            return None
        if self.hub.stagnant_relocalize_count >= 1:
            print(
                f"[Explore][Guard] 连续 {self.hub.stagnant_relocalize_count + 1} 轮卡顿重定位后仍无新格子"
                f"（已原地徘徊 {self.hub.navigator.steps_since_new_cell} 步），转入步数熔断安全处置。"
            )
            self.hub.floor_step_overflow_handled = True
            return self._handle_step_overflow(ctrl, img)
        self.hub.stagnant_relocalize_count += 1
        self.hub.relocalize_pending = True
        print(
            f"[Explore][Guard] 已 {self.hub.navigator.steps_since_new_cell} 步没有探索到新格子，"
            f"触发第 {self.hub.stagnant_relocalize_count} 次卡顿重定位。"
        )
        return None

    def _handle_step_overflow(self, ctrl: Controller, img: np.ndarray) -> bool:
        """单层总步数超上限：打印诊断 + 落盘截图，小地图终检后要么直走开启之门，要么安全放弃本层。"""
        nav = self.hub.navigator
        diag = (
            f"玩家虚拟坐标={nav.pos} 已访问格={len(nav.visited)} "
            f"已知通道={sum(len(v) for v in nav.graph.values())} 受阻边={len(nav.blocked_edges)} "
            f"扫荡轮次={nav.sweep_round} 方向优先级={self.hub.nav_priority}"
        )
        print(
            f"[Explore][Guard] 单层步数已达上限 {nav.steps_taken} 步 (阈值 {self.hub.max_floor_steps})：{diag}"
        )
        shot = self.hub.project_root / "logs" / "smoke" / "live_floor_step_overflow.png"
        save_image_unicode(shot, img)
        print(f"[Explore][Guard] 现场截图已落盘: {shot}")

        check = self._verify_minimap_clear(ctrl)
        if check["opened"] and not check["has_remaining"]:
            print("[Explore][Guard] 小地图确认 0 绿边怪残留，跳过探索直接前往「开启之门」过层。")
            nav.minimap_verified_clear = True
            return True

        print(
            "[Explore][Guard] 步数已耗尽且清怪未完成"
            f"(开图={check['opened']}, 残怪={check['has_remaining']}, clusters={check['clusters']})："
            "点左上「离开」退回大地图，交由主循环接管（杜绝 5 分钟原地空转）。"
        )
        ctrl.post_click(53, 148).wait()
        time.sleep(1.2)
        after = ensure_720p(ctrl.post_screencap().wait().get())
        if self._dismiss_leave_confirm(ctrl, after):
            print("[Explore][Guard] 已确认离开本层纪念碑，返回大地图。")
        nav.reset(0)
        self.hub.nav_priority = None
        return True

    def _verify_minimap_clear(self, ctrl: Controller) -> dict[str, Any]:
        """打开整层小地图做绿边怪 0 残留校验。

        返回 {"opened", "has_remaining", "green_pixels", "clusters"}；
        未能确认小地图真的打开时 has_remaining 保守判为 True，绝不把「没开到图」当成「已清空」。
        """
        print("[Minimap] 打开整层小地图执行绿边活动怪全清校验...")
        opened, mm_img = self._open_minimap(ctrl)
        if not opened:
            self._close_minimap(ctrl)
            print("[Minimap] 校验失败：关闭 X 按钮未命中，无法确认小地图已打开，按「仍有残怪」保守处理。")
            return {"opened": False, "has_remaining": True, "green_pixels": 0, "clusters": 0}
        info = detect_minimap_green_monsters(mm_img)
        print(
            f"[Minimap] 校验结果(已确认开图): has_remaining={info['has_remaining']}, "
            f"green_pixels={info['green_pixels']}, clusters={info['monster_count_est']}"
        )
        self._close_minimap(ctrl)
        return {
            "opened": True,
            "has_remaining": bool(info["has_remaining"]),
            "green_pixels": int(info["green_pixels"]),
            "clusters": int(info["monster_count_est"]),
        }

    def _dismiss_leave_confirm(self, ctrl: Controller, img: np.ndarray) -> bool:
        """若弹出「离开纪念碑」二次确认框则点「确认」并返回 True。"""
        hit = has_leave_confirm(img, self.hub.templates_dir)
        if not hit["found"]:
            return False
        print(f"[Explore] 检测到「离开纪念碑」二次确认框 (score={hit['score']:.2f})，点击「确认」{LEAVE_CONFIRM_CLICK_POINT}...")
        ctrl.post_click(*LEAVE_CONFIRM_CLICK_POINT).wait()
        time.sleep(1.4)
        return True

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())
        nav = self.hub.navigator

        # 0. 已弹出的「离开纪念碑」二次确认框必须先确认掉，否则会卡在弹窗里空点
        if self._dismiss_leave_confirm(ctrl, img):
            return True

        # 1. 步数熔断（NAV-3）：单层步数超上限先诊断，再小地图终检决定过层还是放弃本层
        if nav.steps_taken >= self.hub.floor_step_warn and not self.hub.floor_step_warned:
            self.hub.floor_step_warned = True
            print(
                f"[Explore][Guard] 第 {nav.steps_taken} 步：本层已探索 {len(nav.visited)} 格、"
                f"受阻边 {len(nav.blocked_edges)}，尚有 {self.hub.max_floor_steps - nav.steps_taken} 步额度。"
            )
        if nav.steps_taken >= self.hub.max_floor_steps and not self.hub.floor_step_overflow_handled:
            self.hub.floor_step_overflow_handled = True
            return self._handle_step_overflow(ctrl, img)

        # 1.1 长时间原地徘徊：先重定位，连续无效则安全处置
        stagnant = self._handle_stagnation(ctrl, img)
        if stagnant is not None:
            return stagnant

        # 2. 小地图石台连通图重定位：开局 / 打完怪 / 连续走满 3~4 步 / 撞墙回弹时读取权威 player_platform_id
        if self._need_relocalize() and (
            not nav.minimap_verified_clear
            or self.hub.relocalize_pending
            or nav.pingpong_verify_pending
            or self.hub.steps_since_battle >= self.hub.max_no_progress_steps
        ):
            img = self._relocalize_minimap(ctrl, context)

        # 3. 尚未确认全清时：扫描当前石台视野内的黑底白框标签（活动怪 vs 开启之门 vs 宝箱）
        if not nav.minimap_verified_clear:
            tag_reco = MonsterTagReco(self.hub)
            tag_res = tag_reco.analyze(
                context,
                CustomRecognition.AnalyzeArg(
                    task_detail=argv.task_detail,
                    node_name=argv.node_name,
                    custom_recognition_name="MonsterTagReco",
                    custom_recognition_param="{}",
                    image=img,
                    roi=argv.box,
                ),
            )

            tag_loc_key = (0, nav.current_platform_id) if nav.has_platform_graph() and nav.current_platform_id is not None else nav.pos
            tries_here = self.hub.ignored_far_tags_at_pos.get(tag_loc_key, 0)
            if isinstance(tag_res, CustomRecognition.AnalyzeResult) and tag_res.box and tries_here < 2:
                bx, by, bw, bh = tag_res.box
                mx, my = int(bx + bw / 2), int(by + bh / 2)
                loc_str = f"石台 P{nav.current_platform_id}" if nav.has_platform_graph() else f"格子 {nav.pos}"
                print(f"[Explore] 在{loc_str} 点击活动怪标签「{tag_res.detail.get('tag')}」({mx}, {my})")
                self.hub.steps_since_battle = 0
                self.hub.on_battle_escaped()
                ctrl.post_click(mx, my).wait()
                in_combat, after = wait_for_combat_panel(context, ctrl, self.hub, max_wait=1.25)
                if in_combat or not self._is_still_in_room(after):
                    self.hub.ignored_far_tags_at_pos[tag_loc_key] = 0
                    self.hub.opens_without_progress = 0
                    # ITEM-3 提速4：进层开一次图后按内存石台队列连清，打完这一只不再重开小地图；
                    # 仅「0 残怪终检 / 目标石台无怪标签 / 幻影回弹」时才重新开图校准
                    if nav.has_platform_graph() and nav.current_platform_id is not None:
                        nav.mark_monster_defeated_on_platform()
                        self.hub.relocalize_pending = False
                        self.hub.post_battle_check_pending = True
                    else:
                        self.hub.relocalize_pending = True
                    nav.recent_step_frames.clear()
                    self.hub.prev_step_frame = None
                    self.hub.prev_step_dir = None
                    return True
                self.hub.ignored_far_tags_at_pos[tag_loc_key] = tries_here + 1
                misses = self.hub.note_tag_point_miss(mx, my)
                print(
                    f"[Explore] 标签「{tag_res.detail.get('tag')}」点击后未进战，"
                    f"该点位 24px 内累计 {misses} 次（≥2 次本层拉黑）"
                )

            # 3.5 战后及时核图（009 第 2 条）：刚打完怪、视野内扫不到任何合法怪标签，
            # 且剩余目标为空或就在当前/相邻台 → 直接开小地图核对，不再先盲目左右/上下横跳。
            if self._should_verify_after_battle(nav, tag_res):
                img = self._post_battle_verify(ctrl, context)

        # 4. 更新十字方向键亮白可通行状态并推进石台级 BFS
        passable = detect_dpad_passable(img, self.hub.templates_dir)
        nav.update_passable(passable)

        if not nav.minimap_verified_clear:
            if nav.has_platform_graph():
                nxt_dir = nav.next_platform_move(passable, self.hub.nav_priority)
                if nxt_dir is None:
                    # 预计已到目标石台但当前画面未见怪物（可能跨长石台差一步，或怪已清空）-> 立即开小地图校偏
                    print("[Explore][PlatformGraph] 当前石台未见活动怪且待校偏，打开小地图同步权威石台位置...")
                    img = self._relocalize_minimap(ctrl, context)
                    if nav.minimap_verified_clear:
                        passable = detect_dpad_passable(img, self.hub.templates_dir)
                        nav.update_passable(passable)
                    else:
                        passable = detect_dpad_passable(img, self.hub.templates_dir)
                        nav.update_passable(passable)
                        nxt_dir = nav.next_platform_move(passable, self.hub.nav_priority)
                if not nav.minimap_verified_clear:
                    if nxt_dir is not None:
                        return self._step_direction(ctrl, img, nxt_dir)
                    # 重定位后 BFS 仍然给不出方向（石台图与当前站位对不上）：连续计数，
                    # 第 1 次只重置局部搜索；第 2 次就要求整层重建石台图（实测漂移会让 BFS 永远无路）；
                    # 开图次数再超上限则不再空转，直接按「门口可见就过层，否则退塔」收尾。
                    self.hub.platform_no_path_count += 1
                    opens = self.hub.minimap_opens_this_floor
                    if (
                        self.hub.opens_without_progress >= self.hub.max_opens_without_progress
                        or opens >= self.hub.hard_minimap_opens_per_floor
                    ):
                        return self._escape_floor_when_navigation_stuck(context, ctrl, img)
                    if self.hub.platform_no_path_count >= 2:
                        legacy_dir = nav.next_exploration_move(self.hub.nav_priority)
                        print(
                            f"[Explore][PlatformGraph] 连续 {self.hub.platform_no_path_count} 次石台 BFS 无路可走"
                            f"（本层已开图 {opens} 次），格子级兜底下一步={legacy_dir}；"
                            f"同时要求下一次小地图同步整层重建石台图"
                        )
                        if legacy_dir is not None:
                            self.hub.platform_no_path_count = 0
                            nav.force_full_rebuild = True
                            return self._step_direction(ctrl, img, legacy_dir)
                        nav.force_full_rebuild = True
                        nav.reset_for_residual_sweep()
                        self.hub.platform_no_path_count = 0
                        self.hub.relocalize_pending = True
                        return True
                    nav.reset_for_residual_sweep()
                    self.hub.relocalize_pending = True
                    return True
            else:
                nxt_dir = nav.next_exploration_move(self.hub.nav_priority)
                if nxt_dir is not None:
                    return self._step_direction(ctrl, img, nxt_dir)

                check = self._verify_minimap_clear(ctrl)
                if check["opened"] and not check["has_remaining"]:
                    nav.minimap_verified_clear = True
                    print("[Explore] 小地图确认 0 绿边怪残留，准备前往「开启之门」过层！")
                else:
                    print(
                        f"[Explore] 小地图仍有绿边怪残留 (开图={check['opened']}, clusters={check['clusters']})！"
                        "重置本层访问标记继续清剿！"
                    )
                    nav.reset_for_residual_sweep()
                    self.hub.ignored_far_tags_at_pos.clear()
                    return True

        # 5. 已通过小地图 0 残留校验：查找当前石台「开启之门」，若不在当前石台则沿石台连通图 BFS 直奔开启之门
        img_now = img if nav.has_platform_graph() else ensure_720p(ctrl.post_screencap().wait().get())
        items = run_ocr_items(context, img_now, roi=(80, 110, 570, 810))
        for t, b, _ in items:
            if "开启之门" in t:
                gx, gy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                print(f"[Explore] 点击「开启之门」({gx}, {gy})，并执行防跳过等待 {self.hub.chest_ui_settle_ms}ms...")
                ctrl.post_click(gx, gy).wait()
                time.sleep(max(0.85, self.hub.chest_ui_settle_ms / 1000.0))
                return True

        if nav.has_platform_graph():
            nav.mark_current_platform_no_gate()
            passable_now = detect_dpad_passable(img_now, self.hub.templates_dir)
            gate_dir = nav.next_platform_move(passable_now, self.hub.nav_priority)
            if gate_dir is not None:
                return self._step_direction(ctrl, img_now, gate_dir)
            # 若候选门石台均未命中，开一次小地图校偏真实 player_platform_id 后继续搜门
            self.hub.relocalize_pending = True
            return True

        back_dir = nav.next_move_to_gate()
        if back_dir is not None:
            return self._step_direction(ctrl, img_now, back_dir)

        nav.reset_for_residual_sweep()
        nav.minimap_verified_clear = True
        return True

    def _escape_floor_when_navigation_stuck(
        self, context: Context, ctrl: Controller, img: np.ndarray
    ) -> bool:
        """小地图连续开图仍无可行路径时的脱困收尾：门口可见就过层，否则点「离开」退塔，绝不原地空转。"""
        print(
            f"[Explore][Escape] 已连续 {self.hub.opens_without_progress} 次开图既无击杀也无有效位移"
            f"（阈值 {self.hub.max_opens_without_progress}，本层累计开图 {self.hub.minimap_opens_this_floor} 次），"
            f"执行脱困收尾..."
        )
        items = run_ocr_items(context, img, roi=(80, 60, 580, 900))
        for t, b, _ in items:
            if "开启之门" in t:
                gx, gy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                print(f"[Explore][Escape] 画面可见「开启之门」({gx},{gy})，优先过层而不是退塔。")
                ctrl.post_click(gx, gy).wait()
                if not self.hub.sleep(0.95):
                    return False
                self.hub.platform_no_path_count = 0
                self.hub.opens_without_progress = 0
                self.hub.minimap_opens_this_floor = 0
                self.hub.relocalize_pending = True
                return True
        print("[Explore][Escape] 未见「开启之门」，点左上「离开」退塔，交回主循环换下一座。")
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_escape_stuck_floor.png", img
        )
        self.hub.state.mark_monument_failed(self.hub.state.round_state.get("current_monument"))
        ctrl.post_click(53, 148).wait()
        if not self.hub.sleep(0.9):
            return False
        confirm = has_leave_confirm(
            ensure_720p(ctrl.post_screencap().wait().get()), self.hub.templates_dir
        )
        if confirm.get("found"):
            ctrl.post_click(*LEAVE_CONFIRM_CLICK_POINT).wait()
            if not self.hub.sleep(1.2):
                return False
        self.hub.forget_floor_context()
        self.hub.platform_no_path_count = 0
        self.hub.opens_without_progress = 0
        self.hub.minimap_opens_this_floor = 0
        self.hub.relocalize_pending = True
        return True

    def _is_still_in_room(self, image: np.ndarray) -> bool:
        """检查左上角是否仍存在纪念碑房间「离开」按钮。"""
        img = ensure_720p(image)
        tpl_leave = imread_utf8(self.hub.templates_dir / "btn_leave_room.png")
        if tpl_leave is None:
            return True
        _, lv_v, _, _ = cv2.minMaxLoc(
            cv2.matchTemplate(img[95:210, 5:110], tpl_leave, cv2.TM_CCOEFF_NORMED)
        )
        return lv_v >= 0.72

    def _step_direction(self, ctrl: Controller, before_img: np.ndarray, direction: str) -> bool:
        """点一次方向键，结合遮罩背景真实位移校验与最近 6 帧回弹比对判定是否真正跨台/跨格。

        若发生撞墙或非零净位移回弹，动态封锁该边（含石台图边）并触发权威小地图校偏，绝不累加幻影坐标。
        """
        dx_pt, dy_pt = DPAD_CLICK_POINTS[direction]
        self.hub.jitter_step_delay()
        ctrl.post_click(dx_pt, dy_pt).wait()
        t_step = time.time()
        after_img = wait_scene_steady(before_img, ctrl, self.hub)
        settle_s = time.time() - t_step
        self.hub.add_wait("步进等待", settle_s)
        shift = detect_background_shift(before_img, after_img, direction)
        nav = self.hub.navigator
        self.hub.steps_since_battle += 1

        bounced = False
        # 1. 两步前非逆向快速回弹校验
        if shift["moved"] and self.hub.prev_step_frame is not None and self.hub.prev_step_dir:
            if self.hub.prev_step_dir != OPPOSITE_DIR.get(direction):
                rewind = detect_background_shift(self.hub.prev_step_frame, after_img)
                if rewind["mask_ratio"] < 0.05:
                    bounced = True
                    shift = {
                        **shift,
                        "reason": (
                            f"幻影回弹：点击后画面与两步前一致 (回弹差={rewind['mask_ratio']:.3f})，"
                            f"方向 {self.hub.prev_step_dir}→{direction} 非逆向"
                        ),
                    }

        # 2. 最近 6 帧历史非零净位移回弹比对（排除净位移为 (0,0) 的合法原路折返；两步前已由上面处理，此处查 2~6 步历史）
        if shift["moved"] and not bounced and len(nav.recent_step_frames) >= 2:
            net_dx, net_dy = DIR_DELTAS[direction]
            hist_list = list(nav.recent_step_frames)
            for back_steps in range(1, len(hist_list) + 1):
                hist_frame, hist_dir = hist_list[-back_steps]
                ddx, ddy = DIR_DELTAS[hist_dir]
                net_dx += ddx
                net_dy += ddy
                if back_steps == 1 or (net_dx, net_dy) == (0, 0):
                    continue
                rewind_k = detect_background_shift(hist_frame, after_img)
                if rewind_k["mask_ratio"] < 0.042:
                    bounced = True
                    shift = {
                        **shift,
                        "reason": (
                            f"6帧回弹：点击后画面与 {back_steps + 1} 步前一致 "
                            f"(回弹差={rewind_k['mask_ratio']:.3f}, 累计净位移=({net_dx},{net_dy}))"
                        ),
                    }
                    break

        prev_success_dir = self.hub.last_success_dir
        if bounced and prev_success_dir:
            back_dir = prev_success_dir
            bdx, bdy = DIR_DELTAS[back_dir]
            start = (nav.pos[0] - bdx, nav.pos[1] - bdy)
            nav.pos = start
            nav.blocked_edges.add((start, back_dir))
            nav.graph.get(start, {}).pop(back_dir, None)
            nav.steps_taken = max(0, nav.steps_taken - 1)
            nav.rollback_last_platform_step(blocked_dir_from_prev=back_dir)
            self.hub.last_success_dir = None
            self.hub.prev_step_dir = None
            if nav.recent_step_frames:
                nav.recent_step_frames.pop()

        self.hub.prev_step_frame = before_img
        self.hub.prev_step_dir = direction if shift["moved"] and not bounced else None

        if shift["moved"] and not bounced:
            nav.recent_step_frames.append((before_img, direction))
            from_pid = nav.current_platform_id
            nav.mark_step_succeeded(direction)
            nav.mark_platform_step_succeeded(direction)
            self.hub.last_success_dir = direction
            self.hub.reset_battle_state()
            # 发生真实位移即视为有效进展，清零「连续无进展开图」计数
            self.hub.opens_without_progress = 0
            if nav.has_platform_graph():
                print(
                    f"[Explore][PlatformGraph] 真实跳转 {direction}: P{from_pid} -> P{nav.current_platform_id} "
                    f"({shift['reason']}, 稳定耗时={settle_s:.2f}s, 本层步数={nav.steps_taken}, 剩余路径={nav.planned_dirs})"
                )
                self.hub.platform_no_path_count = 0
            else:
                print(
                    f"[Explore] 真实位移 {direction} ({shift['reason']}, 稳定耗时={settle_s:.2f}s) -> 当前格 {nav.pos} "
                    f"(已探索 {len(nav.visited)} 格, 本层步数 {nav.steps_taken})"
                )
        else:
            nav.mark_step_blocked(direction)
            if nav.has_platform_graph():
                nav.mark_platform_edge_blocked(nav.current_platform_id, direction)
                # SPEED-3：撞墙只是该方向不可通行，封边后由石台 BFS 绕行即可，不再为此开小地图；
                # 只有幻影回弹（净位移为 0，权威位置可能已错）才需要立刻开图校偏。
                if bounced:
                    self.hub.relocalize_pending = True
            loc_desc = f"石台 P{nav.current_platform_id}" if nav.has_platform_graph() else f"坐标 {nav.pos}"
            print(
                f"[Explore] 方向 {direction} 未发生真实位移：{shift['reason']}；"
                f"标记该边受阻，保持 {loc_desc}（连续受阻 {nav.blocked_streak} 次）"
            )
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "live_shift_blocked.png",
                render_shift_debug_image(before_img, after_img, direction, shift),
            )
        return True


class SelectAndOpenChestAct(CustomAction):
    """阶段 4：「砥砺前行」按 4 级优先级点选宝箱，校验高亮切换后点击右下角绿色按钮。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _wait_chest_ui_stable(self, ctrl: Controller) -> np.ndarray:
        """防跳过保护：短轮询到「砥砺前行」界面连续两帧完全静止才返回，超时也返回静止帧。"""
        max_wait = max(0.80, self.hub.chest_ui_settle_ms / 1000.0) + 0.6
        t0 = time.time()
        prev = ensure_720p(ctrl.post_screencap().wait().get())
        if not self.hub.is_live:
            return prev
        while True:
            if not self.hub.sleep(0.15):
                return prev
            cur = ensure_720p(ctrl.post_screencap().wait().get())
            stable = detect_background_shift(prev, cur)["mask_ratio"] < 0.004
            if stable and (time.time() - t0) >= 0.30:
                return cur
            prev = cur
            if time.time() - t0 >= max_wait:
                print("[Chest] 警告：砥砺前行界面在超时内未完全静止，仍按当前帧继续（防止跳过宝箱）。")
                return cur

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        # 防跳过保护：短轮询直到「砥砺前行」标题区连续两帧完全静止才选箱（绝不因提速误跳宝箱）
        img = self._wait_chest_ui_stable(ctrl)

        title_items = run_ocr_items(context, img, roi=(35, 460, 650, 125))
        choice = select_best_chest(title_items, self.hub.chest_priority)
        target_slot = choice["slot"]
        tx, ty = CHEST_CLICK_POINTS[target_slot]

        print(
            f"[Chest] 识别宝箱={choice['slot_titles']} -> "
            f"命中优先级[{choice['matched_keyword']}]，点选 {target_slot} ({tx}, {ty})"
        )
        if self.hub.is_live:
            save_image_unicode(
                self.hub.project_root
                / "logs"
                / "smoke"
                / f"live_chest_floor_{self.hub.last_floor_num:02d}.png",
                img,
            )

        # 点选目标宝箱并确认高亮选中框已切换到 target_slot
        for _ in range(2):
            ctrl.post_click(tx, ty).wait()
            time.sleep(0.45)
            chk = ensure_720p(ctrl.post_screencap().wait().get())
            cur_sel = detect_selected_chest_slot(chk)
            if cur_sel == target_slot:
                break

        # 点击右下角绿色按钮（「查看」/「继续」，中心约 500, 872）
        chk = ensure_720p(ctrl.post_screencap().wait().get())
        btn_x, btn_y = 500, 872
        btn_items = run_ocr_items(context, chk, roi=(380, 815, 240, 120))
        for t, b, _ in btn_items:
            if any(k in t for k in ("查看", "继续")):
                btn_x = int(b[0] + b[2] / 2)
                btn_y = int(b[1] + b[3] / 2)
                break

        ctrl.post_click(btn_x, btn_y).wait()
        time.sleep(0.9)
        return True


class RoomCompleteContinueAct(CustomAction):
    """「房间攻略完成」结算弹窗：OCR 定位底部绿色「继续」按钮后点击。

    旧实现在 floor.json 里写死点 [260,1125,200,60]，弹窗整体下移后会点空，
    脚本于是反复在结算页上选箱、卡 41 秒（实机 20:33:34）。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())
        items = run_ocr_items(context, img, roi=ROOM_COMPLETE_CONTINUE_ROI)
        pt = find_bottom_continue_point(items)
        if pt is None:
            pt = ROOM_COMPLETE_CONTINUE_FALLBACK
            print(f"[RoomComplete] 底部区未 OCR 到「继续」，退回兜底坐标 {pt}。")
        else:
            print(f"[RoomComplete] OCR 命中底部「继续」{pt}，点击离开结算页。")
        ctrl.post_click(pt[0], pt[1]).wait()
        if not self.hub.sleep(0.9):
            return False
        return True


class BossFloorStepAct(CustomAction):
    """阶段 5：第 12 层（房间 12 OF 12）专属动作：不开小地图，直走向上点击「最终头目」并长按「长按进入战斗」。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())

        # 1. 若已在头目确认页（存在「长按进入战斗」），直接执行长按
        confirm_items = run_ocr_items(context, img, roi=(340, 360, 360, 170))
        for t, b, _ in confirm_items:
            if "长按进入战斗" in t:
                bx, by = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                self.hub.on_battle_escaped()
                print(f"[BossFloor] 检测到头目确认页，长按「长按进入战斗」({bx}, {by})...")
                ctrl_long_press(ctrl, bx, by, self.hub.boss_long_press_ms)
                time.sleep(1.4)
                return True

        # 2. 检查当前视野是否已出现头顶黑框「最终头目」
        boss_items = run_ocr_items(context, img, roi=(140, 100, 450, 420))
        for t, b, _ in boss_items:
            if "最终头目" in t:
                bx, by = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                self.hub.on_battle_escaped()
                print(f"[BossFloor] 发现「最终头目」黑框 ({bx}, {by})，点击打开确认页...")
                ctrl.post_click(bx, by).wait()
                time.sleep(0.85)
                chk = ensure_720p(ctrl.post_screencap().wait().get())
                c_items = run_ocr_items(context, chk, roi=(340, 360, 360, 170))
                lx, ly = 532, 445
                for ct, cb, _ in c_items:
                    if "长按进入战斗" in ct:
                        lx, ly = int(cb[0] + cb[2] / 2), int(cb[1] + cb[3] / 2)
                        break
                if self.hub.is_live:
                    save_image_unicode(
                        self.hub.project_root / "logs" / "smoke" / "live_floor12_boss_confirm.png",
                        chk,
                    )
                print(f"[BossFloor] 长按「长按进入战斗」({lx}, {ly})...")
                ctrl_long_press(ctrl, lx, ly, self.hub.boss_long_press_ms)
                time.sleep(1.4)
                return True

        # 3. 尚未看到「最终头目」，直接按方向键「上（↑）」前进
        ux, uy = DPAD_CLICK_POINTS["up"]
        print("[BossFloor] 第 12 层直走向上 (↑)...")
        ctrl.post_click(ux, uy).wait()
        time.sleep(0.82)
        return True


class PressToFightConfirmAct(CustomAction):
    """通用「长按进入战斗」确认页动作：红色最终头目与绿色门之守护者共用同一套 1650ms 长按流程。

    逃跑重进后再次弹出该确认页时同样由本动作自动长按进战，进入后立即做一次开局召唤物红血条初检。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        box: Optional[tuple[int, int, int, int]] = None
        if argv.box and argv.box.w > 0:
            box = (int(argv.box.x), int(argv.box.y), int(argv.box.w), int(argv.box.h))
        img_pre = ensure_720p(ctrl.post_screencap().wait().get())

        # 长按其实已经生效、只是技能栏还没渲染时，绝不再补按：009 run2 第 5 层就在这里连按 42 次
        if is_active_combat_command_panel(
            img_pre, run_ocr_items(context, img_pre, roi=(0, 0, 720, 1280)), self.hub.templates_dir
        ):
            print("[PressToFight] 画面已是战斗指令面板（长按已生效），跳过重复长按，连击计数清零。")
            self.hub.press_to_fight_not_ready_streak = 0
            return True

        if box is None:
            box = find_press_to_fight_button(context, img_pre)
        if box is None:
            print("[PressToFight] 当前画面未检出「长按进入战斗」按钮，放弃本次确认。")
            return False

        px = box[0] + box[2] // 2
        py = box[1] + box[3] // 2
        lp_ms = max(1600, self.hub.boss_long_press_ms)
        self.hub.on_battle_escaped()
        if self.hub.is_live:
            if self.hub.last_floor_num == self.hub.total_floors:
                save_image_unicode(
                    self.hub.project_root / "logs" / "smoke" / "live_floor12_boss_confirm.png",
                    img_pre,
                )
        print(f"[PressToFight] 通用确认页：长按「长按进入战斗」({px}, {py}) {lp_ms}ms...")
        ctrl_long_press(ctrl, px, py, lp_ms)
        # 事件短轮询等技能栏就绪；召唤物只由 SummonCountReco 做唯一一次权威检测，此处不重复数血条
        t_wait = time.time()
        ready, entry_img = wait_for_combat_panel(
            context, ctrl, self.hub, max_wait=self.hub.press_to_fight_wait_s
        )
        waited = time.time() - t_wait
        self.hub.add_wait("进战等待", waited)
        if self.hub.is_live:
            dbg = self.hub.project_root / "logs" / "smoke" / "live_press_to_fight_entry.png"
            save_image_unicode(dbg, entry_img)
            print(
                f"[PressToFight] 已长按进战，技能栏就绪={ready} "
                f"(等待 {waited:.2f}s, 上限 {self.hub.press_to_fight_wait_s:.1f}s)，"
                f"召唤物检测交由战斗首回合唯一权威检测；入场截图={dbg}"
            )

        if ready:
            if self.hub.press_to_fight_not_ready_streak:
                print(
                    f"[PressToFight] 第 {self.hub.press_to_fight_not_ready_streak} 次重试后"
                    f"技能栏就绪，连击计数清零。"
                )
            self.hub.press_to_fight_not_ready_streak = 0
            return True

        self.hub.press_to_fight_not_ready_streak += 1
        tries = self.hub.press_to_fight_not_ready_streak
        if tries < PRESS_TO_FIGHT_MAX_NOT_READY:
            print(
                f"[PressToFight] 第 {tries}/{PRESS_TO_FIGHT_MAX_NOT_READY} 次长按后技能栏仍未就绪，继续重试..."
            )
            return True

        # 达到上限：立刻中止长按，交回房间重新扫描标签/重定位，绝不再连按
        if self.hub.is_live:
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "live_press_to_fight_abort.png",
                entry_img,
            )
        suppress_sec = self.hub.press_to_fight_suppress_sec
        self.hub.press_to_fight_suppressed_until = time.time() + suppress_sec
        self.hub.press_to_fight_suppress_sec = min(60.0, suppress_sec * 2)
        self.hub.press_to_fight_not_ready_streak = 0
        self.hub.relocalize_pending = True
        self.hub.post_battle_check_pending = False
        print(
            f"[PressToFight][熔断] 连续 {PRESS_TO_FIGHT_MAX_NOT_READY} 次长按后技能栏仍未就绪，"
            f"中止长按并在 {suppress_sec:.0f}s 内不再识别确认页，"
            "退回房间重新扫描标签/重定位（009 run2 第 5 层曾在此连按 42 次白等 103s）。"
        )
        return True


class LeaveCompletedMonumentAct(CustomAction):
    """阶段 5：在「纪念碑攻略完成」界面点击「离开纪念碑」并标记当前纪念碑本轮已完成。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())

        # 通关页的「离开纪念碑」按钮固定在 y≈735，OCR 命中就按实际位置点；命中不到用标定值。
        bx, by = 362, 735
        for t, b, _ in run_ocr_items(context, img, roi=(120, 600, 500, 320)):
            if "离开纪念碑" in t:
                bx, by = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                break

        # 通关证据：通关页顶部仍显示「房间 12 OF 12」，用它和 hub 里的楼层上下文互相印证。
        parsed = parse_room_floor(
            [t for t, _, _ in run_ocr_items(context, img, roi=(15, 25, 520, 180))]
        )
        floor_num = self.hub.last_floor_num
        total_floors = self.hub.total_floors
        if parsed is not None:
            floor_num = max(int(floor_num or 0), int(parsed[0]))
            total_floors = int(parsed[1] or total_floors or 0)
        if self.hub.last_floor_num > 0:
            elapsed = max(0.0, time.time() - self.hub.floor_enter_ts)
            print(
                f"[FloorSummary] 房间 {self.hub.last_floor_num} OF {self.hub.total_floors} 结束 -> "
                f"本层实际移动步数={self.hub.navigator.steps_taken} 步 | 用时={elapsed:.1f}s"
            )
        if self.hub.is_live:
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "live_monument_complete_12f.png",
                img,
            )
        print(f"[Complete] 纪念碑攻略完成！点击「离开纪念碑」({bx}, {by}) 返回大地图。")
        ctrl.post_click(bx, by).wait()
        self.hub.state.mark_monument_completed(floor_num=floor_num, total_floors=total_floors)
        self.hub.forget_floor_context()
        self.hub.reset_battle_state()
        time.sleep(1.6)
        return True


class CombatRerollEscapeAct(CustomAction):
    """阶段 6：开局召唤物 < 3 时点击「逃跑」重随，并确认真正退回纪念碑房间（防止逃跑检定未过留在原战斗连耗重随次数）。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def on_escaped_back_to_room(self) -> None:
        """SPEED-3：逃跑退回同一地块准备重进同一只怪时，跳过小地图重定位计数器清零。"""
        self.hub.relocalize_pending = False
        self.hub.steps_since_battle = 0
        self.hub.navigator.blocked_streak = 0
        print("[Combat] 逃跑重进同一目标：跳过小地图重定位，直接重新点击怪物标签进战。")

    def _click_escape(self, context: Context, ctrl: Controller, x: int, y: int) -> None:
        """点击「逃跑」；若弹出「逃离战斗 / 你确定要从战斗中逃跑吗？」确认框，则点右下「确认」真正退出战斗。"""
        ctrl.post_click(x, y).wait()
        if not self.hub.is_live:
            return
        time.sleep(0.45)
        img = ensure_720p(ctrl.post_screencap().wait().get())
        items = run_ocr_items(context, img, roi=(110, 360, 540, 460))
        joined = " ".join(t for t, _, _ in items)
        if "逃离战斗" not in joined and "逃跑" not in joined:
            return
        cx, cy = 500, 737
        for t, b, _ in items:
            if b[1] > 620 and len(t.strip()) <= 4 and t.strip() in ("确认", "确定", "是"):
                cx, cy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                break
        print(f"[Combat] 弹出「逃离战斗」二次确认框，点击「确认」({cx}, {cy})...")
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_escape_confirm_modal.png",
            img,
        )
        ctrl.post_click(cx, cy).wait()
        time.sleep(0.5)

    def _is_back_in_monument_room(self, context: Context, image: np.ndarray) -> bool:
        img = ensure_720p(image)
        tpl_leave = imread_utf8(self.hub.templates_dir / "btn_leave_room.png")
        if tpl_leave is not None:
            _, lv_v, _, _ = cv2.minMaxLoc(
                cv2.matchTemplate(img[95:210, 5:110], tpl_leave, cv2.TM_CCOEFF_NORMED)
            )
            if lv_v >= 0.72:
                return True
        top_items = run_ocr_items(context, img, roi=(15, 25, 520, 180))
        return parse_room_floor([t for t, _, _ in top_items]) is not None

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        self.hub.reroll_count += 1
        self.hub.on_battle_escaped()

        ex, ey = 190, 1205
        if argv.box and argv.box.w > 0:
            ex = int(argv.box.x + argv.box.w / 2)
            ey = int(argv.box.y + argv.box.h / 2)

        print(
            f"[Combat] 开局召唤物不足 (<{self.hub.min_summons})，"
            f"执行第 {self.hub.reroll_count}/{self.hub.max_rerolls} 次「逃跑」重随 ({ex}, {ey})！"
        )
        self._click_escape(context, ctrl, ex, ey)

        # 离线 MockController 单测仅注入单帧图像，点击一次即完成断言
        if not self.hub.is_live:
            time.sleep(0.2)
            return True

        # 实机必须等待并确认真正退出战斗回到纪念碑房间；若本回合逃跑检定失败仍在战斗中，自动补点「逃跑」
        flee_retries = 0
        for tick in range(12):
            if not self.hub.sleep(0.65):
                return False
            chk = ensure_720p(ctrl.post_screencap().wait().get())
            if self._is_back_in_monument_room(context, chk):
                print(
                    f"[Combat] 已确认成功脱离战斗退回纪念碑房间 "
                    f"(累计重随 {self.hub.reroll_count}/{self.hub.max_rerolls})，即将重新点怪进战！"
                )
                self.on_escaped_back_to_room()
                return True

            # 检查是否因本回合逃跑失败（怪物行动结束）再次回到战斗 6 格指令面板
            if tick >= 2 and flee_retries < 4:
                btns = run_ocr_items(context, chk, roi=(20, 885, 680, 390))
                if is_active_combat_command_panel(chk, btns, self.hub.templates_dir):
                    flee_retries += 1
                    rx, ry = ex, ey
                    for t, b, _ in btns:
                        if "逃跑" in t:
                            rx, ry = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                            break
                    print(
                        f"[Combat] 本回合游戏内逃跑检定未过（仍在原战斗中），补点「逃跑」({rx},{ry}) [补试 {flee_retries}/4]..."
                    )
                    self._click_escape(context, ctrl, rx, ry)

        last_chk = ensure_720p(ctrl.post_screencap().wait().get())
        return self._is_back_in_monument_room(context, last_chk)


class CombatCastFortressAct(CustomAction):
    """阶段 6：召唤物 >= 3 后稳定点击技能「堡垒 III」。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        self.hub.in_battle_verified = True
        fx = int(self.hub.skill_fallback_roi[0] + self.hub.skill_fallback_roi[2] / 2)
        fy = int(self.hub.skill_fallback_roi[1] + self.hub.skill_fallback_roi[3] / 2)
        if argv.box and argv.box.w > 0:
            fx = int(argv.box.x + argv.box.w / 2)
            fy = int(argv.box.y + argv.box.h / 2)

        ctrl.post_click(fx, fy).wait()
        # 短轮询等本次施法结算（指令面板消失或画面静止）再交回主循环，替代固定 0.95s 死等
        wait_until(
            ctrl,
            self.hub,
            lambda im: not is_active_combat_command_panel(
                im, run_ocr_items(context, im, roi=(20, 885, 680, 390)), self.hub.templates_dir
            ),
            max_wait=1.2,
            interval=0.15,
        )
        return True


class CombatVictoryContinueAct(CustomAction):
    """阶段 6：战斗「胜利!」后重置重随计数并点击底部绿色「继续」。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        self.hub.reset_battle_state()
        img = ensure_720p(ctrl.post_screencap().wait().get())

        cx, cy = 360, 1155
        items = run_ocr_items(context, img, roi=(140, 1060, 440, 180))
        for t, b, _ in items:
            if "继续" in t:
                cx, cy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                break

        print(f"[Combat] 战斗胜利！点击绿色「继续」({cx}, {cy})。")
        self.hub.relocalize_pending = True
        self.hub.navigator.recent_step_frames.clear()
        self.hub.prev_step_frame = None
        self.hub.prev_step_dir = None
        ctrl.post_click(cx, cy).wait()
        # 短轮询等战利品页关闭回到房间，替代固定 0.95s 死等
        wait_until(
            ctrl,
            self.hub,
            lambda im: not any(
                k in " ".join(t for t, _, _ in run_ocr_items(context, im, roi=(110, 60, 500, 460)))
                for k in VictoryScreenReco.VICTORY_KEYWORDS
            ),
            max_wait=1.2,
            interval=0.15,
        )
        return True


class CombatDefeatSkipAct(CustomAction):
    """阶段 6：翻车阵亡处理——标记当前纪念碑本轮跳过，安全退回大地图切换下一座。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        cur_m = self.hub.state.round_state.get("current_monument")
        print(f"[Defeat] 检测到战斗翻车/阵亡！将纪念碑 [{cur_m}] 标记为本轮跳过，安全退回大地图。")
        self.hub.state.mark_monument_failed(cur_m)
        self.hub.forget_floor_context()
        self.hub.reset_battle_state()

        # 1. 阵亡结算页：只点「继续/离开/返回/确定」，绝不点「复活」重进同一座碑
        clicked = False
        for attempt in range(1, 4):
            img = ensure_720p(ctrl.post_screencap().wait().get())
            items = run_ocr_items(context, img, roi=(100, 600, 520, 640))
            point: Optional[tuple[int, int]] = None
            for t, b, _ in items:
                if any(k in t for k in ("继续", "离开", "返回", "确定")):
                    point = (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
                    break
            if point is None:
                if clicked:
                    break
                point = (360, 1155)
            print(f"[Defeat] 阵亡结算页点击 ({point[0]}, {point[1]}) 退出战斗 (尝试 {attempt}/3)...")
            ctrl.post_click(*point).wait()
            clicked = True
            if not self.hub.sleep(1.2):
                return False
            if is_clean_overworld_image(
                ensure_720p(ctrl.post_screencap().wait().get()), self.hub.templates_dir
            ):
                print("[Defeat] 已干净退回大地图，该碑本轮跳过，切换下一座。")
                return True

        # 2. 仍停留在纪念碑房间内：强制点「离开」+ 确认退塔，保证不卡在关卡里反复重进同一座碑
        left = exit_monument_room(ctrl, self.hub)
        img = ensure_720p(ctrl.post_screencap().wait().get())
        clean = is_clean_overworld_image(img, self.hub.templates_dir)
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_defeat_exit.png", img
        )
        print(
            f"[Defeat] 退塔结果: left_room={left}, clean_overworld={clean} "
            f"(截图=logs/smoke/live_defeat_exit.png)"
        )
        return True


# ==================== 统一注册入口 ====================


def register_all_custom_components(resource: Resource, hub: RuntimeHub) -> None:
    """将全部自定义识别器与自定义动作注册至 MaaFramework Resource。"""
    recognitions: dict[str, CustomRecognition] = {
        "SummonCountReco": SummonCountReco(hub),
        "ChestPriorityReco": ChestPriorityReco(hub),
        "MinimapMonsterReco": MinimapMonsterReco(hub),
        "RoomFloorReco": RoomFloorReco(hub),
        "PressToFightReco": PressToFightReco(hub),
        "DpadPassableReco": DpadPassableReco(hub),
        "MonsterTagReco": MonsterTagReco(hub),
        "DefeatScreenReco": DefeatScreenReco(),
        "VictoryScreenReco": VictoryScreenReco(),
        "DailyBadgeOnOverworldReco": DailyBadgeOnOverworldReco(hub),
    }
    actions: dict[str, CustomAction] = {
        "TravelToMonumentAct": TravelToMonumentAct(hub),
        "SelectEventCardAndOpenAct": SelectEventCardAndOpenAct(hub),
        "RecordTimerAndLeaveAct": RecordTimerAndLeaveAct(hub),
        "EnterDailySlotAct": EnterDailySlotAct(hub),
        "ChooseUniquePathAct": ChooseUniquePathAct(hub),
        "ExploreNormalFloorAct": ExploreNormalFloorAct(hub),
        "SelectAndOpenChestAct": SelectAndOpenChestAct(hub),
        "RoomCompleteContinueAct": RoomCompleteContinueAct(hub),
        "BossFloorStepAct": BossFloorStepAct(hub),
        "PressToFightConfirmAct": PressToFightConfirmAct(hub),
        "LeaveCompletedMonumentAct": LeaveCompletedMonumentAct(hub),
        "CombatRerollEscapeAct": CombatRerollEscapeAct(hub),
        "CombatCastFortressAct": CombatCastFortressAct(hub),
        "CombatVictoryContinueAct": CombatVictoryContinueAct(hub),
        "CombatDefeatSkipAct": CombatDefeatSkipAct(hub),
    }

    for name, reco in recognitions.items():
        if not resource.register_custom_recognition(name, reco):
            raise RuntimeError(f"注册自定义识别器失败: {name}")

    for name, act in actions.items():
        if not resource.register_custom_action(name, act):
            raise RuntimeError(f"注册自定义动作失败: {name}")

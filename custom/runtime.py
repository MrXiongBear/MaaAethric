"""运行会话、输入与轮询工具。"""
from __future__ import annotations

import json
import numpy as np
import random
import time
from collections import deque
from dataclasses import dataclass, field
from maa.context import Context
from maa.controller import Controller
from maa.pipeline import JOCR, JRecognitionType
from pathlib import Path
from typing import Any, Optional
from custom.floor_navigator import FloorNavigator
from custom.rules import EVENT_MONUMENT_FLOORS, PRESS_TO_FIGHT_SUPPRESS_SEC, RESULT_ROI
from custom.state_manager import StateManager
from custom.vision_utils import detect_background_shift, ensure_720p


@dataclass(slots=True)
class BattleContext:
    last_potion: Optional[tuple] = None
    unchanged_potions: int = 0
    in_battle_verified: bool = False
    battle_turn1_checked: bool = False
    verified_summon_count: int = -1
    skill_cached_box: Optional[tuple[int, int, int, int]] = None
    reroll_count: int = 0
    press_to_fight_not_ready_streak: int = 0
    press_to_fight_suppressed_until: float = 0.0
    frozen_press_frame: Optional[np.ndarray] = None
    press_to_fight_suppress_sec: float = PRESS_TO_FIGHT_SUPPRESS_SEC


@dataclass(slots=True)
class SessionContext:
    is_live: bool = True
    summoner_verified: bool = False
    target_monument_to_open: Optional[str] = None
    card_select_offset_px: int = 0
    drawer_cooldown_hit: bool = False
    stop_requested: bool = False
    fatal_reason: str = ""
    completed: str | None = None
    defeated: str | None = None


@dataclass(slots=True)
class FloorContext:
    continued_room: bool = False
    required_guard: bool = False
    exit_unlocked: bool = False
    result_pixels: bytes | None = field(default=None, repr=False)
    result_items: tuple = field(default=(), repr=False)
    opens_without_progress: int = 0
    minimap_opens_this_floor: int = 0
    navigator: FloorNavigator = field(default_factory=FloorNavigator)
    last_floor_num: int = 0
    floor_reading_value: int = 0
    floor_reading_frames: int = 0
    floor_reading_since: float = 0.0
    total_floors: int = EVENT_MONUMENT_FLOORS
    ignored_tag_points: dict[tuple[object, int, int], int] = field(default_factory=dict)
    minimap_failures: int = 0
    nav_priority: Optional[list[str]] = None
    last_success_dir: Optional[str] = None
    steps_since_battle: int = 0
    relocalize_pending: bool = True
    post_battle_check_pending: bool = False
    minimap_frame_seq: int = 0
    floor_step_overflow_handled: bool = False
    stagnant_relocalize_count: int = 0
    platform_no_path_count: int = 0
    floor_step_warned: bool = False
    prev_step_frame: Optional[np.ndarray] = None
    prev_step_dir: Optional[str] = None
    recent_step_frames: deque[tuple[np.ndarray, str]] = field(default_factory=lambda: deque(maxlen=6))
    floor_enter_ts: float = field(default_factory=time.time)
    wait_stats: dict[str, float] = field(default_factory=dict)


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
        self.regular_policy = self.clear_policy if self.mode_id == "regular_monument_mixed" else None
        self.max_minimap_opens_per_floor: int = int(exp_cfg.get("max_minimap_opens_per_floor", 12))
        # 单层小地图开图计数：连续多少次开图既没击杀也没有效位移（这才是卡死信号，总数只做兜底）
        self.max_opens_without_progress: int = int(exp_cfg.get("max_opens_without_progress", 6))
        self.hard_minimap_opens_per_floor: int = int(exp_cfg.get("hard_minimap_opens_per_floor", 40))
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
            expected_floors=self.expected_floors,
        )
        self.state.entry_limit = mon_cfg.get("entry_limit", 0)
        self.state.round_limit = mon_cfg.get("round_limit", 0)
        self.state.preferred_paths = dict(mon_cfg.get("preferred_paths", {}))
        self.session = SessionContext()
        self.battle = BattleContext()
        self.floor = FloorContext(total_floors=self.expected_floors)
        self.press_to_fight_wait_s: float = 2.2
        self.stop_file: Path = self.project_root / "STOP.txt"

    def should_stop(self) -> bool:
        """检查是否收到 Ctrl+C 中断请求或根目录存在 STOP.txt 停机文件。"""
        if self.session.stop_requested:
            return True
        if self.stop_file.exists():
            self.session.stop_requested = True
            return True
        return False

    def mark_fatal(self, reason: str) -> None:
        """记录不可恢复的停机原因（只保留第一条，主循环据此安全停机）。"""
        if not self.session.fatal_reason:
            self.session.fatal_reason = str(reason)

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
        self.floor.wait_stats[kind] = self.floor.wait_stats.get(kind, 0.0) + max(0.0, float(seconds))

    def jitter_step_delay(self) -> None:
        """步骤间 20~80ms 的轻微随机微抖动，打散完全固定的点击节奏（不影响提速目标）。"""
        lo, hi = _STEP_JITTER_MS
        if _JITTER_ENABLED and hi > 0:
            self.sleep(_JITTER_RNG.uniform(lo, hi) / 1000.0)

    def _tag_location(self):
        nav = self.floor.navigator
        return nav.current_platform_id if nav.current_platform_id is not None else nav.pos

    def tag_point_blacklisted(self, x: int, y: int, radius: int = 24) -> bool:
        """该屏幕坐标附近（默认 24px 容差，含相邻桶累加）是否已因「点了没进战」被拉黑。"""
        bx, by = int(x) // radius, int(y) // radius
        total = 0
        for gx in (bx - 1, bx, bx + 1):
            for gy in (by - 1, by, by + 1):
                total += self.floor.ignored_tag_points.get((self._tag_location(), gx, gy), 0)
        return total >= 2

    def note_tag_point_miss(self, x: int, y: int, radius: int = 24) -> int:
        """记录一次「点这个坐标的标签没进战」，返回该点位累计次数。"""
        key = (self._tag_location(), int(x) // radius, int(y) // radius)
        self.floor.ignored_tag_points[key] = self.floor.ignored_tag_points.get(key, 0) + 1
        return self.floor.ignored_tag_points[key]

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
        if not self.floor.wait_stats:
            return "无等待统计"
        return " / ".join(f"{k}={v:.1f}s" for k, v in self.floor.wait_stats.items())

    def on_battle_escaped(self) -> None:
        """单次逃跑重进同一怪物时仅重置局内验证标记，保留 reroll_count 累加计数。"""
        self.battle.in_battle_verified = False
        self.battle.battle_turn1_checked = False

    def reset_battle_state(self) -> None:
        """战斗胜利、切换新格/新楼层或跳过纪念碑时彻底清零战斗与重随计数。"""
        self.battle = BattleContext()

    def sync_floor(self, cur_floor: int, total_floors: int = 12) -> None:
        self.floor.total_floors = total_floors
        if cur_floor != self.floor.last_floor_num:
            if self.session.is_live:
                from custom.supervisor import pulse
                pulse(f"第 {cur_floor} 层")
            now_ts = time.time()
            if self.floor.last_floor_num > 0:
                elapsed = max(0.0, now_ts - self.floor.floor_enter_ts)
                print(
                    f"[FloorSummary] 房间 {self.floor.last_floor_num} OF {total_floors} 结束 -> "
                    f"本层实际移动步数={self.floor.navigator.steps_taken} 步 | "
                    f"小地图定位={self.floor.navigator.relocalizations} 次 | 用时={elapsed:.1f}s | "
                    f"分项等待={self.format_wait_stats()}"
                )
            print(f"[Floor] 检测到进入新楼层: 房间 {cur_floor} OF {total_floors}")
            self.floor = FloorContext(last_floor_num=cur_floor, total_floors=total_floors, floor_enter_ts=now_ts)
            self.floor.navigator.reset(cur_floor)
            self.reset_battle_state()

    def note_floor_reading(self, raw_floor: int) -> tuple[int, float]:
        """记录本帧原始楼层读数，返回（同一读数连续出现的帧数含本帧, 已持续秒数）。"""
        now = time.time()
        if int(raw_floor) != self.floor.floor_reading_value:
            self.floor.floor_reading_value = int(raw_floor)
            self.floor.floor_reading_frames = 1
            self.floor.floor_reading_since = now
        else:
            self.floor.floor_reading_frames += 1
        return self.floor.floor_reading_frames, max(0.0, now - self.floor.floor_reading_since)

    def result_text(self, context, image):
        """四个结算识别器共享当前帧的一次 OCR。逐字节比较，换楼或任何像素变化即失效。"""
        pixels = image.tobytes()
        if self.floor.result_pixels != pixels:
            items = run_ocr_items(context, image, roi=RESULT_ROI)
            self.floor.result_items = tuple((text, tuple(box), score) for text, box, score in items)
            self.floor.result_pixels = pixels
        return self.floor.result_items

    def begin_monument(self) -> None:
        self.session.completed = None
        self.session.defeated = None
        self.forget_floor_context()

    def forget_floor_context(self) -> None:
        """退塔/开启新碑/翻车时清掉上一座碑的楼层记忆，防止跨碑残留把新碑锁在高层。"""
        self.floor = FloorContext(total_floors=self.expected_floors)
        self.reset_battle_state()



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
    if not hub.session.is_live:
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
    first_frame: Optional[np.ndarray] = None,
) -> tuple[bool, np.ndarray]:
    """通用事件短轮询：按 0.15s 间隔取帧判断 predicate，命中立刻返回，超时返回最后一次结果。"""
    deadline = time.monotonic() + max_wait
    img = first_frame if first_frame is not None else ensure_720p(ctrl.post_screencap().wait().get())
    while not hub.should_stop():
        if predicate(img):
            return True, img
        remaining = deadline - time.monotonic()
        if not hub.session.is_live or remaining <= 0 or not hub.sleep(min(interval, remaining)):
            break
        img = ensure_720p(ctrl.post_screencap().wait().get())
    return False, img

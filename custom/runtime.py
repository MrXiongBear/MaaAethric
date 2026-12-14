"""运行会话、输入与轮询工具。"""
from __future__ import annotations

import json
import numpy as np
import random
import time
from collections import deque
from maa.context import Context
from maa.controller import Controller
from maa.pipeline import JOCR, JRecognitionType
from pathlib import Path
from typing import Any, Optional
from custom.floor_navigator import FloorNavigator
from custom.rules import EVENT_MONUMENT_FLOORS, PRESS_TO_FIGHT_SUPPRESS_SEC
from custom.state_manager import StateManager
from custom.vision_utils import detect_background_shift, ensure_720p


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
            expected_floors=self.expected_floors,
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
        # 同一屏幕坐标被当成怪物标签点过却进不了战斗的次数（半径 24px 容差内累计 ≥2 即本层拉黑，
        # 防止「X生命药水」这类物品名被反复误点）
        self.ignored_tag_points: dict[tuple[object, int, int], int] = {}
        self.minimap_failures = 0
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

    def _tag_location(self):
        nav = self.navigator
        return nav.current_platform_id if nav.current_platform_id is not None else nav.pos

    def tag_point_blacklisted(self, x: int, y: int, radius: int = 24) -> bool:
        """该屏幕坐标附近（默认 24px 容差，含相邻桶累加）是否已因「点了没进战」被拉黑。"""
        bx, by = int(x) // radius, int(y) // radius
        total = 0
        for gx in (bx - 1, bx, bx + 1):
            for gy in (by - 1, by, by + 1):
                total += self.ignored_tag_points.get((self._tag_location(), gx, gy), 0)
        return total >= 2

    def note_tag_point_miss(self, x: int, y: int, radius: int = 24) -> int:
        """记录一次「点这个坐标的标签没进战」，返回该点位累计次数。"""
        key = (self._tag_location(), int(x) // radius, int(y) // radius)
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
            self.minimap_failures = 0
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

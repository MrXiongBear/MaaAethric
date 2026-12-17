"""状态与计时器持久化模块。

负责管理：
1. state/monument_timers.json：按碑保存开碑时间与游戏刷新截止时间。
2. state/round_state.json：当前轮次开启进度、通关/翻车跳过记录，以及 4 条之路不重复分配（used_paths）。
所有 JSON 文件严格采用 UTF-8 无 BOM 编码落盘，支持中断重启恢复。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


DEFAULT_MONUMENTS = [
    "瓦肯纪念碑",
    "以斯拉纪念碑",
    "索尔纪念碑",
    "狄蜜特纪念碑",
]

DEFAULT_PATHS = [
    "野兽之路",
    "战士之路",
    "法师之路",
    "盗贼之路",
]


def load_json_utf8(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    """以 UTF-8（兼容读取并剥离可能存在的外部 BOM）读取 JSON 文件。"""
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except Exception as exc:
        print(f"[StateManager] 读取 {path} 失败，使用默认状态: {exc}")
    return json.loads(json.dumps(default))


def save_json_utf8_nobom(path: Path, data: dict[str, Any]) -> None:
    """严格以 UTF-8 无 BOM 编码保存 JSON 文件（临时文件 + 原子替换）。

    直接覆盖写在中途断电/被杀进程时会留下半截 JSON，下次启动读不回来会丢整轮进度；
    先写 `.tmp` 再 `os.replace()`，任何时刻磁盘上要么是旧的完整文件，要么是新的完整文件。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    # 界面读进度时 Windows 可能短暂拒绝替换。每次保存独占同目录临时文件，
    # 只重试替换，绝不先删除目标或回退为原地覆盖。
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name+".", suffix=".tmp",
                                         delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(content.encode("utf-8"))
        for delay in (.01, .02, .04, .08, .16, .32, None):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def remaining_seconds(info: dict[str, Any], cooldown: int, now: float) -> float:
    """界面和主循环共用到期时间，兼容旧版只存开启时间的计时器。"""
    opened = float(info.get("opened_at") or 0)
    until = float(info.get("cooldown_until") or (opened + cooldown if opened else 0))
    return max(0.0, until - now)


class StateManager:
    """纪念碑独立冷却计时器与轮次四路状态管理器。"""

    def __init__(
        self,
        project_root: Path | str,
        cooldown_seconds: int = 3600,
        monument_order: Optional[list[str]] = None,
        four_paths: Optional[list[str]] = None,
        expected_floors: int = 12,
    ) -> None:
        self.project_root = Path(project_root)
        self.state_dir = self.project_root / "state"
        self.timers_path = self.state_dir / "monument_timers.json"
        self.round_path = self.state_dir / "round_state.json"

        self.cooldown_seconds = int(cooldown_seconds)
        self.expected_floors = expected_floors
        self.monument_order = list(monument_order or DEFAULT_MONUMENTS)
        self.four_paths = list(four_paths or DEFAULT_PATHS)
        self.entry_limit = 0
        self.round_limit = 0
        self.preferred_paths = {}

        self.timers: dict[str, Any] = self._load_timers()
        self.round_state: dict[str, Any] = self._load_round_state()
        self.save_all()

    def _default_timers(self) -> dict[str, Any]:
        return {
            "cooldown_seconds": self.cooldown_seconds,
            "monuments": {
                name: {
                    "opened_at": 0.0,
                    "opened_iso": "",
                }
                for name in self.monument_order
            },
        }

    def _default_round_state(self) -> dict[str, Any]:
        return {
            "round_id": 1,
            "session_round": 1,
            "phase": "opening",
            "opened_monuments": [],
            "completed_monuments": [],
            "failed_monuments": [],
            "used_paths": [],
            "monument_path_map": {},
            "current_monument": None,
            "session_clear_counts": {},
            "session_entries": 0,
            "counted_monuments": [],
            "total_clear_counts": {},
            "updated_at": "",
        }

    def begin_session(self, resume_active: bool = False, lifetime_s: int = 7200) -> None:
        """新一次挂机会话开场：本次轮次从第 1 轮重新计数、本次通关次数清零。

        冷却计时器（monument_timers.json）绝不动：重启后仍要按服务器真实冷却安排跑图。
        `total_clear_counts` 是跨会话的长期统计，同样保留。
        """
        prev = self.round_state
        totals = dict(prev.get("total_clear_counts") or {})
        new_state = self._default_round_state()
        new_state["round_id"] = int(prev.get("round_id", 0) or 0) + 1
        new_state["session_round"] = 1
        new_state["total_clear_counts"] = totals
        # 仅当启动截图确认在塔内，且上次攻略的碑仍有效，才沿用归属和选路。
        name = prev.get("current_monument")
        if (resume_active and prev.get("phase") == "clearing" and name in self.monument_order
                and name in prev.get("opened_monuments", []) and not self.is_monument_done_or_skipped(name)):
            opened = float(self.timers["monuments"][name].get("opened_at") or 0)
            if 0 <= time.time() - opened < lifetime_s:
                for key in ("current_monument", "opened_monuments", "used_paths", "monument_path_map"):
                    new_state[key] = prev[key]
                new_state["phase"] = "clearing"
                print(f"[State] 塔内续打，沿用有效进度：{name}")
        self.round_state = new_state
        self.save_round_state()
        print(
            f"[State] 新挂机会话开始：本次从第 1 轮计数（历史累计通关 {sum(totals.values())} 次），"
            f"冷却计时器保持不变。"
        )

    def _load_timers(self) -> dict[str, Any]:
        data = load_json_utf8(self.timers_path, self._default_timers())
        data["cooldown_seconds"] = self.cooldown_seconds
        monuments = data.setdefault("monuments", {})
        for name in self.monument_order:
            if name not in monuments or not isinstance(monuments[name], dict):
                monuments[name] = {"opened_at": 0.0, "opened_iso": ""}
        return data

    def _load_round_state(self) -> dict[str, Any]:
        default = self._default_round_state()
        data = load_json_utf8(self.round_path, default)
        for key, val in default.items():
            if key not in data:
                data[key] = val
        return data

    def save_timers(self) -> None:
        """持久化保存 monument_timers.json（UTF-8 无 BOM）。"""
        self.timers["cooldown_seconds"] = self.cooldown_seconds
        save_json_utf8_nobom(self.timers_path, self.timers)

    def save_round_state(self) -> None:
        """持久化保存 round_state.json（UTF-8 无 BOM）。"""
        self.round_state["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json_utf8_nobom(self.round_path, self.round_state)

    def save_all(self) -> None:
        self.save_timers()
        self.save_round_state()

    # -------------------- 独立冷却计时器 --------------------

    def at_limit(self):
        return bool(self.entry_limit and self.round_state["session_entries"] >= self.entry_limit)

    def plan_complete(self):
        if self.round_limit:
            return (self.round_state["session_round"] >= self.round_limit
                    and self.all_monuments_finished_this_round())
        return self.at_limit() and all(self.is_monument_done_or_skipped(n)
                                       for n in self.round_state["counted_monuments"])

    def reconcile_missing_slots(self, lifetime_s, now):
        """仅在多次回到干净地图且日常无可续打项后调用。刷新冷却与续打时间无关。"""
        waits = []
        for name in self.round_state["counted_monuments"]:
            if self.is_monument_done_or_skipped(name):
                continue
            timer = self.timers["monuments"][name]
            opened = timer.get("opened_at", 0)
            if not 0 < opened <= now:
                return None
            remaining = (timer.get("slot_until") or opened + lifetime_s) - now
            if remaining > 0:
                waits.append(remaining)
            else:
                print(f"[托管] {name} 日常入口已消失且续打时间已过，本轮跳过，不记通关")
                self.mark_monument_failed(name)
        return min(waits, default=0)

    def slot_allowed(self, name):
        if name not in self.monument_order or self.is_monument_done_or_skipped(name):
            return False
        return not self.at_limit() or name in self.round_state["counted_monuments"]

    def count_entry(self, name):
        # 首次开碑即占用一次，随后点日常继续、断线重进同一座都不重复计数。
        counted = self.round_state["counted_monuments"]
        if name in counted or name not in self.monument_order or self.at_limit():
            return
        counted.append(name)
        self.round_state["session_entries"] += 1
        self.save_round_state()
        if self.entry_limit:
            print(f"[Plan] {name} 本次已进场 {self.round_state['session_entries']}/{self.entry_limit}")

    def record_monument_opened(self, monument_name: str, timestamp: Optional[float] = None) -> float:
        """确认进入房间 1 OF 12 时调用，立刻记录该纪念碑独立开启时间戳并落盘。"""
        now = float(timestamp if timestamp is not None else time.time())
        iso = datetime.fromtimestamp(now).isoformat(timespec="seconds")
        self.timers.setdefault("monuments", {})[monument_name] = {
            "opened_at": now,
            "opened_iso": iso,
        }
        self.save_timers()

        opened_list: list[str] = self.round_state.setdefault("opened_monuments", [])
        if monument_name not in opened_list:
            opened_list.append(monument_name)
        self.count_entry(monument_name)
        self.save_round_state()
        return now

    def get_remaining_cooldown(self, monument_name: str, now: Optional[float] = None) -> float:
        """获取指定纪念碑剩余冷却秒数（<=0 表示冷却已就绪）。"""
        cur = float(now if now is not None else time.time())
        info = self.timers.get("monuments", {}).get(monument_name, {})
        return remaining_seconds(info, self.cooldown_seconds, cur)

    def sync_remaining_from_game(self, monument_name: str, remaining_seconds: float, *, source="drawer") -> float:
        """返回抽屉同步的到期时间。长冷却不能倒推出未来的开启时间，影响日常槽位排序。"""
        remaining = max(0.0, float(remaining_seconds))
        if remaining <= 0.0:
            return 0.0
        now = time.time()
        info = self.timers["monuments"].setdefault(monument_name, {})
        if float(info.get("opened_at") or 0) > now:
            info.update(opened_at=0.0, opened_iso="")
        if source == "drawer" and info.get("source") == "detail" and info.get("cooldown_until", 0) > now:
            return info["cooldown_until"]
        info.update(cooldown_until=now + remaining, synced_remaining=remaining, source=source)
        self.save_timers()
        return info["cooldown_until"]

    def get_all_cooldowns(self, now: Optional[float] = None) -> dict[str, float]:
        """获取全部 4 座纪念碑各自的剩余冷却秒数。"""
        cur = float(now if now is not None else time.time())
        return {name: self.get_remaining_cooldown(name, cur) for name in self.monument_order}

    def format_cooldown_line(self, now: Optional[float] = None) -> str:
        """格式化终端单行倒计时文本，展示 4 座纪念碑各自剩余冷却。"""
        cds = self.get_all_cooldowns(now)
        parts: list[str] = []
        for name, sec in cds.items():
            short = name.replace("纪念碑", "")
            if sec <= 0:
                parts.append(f"{short}: 就绪")
            else:
                mm, ss = divmod(int(sec), 60)
                parts.append(f"{short}: {mm:02d}:{ss:02d}")
        return " | ".join(parts)

    # -------------------- 轮次进度与四路不重复分配 --------------------

    def start_new_round(self) -> None:
        """开启新一轮 4 碑循环：重置本轮进度，但保留「本次会话」与「历史累计」的通关次数。"""
        prev = self.round_state
        new_state = self._default_round_state()
        new_state["round_id"] = int(prev.get("round_id", 0) or 0) + 1
        new_state["session_round"] = int(prev.get("session_round", 1) or 1) + 1
        new_state["session_clear_counts"] = dict(prev.get("session_clear_counts") or {})
        new_state["session_entries"] = int(prev.get("session_entries", 0))
        if prev.get("run_id"):
            new_state["run_id"] = prev["run_id"]
        new_state["total_clear_counts"] = dict(prev.get("total_clear_counts") or {})
        self.round_state = new_state
        self.save_round_state()

    def set_phase(self, phase: str) -> None:
        self.round_state["phase"] = phase
        self.save_round_state()

    def set_current_monument(self, monument_name: Optional[str]) -> None:
        self.round_state["current_monument"] = monument_name
        self.save_round_state()

    def pick_unused_path(self, visible_paths: Optional[list[str]] = None) -> str:
        """从四条之路中选择一条本轮尚未使用的之路（确保 4 座纪念碑各选 1 条不重复）。"""
        used: list[str] = self.round_state.get("used_paths", [])
        chosen = self.preferred_paths.get(self.round_state.get("current_monument"))
        if chosen:
            return chosen
        unused = [p for p in self.four_paths if p not in used]
        reserved = set(self.preferred_paths.values())
        unused = [p for p in unused if p not in reserved] or unused
        if not unused:
            # 若 4 条已全用完（异常重进兜底），循环回第 1 条
            unused = list(self.four_paths)

        if visible_paths:
            for p in unused:
                if p in visible_paths:
                    return p
        return unused[0]

    def mark_path_used(self, path_name: str, monument_name: Optional[str] = None) -> None:
        """确认选路进入第 2 层后持久化记录该路线已使用。"""
        used: list[str] = self.round_state.setdefault("used_paths", [])
        if path_name not in used:
            used.append(path_name)
        m_name = monument_name or self.round_state.get("current_monument")
        if m_name:
            self.round_state.setdefault("monument_path_map", {})[m_name] = path_name
        self.save_round_state()

    def mark_monument_completed(
        self, monument_name: Optional[str] = None, floor_num: int = 0, total_floors: int = 0
    ) -> bool:
        """纪念碑真的打完最后一层并离开后标记完成，同时累加本次/累计通关次数。

        严格护栏：只要已知总层数、且当前层没到最后一层，一律拒绝写入——中途停机、
        误进 13 层普通模式、结算弹窗被误识别，都不许把碑标成「已通关」。
        """
        name = monument_name or self.round_state.get("current_monument")
        if not name:
            return False
        if floor_num <= 0 or floor_num != total_floors or total_floors != self.expected_floors:
            print(
                f"[State] 拒绝把 {name} 标记为已通关：当前只到 {floor_num}/{total_floors} 层，"
                "未打完最后一层。"
            )
            return False
        comp: list[str] = self.round_state.setdefault("completed_monuments", [])
        if name in comp or name in self.round_state.get("failed_monuments", []):
            return False
        comp.append(name)
        session = self.round_state.setdefault("session_clear_counts", {})
        session[name] = int(session.get(name, 0)) + 1
        totals = self.round_state.setdefault("total_clear_counts", {})
        totals[name] = int(totals.get(name, 0)) + 1
        self.round_state["current_monument"] = None
        self.save_round_state()
        print(
            f"[State] {name} 已通关：本次 {session[name]} 次，累计 {totals[name]} 次。"
        )
        return True

    def mark_monument_failed(self, monument_name: Optional[str] = None) -> None:
        """战斗翻车阵亡时标记本轮跳过该纪念碑，避免死循环重试。"""
        name = monument_name or self.round_state.get("current_monument")
        if name:
            failed: list[str] = self.round_state.setdefault("failed_monuments", [])
            if name not in failed:
                failed.append(name)
        self.round_state["current_monument"] = None
        self.save_round_state()

    def is_monument_done_or_skipped(self, monument_name: str) -> bool:
        comp = self.round_state.get("completed_monuments", [])
        failed = self.round_state.get("failed_monuments", [])
        return (monument_name in comp) or (monument_name in failed)

    def all_monuments_finished_this_round(self) -> bool:
        return all(self.is_monument_done_or_skipped(m) for m in self.monument_order)

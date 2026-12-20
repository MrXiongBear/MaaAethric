"""纪念碑普通层（房间 2 ~ 11）小地图石台连通图 BFS 寻路与状态记忆器。

核心架构：
1. 以内置小地图提取的 6~8 块离散石台岛屿（platform_id）为权威拓扑节点，构建四向石台邻接图。
2. 在石台连通图上执行 BFS：
   - 清怪阶段：从 player_platform_id 规划到最近含绿边活动怪石台的最短跳转序列（通常 1~3 跳）；
   - 过层阶段：当小地图确认 0 绿边怪残留时，直奔已记录或候选的「开启之门」石台。
3. 动态边修正与权威锚点同步：
   - 实机点击 D-pad 受阻、箭头暗灰不可通行或发生相机回弹时，动态封锁该石台方向边并重算 BFS；
   - 每次打开小地图重定位时，按质心匹配跨次持久石台 ID，用权威 player_platform_id 消除一切坐标漂移。
4. 同时完整保留网格层属性与接口，向后兼容离线无小地图单帧单元测试。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import time
from typing import Any, Optional


DIR_DELTAS: dict[str, tuple[int, int]] = {
    "up": (0, -1),
    "down": (0, 1),
    "left": (-1, 0),
    "right": (1, 0),
}

OPPOSITE_DIR: dict[str, str] = {
    "up": "down",
    "down": "up",
    "left": "right",
    "right": "left",
}

DIR_ORDER: tuple[str, ...] = ("up", "left", "right", "down")

# 方向键被判暗后的封锁有效期（秒）：镜头平移/面板淡入期间方向键可能瞬时判暗，
# 永久封锁会把唯一通路锁死（实测导致 BFS 从第一帧起就 PNone），过期后必须允许重试
BLOCK_TTL: float = 6.0


def _bbox_iou(a: Optional[tuple], b: Optional[tuple]) -> float:
    """两矩形 (x, y, w, h) 的 IoU；任一缺失返回 0。"""
    if not a or not b or len(a) < 4 or len(b) < 4:
        return 0.0
    ax, ay, aw, ah = (float(v) for v in a[:4])
    bx, by, bw, bh = (float(v) for v in b[:4])
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    union = aw * ah + bw * bh - inter
    return float(inter / union) if union > 0 else 0.0


def _rank_directions_by_vector(dx: float, dy: float) -> list[str]:
    """根据二维偏移向量 (dx, dy) 生成四向优先级（主轴优先，次轴次之）。"""
    horiz = "right" if dx >= 0 else "left"
    vert = "down" if dy >= 0 else "up"
    if abs(dx) >= abs(dy):
        return [horiz, vert, OPPOSITE_DIR[vert], OPPOSITE_DIR[horiz]]
    return [vert, horiz, OPPOSITE_DIR[horiz], OPPOSITE_DIR[vert]]


@dataclass
class FloorNavigator:
    """单层石台连通图 BFS 寻路器（兼容底层网格回退状态机）。"""

    floor_num: int = 0
    # ---- 兼容旧网格接口状态 ----
    pos: tuple[int, int] = (0, 0)
    visited: set[tuple[int, int]] = field(default_factory=lambda: {(0, 0)})
    graph: dict[tuple[int, int], dict[str, tuple[int, int]]] = field(default_factory=dict)
    blocked_edges: set[tuple[tuple[int, int], str]] = field(default_factory=set)
    gate_pos: Optional[tuple[int, int]] = None
    minimap_verified_clear: bool = False
    sweep_round: int = 1
    steps_taken: int = 0
    blocked_streak: int = 0
    relocalizations: int = 0
    steps_since_new_cell: int = 0

    # ---- 石台连通图核心状态 ----
    platforms: dict[int, dict[str, Any]] = field(default_factory=dict)
    platform_graph: dict[int, dict[str, int]] = field(default_factory=dict)
    blocked_platform_edges: set[tuple[int, str]] = field(default_factory=set)
    # 空间格子的受阻知识（含时间戳）：靠石台质心格子跨帧保留，但只锁 BLOCK_TTL 秒
    blocked_edge_cells: dict[tuple[int, int, str], float] = field(default_factory=dict)
    current_platform_id: Optional[int] = None
    visited_platforms: set[int] = field(default_factory=set)
    monster_platforms: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    gate_platform_id: Optional[int] = None
    gate_searched_platforms: set[int] = field(default_factory=set)
    last_player_mm_xy: Optional[tuple[int, int]] = None
    planned_target_pid: Optional[int] = None
    planned_pids: list[int] = field(default_factory=list)
    planned_dirs: list[str] = field(default_factory=list)
    # 记录自上次权威定位后的单步跳转，用于在线校准真实有向边以及回弹撤销
    pending_single_hop: Optional[tuple[int, str]] = None
    hop_count_since_sync: int = 0
    prev_platform_id: Optional[int] = None
    _tried_aux_align: set[tuple[int, str]] = field(default_factory=set)
    _tried_local_nudge: set[tuple[int, str]] = field(default_factory=set)
    recent_step_frames: deque[tuple[Any, str]] = field(default_factory=lambda: deque(maxlen=6))
    # 首建石台数基线：增量校偏如果让石台数远超它，说明小地图分段漂移，必须整层重建
    platform_count_baseline: int = 0
    force_full_rebuild: bool = False
    # 连续可信零怪帧计数（清层三源确认之一）与本帧是否新建过石台（判断本帧是否可信）
    zero_parse_streak: int = 0
    created_fresh_this_sync: bool = False
    # 上一次可信解析的怪数与本轮已击杀数：怪数掉得比击杀快说明这一帧解析脏，不得据此清层
    prev_monster_total: int = 0
    kills_since_sync: int = 0
    # 逐帧递减跟踪：连续多帧「非零且一致下降」时让 prev_monster_total 跟进收敛，
    # 不再冻在首帧最大值（实机 6→4→3→2→1→0 的末帧就是被冻住的旧基准拒掉的）
    last_reported_total: int = 0
    decrease_streak: int = 0
    # 乒乓封边后请求立即开一次小地图核对（由主循环消费）
    pingpong_verify_pending: bool = False
    # 连续零怪帧计数（不论可信与否）与乒乓检测
    zero_frames: int = 0
    hop_history: deque[tuple[int, int, float]] = field(default_factory=lambda: deque(maxlen=12))
    pingpong_blocks: int = 0
    # 修复记录（Antigravity / Gemini Helium, 2026-12-19）：
    # 跨开图保留已核验无门的石台及假空门坐标，防止重定位后失忆反复锁死 P1 假空门。
    rejected_open_gates: list[tuple[int, int]] = field(default_factory=list)
    last_open_gates: list[tuple[int, int]] = field(default_factory=list)
    last_blocked_gates: list[tuple[int, int]] = field(default_factory=list)
    open_gate_platform_points: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    gate_miss_counts: dict[int, int] = field(default_factory=dict)

    def take_force_rebuild(self) -> bool:
        """取走「下一次小地图同步必须整层重建」标记。"""
        flag = self.force_full_rebuild
        self.force_full_rebuild = False
        return flag

    def rebuild_from_graph(self, graph_info: dict[str, Any]) -> None:
        """丢掉累积漂移的石台图，直接用本次小地图像素结果重建（保持连续定位不中断）。"""
        self.platforms = {}
        self.platform_graph = {}
        self.blocked_platform_edges = set()
        self.visited_platforms = set()
        self.monster_platforms = {}
        self.gate_platform_id = None
        self.gate_searched_platforms = set()
        self.last_open_gates = []
        self.last_blocked_gates = []
        self.open_gate_platform_points = {}
        self.gate_miss_counts = {}
        self.planned_target_pid = None
        self.planned_pids = []
        self.planned_dirs = []
        self.pending_single_hop = None
        self.hop_count_since_sync = 0
        self.prev_platform_id = None
        self._tried_aux_align = set()
        self._tried_local_nudge = set()
        self.current_platform_id = None
        self.platform_count_baseline = 0
        self.zero_parse_streak = 0
        self.created_fresh_this_sync = False
        self.sync_from_minimap_graph(graph_info)


    def reset(self, floor_num: int = 0) -> None:
        """进入新楼层时彻底重置本层石台图与网格记忆。"""
        self.floor_num = floor_num
        self.pos = (0, 0)
        self.visited = {(0, 0)}
        self.graph = {}
        self.blocked_edges = set()
        self.gate_pos = None
        self.minimap_verified_clear = False
        self.sweep_round = 1
        self.steps_taken = 0
        self.blocked_streak = 0
        self.relocalizations = 0
        self.steps_since_new_cell = 0

        self.platforms = {}
        self.platform_graph = {}
        self.blocked_platform_edges = set()
        self.current_platform_id = None
        self.visited_platforms = set()
        self.monster_platforms = {}
        self.gate_platform_id = None
        self.gate_searched_platforms = set()
        # 换新楼层时彻底清空假空门排查记录，避免跨层污染真实出口。
        self.rejected_open_gates = []
        self.last_open_gates = []
        self.last_blocked_gates = []
        self.open_gate_platform_points = {}
        self.gate_miss_counts = {}
        self.last_player_mm_xy = None
        self.planned_target_pid = None
        self.planned_pids = []
        self.planned_dirs = []
        self.pending_single_hop = None
        self.hop_count_since_sync = 0
        self.prev_platform_id = None
        self._tried_aux_align = set()
        self._tried_local_nudge = set()
        self.recent_step_frames.clear()
        self.blocked_edge_cells = {}
        self.platform_count_baseline = 0
        self.force_full_rebuild = False
        self.zero_parse_streak = 0
        self.created_fresh_this_sync = False
        self.prev_monster_total = 0
        self.kills_since_sync = 0
        self.last_reported_total = 0
        self.decrease_streak = 0
        self.pingpong_verify_pending = False
        self.zero_frames = 0
        self.pingpong_blocks = 0
        self.hop_history.clear()

    def reset_for_residual_sweep(self) -> None:
        """当检测到仍有残怪或需重新扫门时，保留已构建的石台拓扑但重置访问与局部尝试标记。"""
        self.pos = (0, 0)
        self.visited = {(0, 0)}
        self.graph = {}
        self.blocked_edges = set()
        self.minimap_verified_clear = False
        self.sweep_round += 1
        self.blocked_streak = 0
        self.steps_since_new_cell = 0
        if self.current_platform_id is not None:
            self.visited_platforms = {self.current_platform_id}
        else:
            self.visited_platforms = set()
        self.gate_searched_platforms = set()
        self._tried_aux_align = set()
        self._tried_local_nudge = set()
        self.recent_step_frames.clear()

    def has_platform_graph(self) -> bool:
        """当前楼层是否已建立有效的小地图石台连通图。"""
        return len(self.platforms) >= 1 and self.current_platform_id is not None

    def record_gate_here(self) -> None:
        """记录当前所在位置/石台存在「开启之门」。"""
        self.gate_pos = self.pos
        if self.current_platform_id is not None:
            self.gate_platform_id = self.current_platform_id
            self.gate_searched_platforms.discard(self.current_platform_id)

    # ==================== 石台连通图同步、在线校偏与 BFS 规划 ====================

    def sync_from_minimap_graph(
        self,
        graph_info: dict[str, Any],
        force_rebuild: bool = False,
        room_has_monster_tag: bool = False,
    ) -> None:
        """用最新一次打开的小地图解析结果同步石台图、权威 player_platform_id 与剩余绿边怪石台。"""
        new_platforms: list[dict[str, Any]] = graph_info.get("platforms", [])
        new_adj: dict[int, dict[str, int]] = graph_info.get("adjacency", {})
        raw_player_pid: Optional[int] = graph_info.get("player_platform_id")
        raw_plat_monsters: dict[int, list[tuple[int, int]]] = graph_info.get("platform_monsters", {})

        if not new_platforms or raw_player_pid is None:
            return

        # 分段漂移护栏：只有 BFS 连续无路时才要求整层重建（force_rebuild）。
        # 不能按「台数与基线不符」自动重建——实测首帧小地图只解析出 2 台（面板淡入未完成），
        # 与真实 8 台来回重建会形成 2↔8 乒乓，反而把寻路彻底搞坏。
        if self.platforms and force_rebuild:
            print(
                f"[Navigator] 按 BFS 连续无路请求整层重建石台图"
                f"（现有 {len(self.platforms)} 台，本次解析到 {len(new_platforms)} 台）"
            )
            self.rebuild_from_graph(graph_info)
            return

        self.relocalizations += 1
        self.last_player_mm_xy = graph_info.get("player")

        # ---- 每帧按当帧解析重建石台图（根治 ID 漂移）----
        # 旧实现把新解析增量并进持久 ID 图：实测同一站位相邻帧玩家被映射成 P2 / P4 两个台号，
        # 邻接边也挂在不同的重复台上，BFS 因此时通时断（→ 反复开图死循环）。
        # 现改为「当帧解析即权威图」，只把学到的受阻边/访问集/门位置按质心迁移到新台号。
        old_platforms = dict(self.platforms)
        old_visited = set(self.visited_platforms)
        old_gate_pid = self.gate_platform_id
        old_gate_searched = set(self.gate_searched_platforms)
        old_gate_miss_counts = dict(self.gate_miss_counts)

        self.platforms = {}
        self.platform_graph = {}
        for pf in new_platforms:
            pid = int(pf["platform_id"])
            self.platforms[pid] = dict(pf)
            self.platform_graph[pid] = {}
        for u, nbrs in new_adj.items():
            for d, v in nbrs.items():
                self.platform_graph.setdefault(int(u), {})[d] = int(v)

        remap: dict[int, int] = {}
        for old_pid, opf in old_platforms.items():
            ocx, ocy = opf["center"]
            best_pid: Optional[int] = None
            best_d = 1e18
            for pid, pf in self.platforms.items():
                cx, cy = pf["center"]
                d = float(((ocx - cx) ** 2 + (ocy - cy) ** 2) ** 0.5)
                if d < best_d:
                    best_d, best_pid = d, pid
            if best_pid is not None and best_d <= 45.0:
                remap[old_pid] = best_pid
        # 受阻边只在「本次开图到下次开图」之间有效：实测把它们跨帧累计到同一台号上，
        # 会陆续封死唯一通路，导致「重建后立刻有路、下一帧又无路」的假死循环。
        # 实时可通行性由左下方向键亮/暗（passable）负责，这里不再持久化历史封锁。
        self.blocked_platform_edges = set()
        self.visited_platforms = {remap[a] for a in old_visited if a in remap}
        self.gate_platform_id = remap.get(old_gate_pid) if old_gate_pid is not None else None
        # 修复记录（Antigravity / Gemini Helium, 2026-12-19）：
        # 以前此处直接把 gate_searched_platforms 清空，导致每次开图核对都忘掉「P1 已经找过没门」，
        # 随后重新选中唯一带拱门提示的 P1，引发 P1↔P2 无限横跳。改为按石台质心迁移保留。
        self.gate_searched_platforms = {remap[a] for a in old_gate_searched if a in remap}
        self.gate_miss_counts = {
            remap[pid]: cnt for pid, cnt in old_gate_miss_counts.items() if pid in remap and cnt > 0
        }
        self.last_open_gates = [tuple(pt) for pt in graph_info.get("open_gates") or []]
        self.last_blocked_gates = [tuple(pt) for pt in graph_info.get("blocked_gates") or []]
        self.open_gate_platform_points = {}
        for pt in self.last_open_gates:
            best_pid: Optional[int] = None
            best_cost = 1e18
            for pid, pf in self.platforms.items():
                bx, by, bw, bh = pf["bbox"]
                cx, cy = pf["center"]
                dx = max(0, bx - pt[0], pt[0] - (bx + bw))
                dy = max(0, by - pt[1], pt[1] - (by + bh))
                cost = (dx * dx + dy * dy) * 100.0 + ((cx - pt[0]) ** 2 + (cy - pt[1]) ** 2) * 0.01
                if cost < best_cost:
                    best_cost, best_pid = cost, pid
            if best_pid is not None:
                self.open_gate_platform_points.setdefault(best_pid, []).append(pt)

        base_player_pid = int(raw_player_pid)
        mapped_monsters: dict[int, list[tuple[int, int]]] = {
            int(k): list(v) for k, v in raw_plat_monsters.items() if int(k) in self.platforms
        }
        self.platform_count_baseline = len(new_platforms)
        self.created_fresh_this_sync = False

        if self.current_platform_id != base_player_pid:
            # 换到了新石台，清理旧石台的局部微移尝试记录
            self._tried_local_nudge = {
                item for item in self._tried_local_nudge if item[0] != base_player_pid
            }
            self._tried_aux_align = {
                item for item in self._tried_aux_align if item[0] != base_player_pid
            }

        self.current_platform_id = base_player_pid
        self.prev_platform_id = None
        self.visited_platforms.add(base_player_pid)
        self.pending_single_hop = None
        self.hop_count_since_sync = 0
        self.steps_since_new_cell = 0

        # ---- 清层三源确认（漏怪修复） ----
        # 单帧小地图解析并不可信：实测相邻两帧出现「绿边怪=2@[4,5]」→「绿边怪=0@[]」后被当成清层直接点门。
        # 可信帧要求：怪点平台号都在本帧图里、总数与 monster_count 自洽、且怪数下降不超过本轮击杀数。
        total_monsters = sum(len(v) for v in mapped_monsters.values())
        declared = int(graph_info.get("monster_count", total_monsters))

        # ---- 逐帧递减跟踪（让参考基准收敛，别冻在首帧最大值）----
        decreasing = 0 < total_monsters < self.last_reported_total
        self.decrease_streak = self.decrease_streak + 1 if decreasing else 0
        self.last_reported_total = total_monsters

        trusted = (
            total_monsters == declared
            and total_monsters >= self.prev_monster_total - self.kills_since_sync
        )
        # 连续 2 帧「非零且一致递减」（实机 6→4→3→2→1→0）：解析读数与小地图对得上，
        # 属于可信收敛，参考基准必须跟进；否则基准永远停在首帧 6，末帧 0 会被当脏帧拒掉。
        if (
            not trusted
            and self.decrease_streak >= 2
            and 0 < total_monsters < self.prev_monster_total
            and total_monsters == declared
        ):
            print(
                f"[Navigator] 小地图连续 {self.decrease_streak} 帧一致递减"
                f"（{self.prev_monster_total}→{total_monsters}），参考怪数跟进收敛"
            )
            trusted = True

        parse_zero = (not graph_info.get("has_remaining", True)) and declared == 0
        self.zero_frames = self.zero_frames + 1 if parse_zero else 0
        # 仲裁：连续 2 帧零绿边 + 当前画面扫不到任何怪标签 → 以解析为准清空队列放行
        # （否则「怪数掉得比击杀快」会被一直拒绝，出现「门永远不点、队列永远不清」）
        if parse_zero and not trusted and self.zero_frames >= 2 and not room_has_monster_tag:
            print(
                "[Navigator] 连续 2 帧零绿边且画面无怪标签，按解析为准清空怪点队列"
                "（本轮击杀数不足的拒绝被仲裁覆盖）"
            )
            trusted = True
            self.zero_parse_streak = 1  # 加上本帧即达 2
        if parse_zero:
            if trusted:
                self.zero_parse_streak += 1
            else:
                self.zero_parse_streak = 0
                print(
                    f"[Navigator] 忽略不可信的零怪帧（上帧怪数 {self.prev_monster_total}，"
                    f"本轮已击杀 {self.kills_since_sync}，本帧声明 0），保留内存怪点队列"
                )
            if self.zero_parse_streak >= 2:
                self.monster_platforms = {}
            elif trusted:
                self.monster_platforms = mapped_monsters or self.monster_platforms
        else:
            self.zero_parse_streak = 0
            self.monster_platforms = mapped_monsters
            if mapped_monsters:
                # v1.1.1：本帧明明扫到活怪，就必须撤销「已确认清层」标记。否则一次瞬时 0 怪把
                # minimap_verified_clear 置 True 之后，BFS 会带着旧标记直奔还不存在的「开启之门」，
                # 在石台间来回撞墙（实机 P2↔P3 空转 5 分钟，日志里 70 帧都是「绿边怪=5」+「0 残留」）。
                if self.minimap_verified_clear:
                    print("[Navigator] 重新扫到活怪 -> 撤销「已确认清层」标记，切回清怪 BFS")
                self.minimap_verified_clear = False

        if trusted:
            # 只有采信了本帧（prev_monster_total 已刷新）才能把击杀账清零：
            # 拒帧时清零会让「本轮已击杀」永远只剩 1，基准却冻在首帧最大值，
            # 最后真正的 0 绿边帧被自己的账本拒掉 → P2↔P3 横跳 26 秒才触发仲裁。
            self.prev_monster_total = total_monsters
            self.kills_since_sync = 0
        else:
            print(
                f"[Navigator] 本帧不采信，击杀账保留（本轮已击杀 {self.kills_since_sync}，"
                f"基准怪数仍为 {self.prev_monster_total}）"
            )

        if self.zero_parse_streak >= 2 and not self.monster_platforms:
            self.minimap_verified_clear = True
            print(
                f"[Navigator] 连续 {self.zero_parse_streak} 次可信小地图解析均为 0 绿边怪且怪点队列已空，"
                f"确认本层清空"
            )

        self.replan_platform_bfs()

    def bfs_shortest_path(
        self,
        start_pid: int,
        target_pids: set[int],
        dir_preference: Optional[list[str]] = None,
    ) -> tuple[Optional[int], list[int], list[str]]:
        """在当前石台连通图（剔除实机受阻边）上运行 BFS 求最短跳转路径。"""
        if not target_pids or start_pid not in self.platforms:
            return None, [], []
        if start_pid in target_pids:
            return start_pid, [start_pid], []

        order: tuple[str, ...] = DIR_ORDER
        if dir_preference:
            order = tuple(dir_preference) + tuple(d for d in DIR_ORDER if d not in dir_preference)

        queue: deque[tuple[int, list[int], list[str]]] = deque([(start_pid, [start_pid], [])])
        seen: set[int] = {start_pid}

        while queue:
            cur, pids, dirs = queue.popleft()
            nbrs = self.platform_graph.get(cur, {})
            for d in order:
                if self._edge_is_blocked(cur, d):
                    continue
                nxt = nbrs.get(d)
                if nxt is None or nxt in seen:
                    continue
                npids = pids + [nxt]
                ndirs = dirs + [d]
                if nxt in target_pids:
                    return nxt, npids, ndirs
                seen.add(nxt)
                queue.append((nxt, npids, ndirs))

        return None, [], []

    def _choose_target_platform_set(self) -> set[int]:
        """根据当前阶段（清怪 vs 0残怪找开启之门）确定 BFS 目标石台集合。"""
        all_pids = set(self.platforms.keys())
        if not self.minimap_verified_clear:
            if self.monster_platforms:
                return set(self.monster_platforms.keys())
            unvisited = all_pids - self.visited_platforms
            return unvisited if unvisited else all_pids

        # 已确认 0 绿边怪残留：直奔开启之门
        if self.gate_platform_id is not None and self.gate_platform_id not in self.gate_searched_platforms:
            return {self.gate_platform_id}
        arch_candidates = {
            pid
            for pid, pf in self.platforms.items()
            if pf.get("has_arch_hint") and pid not in self.gate_searched_platforms
        }
        if arch_candidates:
            return arch_candidates
        unsearched = all_pids - self.gate_searched_platforms
        if unsearched:
            return unsearched
        # 若全部搜过一轮仍未见门，重置已搜集合再巡检
        self.gate_searched_platforms = (
            {self.current_platform_id} if self.current_platform_id is not None else set()
        )
        return all_pids - self.gate_searched_platforms

    def replan_platform_bfs(self, dir_preference: Optional[list[str]] = None) -> list[str]:
        """重新计算从 current_platform_id 到当前目标石台集合的最短路径。"""
        if not self.has_platform_graph() or self.current_platform_id is None:
            self.planned_target_pid = None
            self.planned_pids = []
            self.planned_dirs = []
            return []

        targets = self._choose_target_platform_set()
        tgt, pids, dirs = self.bfs_shortest_path(self.current_platform_id, targets, dir_preference)
        self.planned_target_pid = tgt
        self.planned_pids = pids
        self.planned_dirs = dirs
        return dirs

    def mark_current_platform_no_gate(self) -> None:
        """在 0 残怪阶段确认当前石台视野内没有「开启之门」时调用。"""
        if self.current_platform_id is None:
            return
        self.gate_searched_platforms.add(self.current_platform_id)
        if self.gate_platform_id == self.current_platform_id:
            self.gate_platform_id = None

    def record_open_gate_miss(self, pid: Optional[int] = None, count: int = 1) -> int:
        """累计候选空门石台实机核验未见「开启之门」的次数（Antigravity / Gemini Helium, 2026-12-19）。"""
        target = self.current_platform_id if pid is None else pid
        if target is None:
            return 0
        new_cnt = self.gate_miss_counts.get(target, 0) + max(1, count)
        self.gate_miss_counts[target] = new_cnt
        return new_cnt

    def try_reject_false_open_gates(self, min_misses: int = 2) -> bool:
        """若本层所有候选空门都已实机核验无「开启之门」且存在堵门守卫，剔除假空门并切回清怪。

        修复背景（Antigravity / Gemini Helium, 2026-12-19）：
        瓦肯纪念碑第 3 层火盆拱门 P1 被误判为 open_gates，压制了 P0/P3 堵门守卫。
        该方法不依赖特定火盆皮肤颜色阈值，仅凭实机 OCR 核验结果证伪假空门并回退打守卫。
        """
        if not self.minimap_verified_clear or not self.open_gate_platform_points or not self.last_blocked_gates:
            return False
        candidate_pids = set(self.open_gate_platform_points.keys())
        if not all(self.gate_miss_counts.get(pid, 0) >= min_misses for pid in candidate_pids):
            return False
        added = False
        for pid in candidate_pids:
            for pt in self.open_gate_platform_points.get(pid, []):
                if not any((pt[0] - ex) ** 2 + (pt[1] - ey) ** 2 <= 45 ** 2 for ex, ey in self.rejected_open_gates):
                    self.rejected_open_gates.append(pt)
                    added = True
        if not added:
            return False
        self.minimap_verified_clear = False
        self.zero_parse_streak = 0
        self.zero_frames = 0
        self.gate_platform_id = None
        self.gate_searched_platforms = set()
        self.gate_miss_counts = {}
        self.open_gate_platform_points = {}
        return True

    def mark_monster_defeated_on_platform(self, pid: Optional[int] = None) -> None:
        """当前石台打完一只活动怪：从内存怪点队列里扣掉一只，连清期间无需重开小地图。

        平台怪点全部扣完后自动出队，BFS 自然转向下一块绿边石台；
        若同一石台还有怪，下一轮标签扫描会继续在本台点击，只有确实看不到标签时才回退到开图校偏。
        """
        target = self.current_platform_id if pid is None else pid
        if target is None:
            return
        self.kills_since_sync += 1
        monsters = self.monster_platforms.get(target)
        if not monsters:
            return
        ref_xy = self.last_player_mm_xy
        if ref_xy is not None:
            nearest = min(
                range(len(monsters)),
                key=lambda i: (monsters[i][0] - ref_xy[0]) ** 2 + (monsters[i][1] - ref_xy[1]) ** 2,
            )
            monsters.pop(nearest)
        else:
            monsters.pop(0)
        if not monsters:
            self.monster_platforms.pop(target, None)
            self._tried_local_nudge = {k for k in self._tried_local_nudge if k[0] != target}

    def mark_platform_edge_blocked(self, pid: Optional[int], direction: str) -> None:
        """实机在石台 pid 按 direction 发生撞墙、箭头暗灰或相机回弹时，动态封锁该边并重算路径。

        同时按石台质心的空间格子记一份（40px 一格）：台号每帧重建会变，但「这个位置这个方向不通」
        必须跨帧保留，否则每次开图都会把唯一的负知识清掉，形成「封锁→开图→又走同一条死路」的循环。
        """
        if pid is None:
            return
        self.blocked_platform_edges.add((pid, direction))
        pf = self.platforms.get(pid)
        if pf is not None:
            cx, cy = pf["center"]
            self.blocked_edge_cells[(int(cx) // 40, int(cy) // 40, direction)] = time.time()
        if pid in self.platform_graph:
            self.platform_graph[pid].pop(direction, None)
        self.replan_platform_bfs()

    def _edge_is_blocked(self, pid: int, direction: str) -> bool:
        """该台该方向是否已被证实不可通行（台号封锁 ∪ 空间格子封锁）。"""
        if (pid, direction) in self.blocked_platform_edges:
            return True
        pf = self.platforms.get(pid)
        if pf is None:
            return False
        cx, cy = pf["center"]
        ts = self.blocked_edge_cells.get((int(cx) // 40, int(cy) // 40, direction))
        return ts is not None and (time.time() - ts) < BLOCK_TTL

    def mark_platform_step_succeeded(self, direction: str) -> None:
        """实机在石台模式下成功移动一步后推进预测石台状态（权威位置由定期小地图校准）。"""
        if not self.has_platform_graph() or self.current_platform_id is None:
            return
        cur = self.current_platform_id
        self.prev_platform_id = cur
        self.hop_count_since_sync += 1
        if self.hop_count_since_sync == 1:
            self.pending_single_hop = (cur, direction)
        else:
            self.pending_single_hop = None

        nxt = self.platform_graph.get(cur, {}).get(direction)
        if nxt is not None and nxt != cur:
            self.record_hop(cur, nxt, direction)
            self.current_platform_id = nxt
            self.visited_platforms.add(nxt)
            # 推进后估算小地图参考点到新石台质心
            self.last_player_mm_xy = self.platforms[nxt]["center"]
        self.replan_platform_bfs()

    def rollback_last_platform_step(self, blocked_dir_from_prev: Optional[str] = None) -> None:
        """检测到两步幻影回弹时撤销上一步的预测石台推进，并在原石台封锁触发幻影平移的边。"""
        if not self.has_platform_graph():
            return
        if self.prev_platform_id is not None:
            origin = self.prev_platform_id
            self.current_platform_id = origin
            self.prev_platform_id = None
            if blocked_dir_from_prev:
                self.mark_platform_edge_blocked(origin, blocked_dir_from_prev)
        self.pending_single_hop = None
        self.hop_count_since_sync = max(0, self.hop_count_since_sync - 1)
        self.replan_platform_bfs()

    def record_hop(self, from_pid: int, to_pid: int, direction: str) -> None:
        """记录一次石台跳转；同一对石台 30s 内来回 ≥3 次判定为乒乓，只封锁这两条有向边。"""
        if from_pid == to_pid:
            return
        now = time.time()
        self.hop_history.append((from_pid, to_pid, now))
        pair = {from_pid, to_pid}
        recent = [h for h in self.hop_history if now - h[2] <= 30.0 and {h[0], h[1]} == pair]
        if len(recent) < 3:
            return
        self.pingpong_blocks += 1
        for pid, d in ((from_pid, direction), (to_pid, OPPOSITE_DIR.get(direction, direction))):
            # 台号级与格子级必须同步封锁：格子级负责跨帧保留（台号每帧重建会变），
            # 台号级负责让 BFS 与格级兜底同时看到「这条边刚被证明是乒乓」。
            self.blocked_platform_edges.add((pid, d))
            pf = self.platforms.get(pid)
            if pf is None:
                continue
            cx, cy = pf["center"]
            self.blocked_edge_cells[(int(cx) // 40, int(cy) // 40, d)] = now
        # 封边会让可能存在的唯一通路消失：先开一次小地图核对，别靠兜底继续往回跳
        self.pingpong_verify_pending = True
        print(
            f"[Navigator] 检测到石台乒乓 P{from_pid}<->P{to_pid}（30s 内来回 {len(recent)} 次），"
            f"封锁 {direction} 与 {OPPOSITE_DIR.get(direction, direction)} 两条边（台号级+格子级，"
            f"{BLOCK_TTL:.0f}s 后重试），并请求立即开一次小地图核对"
        )
        self.replan_platform_bfs()

    def take_pingpong_verify(self) -> bool:
        """取走「乒乓封边后立即开一次小地图核对」请求。"""
        flag = self.pingpong_verify_pending
        self.pingpong_verify_pending = False
        return flag

    def next_platform_move(
        self,
        passable: dict[str, bool],
        dir_preference: Optional[list[str]] = None,
    ) -> Optional[str]:
        """结合石台连通图 BFS 与当前左下角亮白十字方向键，输出下一步移动方向。"""
        if not self.has_platform_graph() or self.current_platform_id is None:
            return self.next_exploration_move(dir_preference)

        cur_pid = self.current_platform_id
        cur_pf = self.platforms.get(cur_pid, {})
        _, _, cur_w, cur_h = cur_pf.get("bbox", (0, 0, 120, 120))
        is_large_platform = cur_w >= 175 or cur_h >= 195

        # 1. 若当前石台本身就有小地图标注的绿边怪（但刚才房间 OCR 没扫到标签），在大石台内部朝怪微移一步
        if not self.minimap_verified_clear and cur_pid in self.monster_platforms:
            monsters_here = self.monster_platforms[cur_pid]
            ref_xy = self.last_player_mm_xy or cur_pf.get("center", (360, 760))
            nearest_m = min(
                monsters_here,
                key=lambda m: (m[0] - ref_xy[0]) ** 2 + (m[1] - ref_xy[1]) ** 2,
            )
            local_dirs = _rank_directions_by_vector(
                float(nearest_m[0] - ref_xy[0]),
                float(nearest_m[1] - ref_xy[1]),
            )
            for d in local_dirs:
                if passable.get(d, False) and (cur_pid, d) not in self._tried_local_nudge:
                    self._tried_local_nudge.add((cur_pid, d))
                    print(
                        f"[Navigator] 本台 P{cur_pid} 仍有内存怪点但视野无标签，台内朝怪微移 {d}"
                        f"（本台已试 {len([1 for p, _ in self._tried_local_nudge if p == cur_pid])} 个方向）"
                    )
                    return d
            return None

        # 2. 跨石台 BFS 推进（自动剪除当前被 D-pad 证实暗灰不可通行的边）
        for _ in range(5):
            dirs = self.replan_platform_bfs(dir_preference)
            if not dirs:
                break
            d = dirs[0]
            if passable.get(d, False):
                return d

            # 首选方向 d 当前箭头暗灰：若身处大石台，检查是否需先沿正交次轴对齐出口
            if is_large_platform and len(self.planned_pids) >= 2:
                nxt_pid = self.planned_pids[1]
                nxt_center = self.platforms.get(nxt_pid, {}).get("center")
                ref_xy = self.last_player_mm_xy or cur_pf.get("center")
                if nxt_center is not None and ref_xy is not None:
                    if d in ("left", "right"):
                        dy = nxt_center[1] - ref_xy[1]
                        aux_dirs = ["down", "up"] if dy >= 0 else ["up", "down"]
                    else:
                        dx = nxt_center[0] - ref_xy[0]
                        aux_dirs = ["right", "left"] if dx >= 0 else ["left", "right"]
                    for d_aux in aux_dirs:
                        if (
                            passable.get(d_aux, False)
                            and (cur_pid, d_aux) not in self.blocked_platform_edges
                            and (cur_pid, d_aux) not in self._tried_aux_align
                        ):
                            self._tried_aux_align.add((cur_pid, d_aux))
                            return d_aux

            # 确认 (cur_pid, d) 不通，封锁该边立即重算 BFS
            self.mark_platform_edge_blocked(cur_pid, d)

        # 3. 兜底：若几何邻接边全部封锁，但当前十字方向键仍有亮白未封锁方向（斜向隐藏通道），朝目标方位跨出一步
        targets = self._choose_target_platform_set() - {cur_pid}
        candidate_dirs: list[str] = list(dir_preference or DIR_ORDER)
        if targets and cur_pid in self.platforms:
            cx, cy = self.platforms[cur_pid]["center"]
            nearest_t = min(
                targets,
                key=lambda tid: (
                    (self.platforms[tid]["center"][0] - cx) ** 2
                    + (self.platforms[tid]["center"][1] - cy) ** 2
                ),
            )
            tx, ty = self.platforms[nearest_t]["center"]
            candidate_dirs = _rank_directions_by_vector(float(tx - cx), float(ty - cy))

        for d in candidate_dirs:
            # 必须走 _edge_is_blocked（台号级 ∪ 格子级）：只查 blocked_platform_edges 会让
            # 乒乓封掉的格子级反方向照样被兜底选中，封完边还连跳 5 次（实机 v1.1.1 日志）。
            if passable.get(d, False) and not self._edge_is_blocked(cur_pid, d):
                return d

        return None

    # ==================== 兼容旧网格接口（供离线单帧测试与无图兜底使用） ====================

    def update_passable(self, passable: dict[str, bool]) -> None:
        """用当前格子识别到的十字方向键亮白状态更新底层网格连通图。"""
        gx, gy = self.pos
        self.visited.add(self.pos)
        neighbors = self.graph.setdefault(self.pos, {})

        for d in DIR_ORDER:
            if (self.pos, d) in self.blocked_edges:
                neighbors.pop(d, None)
                continue
            if passable.get(d, False):
                dx, dy = DIR_DELTAS[d]
                npos = (gx + dx, gy + dy)
                neighbors[d] = npos
                rev = OPPOSITE_DIR[d]
                if (npos, rev) not in self.blocked_edges:
                    self.graph.setdefault(npos, {})[rev] = self.pos
            else:
                neighbors.pop(d, None)

    def mark_step_succeeded(self, direction: str) -> None:
        """成功向指定方向移动一格后更新当前网格坐标。"""
        dx, dy = DIR_DELTAS[direction]
        prev = self.pos
        before_visited = len(self.visited)
        self.pos = (prev[0] + dx, prev[1] + dy)
        self.visited.add(self.pos)
        self.graph.setdefault(prev, {})[direction] = self.pos
        self.graph.setdefault(self.pos, {})[OPPOSITE_DIR[direction]] = prev
        self.steps_taken += 1
        self.blocked_streak = 0
        if len(self.visited) > before_visited:
            self.steps_since_new_cell = 0
        else:
            self.steps_since_new_cell += 1

    def mark_step_blocked(self, direction: str) -> None:
        """若点击方向键后画面未发生位移，标记该边受阻，防止死循环撞墙。"""
        self.blocked_edges.add((self.pos, direction))
        if self.pos in self.graph:
            self.graph[self.pos].pop(direction, None)
        self.blocked_streak += 1
        self.steps_since_new_cell += 1

    def next_exploration_move(self, priority: Optional[list[str]] = None) -> Optional[str]:
        """底层网格探索下一步方向（无小地图石台图时回退使用）。"""
        order: tuple[str, ...] = DIR_ORDER
        if priority:
            order = tuple(priority) + tuple(d for d in DIR_ORDER if d not in priority)
        cur_neighbors = self.graph.get(self.pos, {})
        for d in order:
            npos = cur_neighbors.get(d)
            if npos is not None and npos not in self.visited:
                return d

        queue: deque[tuple[tuple[int, int], list[str]]] = deque([(self.pos, [])])
        seen: set[tuple[int, int]] = {self.pos}

        while queue:
            node, path = queue.popleft()
            for d in order:
                nxt = self.graph.get(node, {}).get(d)
                if nxt is None or nxt in seen:
                    continue
                new_path = path + [d]
                if nxt not in self.visited:
                    return new_path[0]
                seen.add(nxt)
                queue.append((nxt, new_path))

        return None

    def next_move_to_gate(self) -> Optional[str]:
        """底层网格 BFS 返回 gate_pos 的下一步方向。"""
        if self.gate_pos is None or self.pos == self.gate_pos:
            return None

        queue: deque[tuple[tuple[int, int], list[str]]] = deque([(self.pos, [])])
        seen: set[tuple[int, int]] = {self.pos}

        while queue:
            node, path = queue.popleft()
            for d in DIR_ORDER:
                nxt = self.graph.get(node, {}).get(d)
                if nxt is None or nxt in seen:
                    continue
                new_path = path + [d]
                if nxt == self.gate_pos:
                    return new_path[0]
                seen.add(nxt)
                queue.append((nxt, new_path))

        return self.next_exploration_move()

"""导航与石台连通测试。"""
from __future__ import annotations

import cv2
import numpy as np
from typing import Any
from custom.engine import PROJECT_ROOT, build_maa_engine
from custom.floor_explore import ExploreNormalFloorAct
from custom.floor_navigator import FloorNavigator
from custom.mock_controller import MockScreenshotController
from custom.vision_utils import (
    DPAD_ROIS,
    detect_background_shift,
    ensure_720p,
    extract_minimap_platform_graph,
    has_leave_confirm,
    is_minimap_open,
    parse_minimap_navigation,
    render_minimap_navigation_debug,
    save_image_unicode,
)
from tests.support import read_image_unicode, sample_path, sample_path_opt


def run_test_nav(config: dict[str, Any]) -> bool:
    """单元测试（NAV-1/2/3 回归）：遮罩背景真实位移校验、撞墙不推进坐标、
    小地图玩家/绿边怪定位与方向优先级、单层步数熔断与卡顿重定位护栏。
    """
    print("\n========== [TEST NAV] 真实位移校验 / 小地图导航仪 / 步数熔断测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    smoke = PROJECT_ROOT / "logs" / "smoke"

    before_move = read_image_unicode(sample_path("nav_move_before.png"))
    after_move = read_image_unicode(sample_path("nav_move_after.png"))
    before_still = read_image_unicode(sample_path("nav_still_before.png"))
    after_still = read_image_unicode(sample_path("nav_still_after.png"))

    # [1] 真实跨格：背景石砖整体平移必须判 moved=True
    m_move = detect_background_shift(before_move, after_move, "up")
    print(
        f"  [1] 真实跨格帧对: moved={m_move['moved']}, mask_ratio={m_move['mask_ratio']:.3f}, "
        f"平移量={m_move['magnitude']:.1f}px ({m_move['reason']}) [PASS]"
    )
    assert m_move["moved"] is True and m_move["mask_ratio"] >= 0.30, m_move

    # [2] 撞墙静止：旧整帧 diff 会误判为移动，新遮罩检测必须判 moved=False
    old_diff = cv2.absdiff(before_still[280:780, 140:580], after_still[280:780, 140:580])
    old_ratio = float(np.count_nonzero(old_diff > 20)) / float(old_diff.size)
    m_still = detect_background_shift(before_still, after_still, "up")
    print(
        f"  [2] 撞墙静止帧对: 旧 ROI diff={old_ratio:.4f} (旧阈值 0.015 会误判移动) -> "
        f"新检测 moved={m_still['moved']}, mask_ratio={m_still['mask_ratio']:.4f} [PASS]"
    )
    assert old_ratio >= 0.015, f"样本不足以复现旧误判: {old_ratio}"
    assert m_still["moved"] is False and m_still["mask_ratio"] < 0.10, m_still

    # [3] 方向键高亮 + 角色呼吸动画：HUD 会被遮罩排除，仍必须判 moved=False
    lit = after_still.copy()
    ux, uy, uw, uh = DPAD_ROIS["up"]
    lit[uy : uy + uh, ux : ux + uw] = np.clip(
        lit[uy : uy + uh, ux : ux + uw].astype(np.int16) + 95, 0, 255
    ).astype(np.uint8)
    m_lit = detect_background_shift(before_still, lit, "up")
    print(
        f"  [3] 方向键点亮+角色呼吸: moved={m_lit['moved']}, mask_ratio={m_lit['mask_ratio']:.4f}, "
        f"raw_ratio={m_lit['raw_ratio']:.4f} [PASS]"
    )
    assert m_lit["moved"] is False, m_lit

    # [4] 小地图存档 A（瓦肯 房间 2，6 只绿边怪）：玩家坐标 / 怪物坐标 / 最近目标方位
    img_mm_a = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 123032.png")))
    nav_a = parse_minimap_navigation(img_mm_a, hub.templates_dir)
    assert nav_a["player"] is not None, nav_a
    assert abs(nav_a["player"][0] - 252) <= 14 and abs(nav_a["player"][1] - 936) <= 14, nav_a["player"]
    assert nav_a["monster_count"] == 6, f"绿边怪数应为 6，实际 {nav_a['monster_count']}: {nav_a['monsters']}"
    assert nav_a["nearest"] is not None
    assert abs(nav_a["nearest"][0] - 406) <= 14 and abs(nav_a["nearest"][1] - 848) <= 14, nav_a["nearest"]
    assert nav_a["priority"][0] == "right", nav_a["priority"]
    print(
        f"  [4] 小地图A(123032): 玩家={nav_a['player']}(score={nav_a['player_score']:.2f}) "
        f"绿边怪={nav_a['monster_count']} 最近={nav_a['nearest']} 方位={nav_a['vector']} "
        f"优先级={'>'.join(nav_a['priority'])} [PASS]"
    )

    # [5] 小地图存档 B（狄蜜特 房间 2，4 只绿边怪）：最近怪正上方 -> 首选 up
    img_mm_b = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 233419.png")))
    nav_b = parse_minimap_navigation(img_mm_b, hub.templates_dir)
    assert nav_b["player"] is not None and nav_b["monster_count"] == 4, nav_b
    assert abs(nav_b["player"][0] - 343) <= 14 and abs(nav_b["player"][1] - 772) <= 14, nav_b["player"]
    assert abs(nav_b["nearest"][0] - 346) <= 14 and abs(nav_b["nearest"][1] - 719) <= 14, nav_b["nearest"]
    assert nav_b["priority"] == ["up", "right", "left", "down"], nav_b["priority"]
    print(
        f"  [5] 小地图B(233419): 玩家={nav_b['player']} 绿边怪={nav_b['monster_count']} "
        f"最近={nav_b['nearest']} 方位={nav_b['vector']} 优先级={'>'.join(nav_b['priority'])} [PASS]"
    )

    # [6] 小地图存档 C（0 残怪）：必须识别为已清空且仍能定位玩家
    img_mm_c = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 124152.png")))
    nav_c = parse_minimap_navigation(img_mm_c, hub.templates_dir)
    assert nav_c["has_remaining"] is False and nav_c["monster_count"] == 0, nav_c
    assert nav_c["player"] is not None and nav_c["nearest"] is None, nav_c
    print(
        f"  [6] 小地图C(124152): 0 绿边怪, 玩家={nav_c['player']}, 优先级回退默认="
        f"{'>'.join(nav_c['priority'])} [PASS]"
    )

    # [7] 动作级：撞墙必须标记受阻且坐标不动；真实位移必须推进一格
    act = ExploreNormalFloorAct(hub)
    hub.floor.navigator.reset(2)
    mock_ctrl.set_image(before_still)
    mock_ctrl.clear_events()
    mock_ctrl.on_click_hook = lambda x, y: after_still
    act._step_direction(mock_ctrl, before_still, "up")
    assert hub.floor.navigator.pos == (0, 0), f"撞墙后坐标不得漂移: {hub.floor.navigator.pos}"
    assert ((0, 0), "up") in hub.floor.navigator.blocked_edges
    blocked_pos = hub.floor.navigator.pos

    hub.floor.navigator.reset(2)
    mock_ctrl.on_click_hook = lambda x, y: after_move
    act._step_direction(mock_ctrl, before_move, "up")
    assert hub.floor.navigator.pos == (0, -1), f"真实位移未推进坐标: {hub.floor.navigator.pos}"
    assert len(mock_ctrl.events) >= 2
    print(
        f"  [7] 动作级位移判定: 撞墙后坐标={blocked_pos} 且已标记受阻边; "
        f"真实位移后坐标={hub.floor.navigator.pos} [PASS]"
    )
    mock_ctrl.on_click_hook = None

    # [8] 小地图重定位动作级：开图 -> 解析 -> 关图，并把方向优先级写入 hub
    room_frame = before_still
    mock_ctrl.set_image_sequence([img_mm_a, room_frame])
    mock_ctrl.clear_events()
    hub.floor.nav_priority = None
    hub.floor.relocalize_pending = True
    hub.floor.steps_since_battle = 9
    hub.floor.navigator.blocked_streak = 4
    refreshed = act._relocalize_minimap(mock_ctrl)
    clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert clicks[:2] == [(415, 1068), (360, 1185)], f"小地图开关点击异常: {clicks}"
    assert hub.floor.nav_priority == ["right", "up", "down", "left"], hub.floor.nav_priority
    assert hub.floor.steps_since_battle == 0 and hub.floor.relocalize_pending is False
    assert hub.floor.navigator.blocked_streak == 0 and refreshed.shape[:2] == (1280, 720)
    print(
        f"  [8] 小地图重定位: 开图点击={clicks[0]} 关图点击={clicks[1]} "
        f"优先级={'>'.join(hub.floor.nav_priority)} 计数已复位 [PASS]"
    )

    # [9] 护栏：无进展步数 / 连续撞墙 / 新层开局 都必须触发重定位，正常行走不得每步开图
    hub.floor.relocalize_pending = False
    hub.floor.steps_since_battle = 0
    hub.floor.navigator.blocked_streak = 0
    assert act._need_relocalize() is False
    hub.floor.steps_since_battle = hub.max_no_progress_steps
    assert act._need_relocalize() is True
    hub.floor.steps_since_battle = 0
    hub.floor.navigator.blocked_streak = hub.max_blocked_streak
    assert act._need_relocalize() is True
    hub.floor.navigator.blocked_streak = 0
    hub.floor.relocalize_pending = True
    assert act._need_relocalize() is True
    print(
        f"  [9] 重定位触发条件: 常态=False, 连续 {hub.max_no_progress_steps} 步无战斗=True, "
        f"连续 {hub.max_blocked_streak} 次撞墙=True, 新层开局=True [PASS]"
    )

    # [10] 步数熔断：小地图 0 残怪 -> 跳过探索直走门；仍有残怪 -> 放弃本层点「离开」
    hub.max_floor_steps = 3
    hub.floor.navigator.reset(3)
    hub.floor.navigator.steps_taken = 5
    hub.floor.floor_step_overflow_handled = False
    mock_ctrl.set_image_sequence([img_mm_c])
    mock_ctrl.clear_events()
    assert act._handle_step_overflow(mock_ctrl, room_frame) is True
    assert hub.floor.navigator.minimap_verified_clear is True
    assert (53, 148) not in [(e.x, e.y) for e in mock_ctrl.events], "0 残怪时不该放弃本层"
    print("  [10a] 步数熔断(0 残怪): 中检通过 -> 直接走「开启之门」，未点离开 [PASS]")

    hub.floor.navigator.reset(3)
    hub.floor.navigator.steps_taken = 5
    hub.floor.floor_step_overflow_handled = False
    mock_ctrl.set_image_sequence([img_mm_a, room_frame, room_frame,
        read_image_unicode(sample_path("sample_leave_confirm.png")),
        read_image_unicode(sample_path("屏幕截图 2026-12-10 121550.png"))])
    mock_ctrl.clear_events()
    assert act._handle_step_overflow(mock_ctrl, room_frame) is False
    assert not hub.session.fatal_reason
    leave_clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click" and (e.x, e.y) == (53, 148)]
    assert leave_clicks, f"仍有残怪时必须点「离开」安全放弃本层: {mock_ctrl.events}"
    assert hub.floor.navigator.steps_taken == 0, "放弃本层后步数计数必须清零"
    print("  [10b] 步数熔断(仍有残怪): 点左上「离开」(53,148) 安全放弃本层，步数已清零 [PASS]")

    # [11] 「没开到小地图」绝不能被当成「已清空」：非小地图画面下开图校验必须保守判为有残怪
    assert is_minimap_open(img_mm_c, hub.templates_dir)["found"] is True
    assert is_minimap_open(room_frame, hub.templates_dir)["found"] is False
    mock_ctrl.set_image_sequence([room_frame])
    mock_ctrl.clear_events()
    blind = act._verify_minimap_clear(mock_ctrl)
    assert blind["opened"] is False and blind["has_remaining"] is True, blind
    print(
        f"  [11] 小地图开图校验: 真小地图命中={is_minimap_open(img_mm_c, hub.templates_dir)['score']:.2f}, "
        f"房间画面不命中 -> 开图失败时按仍有残怪保守处理 [PASS]"
    )

    # [12] 「离开纪念碑」二次确认框必须被识别并点「确认」，避免卡在弹窗里空点
    confirm_sample = read_image_unicode(sample_path("sample_leave_confirm.png"))
    assert has_leave_confirm(confirm_sample, hub.templates_dir)["found"] is True
    assert has_leave_confirm(room_frame, hub.templates_dir)["found"] is False
    mock_ctrl.set_image(confirm_sample)
    mock_ctrl.clear_events()
    assert act._dismiss_leave_confirm(mock_ctrl, confirm_sample) is True
    yes_clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert yes_clicks == [has_leave_confirm(confirm_sample, hub.templates_dir)["pos"]], yes_clicks
    print(f"  [12] 离开纪念碑二次确认框: 识别成功并点击「确认」{yes_clicks} [PASS]")

    # [13] 方向优先级参与探索排序：朝最近绿边怪的轴优先被选为下一步
    hub.floor.navigator.reset(2)
    hub.floor.navigator.update_passable({"up": True, "down": True, "left": True, "right": True})
    pick_seek = hub.floor.navigator.next_exploration_move(["down", "left", "right", "up"])
    pick_default = hub.floor.navigator.next_exploration_move(None)
    assert pick_seek == "down" and pick_default == "up", (pick_seek, pick_default)
    hub.floor.navigator.mark_step_blocked("down")
    pick_blocked = hub.floor.navigator.next_exploration_move(["down", "left", "right", "up"])
    assert pick_blocked == "left", pick_blocked
    print(
        f"  [13] 方向优先级参与探索排序: 默认={pick_default}, 朝怪方位={pick_seek}, "
        f"首选受阻后={pick_blocked} [PASS]"
    )

    # [14] 幻影回弹：点击后画面与两步前一致且两方向非逆向 -> 不推进坐标；互逆返回则算真实位移
    frame_a = before_move  # 两步前的画面
    frame_b = after_move
    hub.floor.navigator.reset(2)
    hub.floor.prev_step_frame = frame_a
    hub.floor.prev_step_dir = "left"
    hub.floor.last_success_dir = None
    mock_ctrl.on_click_hook = lambda x, y: frame_a
    act._step_direction(mock_ctrl, frame_b, "down")
    assert hub.floor.navigator.pos == (0, 0), f"幻影回弹后坐标不得漂移: {hub.floor.navigator.pos}"
    assert ((0, 0), "down") in hub.floor.navigator.blocked_edges

    hub.floor.navigator.reset(2)
    hub.floor.prev_step_frame = frame_a
    hub.floor.prev_step_dir = "left"
    hub.floor.last_success_dir = None
    mock_ctrl.on_click_hook = lambda x, y: frame_a
    act._step_direction(mock_ctrl, frame_b, "right")
    assert hub.floor.navigator.pos == (1, 0), f"互逆方向返回原画面应算真实位移: {hub.floor.navigator.pos}"
    mock_ctrl.on_click_hook = None
    print("  [14] 幻影回弹校验: 垂直方向回到两步前画面 -> 判受阻不漂移；原路返回 -> 正常推进 [PASS]")

    # [15] 连续交替回弹：A 方向有效 / B 方向回弹 -> 撤销 A 的幻影位移并把 A 标记受阻，打破死循环
    hub.floor.navigator.reset(2)
    hub.floor.prev_step_frame = None
    hub.floor.prev_step_dir = None
    hub.floor.last_success_dir = None
    mock_ctrl.set_image_sequence([frame_b, frame_a])
    act._step_direction(mock_ctrl, frame_a, "down")
    assert hub.floor.navigator.pos == (0, 1) and hub.floor.last_success_dir == "down", hub.floor.navigator.pos
    act._step_direction(mock_ctrl, frame_b, "left")
    assert hub.floor.navigator.pos == (0, 0), f"回弹后应撤销上一步幻影位移: {hub.floor.navigator.pos}"
    assert ((0, 0), "down") in hub.floor.navigator.blocked_edges, "回弹后应把上一步方向标记为受阻"
    print("  [15] 交替回弹处置: down 幻影位移已撤销、down 边标记受阻、坐标回到 (0, 0) [PASS]")

    print("========== [TEST NAV] 全部断言通过！ ==========\n")
    return True


def run_test_platform_graph(config: dict[str, Any]) -> bool:
    """单元测试（小地图石台连通图提取与 BFS 最短路径寻路）：
    使用真实小地图截图 123032、233419 与 08_floor3_one_monster_left.png 断言离散石台分割、
    玩家/绿边怪石台映射、最短跳转路径 BFS、受阻边动态封锁重算、6帧回弹与南侧怪物标签识别。
    """
    print("\n========== [TEST PLATFORM GRAPH] 小地图石台连通图提取与最短路 BFS 测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    smoke = PROJECT_ROOT / "logs" / "smoke"

    # [1] 真实小地图 123032（瓦肯 房间 2，7 块离散石台，玩家在底部 P6，6 只绿边怪在 P0..P5）
    img_123032 = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 123032.png")))
    g_123032 = extract_minimap_platform_graph(img_123032, hub.templates_dir)
    assert g_123032["platform_count"] == 7, f"123032 石台数应为 7，实际 {g_123032['platform_count']}"
    assert g_123032["player_platform_id"] == 6, f"123032 玩家应在底部石台 P6，实际 {g_123032['player_platform_id']}"
    assert set(g_123032["monster_platform_ids"]) == {0, 1, 2, 3, 4, 5}, g_123032["monster_platform_ids"]
    assert g_123032["target_platform_id"] == 3 and g_123032["bfs_path_dirs"] == ["up"], g_123032
    print(
        f"  [1] 小地图 123032: 石台={g_123032['platform_count']} 块, 玩家=P{g_123032['player_platform_id']}, "
        f"怪石台={sorted(g_123032['platform_monsters'].keys())} -> BFS最近=P{g_123032['target_platform_id']} "
        f"路径={g_123032['bfs_path_dirs']} (1跳) [PASS]"
    )

    # [2] 真实小地图 233419（狄蜜特 房间 2，6 块离散石台，玩家与上方怪同在 P1，其余 3 怪在 P0/P2/P3）
    img_233419 = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 233419.png")))
    g_233419 = extract_minimap_platform_graph(img_233419, hub.templates_dir)
    assert g_233419["platform_count"] == 6, f"233419 石台数应为 6，实际 {g_233419['platform_count']}"
    assert g_233419["player_platform_id"] == 1, f"233419 玩家应在 P1，实际 {g_233419['player_platform_id']}"
    assert set(g_233419["monster_platform_ids"]) == {0, 1, 2, 3}, g_233419["monster_platform_ids"]
    assert g_233419["target_platform_id"] == 1 and g_233419["bfs_path_dirs"] == [], g_233419
    print(
        f"  [2] 小地图 233419: 石台={g_233419['platform_count']} 块, 玩家=P{g_233419['player_platform_id']}, "
        f"怪石台={sorted(g_233419['platform_monsters'].keys())} -> 同台 0 跳原地清怪 [PASS]"
    )

    # [3] 真实小地图 08_floor3_one_monster_left.png（索尔 房间 3，7 块石台，玩家在 P6，最后 1 只绿边怪在 P4）
    sample_f3 = sample_path("sample_floor3_one_monster_left.png")
    img_f3 = ensure_720p(read_image_unicode(sample_f3))
    nav_f3 = parse_minimap_navigation(img_f3, hub.templates_dir)
    assert nav_f3["platform_count"] == 7, f"房间3石台数应为 7，实际 {nav_f3['platform_count']}"
    assert nav_f3["player_platform_id"] == 6, f"房间3玩家应在 P6，实际 {nav_f3['player_platform_id']}"
    assert nav_f3["monster_platform_ids"] == [4], f"房间3唯一残怪应在 P4，实际 {nav_f3['monster_platform_ids']}"
    assert nav_f3["bfs_path_pids"] == [6, 3, 4] and nav_f3["bfs_path_dirs"] == ["up", "right"], nav_f3

    dbg_out = smoke / "ut_platform_graph_floor3.png"
    vis_f3 = render_minimap_navigation_debug(img_f3, nav_f3)
    assert save_image_unicode(dbg_out, vis_f3) and dbg_out.exists(), f"未能落盘石台图可视化调试图: {dbg_out}"
    print(
        f"  [3] 房间3单残怪图(08_floor3): 石台={nav_f3['platform_count']} 块, 玩家=P{nav_f3['player_platform_id']}, "
        f"残怪=P{nav_f3['target_platform_id']} -> BFS最短路径={nav_f3['bfs_path_pids']} "
        f"跳转={nav_f3['bfs_path_dirs']} (2跳), 调试图={dbg_out} [PASS]"
    )

    # [4] 动态封锁受阻边并重规划 + 0残怪直奔「开启之门」石台 BFS
    nav = FloorNavigator()
    nav.reset(3)
    nav.sync_from_minimap_graph(nav_f3)
    assert nav.has_platform_graph() and nav.planned_dirs == ["up", "right"]
    # 模拟走到 P3 后向右去 P4 受阻 -> 自动动态封锁 (3, 'right') 并绕行 P3->P0->P1->P4
    nav.mark_platform_step_succeeded("up")
    assert nav.current_platform_id == 3
    nav.mark_platform_edge_blocked(3, "right")
    assert (3, "right") in nav.blocked_platform_edges
    assert nav.planned_pids == [3, 0, 1, 4] and nav.planned_dirs == ["up", "right", "down"], (
        nav.planned_pids,
        nav.planned_dirs,
    )
    # 模拟打完怪后小地图确认 0 残怪，已知开启之门在 P0 -> 从 P4 直奔 P0 (up -> left)
    nav.gate_platform_id = 0
    cleared_info = {
        **nav_f3,
        "player": nav.platforms[4]["center"],
        "player_platform_id": 4,
        "monsters": [],
        "monster_count": 0,
        "monster_platform_ids": [],
        "platform_monsters": {},
        "has_remaining": False,
        "green_pixels": 0,
    }
    # 模拟「剩余怪已全部击杀」：清层确认要求怪数下降不超过本轮击杀数，否则视为脏帧
    nav.kills_since_sync = nav.prev_monster_total
    nav.sync_from_minimap_graph(cleared_info)
    assert nav.minimap_verified_clear is False, "单帧 0 绿边不得直接判清层（必须连续两次可信帧）"
    nav.sync_from_minimap_graph(cleared_info)
    assert nav.minimap_verified_clear is True and nav.current_platform_id == 4
    assert nav.planned_target_pid == 0 and nav.planned_dirs == ["up", "left"], (
        nav.planned_target_pid,
        nav.planned_dirs,
    )
    print(
        f"  [4] 受阻边动态重算与 0 残怪寻门: P3向右受阻绕行={['up', 'right', 'down']} | "
        f"清怪后 P4->开启之门(P0) 最短路={nav.planned_dirs} [PASS]"
    )

    # [5] 6 帧历史非零净位移回弹拦截 + 双联石台南侧 y>700「镇守者」识别
    act = ExploreNormalFloorAct(hub)
    frame_origin = read_image_unicode(sample_path("nav_move_before.png"))
    frame_mid = read_image_unicode(sample_path("nav_move_after.png"))
    frame_third = cv2.flip(frame_mid, 1)
    hub.sync_floor(3, 12)
    hub.floor.navigator.sync_from_minimap_graph(nav_f3)
    # 3 步非闭合路径 (up -> right -> down, 净位移=(1,0)!=0) 却回到 3 步前的起点画面 frame_origin -> 6帧回弹拦截
    mock_ctrl.set_image(frame_mid)
    act._step_direction(mock_ctrl, frame_origin, "up")
    mock_ctrl.set_image(frame_third)
    act._step_direction(mock_ctrl, frame_mid, "right")
    steps_before_bounce = hub.floor.navigator.steps_taken
    assert steps_before_bounce == 2, steps_before_bounce
    mock_ctrl.set_image(frame_origin)
    act._step_direction(mock_ctrl, frame_third, "down")
    assert hub.floor.relocalize_pending is True, "石台模式下触发 6 帧回弹必须立即请求小地图权威校偏"
    assert hub.floor.navigator.steps_taken < steps_before_bounce, "6 帧回弹应拦截并回退幻影步数"

    south_sample = sample_path_opt("sample_south_guardian.png")
    if south_sample is not None:
        img_south = read_image_unicode(south_sample)
        hub.sync_floor(2, 12)
        hub.floor.relocalize_pending = False
        mock_ctrl.set_image(img_south)
        mock_ctrl.clear_events()
        tasker.post_task("HandleNormalFloorExplore", {"HandleNormalFloorExplore": {"next": []}}).wait()
        south_clicks = [
            e for e in mock_ctrl.events if e.kind == "click" and 250 <= e.x <= 460 and 705 <= e.y <= 810
        ]
        assert south_clicks, f"未能识别并点击双联石台南侧(y>700)「镇守者」标签: {mock_ctrl.events}"
        print(
            f"  [5] 6帧回弹拦截与双联石台南侧标签识别: 南侧镇守者点击=({south_clicks[0].x},{south_clicks[0].y}) [PASS]"
        )

    se_sample = sample_path_opt("sample_l_shape_southeast_guardian.png")
    if se_sample is not None:
        img_se = read_image_unicode(se_sample)
        hub.sync_floor(10, 12)
        hub.floor.relocalize_pending = False
        mock_ctrl.set_image(img_se)
        mock_ctrl.clear_events()
        tasker.post_task("HandleNormalFloorExplore", {"HandleNormalFloorExplore": {"next": []}}).wait()
        se_clicks = [
            e for e in mock_ctrl.events if e.kind == "click" and 480 <= e.x <= 615 and 845 <= e.y <= 925
        ]
        assert se_clicks, f"未能识别并点击 L 形石台右下角(x≈545,y≈885)「镇守者」标签: {mock_ctrl.events}"
        print(
            f"  [6] L形大石台右下角(任务圆钮上方)标签识别: 点击=({se_clicks[0].x},{se_clicks[0].y}) [PASS]"
        )

    print("========== [TEST PLATFORM GRAPH] 全部断言通过！ ==========\n")
    return True

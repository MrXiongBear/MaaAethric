"""选卡、冷却和模式回归。"""
from __future__ import annotations

import cv2
import json
import numpy as np
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from custom.engine import (
    BASE_DIR,
    PROJECT_ROOT,
    build_maa_engine,
    classify_empty_round,
    offline_hub,
)
from custom.floor_explore import ExploreNormalFloorAct, monster_targets_within_one_hop
from custom.floor_navigator import FloorNavigator
from custom.mock_controller import MockScreenshotController
from custom.modes import DEFAULT_MODE, apply_mode, list_modes, load_mode
from custom.monument_entry import CARD_SELECT_RETRY_OFFSET_PX, apply_card_select_offset
from custom.overworld import (
    DRAWER_READY_MAX_CD_MIN,
    drawer_row_is_ready,
    parse_drawer_cd_minutes,
    pick_floating_tag_center,
)
from custom.rules import (
    EVENT_MONUMENT_FLOORS,
    PRESS_TO_FIGHT_MAX_NOT_READY,
    PRESS_TO_FIGHT_SUPPRESS_SEC,
)
from custom.screen_state import (
    apply_monotonic_floor_guard,
    apply_total_floors_lock,
    correct_room1_misread,
    is_wrong_monument_mode,
)
from custom.state_manager import StateManager
from custom.vision_utils import (
    detect_minimap_green_monsters,
    ensure_720p,
    imread_utf8,
    imwrite_utf8,
    parse_minimap_navigation,
    parse_room_floor,
)
from tests.support import read_image_unicode, sample_path


def run_test_008(config: dict[str, Any]) -> bool:
    """[TEST-008] 误进普通模式校验 / 动态总层数（OF N）/ 楼层单调递增护栏。"""
    print("\n========== [TEST-008] 模式校验·动态总层数·单调递增护栏 ==========")
    from custom.vision_utils import parse_room_floor

    # [1] 实机标题字体：游戏把 11 画成「II」、13 画成「I3」（截图 logs/smoke/007/title_11of13.png）
    assert EVENT_MONUMENT_FLOORS == 12, EVENT_MONUMENT_FLOORS
    assert parse_room_floor(["房间 II OF I3"]) == (11, 13), parse_room_floor(["房间 II OF I3"])
    assert parse_room_floor(["房间IIOFI3"]) == (11, 13)
    assert parse_room_floor(["房间 11 OF 13"]) == (11, 13)
    assert parse_room_floor(["房间IOFI3"]) == (1, 13), "漏读一个 I 时仍要读出总层数 13"
    assert parse_room_floor(["房间 7 OF 12"]) == (7, 12)
    print("  [1] 标题字体 II/I3 与 1/11 漏读均能解析出 (11,13)，总层数不再写死 12 [PASS]")

    # [2] 「房间 1 OF 13」误读纠正按总层数推算，不再固定 11
    assert correct_room1_misread(1, 13, ["镇守者"], 0) == 12, "无已知层且见镇守者 -> 头目层-1=12"
    assert correct_room1_misread(1, 12, ["镇守者"], 0) == 11
    assert correct_room1_misread(1, 13, ["X之路"], 0) == 1, "真有之路标签就是第 1 层"
    assert correct_room1_misread(1, 13, ["镇守者"], 9) == 9, "优先用已知层"
    assert correct_room1_misread(3, 13, ["镇守者"], 0) == 3, "非 1 层不动"
    print("  [2] 误读纠正按 tot_f 推算：13 层碑 -> 12、12 层碑 -> 11，已知层优先 [PASS]")

    # [3] 单调递增护栏：同碑内层号不许回退
    assert apply_monotonic_floor_guard(1, 13, 11) == (11, True), "读回 1 层要按已知 11 层保持"
    assert apply_monotonic_floor_guard(12, 13, 11) == (12, False), "正常推进不拦"
    assert apply_monotonic_floor_guard(1, 12, 0) == (1, False), "刚进塔（已知 0）不拦"
    assert apply_monotonic_floor_guard(3, 12, 3) == (3, False)
    # v1.1.1：单帧把 3 读成 11 不许改写已知层，否则之后所有正常的 3 都会被当「回退」拒掉、整座碑锁死
    assert apply_monotonic_floor_guard(11, 12, 3, 1, 0.0) == (3, True), "上跳 8 层的单帧读数不得采信"
    assert apply_monotonic_floor_guard(11, 12, 3, 2, 0.1) == (3, True), "2 帧但不足 0.8s 仍不采信"
    assert apply_monotonic_floor_guard(11, 12, 3, 2, 1.2) == (11, False), "连续 2 帧同值且 >=0.8s 才采信"
    # 反方向：被毒化后同一低值连续 3 帧 + >=1.5s 才认回退（可自愈）；1 层仍由「之路」证据兜底
    assert apply_monotonic_floor_guard(3, 12, 11, 1, 0.2) == (11, True), "回退单帧不得改写已知层"
    assert apply_monotonic_floor_guard(3, 12, 11, 3, 2.0) == (3, False), "连续 3 帧同值才认回退"
    assert apply_monotonic_floor_guard(1, 12, 11, 9, 9.0) == (11, True), "掉回 1 层仍由护栏保持"
    print("  [3] 同碑内 1 层回退被护栏拉回已知层，新碑/正常推进不受影响 [PASS]")

    # [3c] 防抖记忆 + 退塔清上下文：跨碑残留必须被清掉
    hub_g = offline_hub(config)
    hub_g.floor.last_floor_num = 3
    frames, secs = hub_g.note_floor_reading(11)
    assert frames == 1 and secs >= 0.0, (frames, secs)
    assert hub_g.note_floor_reading(11)[0] == 2, "同一读数连续出现必须累加"
    assert hub_g.note_floor_reading(3)[0] == 1, "换了读数必须从 1 重新计数"
    hub_g.forget_floor_context()
    assert hub_g.floor.last_floor_num == 0 and hub_g.floor.floor_reading_frames == 0 and hub_g.floor.floor_reading_value == 0
    print("  [3c] 防抖计数按读数连续帧累加；退塔/开新碑清空楼层上下文 [PASS]")

    # [3b] 总层数锁定：同碑内 OCR 把 13 读成 12 时不采信
    assert apply_total_floors_lock(12, 13, 5) == (13, True), "13 层碑中途读成 12 要锁回 13"
    assert apply_total_floors_lock(12, 12, 5) == (12, False)
    assert apply_total_floors_lock(12, 0, 0) == (12, False), "进塔首帧（未绑定）不锁"
    print("  [3b] 总层数绑定后中途不被 OCR 改写 [PASS]")

    # [4] 模式校验：>12 层即普通纪念碑
    assert is_wrong_monument_mode(13) is True
    assert is_wrong_monument_mode(12) is False
    assert is_wrong_monument_mode(0) is False and is_wrong_monument_mode(None) is False
    print("  [4] 进图后 13 层判定为误进普通模式，12 层视为活动模式 [PASS]")

    # [5] v1.1 崩溃回归：Phase 2 校验用的 is_wrong_monument_mode 必须在 main 模块级导入
    main_mod = sys.modules.get("__main__")
    assert main_mod is not None and "is_wrong_monument_mode" in main_mod.__dict__, (
        "main.py 必须在模块级导入 is_wrong_monument_mode，否则 Phase 2 模式校验直接 NameError"
    )
    assert main_mod.is_wrong_monument_mode(13, 12) is True
    assert main_mod.is_wrong_monument_mode(12, 12) is False
    print("  [5] main 模块级已导入 is_wrong_monument_mode，Phase 2 模式校验不再 NameError [PASS]")

    print("========== [TEST-008] 全部断言通过！ ==========\n")
    return True


def run_test_009(config: dict[str, Any]) -> bool:
    """[TEST-009] 左侧地点抽屉冷却粗筛 + 小地图同怪碎片聚类半径 + 战后及时核图。"""
    print("\n========== [TEST-009] 抽屉冷却粗筛 / 绿边碎片聚类 / 战后核图 ==========")
    from custom.vision_utils import MINIMAP_MONSTER_MERGE_PX

    assert DRAWER_READY_MAX_CD_MIN == 2, DRAWER_READY_MAX_CD_MIN
    assert parse_drawer_cd_minutes("1 分钟") == 1
    assert parse_drawer_cd_minutes("45 分钟") == 45
    assert parse_drawer_cd_minutes("12分钟") == 12
    assert parse_drawer_cd_minutes("") is None
    assert parse_drawer_cd_minutes("G") is None
    assert parse_drawer_cd_minutes(None) is None

    # 游戏 Bug：冷却到期后列表仍常驻「1 分钟」，所以 0/1 分钟都算就绪，>=2 才算冷却
    assert drawer_row_is_ready(1) is True, "「1 分钟」必须视为就绪"
    assert drawer_row_is_ready(0) is True
    assert drawer_row_is_ready(None) is True, "无倒计时=就绪"
    assert drawer_row_is_ready(2) is False, ">=2 分钟视为冷却中"
    assert drawer_row_is_ready(45) is False
    print("  [1] 「1 分钟」/无倒计时视为就绪，>=2 分钟跳过冷却 [PASS]")

    # [2] 同怪碎片聚类半径：实机量测同怪碎片最大 44.4px、两只真怪最近 116.4px（123032 / 233419 / sample_minimap_floor11）
    assert (
        44.4 < MINIMAP_MONSTER_MERGE_PX < 116.4
    ), f"合并半径 {MINIMAP_MONSTER_MERGE_PX}px 必须落在同怪碎片 44.4px 与真怪最近 116.4px 之间"
    img_6 = ensure_720p(
        read_image_unicode(sample_path("屏幕截图 2026-12-10 123032.png"))
    )
    img_4 = ensure_720p(
        read_image_unicode(sample_path("屏幕截图 2026-12-10 233419.png"))
    )
    img_5 = ensure_720p(read_image_unicode(sample_path("sample_minimap_floor11.png")))
    got_6 = detect_minimap_green_monsters(img_6)
    got_4 = detect_minimap_green_monsters(img_4)
    got_5 = detect_minimap_green_monsters(img_5)
    assert got_6["monster_count_est"] == 6, got_6
    assert got_4["monster_count_est"] == 4, got_4
    assert got_5["monster_count_est"] == 5, got_5
    print(
        f"  [2] 合并半径 {MINIMAP_MONSTER_MERGE_PX}px：实机帧 9 碎片->6 怪、6->5、4->4，"
        "同怪合并且真怪不误合 [PASS]"
    )

    # [3] 战后及时核图：目标为空或只在当前/相邻台时才直接开图核对
    nav = FloorNavigator()
    nav.reset(2)
    nav.sync_from_minimap_graph(parse_minimap_navigation(img_6, PROJECT_ROOT / "resource" / "image"))
    assert nav.current_platform_id == 6, nav.current_platform_id
    assert sorted(nav.monster_platforms.keys()) == [0, 1, 2, 3, 4, 5], nav.monster_platforms
    assert monster_targets_within_one_hop(nav) is False, "怪分散在远端石台时不该就地开图"
    nav.monster_platforms = {3: [(406, 848)]}
    assert monster_targets_within_one_hop(nav) is True, "只剩相邻台的怪时应就地开图核对"
    nav.monster_platforms = {6: [(252, 900)]}
    assert monster_targets_within_one_hop(nav) is True, "只剩本台的怪时应就地开图核对"
    nav.monster_platforms = {}
    assert monster_targets_within_one_hop(nav) is True, "队列已空时应就地开图确认清层"
    print("  [3] 战后核图判定：远端怪=False，本台/相邻台/空队列=True [PASS]")

    # [4] 战后核图动作：待核时开图核对，首帧已是 0 怪则就地补第 2 帧确认清层（不再退化成横跳）
    mock_ctrl = MockScreenshotController()
    _, _, _tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    act = ExploreNormalFloorAct(hub)
    nav = hub.floor.navigator
    nav.reset(2)
    room_frame = ensure_720p(read_image_unicode(sample_path("nav_still_before.png")))
    # 合成「同层清完怪」的小地图帧：把 123032 的绿描边整块 inpaint 掉，石台与玩家位置不变
    cleared_frame = ensure_720p(
        read_image_unicode(sample_path("synth_floor_cleared.png"))
    )
    assert detect_minimap_green_monsters(cleared_frame)["green_pixels"] == 0

    hub.floor.post_battle_check_pending = False
    assert act._should_verify_after_battle(nav, None) is False, "没打完怪不该开图"
    hub.floor.post_battle_check_pending = True
    nav.monster_platforms = {0: [(240, 579)]}
    nav.platforms = {6: {"center": (252, 900)}, 0: {"center": (240, 579)}}
    nav.platform_graph = {6: {"up": 3}, 3: {"down": 6}, 0: {}}
    nav.current_platform_id = 6
    assert act._should_verify_after_battle(nav, None) is False, "目标在远端台时先按 BFS 走过去"
    nav.monster_platforms = {}
    assert act._should_verify_after_battle(nav, object()) is False, "视野里还有怪标签时先打眼前这只"
    assert act._should_verify_after_battle(nav, None) is True

    mock_ctrl.set_image(room_frame)
    mock_ctrl.clear_events()

    def open_close_hook(x: int, y: int) -> Optional[np.ndarray]:
        if (x, y) == (415, 1068):
            return cleared_frame
        if (x, y) == (360, 1185):
            return room_frame
        return None

    mock_ctrl.on_click_hook = open_close_hook
    act._post_battle_verify(mock_ctrl, None)
    opens = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert opens == [(415, 1068), (360, 1185), (415, 1068), (360, 1185)], f"应开图 2 次，实际点击 {opens}"
    assert nav.minimap_verified_clear is True, "首帧 0 怪 + 补第 2 帧后应确认清层"
    assert hub.floor.post_battle_check_pending is False, "核图后必须清掉待核标记，避免反复开图"
    mock_ctrl.on_click_hook = None
    print("  [4] 战后核图：开图 2 次（首帧 0 怪就地补第 2 帧）即确认清层，不再横跳 [PASS]")

    print("========== [TEST-009] 全部断言通过！ ==========\n")
    return True


def run_test_010(config: dict[str, Any]) -> bool:
    """[TEST-010] 长按进战熔断：已是战斗面板不补按、连续 3 次未就绪即中止长按、熔断期内不再识别。"""
    print("\n========== [TEST-010] 长按进战 3 次熔断 / v1.0 稳定基线 ==========")

    assert PRESS_TO_FIGHT_MAX_NOT_READY == 3, PRESS_TO_FIGHT_MAX_NOT_READY
    assert 0 < PRESS_TO_FIGHT_SUPPRESS_SEC <= 15, PRESS_TO_FIGHT_SUPPRESS_SEC
    print(f"  [1] 熔断阈值＝连续 {PRESS_TO_FIGHT_MAX_NOT_READY} 次，抑制 {PRESS_TO_FIGHT_SUPPRESS_SEC:.0f}s [PASS]")

    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    img_confirm = read_image_unicode(sample_path("屏幕截图 2026-12-10 233429.png"))
    img_combat = read_image_unicode(sample_path("ut_combat_2summons.png"))

    # [2] 长按其实已生效、画面已是战斗指令面板：绝不再补按（009 run2 第 5 层在这里连按 42 次）
    hub.battle.press_to_fight_not_ready_streak = 2
    hub.battle.press_to_fight_suppressed_until = 0.0
    mock_ctrl.set_image(img_combat)
    mock_ctrl.clear_events()
    job_guard = tasker.post_task("TestPressToFightGuard").wait()
    lp_guard = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert job_guard.succeeded and not lp_guard, f"已在战斗面板时不得补按: {mock_ctrl.events}"
    assert hub.battle.press_to_fight_not_ready_streak == 0, "进了战斗面板必须清零连击计数"
    print("  [2] 画面已是战斗指令面板 -> 0 次补按，连击计数清零 [PASS]")

    # [3] 连续 3 次长按后技能栏仍未就绪（mock 下 wait_for_combat_panel 立即返回 False）：第 3 次必须中止
    hub.battle.press_to_fight_not_ready_streak = 0
    hub.battle.press_to_fight_suppressed_until = 0.0
    hub.floor.relocalize_pending = False
    mock_ctrl.set_image(img_confirm)
    press_count = 0
    for i in range(1, PRESS_TO_FIGHT_MAX_NOT_READY + 1):
        mock_ctrl.clear_events()
        job = tasker.post_task("TestPressToFightConfirm").wait()
        lp = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
        assert job.succeeded and len(lp) == 1, f"第 {i} 次应恰好长按 1 次: {mock_ctrl.events}"
        press_count += len(lp)
        if i < PRESS_TO_FIGHT_MAX_NOT_READY:
            assert hub.battle.press_to_fight_not_ready_streak == i, hub.battle.press_to_fight_not_ready_streak
            assert hub.battle.press_to_fight_suppressed_until == 0.0, "未到上限不得熔断"
    assert press_count == PRESS_TO_FIGHT_MAX_NOT_READY, press_count
    assert hub.battle.press_to_fight_suppressed_until > time.time(), "第 3 次后必须进入熔断抑制"
    assert hub.battle.press_to_fight_not_ready_streak == 0, "熔断后连击计数必须清零"
    assert hub.floor.relocalize_pending is True, "熔断后必须请求重定位，退回房间重扫标签"
    assert hub.battle.press_to_fight_suppress_sec == PRESS_TO_FIGHT_SUPPRESS_SEC * 2, (
        f"熔断后抑制时长必须递进，实际 {hub.battle.press_to_fight_suppress_sec}"
    )
    print(
        f"  [3] 连按 {PRESS_TO_FIGHT_MAX_NOT_READY} 次未进战 -> 立即熔断、请求重定位、"
        f"抑制时长递进到 {hub.battle.press_to_fight_suppress_sec:.0f}s [PASS]"
    )

    # [4] 熔断期内识别器直接不命中：绝不再长按（把抑制窗口拉长到超过单次任务重试窗口）
    hub.battle.press_to_fight_suppressed_until = time.time() + 40.0
    mock_ctrl.clear_events()
    t_supp = time.time()
    tasker.post_task("TestPressToFightConfirm").wait()
    lp_after = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert not lp_after, f"熔断期内不得再长按: {mock_ctrl.events}"
    print(f"  [4] 熔断期内「长按进入战斗」识别器不命中 -> 0 次长按（{time.time() - t_supp:.1f}s 空转）[PASS]")

    # [5] 抑制到期后恢复识别，长按照常发生
    hub.battle.press_to_fight_suppressed_until = 0.0
    hub.battle.press_to_fight_suppress_sec = PRESS_TO_FIGHT_SUPPRESS_SEC
    mock_ctrl.clear_events()
    job_resume = tasker.post_task("TestPressToFightConfirm").wait()
    lp_resume = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert job_resume.succeeded and len(lp_resume) == 1, "抑制到期后必须恢复长按"
    hub.battle.press_to_fight_suppressed_until = 0.0
    hub.battle.press_to_fight_not_ready_streak = 0
    print(f"  [5] 抑制到期后恢复识别：长按 ({lp_resume[0].x},{lp_resume[0].y}) {lp_resume[0].duration}ms [PASS]")

    from custom.combat import frozen_press_frame, PressToFightReco
    from types import SimpleNamespace
    from unittest.mock import patch
    # 索尔 5 层，进战条停在 16 像素。只在原熔断后阻止静止帧的重复长按。
    still = np.zeros_like(img_confirm)
    still[448:538,394:668] = (117,160,115)
    assert frozen_press_frame(still,still,528,490) is None
    still[448:538,394:410] = (58,174,235)
    assert frozen_press_frame(still,img_combat,528,490) is None
    battle = hub.battle
    battle.frozen_press_frame = frozen_press_frame(still,still,528,490)
    assert battle.frozen_press_frame is not None
    battle.press_to_fight_suppressed_until = time.time()-1
    reco = PressToFightReco(hub)
    with patch("custom.combat.find_press_to_fight_button",return_value=None) as lookup:
        for _ in range(12):
            assert reco.analyze(None,SimpleNamespace(image=still.copy())) is None
        lookup.assert_not_called()
        reco.analyze(None,SimpleNamespace(image=img_combat))
        assert lookup.call_count==1 and battle.frozen_press_frame is None
        battle.frozen_press_frame = still
        battle.press_to_fight_suppressed_until = time.time()-151
        reco.analyze(None,SimpleNamespace(image=still))
        assert lookup.call_count==2 and battle.frozen_press_frame is None
    battle.press_to_fight_suppressed_until = 0
    print("  [5b] 进战条冻结时暂停重复长按，画面变化或到期恢复识别 [PASS]")

    # [6] 双选项卡片落点：开启失败重试时下移，且不越出面板底部

    assert CARD_SELECT_RETRY_OFFSET_PX == 90, CARD_SELECT_RETRY_OFFSET_PX
    assert apply_card_select_offset(880) == 880
    assert apply_card_select_offset(880, offset_px=CARD_SELECT_RETRY_OFFSET_PX) == 970, "重试必须下移落到活动卡"
    assert apply_card_select_offset(880, attempt=1) == 910
    assert apply_card_select_offset(980, offset_px=CARD_SELECT_RETRY_OFFSET_PX) == 990, "不得越过面板底部"
    assert apply_card_select_offset(700, offset_px=-90) == 740, "不得高于面板顶部"
    print("  [6] 卡片落点 880 -> 重试 970（钳制 740..990），首次开启不受影响 [PASS]")

    # [7] 门前浮窗配对：碑名必须和「点击进入」在同一块浮窗里，右侧活动挂件上的碑名不算

    def ocr(text: str, x: int, y: int, w: int = 120, h: int = 40) -> tuple[str, list[int], float]:
        return (text, [x, y, w, h], 0.95)

    at_vulcan = [ocr("瓦肯纪念碑", 240, 60), ocr("点击进入", 300, 108)]
    assert pick_floating_tag_center(at_vulcan, "瓦肯") == (360, 128), pick_floating_tag_center(at_vulcan, "瓦肯")
    # 站在狄蜜特门前，但右侧挂件印着「瓦肯纪...」：旧实现会误判已到瓦肯门前
    wrong_door = [ocr("瓦肯纪...", 600, 400), ocr("狄蜜特纪念碑", 240, 60), ocr("点击进入", 300, 108)]
    assert pick_floating_tag_center(wrong_door, "瓦肯") is None, "右侧挂件的碑名不得当成门前浮窗"
    assert pick_floating_tag_center(wrong_door, "狄蜜特") == (360, 128)
    assert pick_floating_tag_center(at_vulcan, "以斯拉") is None
    assert pick_floating_tag_center(at_vulcan, "") is None
    print("  [7] 门前浮窗配对：错碑名 + 远处「点击进入」不再误判已到门前 [PASS]")

    # [7b] 抽屉冷却回写本地计时器：本地计时器丢了也不能反复去点进不去的碑
    with tempfile.TemporaryDirectory() as tmpdir:
        st = StateManager(
            tmpdir,
            cooldown_seconds=3600,
            monument_order=hub.monument_order,
            four_paths=hub.four_paths,
        )
        assert st.get_remaining_cooldown("瓦肯纪念碑") == 0.0
        st.sync_remaining_from_game("瓦肯纪念碑", 42 * 60)
        rem_now = st.get_remaining_cooldown("瓦肯纪念碑")
        assert 40 * 60 <= rem_now <= 42 * 60, rem_now
        assert st.sync_remaining_from_game("索尔纪念碑", 0) == 0.0, "0 分钟不该写回"
    print(f"  [7b] 抽屉报 42 分钟 -> 本地计时器回写后剩余 {rem_now / 60:.1f} 分钟 [PASS]")

    # [8] 单卡「大纪念碑 + 继续」面板（刷新窗口未走完）：必须点「继续」，绝不盲目长按空白处
    single_card = read_image_unicode(sample_path("sample_modal_single_card.png"))
    mock_ctrl.set_image(single_card)
    mock_ctrl.clear_events()
    job_card = tasker.post_task("TestSelectEventCard").wait()
    clicks = [(ev.x, ev.y) for ev in mock_ctrl.events if ev.kind == "click"]
    lps = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    resume_clicks = [(x, y) for x, y in clicks if 480 <= x <= 700 and 600 <= y <= 780]
    assert resume_clicks, f"单卡面板未点「继续」: {clicks}"
    assert not lps, f"单卡面板无「长按进入」，不得盲目长按: {lps}"
    print(
        f"  [8] 单卡「大纪念碑」面板: 点「继续」{resume_clicks[0]}，0 次盲目长按 [PASS]"
    )

    # [9] 模式层：默认模式参数、必填键校验、user.json 覆盖、坏模式拒绝启动
    from custom.modes import DEFAULT_MODE, apply_mode, list_modes, load_mode

    assert DEFAULT_MODE == "event_monument_12f", DEFAULT_MODE
    assert "event_monument_12f" in list_modes(BASE_DIR), list_modes(BASE_DIR)
    mode = load_mode(BASE_DIR)
    assert mode["expected_floors"] == 12, mode
    assert mode["entry_card"] == "event_lower" and mode["clear_policy"] == "minimap_green_monsters", mode
    assert len(mode["monument_order"]) == 4 and len(mode["four_paths"]) == 4, mode
    applied = apply_mode({}, BASE_DIR, DEFAULT_MODE)
    assert applied["mode_id"] == "event_monument_12f", applied.get("mode_id")
    assert applied["monument"]["monument_order"] == mode["monument_order"], applied["monument"]
    assert hub.expected_floors == 12 and hub.floor.total_floors == 12, (hub.expected_floors, hub.floor.total_floors)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_root = Path(tmpdir)
        (tmp_root / "config" / "modes").mkdir(parents=True)
        (tmp_root / "config" / "modes" / "event_monument_12f.json").write_text(
            json.dumps(mode, ensure_ascii=False), encoding="utf-8"
        )
        (tmp_root / "config" / "modes" / "bad.json").write_text(
            json.dumps({"mode_id": "bad", "expected_floors": 12}), encoding="utf-8"
        )
        try:
            load_mode(tmp_root, "bad")
            raise AssertionError("缺必填键的模式必须拒绝加载")
        except ValueError as exc:
            assert "缺少必填键" in str(exc), exc
        (tmp_root / "config" / "user.json").write_text(
            json.dumps({"monument": {"monument_order": ["测试碑A"]}}, ensure_ascii=False), encoding="utf-8"
        )
        overridden = apply_mode({}, tmp_root)
        assert overridden["monument"]["monument_order"] == ["测试碑A"], overridden["monument"]
    print(
        f"  [9] 模式层：默认 {mode['mode_id']} 层数={mode['expected_floors']} 碑数={len(mode['monument_order'])}；"
        "缺键拒绝加载、user.json 可覆盖 [PASS]"
    )

    print("========== [TEST-010] 全部断言通过！ ==========\n")
    return True


def run_test_012(config: dict[str, Any]) -> bool:
    """[TEST-012] 体检修复回归：空转判定 / 中文路径 IO / 模式合并优先级 / 层数双向校验 / 去重函数。"""
    print("\n========== [TEST-012] 体检修复回归 ==========")
    import inspect

    from custom import screen_state as mc
    from custom.modes import apply_mode, load_mode
    from custom.vision_utils import imread_utf8, imwrite_utf8

    # [1] 零进展轮次判定：必须 all() 才算正常等待，否则「1 座冷却 + 1 座就绪但打不出去」会 0 间隔无限空转
    assert classify_empty_round({"瓦肯": 100.0, "索尔": 200.0}) == "wait"
    assert classify_empty_round({"瓦肯": 100.0, "索尔": 0.0}) == "stall", "有碑就绪却零进展必须计入空转"
    assert classify_empty_round({"瓦肯": 0.0}) == "stall"
    assert classify_empty_round({}) == "stall", "空字典不能当正常等待"
    print("  [1] 空转判定：全部冷却=wait / 任一就绪=stall [PASS]")

    # [2] 中文/Unicode 路径读写 + 真实模板匹配（便携包解压到中文目录的保命项）
    with tempfile.TemporaryDirectory() as tmpdir:
        zh_dir = Path(tmpdir) / "以太纪元测试" / "MaaAethric_v1.0.1_win64" / "资源 图片"
        zh_dir.mkdir(parents=True)
        img = imread_utf8(sample_path("sample_minimap_floor11.png"))
        assert img is not None, "imread_utf8 读不到样本"
        out_path = zh_dir / "中文 截图.png"
        assert imwrite_utf8(out_path, img) is True, "imwrite_utf8 写中文路径失败"
        back = imread_utf8(out_path)
        assert back is not None and back.shape == img.shape, "中文路径往返后图像不一致"

        tpl = imread_utf8(PROJECT_ROOT / "resource" / "image" / "minimap_player.png")
        assert tpl is not None, "模板读取失败"
        zh_tpl = zh_dir / "玩家 模板.png"
        assert imwrite_utf8(zh_tpl, tpl) is True
        tpl2 = imread_utf8(zh_tpl)
        assert tpl2 is not None and tpl2.shape == tpl.shape
        canvas = np.zeros((300, 300, 3), dtype=np.uint8)
        canvas[100 : 100 + tpl.shape[0], 100 : 100 + tpl.shape[1]] = tpl
        assert imwrite_utf8(zh_dir / "画布.png", canvas) is True
        cv_zh = imread_utf8(zh_dir / "画布.png")
        _, score, _, loc = cv2.minMaxLoc(cv2.matchTemplate(cv_zh, tpl2, cv2.TM_CCOEFF_NORMED))
        assert score > 0.99 and loc == (100, 100), (score, loc)
    print("  [2] 中文路径：imread_utf8/imwrite_utf8 往返一致，模板匹配 score>0.99 [PASS]")

    # [3] 模式合并优先级：模式值必须压过 config.json；user.json 能切 mode_id
    mode = load_mode(BASE_DIR)
    merged = apply_mode(
        {"monument": {"monument_order": ["旧配置碑"], "four_paths": ["旧路"]}, "mode_id": mode["mode_id"]},
        BASE_DIR,
    )
    assert merged["monument"]["monument_order"] == mode["monument_order"], "模式必须覆盖 config.json"
    assert merged["monument"]["four_paths"] == mode["four_paths"]
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        (root / "config" / "modes").mkdir(parents=True)
        alt = dict(mode)
        alt["mode_id"] = "m_alt"
        alt["expected_floors"] = 11
        (root / "config" / "modes" / "m_alt.json").write_text(
            json.dumps(alt, ensure_ascii=False), encoding="utf-8"
        )
        (root / "config" / "user.json").write_text(
            json.dumps({"mode_id": "m_alt"}, ensure_ascii=False), encoding="utf-8"
        )
        switched = apply_mode({"monument": {"four_paths": ["旧路"]}}, root)
        assert switched["mode_id"] == "m_alt" and switched["mode"]["expected_floors"] == 11
        assert switched["monument"]["four_paths"] == alt["four_paths"], "切换模式后四路也必须跟着换"
    print("  [3] 模式合并：模式压过 config.json；user.json 的 mode_id 可切模式 [PASS]")

    # [4] 层数双向校验
    assert mc.is_wrong_monument_mode(12, 12) is False
    assert mc.is_wrong_monument_mode(13, 12) is True
    assert mc.is_wrong_monument_mode(12, 13) is True, "13 层模式误进 12 层也必须拦住"
    assert mc.is_wrong_monument_mode(0, 12) is False, "层数读不出来时不得误杀"
    assert mc.is_wrong_monument_mode(None, 12) is False
    print("  [4] 层数校验双向成立，层数未知放行 [PASS]")

    # [5] has_leave_room_button 只允许一个定义，且带可选 threshold（默认 0.72 与历史行为一致）
    src = Path(mc.__file__).read_text(encoding="utf-8")
    assert src.count("def has_leave_room_button(") == 1, "同名函数重复定义会静默覆盖"
    sig = inspect.signature(mc.has_leave_room_button)
    assert "threshold" in sig.parameters and sig.parameters["threshold"].default == 0.72
    print("  [5] has_leave_room_button 单一定义，threshold 可传、默认 0.72 [PASS]")

    print("========== [TEST-012] 全部断言通过！ ==========\n")
    return True

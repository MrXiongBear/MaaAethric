"""结算、退塔及通关回归。"""
from __future__ import annotations

import json
import numpy as np
import tempfile
import time
from typing import Any
from custom.engine import build_maa_engine, ocr_screen_items, run_task_interruptible
from custom.floor_explore import ExploreNormalFloorAct
from custom.mock_controller import MockScreenshotController
from custom.monument_entry import find_enter_button_point, find_lower_card_text_point
from custom.overworld import (
    collect_drawer_cd,
    drawer_row_is_ready,
    parse_drawer_cd_minutes,
    resume_journey_point,
)
from custom.screen_state import (
    classify_screen_state,
    exit_monument_room,
    exit_monument_room_or_abort,
    find_leave_confirm_click_point,
    has_leave_room_button,
)
from custom.state_manager import StateManager
from custom.vision_utils import ensure_720p, has_leave_confirm, imread_utf8
from tests.support import read_image_unicode, sample_path, sample_path_opt


def run_test_013(config: dict[str, Any]) -> bool:
    """单元测试（v1.1.3/v1.1.4）：下卡定位 / 退塔确认框 OCR 兜底 / 退塔失败熔断停机 / 小时级冷却 / 弹窗就绪等待。"""
    print("\n========== [TEST-013] 下卡定位·退塔确认兜底·熔断停机·小时级冷却·弹窗就绪等待 ==========")

    # [1] 抽屉冷却：小时段必须完整解析（旧实现只认「分」，1 小时 50 分钟被截成 50 分钟）
    for text, expect in [
        ("1 分钟", 1),
        ("45 分钟", 45),
        ("1 小时 50 分钟", 110),
        ("1小时1分钟", 61),
        ("2 小时", 120),
        ("刷新剩余时间", None),
        ("冷却中", None),
    ]:
        got = parse_drawer_cd_minutes(text)
        assert got == expect, f"{text!r} 期望 {expect}, 实际 {got}"
    assert drawer_row_is_ready(1) is True
    assert drawer_row_is_ready(61) is False and drawer_row_is_ready(120) is False
    print(
        "  [1] 冷却解析: 「1分钟」->1 就绪 / 「45分钟」->45 / 「1小时50分钟」->110 / "
        "「1小时1分钟」->61 冷却中 / 「2小时」->120 冷却中 [PASS]"
    )

    # [2] 抽屉行可能把「1 小时」「50 分钟」拆成两框，整点冷却只有「2 小时」
    row_items = [
        ("以斯拉纪念碑", [260, 900, 200, 30], 1.0),
        ("1 小时", [300, 940, 90, 24], 1.0),
        ("50 分钟", [400, 940, 90, 24], 1.0),
    ]
    assert collect_drawer_cd(row_items, 915) == 110, collect_drawer_cd(row_items, 915)
    assert (
        collect_drawer_cd(
            [("以斯拉纪念碑", [260, 900, 200, 30], 1.0), ("2 小时", [300, 940, 90, 24], 1.0)], 915
        )
        == 120
    )
    assert collect_drawer_cd(row_items, 300) is None, "别的行的冷却不能算进来"
    assert collect_drawer_cd([("1 分钟", [65, 845, 90, 20], 1.0)] + row_items, 915) == 110
    assert collect_drawer_cd([("1 小时", [65, 845, 90, 20], 1.0),
                              ("1 分钟", [65, 942, 90, 20], 1.0)], 915) == 1
    print("  [2] 抽屉行聚合: 拆框「1 小时」+「50 分钟」->110 / 整点「2 小时」->120 / 跨行不误取 [PASS]")

    # [3] 下卡文案：正文小写叙述句排除，全大写卡名命中，多行命中取最下面那行
    def _box(cy: int) -> list[int]:
        return [264, cy - 14, 343, 28]

    assert find_lower_card_text_point([("Scruug has filled this monument", _box(862), 1.0)]) is None
    pt = find_lower_card_text_point(
        [
            ("FROSTFALLEN: CHAPTER7", _box(759), 0.81),
            ("MONUMENTOFSCRUUG", _box(826), 0.99),
            ("Scruug has filled this monument", _box(862), 0.98),
        ]
    )
    assert pt is not None and pt[1] == 826, pt
    btn = find_enter_button_point([("长按进入", [500, 1044, 113, 32], 1.0)])
    assert btn is not None and btn[1] == 1060, btn
    print(f"  [3] 下卡文案: 正文句排除 / 全大写卡名命中 y={pt[1]} / 「长按进入」按钮 y={btn[1]} [PASS]")

    # [4] 以斯拉面板整体低 84px：落点必须跟着实时画面走，绝不再硬点固定 880
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    room_img = ensure_720p(read_image_unicode(sample_path("wrong_mode_entered.png")))
    hi_modal = ensure_720p(read_image_unicode(sample_path("live_modal_card_selected.png")))
    low_modal = np.zeros_like(hi_modal)
    low_modal[:480] = hi_modal[:480]
    low_modal[480:1200] = hi_modal[396:1116]  # 面板整体下移 84px（以斯拉实机排版）
    for tag, sample, lo, hi in [
        ("基准面板", hi_modal, 800, 850),
        ("整体下移 84px 面板", low_modal, 890, 930),
    ]:
        # 点卡后面板仍在，只有长按后才换房间，防止旧测试依赖盲按。
        mock_ctrl.set_image(sample)
        mock_ctrl.after_long_press = room_img
        mock_ctrl.clear_events()
        ok_m, _ = run_task_interruptible(
            tasker, hub, "SelectEventCardAndLongPress", {"SelectEventCardAndLongPress": {"next": []}}
        )
        assert mock_ctrl.after_long_press is None
        clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
        hit = [c for c in clicks if lo <= c[1] <= hi]
        lps = [e for e in mock_ctrl.events if e.kind == "long_press"]
        assert ok_m, f"{tag} 未开启成功: {clicks}"
        assert hit, f"{tag} 未点中下卡: {clicks}"
        assert not any(abs(c[1] - 880) <= 2 for c in clicks), f"{tag} 又落回写死的 880: {clicks}"
        assert lps, f"{tag} 没有长按「长按进入」"
    print(
        "  [4] 下卡定位: 基准面板点中下卡标题 y≈826 / 整体下移 84px 后跟到 y≈910，"
        "两种排版都不再落回写死的 880 [PASS]"
    )

    # [5] 退塔二次确认框：模板漏检时必须由 OCR 兜底点「确认」
    confirm_src = ensure_720p(read_image_unicode(sample_path("sample_leave_confirm.png")))
    mixed = room_img.copy()
    band = confirm_src[360:840, 0:570]
    target = mixed[360:840, 150:720]
    mask = band.any(axis=2)
    target[mask] = band[mask]
    assert has_leave_room_button(mixed, hub.templates_dir) is True, "构造样本必须还带左上角「离开」"
    assert has_leave_confirm(mixed, hub.templates_dir)["found"] is False, "构造样本必须让模板漏检"
    ocr_fn = lambda im: ocr_screen_items(tasker, hub, im)  # noqa: E731
    ocr_pt = find_leave_confirm_click_point(ocr_fn(mixed))
    assert ocr_pt is not None, "模板漏检时 OCR 必须能兜底找到退塔确认按钮"
    assert ocr_pt[0] > 620, f"构造样本的确认按钮应落在模板 ROI 之外: {ocr_pt}"
    overworld_img = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 121550.png")))
    mock_ctrl.set_image_sequence([room_img, mixed, overworld_img])
    mock_ctrl.clear_events()
    hub.session.fatal_reason = ""
    assert exit_monument_room(mock_ctrl, hub, max_tries=1, ocr_items=ocr_fn) is True
    clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert clicks[0] == (53, 148), clicks
    assert any(abs(x - ocr_pt[0]) <= 6 and abs(y - ocr_pt[1]) <= 6 for x, y in clicks[1:]), clicks
    print(
        f"  [5] 退塔确认兜底: 模板漏检 -> OCR 找到「确认」{ocr_pt} 并点击，成功退回大地图 [PASS]"
    )

    # [6] 退塔确认框不得再被误判成「纪念碑攻略完成」
    info = classify_screen_state(confirm_src, ocr_fn(confirm_src), hub.templates_dir)
    assert info["screen"] == "monument_room" and info["sub_state"] == "leave_confirm", info
    done_sample = sample_path_opt("live_monument_complete_12f.png")
    if done_sample is not None:
        done_img = ensure_720p(read_image_unicode(done_sample))
        done_info = classify_screen_state(done_img, ocr_fn(done_img), hub.templates_dir)
        assert done_info["sub_state"] != "leave_confirm", done_info
    print("  [6] 画面分类: 退塔确认框 -> monument_room:leave_confirm（不再误判 monument_complete）[PASS]")

    # [7] 连试 3 次仍退不出去 -> 保存现场截图 + 写停机原因（绝不回 Phase 7 无限空转）
    mock_ctrl.set_image_sequence([mixed] * 8)
    mock_ctrl.clear_events()
    hub.session.fatal_reason = ""
    fatal_png = hub.project_root / "logs" / "smoke" / "leave_room_failed.png"
    assert exit_monument_room_or_abort(mock_ctrl, hub, max_tries=1, ocr_items=ocr_fn) is False
    assert hub.session.fatal_reason, "退塔失败必须写出停机原因"
    assert fatal_png.exists(), "退塔失败必须落盘现场截图"
    print(f"  [7] 退塔熔断停机: 现场截图已落盘 + 停机原因「{hub.session.fatal_reason[:28]}…」[PASS]")
    hub.session.fatal_reason = ""

    # [8] 弹窗动画竞态：前 2 帧空白 / 只有标题动画中，第 3 帧才渲染出完整双卡面板
    blank_frame = np.zeros_like(hi_modal)
    title_only = hi_modal.copy()
    title_only[620:, :] = 0  # 只剩顶部「大纪念碑」标题，下半截活动卡与按钮还没画出来
    mock_ctrl.set_image_sequence([blank_frame, title_only, hi_modal, hi_modal])
    mock_ctrl.after_long_press = room_img
    mock_ctrl.clear_events()
    ok_w, _ = run_task_interruptible(
        tasker, hub, "SelectEventCardAndLongPress", {"SelectEventCardAndLongPress": {"next": []}}
    )
    assert mock_ctrl.after_long_press is None
    click_w = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert ok_w, f"弹窗动画未播完就被抢跑判失败: {click_w}"
    assert any(800 <= y <= 850 for _x, y in click_w), f"没等到完整面板再点下卡: {click_w}"
    print(f"  [8] 弹窗动画竞态: 空白帧+仅标题帧都不抢跑，第 3 帧完整面板后才点下卡 {click_w[:1]} [PASS]")

    # [9] 等满超时仍只有标题：放弃本次开启 + 落盘现场帧，且绝不盲点固定坐标
    fail_png = hub.project_root / "logs" / "smoke" / "live_modal_locate_failed.png"
    mock_ctrl.set_image(title_only)
    mock_ctrl.clear_events()
    ok_t, _ = run_task_interruptible(
        tasker, hub, "SelectEventCardAndLongPress", {"SelectEventCardAndLongPress": {"next": []}}
    )
    click_t = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert not ok_t, "只有标题的半截面板不该判定开启成功"
    assert fail_png.exists(), "超时放弃前必须落盘 logs/smoke/live_modal_locate_failed.png"
    assert not any(abs(y - 880) <= 2 for _x, y in click_t), f"又盲点了写死的 880: {click_t}"
    print("  [9] 半截弹窗超时: 落盘 live_modal_locate_failed.png 并放弃，未盲点 880 [PASS]")

    # [10] 新版「房间攻略完成」弹窗整体下移：ChestPriorityReco 必须直接放弃，绝不在结算页上重复选箱
    settled_img = ensure_720p(read_image_unicode(sample_path("live_chest_floor_02.png")))
    mock_ctrl.set_image(settled_img)
    mock_ctrl.clear_events()
    ok_chest, _ = run_task_interruptible(
        tasker, hub, "HandleChestSelection", {"HandleChestSelection": {"next": []}}
    )
    chest_clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert not ok_chest, f"结算弹窗上不该命中宝箱选择: {chest_clicks}"
    assert not chest_clicks, f"结算弹窗上不该点任何宝箱: {chest_clicks}"
    print("  [10] 结算弹窗（获得战利品）: ChestPriorityReco 返回 None，0 次误选箱 [PASS]")

    # [11] HandleRoomCompleteModal 扩 ROI 后能识别，并用 OCR 点中底部绿色「继续」
    mock_ctrl.set_image(settled_img)
    mock_ctrl.clear_events()
    ok_modal, _ = run_task_interruptible(
        tasker, hub, "HandleRoomCompleteModal", {"HandleRoomCompleteModal": {"next": []}}
    )
    modal_clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert ok_modal, f"扩大后的 ROI 应能识别「房间攻略完成」: {modal_clicks}"
    assert any(300 <= x <= 420 and 1120 <= y <= 1190 for x, y in modal_clicks), (
        f"没点中底部「继续」: {modal_clicks}"
    )
    print(f"  [11] 房间攻略完成弹窗: OCR 点中底部「继续」{modal_clicks[:1]} [PASS]")

    # [12] 正向回归：普通「砥砺前行」画面仍必须能选中宝箱（防止新排除逻辑把选箱改瞎）
    normal_chest = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 123111.png")))
    mock_ctrl.set_image(normal_chest)
    mock_ctrl.clear_events()
    ok_normal, _ = run_task_interruptible(
        tasker, hub, "HandleChestSelection", {"HandleChestSelection": {"next": []}}
    )
    assert ok_normal, "普通砥砺前行画面必须仍能选中宝箱"
    print("  [12] 正向回归: 普通砥砺前行画面仍正常选箱 [PASS]")

    # [13] 状态护栏：只有真的打完最后一层才写入「已通关」；轮次按会话重算，冷却计时器不动
    import tempfile  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as td:
        sm = StateManager(project_root=td, cooldown_seconds=3600)
        sm.begin_session()
        assert sm.round_state["session_round"] == 1, sm.round_state
        sm.set_current_monument("瓦肯纪念碑")
        for invalid in [(0, 0), (0, 12), (13, 12), (13, 13), (7, 7)]:
            assert not sm.mark_monument_completed("瓦肯纪念碑", *invalid)
        assert sm.mark_monument_completed(floor_num=2, total_floors=12) is False, "2/12 层绝不许标已通关"
        assert "瓦肯纪念碑" not in sm.round_state["completed_monuments"], sm.round_state
        assert sm.mark_monument_completed(floor_num=12, total_floors=12) is True
        assert not sm.mark_monument_completed("瓦肯纪念碑", 12, 12)
        assert sm.round_state["session_clear_counts"]["瓦肯纪念碑"] == 1
        assert sm.round_state["total_clear_counts"]["瓦肯纪念碑"] == 1
        sm.start_new_round()
        assert sm.round_state["session_round"] == 2, sm.round_state
        assert sm.round_state["total_clear_counts"]["瓦肯纪念碑"] == 1, "换轮不清累计"
        assert sm.round_state["session_clear_counts"]["瓦肯纪念碑"] == 1, "换轮不清本次会话计数"
        sm.record_monument_opened("瓦肯纪念碑")
        cd_before = sm.get_remaining_cooldown("瓦肯纪念碑")
        sm.begin_session()
        assert sm.round_state["session_round"] == 1, "新会话必须回到第 1 轮"
        assert sm.round_state["session_clear_counts"] == {}, "新会话本次计数清零"
        assert sm.round_state["total_clear_counts"]["瓦肯纪念碑"] == 1, "累计通关次数跨会话保留"
        assert abs(sm.get_remaining_cooldown("瓦肯纪念碑") - cd_before) < 5, "冷却计时器不许被会话重置"
        from gui import server
        from unittest.mock import patch
        opened_before_sync = sm.timers["monuments"]["瓦肯纪念碑"]["opened_at"]
        sm.sync_remaining_from_game("瓦肯纪念碑", 110 * 60)
        sm = StateManager(td)
        assert sm.timers["monuments"]["瓦肯纪念碑"]["opened_at"] == opened_before_sync
        assert 6598 <= sm.get_remaining_cooldown("瓦肯纪念碑") <= 6600
        with patch.object(server, "STATE_DIR", sm.state_dir):
            record = next(m for m in server.collect_monuments()["monuments"] if m["short"] == "瓦肯")
            assert 6598 <= record["remaining"] <= 6600, record
            assert record["total_clears"] == 1 and record["session_clears"] == 0
            assert record["opened_iso"] == sm.timers["monuments"]["瓦肯纪念碑"]["opened_iso"]
        sm.record_monument_opened("瓦肯纪念碑")
        assert 3598 <= sm.get_remaining_cooldown("瓦肯纪念碑") <= 3600
        sm.set_phase("clearing")
        sm.set_current_monument("瓦肯纪念碑")
        sm.mark_path_used("野兽之路")
        sm.begin_session(resume_active=True)
        assert sm.round_state["used_paths"] == ["野兽之路"]
        assert sm.mark_monument_completed(floor_num=12, total_floors=12)
        assert sm.round_state["total_clear_counts"]["瓦肯纪念碑"] == 2
        sm.record_monument_opened("索尔纪念碑", timestamp=time.time() - 8000)
        sm.set_current_monument("索尔纪念碑")
        sm.begin_session(resume_active=True)
        assert sm.round_state["current_monument"] is None and sm.round_state["used_paths"] == []
    print(
        "  [13] 状态护栏: 2/12 层拒绝标已通关 / 12/12 才 +1 次 / 新会话轮次归 1 且累计与冷却保留 [PASS]"
    )

    # [14] 只有真正的通关页才触发 HandleMonumentComplete；退塔确认框不许误判成已通关
    saved_round = json.loads(json.dumps(hub.state.round_state))
    hub.floor.last_floor_num = 12
    hub.floor.total_floors = 12
    hub.state.round_state["completed_monuments"] = []
    hub.state.round_state["total_clear_counts"] = {}
    hub.state.round_state["session_clear_counts"] = {}
    hub.state.set_current_monument("瓦肯纪念碑")
    done_img = ensure_720p(read_image_unicode(sample_path("live_monument_complete_12f.png")))
    mock_ctrl.set_image(done_img)
    mock_ctrl.clear_events()
    ok_done, _ = run_task_interruptible(
        tasker, hub, "HandleMonumentComplete", {"HandleMonumentComplete": {"next": []}}
    )
    clicks_done = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert ok_done, f"真正的通关页必须命中: {clicks_done}"
    assert any(300 <= x <= 420 and 700 <= y <= 770 for x, y in clicks_done), (
        f"没点中「离开纪念碑」: {clicks_done}"
    )
    assert "瓦肯纪念碑" in hub.state.round_state["completed_monuments"], hub.state.round_state
    hub.state.set_current_monument("瓦肯纪念碑")
    mock_ctrl.set_image(confirm_src)
    mock_ctrl.clear_events()
    ok_false, _ = run_task_interruptible(
        tasker, hub, "HandleMonumentComplete", {"HandleMonumentComplete": {"next": []}}
    )
    assert not ok_false, "退塔二次确认框绝不能触发「纪念碑攻略完成」"
    hub.state.round_state = saved_round
    hub.state.save_round_state()
    print("  [14] 通关页判定: 真通关页命中并记 1 次 / 退塔确认框不命中，测试后状态已还原 [PASS]")

    from types import SimpleNamespace
    new_confirm = read_image_unicode(sample_path("leave_20261214.png"))
    hit = has_leave_confirm(new_confirm, hub.templates_dir)
    assert hit["found"] and abs(hit["pos"][1] - 706) < 10, hit
    resume = read_image_unicode(sample_path("resume_20261214.png"))
    resume_pt = resume_journey_point(None, resume, imread_utf8(hub.templates_dir / "btn_resume_journey.png"))
    assert resume_pt and 510 < resume_pt[1] < 600
    print(f"  [15] 实机新布局回放：退塔确认 {hit['pos']}、继续旅程 {resume_pt} [PASS]")

    # 识别时是宝箱，等到动作真正执行时已切为战利品页。
    settled3 = read_image_unicode(sample_path("settled_20261213.png"))
    mock_ctrl.set_image_sequence([normal_chest, settled3])
    mock_ctrl.clear_events()
    ok_race, _ = run_task_interruptible(
        tasker, hub, "HandleChestSelection", {"HandleChestSelection": {"next": []}}
    )
    assert ok_race and not mock_ctrl.events, mock_ctrl.events
    print("  [16] 选箱等待中变为结算页，取消所有后续点击 [PASS]")

    hub.sync_floor(7, 12)
    hub.floor.navigator.current_platform_id = 2
    for _ in range(2):
        hub.note_tag_point_miss(328, 523)
    assert hub.tag_point_blacklisted(328, 523)
    assert not hub.tag_point_blacklisted(328, 382)
    hub.floor.navigator.current_platform_id = 3
    assert not hub.tag_point_blacklisted(328, 523)
    hub.floor.navigator.current_platform_id = 2
    guard = read_image_unicode(sample_path("guard_20261213.png"))
    mock_ctrl.clear_events()
    mock_ctrl.set_image_sequence([guard, new_confirm, overworld_img])
    hub.state.set_current_monument("瓦肯纪念碑")
    with patch("custom.floor_explore.run_ocr_items", return_value=[]):
        assert not ExploreNormalFloorAct(hub)._escape_floor_when_navigation_stuck(
            SimpleNamespace(), mock_ctrl, guard
        )
    assert [(ev.x, ev.y) for ev in mock_ctrl.events] == [(53, 148), hit["pos"]]
    assert not hub.session.fatal_reason and "瓦肯纪念碑" in hub.state.round_state["failed_monuments"]
    print("  [17] 第七层误点仅屏蔽同台同位置，退塔两次点击后退出探索 [PASS]")
    print("========== [TEST-013] 全部断言通过！ ==========")
    return True

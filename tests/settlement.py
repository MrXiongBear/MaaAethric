"""战败优先、偏移弹窗、未知结算和跨碑状态回归。"""
from types import SimpleNamespace
from unittest.mock import patch

from custom.combat import DefeatScreenReco, VictoryScreenReco
from custom.engine import build_maa_engine, GracefulStopRequested, run_task_interruptible, ocr_screen_items
from custom.mock_controller import MockScreenshotController
from custom.modals import button_point, chest_layout
from custom.rules import DEFEAT_WORDS
from custom.runtime import wait_until
from custom.screen_state import classify_screen_state
from custom.vision_utils import imread_utf8
from tests.support import sample_path


def run_settlement(config):
    image = imread_utf8(sample_path("defeat_1215.png"))
    world = imread_utf8(sample_path("屏幕截图 2026-12-10 121550.png"))
    mock = MockScreenshotController(image)
    _, _, tasker, hub = build_maa_engine(config, controller=mock)
    daily = imread_utf8(sample_path("daily_reward_1215.png"))
    daily_items = ocr_screen_items(tasker, hub, daily)
    claimed = classify_screen_state(daily, daily_items, hub.templates_dir)
    assert claimed["screen"] == "daily_reward" and abs(claimed["close_pt"][1] - 1181) < 20
    missing = [item for item in daily_items if "继续" not in item[0]]
    assert classify_screen_state(daily, missing, hub.templates_dir)["screen"] == "unknown"
    with patch("custom.combat.run_ocr_items", return_value=daily_items):
        assert VictoryScreenReco().analyze(None, SimpleNamespace(image=daily)) is None
    print("[PASS] 每日奖励与战斗结算分离，缺少继续按钮时不点击")
    for sample in ("victory_return_1215.png", "victory_return11_1215.png"):
        hub.floor.relocalize_pending = False
        room = imread_utf8(sample_path(sample))
        mock.set_image_sequence([imread_utf8(sample_path("sample_victory_low.png")), room])
        assert tasker.post_task("HandleCombatVictory", {"HandleCombatVictory": {
            "next": [], "timeout": 1800,
        }}).wait().succeeded
        assert not mock.events and not hub.session.fatal_reason and hub.floor.relocalize_pending
    print("[PASS] 第 7、11 层胜利页自动消失，不点击房间、不停机")
    mock.set_image(image)
    # 首帧已命中或超时，无需再从控制器取图。
    assert wait_until(None, hub, lambda im: True, first_frame=image)[0]
    assert not wait_until(None, hub, lambda im: False, max_wait=0, first_frame=image)[0]
    with patch("custom.runtime.run_ocr_items", return_value=[]) as read:
        changed = image.copy()
        hub.result_text(None, image)
        hub.result_text(None, changed)
        assert read.call_count == 1
        changed[200, 100, 0] ^= 1
        hub.result_text(None, changed)
        assert read.call_count == 2
        hub.begin_monument()
        hub.result_text(None, changed)
        assert read.call_count == 3
    name = hub.monument_order[0]
    hub.state.set_current_monument(name)
    hub.sync_floor(11)
    hub.battle.skill_cached_box = (1, 1, 1, 1)
    hub.battle.press_to_fight_suppressed_until = 123
    hub.note_tag_point_miss(125, 180)
    argv = SimpleNamespace(image=image)
    for word in DEFEAT_WORDS:
        items = [("于房间 11 " + word, [100, 645, 260, 45], 1),
                 ("获得战利品", [230, 735, 180, 30], 1), ("继续", [300, 1100, 120, 40], 1)]
        assert classify_screen_state(image, items, hub.templates_dir)["sub_state"] == "defeat"
        with patch("custom.combat.run_ocr_items", return_value=items):
            assert DefeatScreenReco().analyze(None, argv)
            assert VictoryScreenReco().analyze(None, argv) is None
        assert not chest_layout(items)
    assert button_point("continue", [("复活", [100, 1005, 60, 25], 1)], image, None) is None
    assert button_point("continue", items, image, None) == (360, 1120)
    assert button_point("chest", [("查看", [450, 933, 60, 32], 1)], image, None) == (480, 949)
    assert button_point("complete", [("离开纪念碑", [275, 800, 160, 40], 1)], image, None) == (355, 820)
    assert chest_layout([("砥砺前行", [100, 374, 260, 48], 1)])[1] == 84
    assert not chest_layout([("砥砺前行", [100, 374, 260, 48], 1), ("房间攻略完成", [160, 681, 320, 40], 1)])
    steps = iter([imread_utf8(sample_path("defeat_room_1215.png")), world])
    mock.on_click_hook = lambda x, y: next(steps)
    assert tasker.post_task("HandleCombatDefeat", {"HandleCombatDefeat": {"timeout": 1800}}).wait().succeeded
    assert len(mock.events) == 2 and abs(mock.events[0].y - 1155) < 20
    assert abs(mock.events[1].y - 673) < 20
    assert hub.session.defeated == name and hub.state.is_monument_done_or_skipped(name)
    assert not hub.state.is_monument_done_or_skipped(hub.monument_order[1])
    assert not hub.state.round_state["completed_monuments"] and not hub.session.completed
    assert not hub.floor.ignored_tag_points and not hub.floor.last_floor_num
    assert not hub.battle.skill_cached_box and not hub.battle.press_to_fight_suppressed_until
    hub.begin_monument()
    assert hub.session.defeated is None and hub.state.is_monument_done_or_skipped(name)
    print("[PASS] 实机战败回放、落败优先、偏移按钮、回图跳过与跨碑隔离")
    mock.clear_events()
    mock.set_image(image * 0)
    hub.session.is_live = True  # 仅启用失败取证，控制器和写入目录仍为沙盒。
    try:
        run_task_interruptible(tasker, hub, "ClearActiveMonument",
                               {"ClearActiveMonument": {"timeout": 450}})
    except GracefulStopRequested:
        pass
    else:
        raise AssertionError("未知页面未触发保护")
    assert not mock.events and "OCR=" in hub.session.fatal_reason
    assert imread_utf8(hub.project_root / "logs/smoke/unknown_modal.png") is not None
    print("[PASS] 未知弹窗无点击，超时后留图和文字并退出")

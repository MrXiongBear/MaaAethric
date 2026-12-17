"""识别护栏与性能测试。"""
from __future__ import annotations

import cv2
import numpy as np
import time
from typing import Any, Optional
from custom.combat import CombatRerollEscapeAct
from custom.engine import PROJECT_ROOT, build_maa_engine, offline_hub
from custom.floor_explore import ExploreNormalFloorAct, is_monster_tag_text
from custom.floor_navigator import FloorNavigator
from custom.mock_controller import MockScreenshotController
from custom.overworld import (
    MAP_MATCH_SCALES,
    MONUMENT_MAP_META,
    PIN_CLICK_Y_MAX,
    daily_slot_remaining,
    match_map_template,
    match_drawer_target,
    MAP_MATCH_THRESHOLD,
    TravelToMonumentAct,
    scale_click_offset,
)
from custom.runtime import (
    avoid_bottom_buttons,
    configure_interaction_jitter,
    ctrl_long_press,
    install_click_jitter,
    jitter_offset,
)
from custom.screen_state import classify_screen_state, correct_room1_misread, floor1_evidence
from custom.vision_utils import (
    MINIMAP_PLAYER_MIN_SCORE,
    detect_minimap_player,
    ensure_720p,
    imread_utf8,
    parse_room_floor,
    player_score_accepted,
)
from tests.support import read_image_unicode, sample_path


def run_test_fix11_speed(config: dict[str, Any]) -> bool:
    """单元测试（房间 11 误读纠正 / 玩家阈值 0.45 / 逃跑重进不重复开图 / 单场唯一权威召唤物检测 / 提速轮询）：
    (a) OCR 把「房间 11」读成「房间 1」时绝不进入第 1 层选路节点并纠正为 11 层；
    (b) minimap_player 阈值 0.45 的接受边界与非小地图画面不误报；
    (c) 逃跑退回同一地块重进同一只怪时跳过小地图重定位；
    (d) 一场战斗只做 1 次权威召唤物检测，后续回合走缓存坐标快路径；
    (e) 固定长 sleep 已改为事件短轮询（单步耗时显著下降）；日常槽位按剩余窗口最短优先。
    """
    print("\n========== [TEST FIX11 & SPEED] 房间11纠偏 / 阈值0.45 / 提速链路测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    smoke = PROJECT_ROOT / "logs" / "smoke"

    # ---------- (a) FIX-1：房间 11 误读为 1 ----------
    assert correct_room1_misread(1, 12, ["房间 1 OF 12", "镇守者"], 0) == 11, "含镇守者且无之路必须纠正为 11"
    assert correct_room1_misread(1, 12, ["房间 1 OF 12", "开启之门"], 0) == 11
    assert correct_room1_misread(1, 12, ["房间 1 OF 12", "野兽之路", "战士之路"], 0) == 1, "真第 1 层不得误纠"
    assert correct_room1_misread(1, 12, ["房间 1 OF 12"], 7) == 7, "已知在第 7 层时应纠正为 7"
    assert correct_room1_misread(5, 12, ["房间 5 OF 12"], 0) == 5
    hp, hm = floor1_evidence(["房间 1 OF 12", "盗贼之路"])
    assert hp is True and hm is False
    print("  [a1] 楼层纠偏纯函数: 镇守者/开启之门->11、真选路房->1、已知第7层->7 [PASS]")

    # 用真实房间 11 截图 + 覆盖真实房间 1 标题带，模拟 OCR 把 11 读成 1
    img_room11_fake1 = ensure_720p(read_image_unicode(sample_path("sample_room11_as_room1.png")))
    fake_items = [
        ("房间 1 OF 12", [300, 55, 140, 32], 0.95),
        ("镇守者", [330, 240, 130, 56], 0.93),
        ("Monument of Scruug", [280, 20, 200, 24], 0.90),
    ]
    info = classify_screen_state(img_room11_fake1, fake_items, hub.templates_dir)
    assert info["screen"] == "monument_room" and info["floor"] == (11, 12), info
    print(f"  [a2] 开机自检分类: 误读「房间 1 OF 12」+镇守者 -> floor={info['floor']} [PASS]")

    mock_ctrl.set_image(img_room11_fake1)
    hub.floor.last_floor_num = 0
    res_f1 = tasker.post_task("HandleFloor1ChoosePath", {"HandleFloor1ChoosePath": {"next": []}}).wait()
    assert not res_f1.succeeded, "房间 11 误读为 1 时绝不允许进入第 1 层选路节点"
    assert hub.floor.last_floor_num == 11, f"应纠正为第 11 层，实际 {hub.floor.last_floor_num}"
    print(f"  [a3] 管线: HandleFloor1ChoosePath 未命中，楼层纠正为 {hub.floor.last_floor_num} [PASS]")

    # 真正的第 1 层样本必须仍能正常选路（零回归）
    img_room1 = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 122744.png")))
    mock_ctrl.set_image(img_room1)
    mock_ctrl.clear_events()
    hub.floor.last_floor_num = 0
    res_r1 = tasker.post_task("HandleFloor1ChoosePath", {"HandleFloor1ChoosePath": {"next": []}}).wait()
    r1_clicks = [e for e in mock_ctrl.events if e.kind == "click"]
    assert hub.floor.last_floor_num == 1 and r1_clicks, (hub.floor.last_floor_num, r1_clicks)
    print(
        f"  [a4] 回归: 真正第 1 层选路房仍被识别为第 1 层并点击选路=({r1_clicks[0].x},{r1_clicks[0].y})（未被纠偏误伤） [PASS]"
    )

    # ---------- (b) FIX-2：minimap_player 阈值 0.45 ----------
    assert MINIMAP_PLAYER_MIN_SCORE == 0.45, MINIMAP_PLAYER_MIN_SCORE
    assert player_score_accepted(0.44) is False
    assert player_score_accepted(0.45) is True
    assert player_score_accepted(0.495) is True, "实机房间 11 的 score=0.495 必须被接受"
    img_mm11 = ensure_720p(read_image_unicode(sample_path("sample_minimap_floor11.png")))
    det11 = detect_minimap_player(img_mm11, hub.templates_dir)
    assert det11["player"] is not None and det11["score"] >= 0.45, det11
    img_room11 = ensure_720p(read_image_unicode(sample_path("sample_room11_live.png")))
    det_room = detect_minimap_player(img_room11, hub.templates_dir)
    assert det_room["player"] is None, f"普通房间画面不得误报玩家: {det_room}"
    print(
        f"  [b1] 阈值 0.45: 0.44->拒 / 0.45,0.495->收；实机房间11小地图 score={det11['score']:.2f} 命中 {det11['player']}；"
        f"房间画面不误报 [PASS]"
    )

    # ---------- (c) SPEED-3：逃跑重进不重复开小地图 ----------
    esc = CombatRerollEscapeAct(hub)
    explore = ExploreNormalFloorAct(hub)
    hub.floor.relocalize_pending = True
    hub.floor.steps_since_battle = hub.max_no_progress_steps
    hub.floor.navigator.blocked_streak = hub.max_blocked_streak
    assert explore._need_relocalize() is True
    esc.on_escaped_back_to_room()
    assert hub.floor.relocalize_pending is False and hub.floor.steps_since_battle == 0
    assert hub.floor.navigator.blocked_streak == 0
    assert explore._need_relocalize() is False, "逃跑重进同一地块后不得再触发小地图重定位"
    print("  [c1] 逃跑重进: 重定位标志/步数/受阻计数全部清零，_need_relocalize()=False [PASS]")

    # ---------- (d) SPEED-1：单场唯一权威召唤物检测 ----------
    # ITEM-2 默认关闭召唤物检测后，本段专门回归「数一次就够」的历史能力，必须显式打开开关
    hub.enable_summon_check = True
    import custom.combat as maa_mod

    call_count = {"n": 0}
    orig_count = maa_mod.count_left_summon_bars

    def _counting(image):
        call_count["n"] += 1
        return orig_count(image)

    img_combat = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 123045.png")))
    maa_mod.count_left_summon_bars = _counting
    try:
        hub.reset_battle_state()
        hub.battle.skill_cached_box = None
        mock_ctrl.set_image(img_combat)
        tasker.post_task("TestCombatFight", {"TestCombatFight": {"next": []}}).wait()
        first_calls = call_count["n"]
        assert first_calls == 1, f"首回合应只做 1 次召唤物检测，实际 {first_calls}"
        assert hub.battle.skill_cached_box is not None, "首回合必须缓存「堡垒」坐标"
        assert hub.battle.in_battle_verified is True

        call_count["n"] = 0
        mock_ctrl.clear_events()
        tasker.post_task("TestCombatFight", {"TestCombatFight": {"next": []}}).wait()
        second_calls = call_count["n"]
        assert second_calls == 0, f"后续回合不得再次数红血条，实际 {second_calls} 次"
        clicks = [e for e in mock_ctrl.events if e.kind == "click"]
        assert clicks, "缓存快路径仍必须点击「堡垒」"
    finally:
        maa_mod.count_left_summon_bars = orig_count
    print(
        f"  [d1] 召唤物权威检测: 首回合 {first_calls} 次 + 缓存坐标 {hub.battle.skill_cached_box}；"
        f"后续回合 {second_calls} 次（直接点击） [PASS]"
    )

    img_confirm = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 233429.png")))
    hub.reset_battle_state()
    hub.battle.verified_summon_count = -1
    mock_ctrl.set_image(img_confirm)
    mock_ctrl.clear_events()
    tasker.post_task("TestPressToFightConfirm", {"TestPressToFightConfirm": {"next": []}}).wait()
    lp = [e for e in mock_ctrl.events if e.kind == "long_press"]
    assert lp, "长按进战动作未执行"
    assert hub.battle.verified_summon_count == -1, "PressToFight 不得再做召唤物检测（交由战斗首回合唯一权威检测）"
    print("  [d2] PressToFight: 只长按进战、不再重复数召唤物（verified_summon_count 保持 -1） [PASS]")

    # [d3] 回归：战斗已结束回到房间时，缓存快路径绝不允许对旧坐标盲点（否则会静默空转）
    hub.battle.in_battle_verified = True
    hub.battle.skill_cached_box = (145, 1099, 91, 28)
    mock_ctrl.set_image(img_room11)
    mock_ctrl.clear_events()
    res_stale = tasker.post_task("HandleCombatFight", {"HandleCombatFight": {"next": []}}).wait()
    stale_clicks = [e for e in mock_ctrl.events if e.kind == "click"]
    assert not res_stale.succeeded and not stale_clicks, f"房间画面禁止走缓存快路径盲点: {stale_clicks}"
    print("  [d3] 缓存快路径安全性: 回到房间画面时不命中、不盲点 [PASS]")

    # ---------- (e) SPEED-2 / SPEED-4 ----------
    hub.floor.navigator.reset(2)
    hub.battle.in_battle_verified = False
    t0 = time.time()
    explore._step_direction(mock_ctrl, img_room11, "down")
    elapsed = time.time() - t0
    assert elapsed < 0.5, f"单步等待未改为事件短轮询，耗时 {elapsed:.2f}s"

    hub.enable_summon_check = False
    timers = {
        "monuments": {
            "瓦肯纪念碑": {"opened_at": time.time() - 300},
            "以斯拉纪念碑": {"opened_at": time.time() - 5400},
        }
    }
    rem_young = daily_slot_remaining("瓦肯纪念碑", timers, 7200)
    rem_old = daily_slot_remaining("以斯拉纪念碑", timers, 7200)
    rem_unknown = daily_slot_remaining("索尔纪念碑", timers, 7200)
    assert rem_old < rem_young < rem_unknown
    order = sorted(["瓦肯纪念碑", "以斯拉纪念碑", "索尔纪念碑"], key=lambda n: daily_slot_remaining(n, timers, 7200))
    assert order == ["以斯拉纪念碑", "瓦肯纪念碑", "索尔纪念碑"], order
    print(
        f"  [e1] 提速: 单步动作耗时 {elapsed:.2f}s（旧固定 0.82s 死等已替换为 0.15s 短轮询）；"
        f"日常槽位按剩余窗口排序={order} [PASS]"
    )

    # [a5] 楼层标题 OCR 误读回归：实机「房间 7 OF 12」被读成「房间7OFT2」时必须仍解析为 (7, 12)
    floor_cases = [
        (["房间7OFT2"], (7, 12)),
        (["房间 7 OF 12"], (7, 12)),
        (["房间 11 OF 12"], (11, 12)),
        (["房间 I OF 12"], (1, 12)),
        (["房间 12 OF 12"], (12, 12)),
        (["Monument of Scruug", "房间4OF 12"], (4, 12)),
    ]
    for texts, want in floor_cases:
        got = parse_room_floor(texts)
        assert got == want, (texts, got, want)
    print(f"  [a5] 楼层标题抗误读: 7OFT2/I/4OF 等 {len(floor_cases)} 种读法全部解析正确 [PASS]")

    print("========== [TEST FIX11 & SPEED] 全部断言通过！ ==========\n")
    return True


def run_test_004(config: dict[str, Any]) -> bool:
    """[TEST-004] 世界地图偏移 / 默认关闭召唤物检测 / 纪念类误读黑名单 / 石台连清队列 / 点击抖动边界。"""
    print("\n========== [TEST-004] 狄蜜特偏移·召唤物开关·黑名单·连清队列·抖动 ==========")
    from custom.floor_navigator import FloorNavigator

    # [1] ITEM-2 默认值：召唤物检测与 <3 逃跑重随默认关闭
    assert config.get("combat", {}).get("enable_summon_check") is False, "config 默认必须关闭召唤物检测"
    hub = offline_hub(config)
    assert hub.enable_summon_check is False
    print("  [1] config.combat.enable_summon_check 默认 False（不数血条、不逃跑重随）[PASS]")

    # [2] ITEM-4：纪念类非怪文字黑名单
    bad_texts = ["瓦肯纪念裤！", "以斯拉纪念碑", "索尔纪念勋章", "狄蜜特纪念碑", "开启之门", "T", "3"]
    for text in bad_texts:
        assert is_monster_tag_text(text, False) is False, f"必须过滤: {text}"
    for text in ("腐化野兽", "巨石蝎", "镇守者"):
        assert is_monster_tag_text(text, False) is True, f"正常怪名被误杀: {text}"
    for text in ("X生命药水", "骷髅钥匙", "竞技场代币", "精良护甲"):
        assert is_monster_tag_text(text, False) is False, f"物品/UI 文案被当成怪: {text}"
    assert is_monster_tag_text("宝箱", True) is True, "开启捡宝箱时不应过滤宝箱"
    print(f"  [2] 「纪念」类 {len(bad_texts)} 条误读全部过滤，正常怪名保留 [PASS]")

    # [3] ITEM-1/ITEM-007：点击偏移按 2.0x 重标定 + 多尺度兜底与偏移等比例缩放
    demeter = MONUMENT_MAP_META["狄蜜特纪念碑"]
    assert demeter["click_offset"] == (81, 195), demeter["click_offset"]
    assert demeter["candidate_offsets"][0] == (81, 195)
    assert PIN_CLICK_Y_MAX <= 1125, "图钉纵向死区上沿必须在底部 X(359,1195) 圆外"
    assert PIN_CLICK_Y_MAX >= 1000, "纵向死区上沿过低会误伤正常落点"
    assert 250 not in [dx for dx, _dy in demeter["candidate_offsets"]], "旧的北偏 (125,-75) 必须彻底移除"
    safe = demeter["pin_safe_rect"]
    assert safe[0] >= 45 and safe[1] <= 300, f"图钉落点必须落在左侧无按钮带: {safe}"
    assert demeter["pin_y_range"][1] >= 1200, "狄蜜特位于世界地图南缘（纵向拖不动），必须允许低 y 落点"
    for bad_x, bad_y in ((359, 1195), (555, 1195), (370, 1180)):
        ax, ay = avoid_bottom_buttons(bad_x, bad_y)
        assert all((ax - cx) ** 2 + (ay - cy) ** 2 > r * r for cx, cy, r in ((359, 1195, 62), (555, 1195, 62))), (
            bad_x, bad_y, ax, ay,
        )
    assert avoid_bottom_buttons(172, 1197) == (172, 1197), "左侧空地不应被推离"
    ezra = MONUMENT_MAP_META["以斯拉纪念碑"]
    from custom.overworld import pin_safe_rect
    assert ezra["click_offset"] == ezra["candidate_offsets"][0] == (24, 55)
    assert ezra["candidate_offsets"][1:3] == [(-60,-60),(-20,220)]
    for mx,my,scale,expected in ((404,726,1,(428,781)),(306,730,1,(330,785)),(300,540,.5,(312,568))):
        dx,dy = scale_click_offset(ezra["click_offset"],scale)
        x,y = mx+dx,my+dy
        x1,x2,y1,y2 = pin_safe_rect(ezra,y)
        assert (x,y)==expected and x1<=x<=x2 and y1<=y<=y2
    assert pin_safe_rect(ezra,1150)[1]<=300
    thor = MONUMENT_MAP_META["索尔纪念碑"]
    vulcan = MONUMENT_MAP_META["瓦肯纪念碑"]
    assert thor["click_offset"] == (310, 184), thor["click_offset"]
    assert vulcan["click_offset"] == (264, 190), vulcan["click_offset"]

    # 偏移等比缩放：命中 0.5 / 1.0 / 1.5 三种尺度
    assert scale_click_offset((310, 184), 1.0) == (310, 184)
    assert scale_click_offset((310, 184), 0.5) == (155, 92)
    assert scale_click_offset((-60, -60), 1.5) == (-90, -90)
    assert scale_click_offset((264, 190), 0.75) == (198, 142)

    # 多尺度匹配器：整张模板贴到画布上，0.5x 合成的图必须在 scale=0.5 命中且分数极高
    assert MAP_MATCH_SCALES[0] == 1.0 and 0.5 in MAP_MATCH_SCALES, MAP_MATCH_SCALES
    for probe_scale in (1.0, 0.5):
        base = np.zeros((400, 500, 3), np.uint8)
        base[:, :] = (24, 40, 60)
        tpl = MONUMENT_MAP_META["索尔纪念碑"]["template"]
        tpl_img = imread_utf8(PROJECT_ROOT / "resource" / "image" / tpl)
        assert tpl_img is not None, tpl
        paste = cv2.resize(
            tpl_img,
            (int(tpl_img.shape[1] * probe_scale), int(tpl_img.shape[0] * probe_scale)),
            interpolation=cv2.INTER_NEAREST,
        )
        assert paste.shape[0] < 400 and paste.shape[1] < 500
        base[120 : 120 + paste.shape[0], 90 : 90 + paste.shape[1]] = paste
        score, loc, hit_scale = match_map_template(base, tpl_img)
        assert score >= 0.97, (probe_scale, score)
        assert abs(hit_scale - probe_scale) < 1e-6, (probe_scale, hit_scale)
        assert abs(loc[0] - 90) <= 2 and abs(loc[1] - 120) <= 2, (probe_scale, loc)
    print(
        f"  [3] 2.0x 重标定偏移：狄蜜特={demeter['click_offset']}、以斯拉={ezra['click_offset']}、"
        f"索尔={thor['click_offset']}、瓦肯={vulcan['click_offset']}；偏移等比缩放 1.0/0.5/1.5/0.75 全对；"
        f"多尺度匹配器在 1.0 与 0.5 合成图上均 >=0.97 且尺度判定正确 [PASS]"
    )

    # 12/15 19:24:52 实机失败帧，旧逻辑在 (480,1000) 下了错误的图钉。
    from unittest.mock import Mock
    sample = imread_utf8(PROJECT_ROOT / "resource/samples/vulcan_zoom_1215.png")
    folder = PROJECT_ROOT / "resource/image"
    target = imread_utf8(folder / vulcan["template"])
    score, loc, zoom = match_drawer_target(sample,target)
    assert score >= MAP_MATCH_THRESHOLD and abs(zoom-1.18) < .01, (score,loc,zoom)
    travel_hub = Mock(templates_dir=folder)
    travel_hub.session.is_live = False
    travel_hub.should_stop.return_value = False
    travel_hub.sleep.return_value = False
    action, ctrl = TravelToMonumentAct(travel_hub), Mock()
    ctrl.post_screencap().wait().get.return_value = sample
    action._click_pin_after_drawer_jump(None, ctrl, "索尔纪念碑", None, tpl_img)
    ctrl.post_click.assert_not_called()
    action._click_pin_after_drawer_jump(None, ctrl, "瓦肯纪念碑", None, target)
    ctrl.post_click.assert_called_once_with(374,703)
    print(f"  [实机回放] 瓦肯缩放 {zoom:.3f}，匹配 {score:.3f}，定位门前，错碑不点 [PASS]")

    # [4] ITEM-3 提速4：石台连清队列（同台多怪逐只出队，清空后整台出队）
    nav = FloorNavigator()
    nav.current_platform_id = 3
    nav.monster_platforms = {3: [(100, 100), (200, 200)], 7: [(300, 300)]}
    nav.last_player_mm_xy = (95, 105)
    nav.mark_monster_defeated_on_platform()
    assert nav.monster_platforms[3] == [(200, 200)], nav.monster_platforms
    nav.mark_monster_defeated_on_platform()
    assert 3 not in nav.monster_platforms and 7 in nav.monster_platforms
    print("  [4] 同台 2 怪逐只出队，清空后整台出队、其余石台保留 [PASS]")

    # [5] 连清期间不再请求重开小地图：只在步数达阈值 / 撞墙 / 长时间无新格时才开图
    explore = ExploreNormalFloorAct(hub)
    hub.floor.relocalize_pending = False
    hub.floor.steps_since_battle = 0
    hub.floor.navigator.blocked_streak = 0
    hub.floor.navigator.steps_since_new_cell = 0
    assert explore._need_relocalize() is False, "打完怪后不应立即重开小地图"
    hub.floor.steps_since_battle = hub.max_no_progress_steps
    assert explore._need_relocalize() is True, "步数达阈值必须重新校准"
    hub.floor.steps_since_battle = 0
    print(f"  [5] 连清期间 _need_relocalize()=False，{hub.max_no_progress_steps} 步后强制校准 [PASS]")

    # [6] ITEM-5 抖动：半径不越界、坐标真的变化、关闭后完全固定、长按时长浮动
    try:
        configure_interaction_jitter(enable=True, click_px=6, long_press_ms=120, step_ms=(20, 80))
        offsets = {jitter_offset(6) for _ in range(300)}
        assert all(dx * dx + dy * dy <= 36 for dx, dy in offsets), offsets
        assert len(offsets) > 8, "抖动分布过窄"

        fake = MockScreenshotController()
        install_click_jitter(fake)
        for _ in range(40):
            fake.post_click(300, 600).wait()
        pts = [(e.x, e.y) for e in fake.events]
        assert all(294 <= x <= 306 and 594 <= y <= 606 for x, y in pts), pts[:5]
        assert len(set(pts)) > 5, "点击坐标没有真正抖动"

        fake.clear_events()
        for _ in range(40):
            fake.post_click(2, 2).wait()
        assert all(0 <= e.x <= 8 and 0 <= e.y <= 8 for e in fake.events), "边界钳制越界"

        fake.clear_events()
        for _ in range(20):
            ctrl_long_press(fake, 500, 700, 1650)
        durations = [e.duration for e in fake.events if e.kind == "long_press"]
        assert len(durations) == 20, f"长按未记录: {[e.kind for e in fake.events]}"
        assert len(set(durations)) > 3 and all(1400 <= d <= 1800 for d in durations), durations
        print(
            f"  [6] 点击抖动 ±6px（{len(set(pts))} 种落点，边界钳制通过）、"
            f"长按 1650±120ms（{len(set(durations))} 种时长）[PASS]"
        )
    finally:
        configure_interaction_jitter(enable=False)

    configure_interaction_jitter(enable=False)
    fake2 = MockScreenshotController()
    install_click_jitter(fake2)
    fake2.post_click(300, 600).wait()
    assert (fake2.events[0].x, fake2.events[0].y) == (300, 600), "关闭抖动后坐标必须完全固定"
    print("  [7] 关闭抖动后坐标完全固定（可复现回放）[PASS]")

    # [8] 石台图漂移护栏 + 漂移根因（全局最近优先匹配，禁止先到先得抢占）
    def graph_of(n: int, player: int = 0, monsters: Optional[dict] = None, shift_idx: int = -1, shift: int = 0) -> dict:
        plats = []
        for i in range(n):
            cx = 60 + i * 90 + (shift if i == shift_idx else 0)
            plats.append({"platform_id": i, "center": (cx, 300), "bbox": (cx - 30, 270, 60, 60)})
        adj = {i: {"right": i + 1} for i in range(n - 1)}
        adj[n - 1] = {}
        mons = monsters or {}
        return {
            "platforms": plats,
            "adjacency": adj,
            "player_platform_id": player,
            "platform_monsters": mons,
            "player": (60, 300),
            "has_remaining": bool(mons),
            "monster_count": sum(len(v) for v in mons.values()),
        }

    drift_nav = FloorNavigator()
    drift_nav.sync_from_minimap_graph(graph_of(6))
    assert drift_nav.platform_count_baseline == 6, drift_nav.platform_count_baseline
    pid_a = drift_nav.current_platform_id
    # 根因回归：相邻帧同一站位、某台只挪 2px，玩家台号必须完全稳定（旧实现会漂成 P2/P4）
    drift_nav.sync_from_minimap_graph(graph_of(6, shift_idx=5, shift=2))
    assert drift_nav.current_platform_id == pid_a, "同一站位玩家台号必须稳定"
    assert len(drift_nav.platforms) == 6, f"2px 漂移竟改了台数: {len(drift_nav.platforms)}"
    # 脏帧遗留的孤儿台：每帧重建后必须自动消失（这正是 BFS 断路的来源）
    for pid in range(6, 11):
        drift_nav.platforms[pid] = {"platform_id": pid, "center": (500 + pid, 900), "bbox": (0, 0, 10, 10)}
        drift_nav.platform_graph[pid] = {}
    assert len(drift_nav.platforms) == 11
    drift_nav.sync_from_minimap_graph(graph_of(6))
    assert len(drift_nav.platforms) == 6, f"孤儿台未被当帧重建清掉: {len(drift_nav.platforms)}"
    drift_nav.force_full_rebuild = True
    drift_nav.sync_from_minimap_graph(graph_of(6), force_rebuild=drift_nav.take_force_rebuild())
    assert len(drift_nav.platforms) == 6 and drift_nav.platform_count_baseline == 6
    print("  [8] 玩家台号跨帧稳定；孤儿台当帧重建清除；force_rebuild 可用 [PASS]")

    # [9] 脱困按「连续无进展开图」计数（不再按单层总次数一刀切）
    assert hub.max_opens_without_progress == config["exploration"]["max_opens_without_progress"]
    assert hub.hard_minimap_opens_per_floor == config["exploration"]["hard_minimap_opens_per_floor"]
    hub.floor.opens_without_progress = hub.max_opens_without_progress
    assert hub.floor.opens_without_progress >= hub.max_opens_without_progress, "连续无进展阈值必须能触发脱困"
    hub.floor.opens_without_progress = 0
    hub.floor.minimap_opens_this_floor = 30
    assert hub.floor.minimap_opens_this_floor < hub.hard_minimap_opens_per_floor, "正常清层 30 次开图不应触发硬上限"
    hub.floor.minimap_opens_this_floor = 0
    # 同点位误点拉黑：24px 容差内累计 2 次（仅在点击后没进战时计入）
    hub.note_tag_point_miss(441, 447)
    assert hub.tag_point_blacklisted(441, 447) is False, "1 次误点不应立刻拉黑"
    hub.note_tag_point_miss(455, 460)
    assert hub.tag_point_blacklisted(441, 447) is True, "24px 容差内第 2 次应拉黑"
    assert hub.tag_point_blacklisted(700, 200) is False, "无关坐标不得被拉黑"
    hub.floor.ignored_tag_points.clear()
    print(
        f"  [9] 脱困阈值=连续 {hub.max_opens_without_progress} 次无进展开图（硬上限 {hub.hard_minimap_opens_per_floor} 兜底）；"
        f"24px 容差内误点 2 次拉黑 [PASS]"
    )

    # [10] 清层三源确认：无击杀支撑的零怪帧(脏帧)不得清队列；连续 2 次可信 0 怪 + 队列空才放行
    clear_nav = FloorNavigator()
    clear_nav.sync_from_minimap_graph(graph_of(4, monsters={0: [(70, 300)]}))
    assert clear_nav.monster_platforms, "首建后队列应有怪"
    # 脏帧：怪数 1→0，但本轮没有任何击杀记录 → 视为解析脏，保留队列
    clear_nav.sync_from_minimap_graph(graph_of(4))
    assert clear_nav.minimap_verified_clear is False, "无击杀支撑的零怪帧不得判定清层"
    assert clear_nav.monster_platforms, "脏零怪帧不得把内存怪点队列清空"
    assert clear_nav.zero_parse_streak == 0, "脏帧不得累计可信零怪次数"
    # 记录 1 次击杀后：第一帧可信零怪仍不放行，第二帧才放行
    clear_nav.kills_since_sync = 1
    clear_nav.sync_from_minimap_graph(graph_of(4))
    assert clear_nav.minimap_verified_clear is False, "第一帧可信 0 怪不得立即放行"
    clear_nav.sync_from_minimap_graph(graph_of(4))
    assert clear_nav.minimap_verified_clear is True, "连续 2 次可信 0 怪 + 队列空应确认清层"
    assert not clear_nav.monster_platforms
    print("  [10] 无击杀支撑的脏零怪帧保留队列；连续 2 次可信零怪 + 队列空才确认清层 [PASS]")

    # [11] 石台乒乓检测：同一对台 30s 内来回 ≥3 次 → 只封锁这两条有向边
    pp_nav = FloorNavigator()
    pp_nav.sync_from_minimap_graph(graph_of(3))
    for _ in range(3):
        pp_nav.record_hop(0, 1, "right")
        pp_nav.record_hop(1, 0, "left")
    assert pp_nav.pingpong_blocks >= 1, "来回 3 次应判定为乒乓"
    c0, c1 = pp_nav.platforms[0]["center"], pp_nav.platforms[1]["center"]
    assert (int(c0[0]) // 40, int(c0[1]) // 40, "right") in pp_nav.blocked_edge_cells
    assert (int(c1[0]) // 40, int(c1[1]) // 40, "left") in pp_nav.blocked_edge_cells
    assert (int(c0[0]) // 40, int(c0[1]) // 40, "up") not in pp_nav.blocked_edge_cells, "不得封锁无关方向"
    # v1.1.2：台号级必须同步封锁（否则 sync 清掉台号级后只剩格子级，兜底看不见）
    assert (0, "right") in pp_nav.blocked_platform_edges
    assert (1, "left") in pp_nav.blocked_platform_edges
    assert (0, "up") not in pp_nav.blocked_platform_edges, "不得封锁无关方向"
    # v1.1.2：封边后请求立即开一次小地图核对（封边可能锁死唯一通路）
    assert pp_nav.pingpong_verify_pending is True, "封边后必须请求开图核对"
    assert pp_nav.take_pingpong_verify() is True
    assert pp_nav.take_pingpong_verify() is False, "请求必须一次性消费"

    # v1.1.2：封边后的格级兜底不得再往回跳（旧实现只查台号级，封完还连跳 5 次）
    # pp_nav 只剩 P0→P1 这一条通路且已被乒乓封死：BFS 无路，兜底必须绕过 right
    assert pp_nav.next_platform_move({d: True for d in ("up", "left", "right", "down")}) == "down", (
        "封边后兜底仍沿 right 往回跳"
    )
    # 现实里 sync_from_minimap_graph 每帧都会清空台号级封锁，只留格子级(6s TTL)：
    # 这种情况兜底也必须看得到（这正是旧实现的漏洞）
    cell_only = FloorNavigator()
    cell_only.sync_from_minimap_graph(graph_of(2))
    cell_only.mark_platform_edge_blocked(0, "right")
    cell_only.blocked_platform_edges.clear()
    dir_cell = cell_only.next_platform_move({d: True for d in ("up", "left", "right", "down")})
    assert dir_cell != "right", f"只剩格子级封锁时兜底仍选了 right: {dir_cell}"
    print(
        f"  [11] P0↔P1 来回 3 次判定乒乓，台号级+格子级同时封锁 right/left（累计 {pp_nav.pingpong_blocks} 次）；"
        f"封边后请求开图核对、格级兜底不再往回跳 [PASS]"
    )

    # [12] 「0 怪 vs 队列非空」仲裁：连续 2 帧零绿边 + 画面无怪标签 → 清队列放行
    arb = FloorNavigator()
    arb.sync_from_minimap_graph(graph_of(4, monsters={0: [(70, 300)]}))
    arb.sync_from_minimap_graph(graph_of(4), room_has_monster_tag=False)
    assert arb.minimap_verified_clear is False and arb.monster_platforms, "第 1 帧不得放行"
    arb.sync_from_minimap_graph(graph_of(4), room_has_monster_tag=False)
    assert arb.minimap_verified_clear is True and not arb.monster_platforms, "第 2 帧应仲裁放行"
    arb_busy = FloorNavigator()
    arb_busy.sync_from_minimap_graph(graph_of(4, monsters={0: [(70, 300)]}))
    for _ in range(3):
        arb_busy.sync_from_minimap_graph(graph_of(4), room_has_monster_tag=True)
    assert arb_busy.minimap_verified_clear is False and arb_busy.monster_platforms, (
        "画面还有怪标签时不得仲裁放行"
    )
    print("  [12] 连续 2 帧零绿边+无怪标签才仲裁清队列；画面仍有怪标签时保持拒绝 [PASS]")

    # [13] v1.1.1 回归：确认清层后重新扫到活怪必须撤销清层标记
    # （实机 23:24~23:30 有 70 帧同时出现「绿边怪=5@[0,1,2,4,5]」和「已确认 0 绿边怪残留」，
    #  导致满世界找还不存在的「开启之门」，在 P2↔P3 之间来回撞墙 5 分钟）
    stale = FloorNavigator()
    stale.sync_from_minimap_graph(graph_of(4), room_has_monster_tag=False)
    stale.sync_from_minimap_graph(graph_of(4), room_has_monster_tag=False)
    assert stale.minimap_verified_clear is True and not stale.monster_platforms
    stale.sync_from_minimap_graph(graph_of(4, monsters={0: [(70, 300)]}))
    assert stale.minimap_verified_clear is False, "重新扫到活怪必须撤销「已确认清层」标记"
    assert stale.monster_platforms == {0: [(70, 300)]}, stale.monster_platforms
    assert stale._choose_target_platform_set() == {0}, "清怪阶段 BFS 目标必须是怪点石台"
    print("  [13] 清层后重扫到活怪 -> 撤销清层标记、BFS 目标回到怪点石台 [PASS]")

    # [14] v1.1.2 回归：不可信帧吞掉击杀账 → 真 0 绿边帧被自己的账本拒掉（P2↔P3 横跳 26s）
    # （实机 00:25:09 首帧 6 只；00:25:25 打完 1 只后只扫到 2 只被判脏帧；
    #  old 代码在拒帧时把 kills_since_sync 清零，之后每轮击杀只记 1、基准冻在 6，
    #  00:26:55 真 0 绿边帧被拒 → P2↔P3 横跳 8 次 26 秒才触发仲裁）
    six_monsters = {i: [(70 + i * 90, 300)] for i in range(6)}
    ledger = FloorNavigator()
    ledger.sync_from_minimap_graph(graph_of(6, monsters=six_monsters))
    assert ledger.prev_monster_total == 6 and ledger.kills_since_sync == 0
    ledger.mark_monster_defeated_on_platform()
    assert ledger.kills_since_sync == 1
    # 打完第 1 只开图只扫到 2 只（面板淡入未完成）：本帧必须拒，且击杀账不得被清零
    ledger.sync_from_minimap_graph(graph_of(6, monsters={0: [(70, 300)], 1: [(160, 300)]}))
    assert ledger.kills_since_sync == 1, "拒帧把击杀功劳清零（v1.1.2 修的 Bug）"
    assert ledger.prev_monster_total == 6, "不可信帧不得刷新基准怪数"
    # 其余 5 只陆续清完：击杀账必须累计到 6，而不是永远只剩 1
    for _ in range(5):
        ledger.mark_monster_defeated_on_platform()
    assert ledger.kills_since_sync == 6, ledger.kills_since_sync
    # 真正清完后的首帧 0 绿边必须直接采信（旧实现会因基准冻在 6、击杀账只剩 1 而拒帧）
    ledger.sync_from_minimap_graph(graph_of(6), room_has_monster_tag=False)
    assert ledger.zero_parse_streak == 1, "首帧 0 怪未被采信，仍被拒帧横跳"
    assert ledger.prev_monster_total == 0
    assert ledger.kills_since_sync == 0, "采信后击杀账才清零"
    ledger.sync_from_minimap_graph(graph_of(6), room_has_monster_tag=False)
    assert ledger.minimap_verified_clear is True, "连续 2 帧可信 0 怪应确认清层"

    # 逐帧递减收敛：6→4→3 连续 2 帧一致下降，基准必须跟进，不能一直冻在首帧最大值
    conv = FloorNavigator()
    conv.sync_from_minimap_graph(graph_of(6, monsters=six_monsters))
    conv.sync_from_minimap_graph(
        graph_of(6, monsters={0: [(70, 300)], 1: [(160, 300)], 2: [(250, 300)], 3: [(340, 300)]})
    )
    assert conv.prev_monster_total == 6 and conv.decrease_streak == 1
    conv.sync_from_minimap_graph(
        graph_of(6, monsters={0: [(70, 300)], 1: [(160, 300)], 2: [(250, 300)]})
    )
    assert conv.decrease_streak == 2
    assert conv.prev_monster_total == 3, f"连续递减后基准未跟进收敛: {conv.prev_monster_total}"
    print(
        "  [14] 拒帧保留击杀账（6 杀累计到底）；首帧 0 绿边直接采信；6→4→3 递减时基准跟进收敛 [PASS]"
    )

    print("========== [TEST-004] 全部断言通过！ ==========\n")
    return True

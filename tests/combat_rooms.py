"""战斗、选箱、楼层与首领回放。"""
from __future__ import annotations

import numpy as np
import tempfile
import time
from typing import Any
from custom.engine import (
    PROJECT_ROOT,
    build_maa_engine,
    inspect_live_screen,
    recover_to_clean_overworld,
    run_task_interruptible,
)
from custom.mock_controller import MockScreenshotController
from custom.screen_state import detect_world_map_ui, is_clean_overworld_image
from custom.state_manager import StateManager
from custom.vision_utils import (
    count_left_summon_bars,
    detect_dpad_passable,
    imwrite_utf8,
    select_best_chest,
)
from tests.support import read_image_unicode, sample_path, sample_path_opt


# ==================== 单模块测试套件 (--test-*) ====================


def run_test_combat(config: dict[str, Any]) -> bool:
    """单元测试：召唤物左半区独立红血条计数（区分玩家三血条）、<3 逃跑重进、>=3 循环点堡垒 III、胜利继续。"""
    print("\n========== [TEST COMBAT] 召唤师战斗与开局召唤物重随测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)

    img_4s = read_image_unicode(sample_path("屏幕截图 2026-12-10 123045.png"))
    img_3s = read_image_unicode(sample_path("屏幕截图 2026-12-10 123310.png"))
    img_vic = read_image_unicode(sample_path("屏幕截图 2026-12-10 123105.png"))

    s4 = count_left_summon_bars(img_4s)
    print(f"  [1] 4召唤物截图检测: summon_count={s4['summon_count']}, player_detected={s4['player_detected']}")
    assert s4["summon_count"] == 4 and s4["player_detected"] is True, f"期望 4 召唤物+玩家, 实际 {s4}"

    mock_ctrl.set_image(img_4s)
    mock_ctrl.clear_events()
    hub.reset_battle_state()
    tasker.post_task("TestCombatSingleStep").wait()
    assert len(mock_ctrl.events) == 1 and mock_ctrl.events[0].kind == "click", "未触发技能点击"
    cx, cy = mock_ctrl.events[0].x, mock_ctrl.events[0].y
    print(f"      MaaFramework Pipeline 决策: >=3 开打，点击「堡垒 III」@ ({cx}, {cy}) [PASS]")
    assert 30 <= cx <= 350 and 1020 <= cy <= 1145, f"堡垒 III 点击坐标异常: ({cx}, {cy})"

    s3 = count_left_summon_bars(img_3s)
    print(f"  [2] 3召唤物截图检测: summon_count={s3['summon_count']}, player_detected={s3['player_detected']}")
    assert s3["summon_count"] == 3 and s3["player_detected"] is True, f"期望 3 召唤物+玩家, 实际 {s3}"

    img_2s = img_3s.copy()
    bx, by, bw, bh = s3["summon_boxes"][-1]
    img_2s[by - 4 : by + bh + 4, max(0, bx - 6) : min(720, bx + bw + 6)] = (30, 30, 35)
    imwrite_utf8(PROJECT_ROOT / "logs" / "smoke" / "ut_combat_2summons.png", img_2s)

    s2 = count_left_summon_bars(img_2s)
    print(f"  [3] 2召唤物开局检测: summon_count={s2['summon_count']}, player_detected={s2['player_detected']}")
    assert s2["summon_count"] == 2 and s2["player_detected"] is True

    # ITEM-2：默认关闭后，历史「<3 逃跑重随」能力仍要单独覆盖，这里显式打开开关回归
    hub.enable_summon_check = True
    hub.reset_battle_state()
    mock_ctrl.set_image(img_2s)
    mock_ctrl.clear_events()
    tasker.post_task("TestCombatSingleStep").wait()
    assert len(mock_ctrl.events) == 1 and mock_ctrl.events[0].kind == "click"
    ex, ey = mock_ctrl.events[0].x, mock_ctrl.events[0].y
    print(
        f"      MaaFramework Pipeline 决策: <3 触发逃跑重进，点击「逃跑」@ ({ex}, {ey}), "
        f"reroll_count={hub.battle.reroll_count} [PASS]"
    )
    assert 30 <= ex <= 350 and 1150 <= ey <= 1265 and hub.battle.reroll_count == 1

    # ITEM-2 默认值回归：enable_summon_check=False 时，同样的 2 召唤物开局必须直接打「堡垒 III」，禁止逃跑重随
    assert config.get("combat", {}).get("enable_summon_check") is False, "config 默认必须关闭召唤物检测"
    hub.enable_summon_check = False
    hub.reset_battle_state()
    mock_ctrl.set_image(img_2s)
    mock_ctrl.clear_events()
    tasker.post_task("TestCombatSingleStep").wait()
    assert len(mock_ctrl.events) == 1 and mock_ctrl.events[0].kind == "click"
    nx, ny = mock_ctrl.events[0].x, mock_ctrl.events[0].y
    print(
        f"  [3b] 默认关闭召唤物检测: 2 召唤物开局直接开打「堡垒 III」@ ({nx}, {ny}), "
        f"reroll_count={hub.battle.reroll_count}（零逃跑重随）[PASS]"
    )
    assert 30 <= nx <= 350 and 1020 <= ny <= 1145, f"应为技能点击而非逃跑: ({nx}, {ny})"
    assert hub.battle.reroll_count == 0, "默认关闭时不得触发逃跑重随"

    mock_ctrl.set_image(img_vic)
    mock_ctrl.clear_events()
    tasker.post_task("TestCombatSingleStep").wait()
    vx, vy = mock_ctrl.events[-1].x, mock_ctrl.events[-1].y
    print(f"  [4] 胜利结算页检测: 点击绿色「继续」@ ({vx}, {vy}), reroll_count={hub.battle.reroll_count} [PASS]")
    assert hub.battle.reroll_count == 0 and 200 <= vx <= 520 and 1100 <= vy <= 1200

    print("========== [TEST COMBAT] 全部断言通过！ ==========\n")
    return True


def run_test_chest(config: dict[str, Any]) -> bool:
    """单元测试：「砥砺前行」三选一宝箱 4 级优先级（钥匙 > 欧币 > 材料 > 中间兜底）测试。"""
    print("\n========== [TEST CHEST] 砥砺前行 4 级宝箱优先级测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)

    img_c1 = read_image_unicode(sample_path("屏幕截图 2026-12-10 123111.png"))
    mock_ctrl.set_image(img_c1)
    mock_ctrl.clear_events()
    tasker.post_task("TestChestSingleStep").wait()
    first_click = mock_ctrl.events[0]
    last_click = mock_ctrl.events[-1]
    print(
        f"  [1] 实机图1 (盔甲/药剂/骷髅钥匙): 首点宝箱=({first_click.x},{first_click.y}), "
        f"确认查看=({last_click.x},{last_click.y}) [PASS]"
    )
    assert abs(first_click.x - 555) <= 20
    assert 420 <= last_click.x <= 580 and 830 <= last_click.y <= 915

    img_c2 = read_image_unicode(sample_path("屏幕截图 2026-12-10 124139.png"))
    mock_ctrl.set_image(img_c2)
    mock_ctrl.clear_events()
    tasker.post_task("TestChestSingleStep").wait()
    first_click2 = mock_ctrl.events[0]
    print(
        f"  [2] 实机图2 (材料/骷髅钥匙/竞技场代币): 钥匙 > 材料，首点宝箱=({first_click2.x},{first_click2.y}) [PASS]"
    )
    assert abs(first_click2.x - 360) <= 20

    c_orns = select_best_chest(
        [
            ("材料宝箱", [110, 505, 100, 28], 0.99),
            ("竞技场代币宝箱", [290, 522, 130, 24], 0.99),
            ("欧币宝箱", [495, 522, 105, 24], 0.99),
        ],
        hub.chest_priority,
    )
    print(f"  [3] 优先级2校验 (材料/竞技场/欧币): slot={c_orns['slot']}, kw={c_orns['matched_keyword']} [PASS]")
    assert c_orns["slot"] == "right" and c_orns["matched_keyword"] == "欧币"

    c_mat = select_best_chest(
        [
            ("材料宝箱", [110, 505, 100, 28], 0.99),
            ("药剂宝箱", [315, 522, 90, 24], 0.99),
            ("竞技场代币宝箱", [480, 522, 140, 24], 0.99),
        ],
        hub.chest_priority,
    )
    print(f"  [4] 优先级3校验 (材料/药剂/竞技场): slot={c_mat['slot']}, kw={c_mat['matched_keyword']} [PASS]")
    assert c_mat["slot"] == "left" and c_mat["matched_keyword"] == "材料"

    c_fb = select_best_chest(
        [
            ("盔甲宝箱", [110, 505, 100, 28], 0.99),
            ("药剂宝箱", [315, 522, 90, 24], 0.99),
            ("武器宝箱", [495, 522, 100, 24], 0.99),
        ],
        hub.chest_priority,
    )
    print(f"  [5] 优先级4兜底校验 (盔甲/药剂/武器): slot={c_fb['slot']}, kw={c_fb['matched_keyword']} [PASS]")
    assert c_fb["slot"] == "middle" and c_fb["click_point"] == (360, 600)

    print("========== [TEST CHEST] 全部断言通过！ ==========\n")
    return True


def run_test_floor(config: dict[str, Any]) -> bool:
    """单元测试：普通层方向键可通行、小地图绿怪校验、进门双选项跨高度(+78px)适配与开机画面自检分类测试。"""
    print("\n========== [TEST FLOOR & STARTUP DETECTOR] 楼层/进门双选项/开机自检测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)

    img_f1 = read_image_unicode(sample_path("屏幕截图 2026-12-10 122744.png"))
    img_f2 = read_image_unicode(sample_path("屏幕截图 2026-12-10 123026.png"))
    img_f5 = read_image_unicode(sample_path("屏幕截图 2026-12-10 123452.png"))
    img_mm_has = read_image_unicode(sample_path("屏幕截图 2026-12-10 123032.png"))
    img_mm_clr = read_image_unicode(sample_path("屏幕截图 2026-12-10 124152.png"))
    img_modal = read_image_unicode(sample_path("屏幕截图 2026-12-10 121559.png"))
    img_ov = read_image_unicode(sample_path("屏幕截图 2026-12-10 121550.png"))
    img_combat = read_image_unicode(sample_path("屏幕截图 2026-12-10 123045.png"))

    # 1. 验证十字方向键亮白 vs 暗灰
    d1 = detect_dpad_passable(img_f1, hub.templates_dir)
    d2 = detect_dpad_passable(img_f2, hub.templates_dir)
    d5 = detect_dpad_passable(img_f5, hub.templates_dir)
    print(f"  [1] 房间1 D-pad: {d1} | 房间2: {d2} | 房间5: {d5} [PASS]")
    assert d1 == {"up": False, "down": False, "left": False, "right": False}
    assert d2 == {"up": True, "down": False, "left": True, "right": False}
    assert d5 == {"up": True, "down": True, "left": False, "right": True}

    # 2. 验证小地图绿边怪残怪校验
    mock_ctrl.set_image(img_mm_has)
    raw_has = tasker.post_task("TestMinimapReco").wait().get().nodes[0].recognition.raw_detail
    det_has = raw_has.get("best", {}).get("detail", raw_has)
    assert det_has["has_remaining"] is True and det_has["monster_count_est"] >= 4

    mock_ctrl.set_image(img_mm_clr)
    raw_clr = tasker.post_task("TestMinimapReco").wait().get().nodes[0].recognition.raw_detail
    det_clr = raw_clr.get("best", {}).get("detail", raw_clr)
    assert det_clr["has_remaining"] is False and det_clr["green_pixels"] == 0
    print(f"  [2] 小地图绿边怪残留检测: 有怪={det_has['has_remaining']}, 无怪={det_clr['has_remaining']} [PASS]")

    # 3. 验证房间 5 精准点击「镇守者」跳过地面「宝箱」
    hub.floor.navigator.reset(5)
    mock_ctrl.set_image(img_f5)
    mock_ctrl.clear_events()
    tasker.post_task("HandleNormalFloorExplore", {"HandleNormalFloorExplore": {"next": []}}).wait()
    # 进房间后第一步会先开小地图重定位（NAV-2），因此从全部点击里挑出「镇守者」标签那一次
    tag_clicks = [
        e for e in mock_ctrl.events if e.kind == "click" and 290 <= e.x <= 415 and 400 <= e.y <= 485
    ]
    assert tag_clicks, f"未点击「镇守者」标签: {[(e.kind, e.x, e.y) for e in mock_ctrl.events]}"
    clk = tag_clicks[0]
    print(f"  [3] 房间5 怪物 vs 地面宝箱过滤: 点击坐标=({clk.x}, {clk.y}) [PASS]")

    # 4. 验证以斯拉多行祝福下移 (+78px) 的进门双选项弹窗仍能 100% 选中下方活动卡并长按「长按进入」！
    img_ezra_modal = np.zeros_like(img_modal)
    img_ezra_modal[:500, :] = img_modal[:500, :]
    img_ezra_modal[578:1130, :] = img_modal[500:1052, :]  # 模拟多2行祝福整体下推 +78px (长按进入移至 y=1043~1072)
    img_ezra_modal[1130:, :] = img_modal[1130:, :]
    mock_ctrl.set_image(img_ezra_modal)
    mock_ctrl.after_long_press = img_f1
    mock_ctrl.clear_events()
    ok_m, _ = run_task_interruptible(
        tasker,
        hub,
        "SelectEventCardAndLongPress",
        {"SelectEventCardAndLongPress": {"next": []}},
    )
    has_card_clk = any(ev.kind == "click" and 360 <= ev.x <= 460 and 780 <= ev.y <= 920 for ev in mock_ctrl.events)
    has_enter_lp = any(
        ev.kind == "long_press" and 450 <= ev.x <= 660 and 1020 <= ev.y <= 1100 and ev.duration >= 1500
        for ev in mock_ctrl.events
    )
    print(
        f"  [4] 进门双选项 +78px 下移适配 (以斯拉场景): ok={ok_m}, "
        f"点击下方活动卡={has_card_clk}, 长按进入={has_enter_lp} [PASS]"
    )
    assert ok_m and has_card_clk and has_enter_lp

    # 5. 验证开机画面自检分类器 (大地图 / 雪地透色世界地图 guardrail_abort.png / 进门弹窗 / 纪念碑房间 / 战斗画面) + 防乱点护栏
    # 固定使用资源内的雪地世界地图样本，不依赖运行时现场截图 guardrail_abort.png（后者会被实机运行覆盖）
    img_wm_snow = read_image_unicode(hub.templates_dir / "sample_world_map_snow.png")
    wm_det = detect_world_map_ui(img_wm_snow, hub.templates_dir)
    assert wm_det["is_open"] is True and wm_det["x_score"] >= 0.90 and wm_det["locate_score"] >= 0.90, (
        f"雪地世界地图按钮识别异常: {wm_det}"
    )

    for tag, sample, expected_scr in [
        ("大地图", img_ov, "overworld"),
        ("雪地世界地图(guardrail_abort)", img_wm_snow, "world_map"),
        ("进门双选项", img_ezra_modal, "monument_modal"),
        ("纪念碑房间5", img_f5, "monument_room"),
        ("战斗界面", img_combat, "combat"),
    ]:
        mock_ctrl.set_image(sample)
        _, s_info = inspect_live_screen(tasker, mock_ctrl, hub)
        print(f"  [5] 开机画面自检 [{tag}] -> 识别为 {s_info['screen']}:{s_info['sub_state']} [PASS]")
        assert s_info["screen"] == expected_scr, f"{tag} 期望 {expected_scr}, 实际 {s_info}"

    assert is_clean_overworld_image(img_f5, hub.templates_dir) is False, "房间画面绝不可误判为大地图！"

    # 6. 回归断言 (P0 故障 2)：在「房间 1 OF 12」与「房间 5 OF 12」存在底部「物品」图标时，绝不可误触发战斗逃跑/堡垒识别！
    for r_tag, r_img in [("房间1(live_room1)", img_f1), ("房间5", img_f5), ("大地图", img_ov)]:
        mock_ctrl.set_image(r_img)
        j_reroll = tasker.post_task(
            "HandleCombatReroll",
            {"HandleCombatReroll": {"timeout": 400, "action": "DoNothing", "next": []}},
        ).wait()
        j_fight = tasker.post_task(
            "HandleCombatFight",
            {"HandleCombatFight": {"timeout": 400, "action": "DoNothing", "next": []}},
        ).wait()
        assert not j_reroll.succeeded and not j_fight.succeeded, (
            f"严重回归失败：{r_tag} 误触发了战斗识别器！"
        )
    print("  [6] 房间1 / 房间5 / 大地图「物品」图标零误触战斗识别回归测试 [PASS]")

    print("========== [TEST FLOOR & STARTUP DETECTOR] 全部断言通过！ ==========\n")
    return True


def run_test_boss(config: dict[str, Any]) -> bool:
    """单元测试：第 12 层直走向上、点击「最终头目」、长按「长按进入战斗」、通关点击「离开纪念碑」及状态持久化。"""
    print("\n========== [TEST BOSS] 第 12 层最终头目专属流程与状态持久化测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)

    img_b_start = read_image_unicode(sample_path("屏幕截图 2026-12-10 124157.png"))
    img_b_tag = read_image_unicode(sample_path("屏幕截图 2026-12-10 124400.png"))
    img_b_conf = read_image_unicode(sample_path("屏幕截图 2026-12-10 124528.png"))
    img_b_done = read_image_unicode(sample_path("屏幕截图 2026-12-10 124544.png"))

    mock_ctrl.set_image(img_b_start)
    mock_ctrl.clear_events()
    tasker.post_task("TestBossSingleStep").wait()
    e1 = mock_ctrl.events[0]
    print(f"  [1] 房间 12 OF 12 起点: 动作={e1.kind} @ ({e1.x}, {e1.y}) (方向键↑) [PASS]")
    assert e1.kind == "click" and abs(e1.x - 176) <= 15 and abs(e1.y - 991) <= 15

    mock_ctrl.set_image_sequence([img_b_tag, img_b_tag, img_b_conf])
    mock_ctrl.clear_events()
    tasker.post_task("TestBossSingleStep").wait()
    has_tag_click = any(ev.kind == "click" and 300 <= ev.x <= 480 and 140 <= ev.y <= 230 for ev in mock_ctrl.events)
    has_lp = any(ev.kind == "long_press" and ev.duration >= 1200 for ev in mock_ctrl.events)
    print(f"  [2] 发现「最终头目」-> 点击黑框({has_tag_click}) + 长按进入战斗({has_lp}) [PASS]")
    assert has_tag_click and has_lp

    mock_ctrl.set_image(img_b_conf)
    mock_ctrl.clear_events()
    tasker.post_task("TestBossSingleStep").wait()
    lp_ev = mock_ctrl.events[0]
    print(
        f"  [3] 头目确认页 LongPress: kind={lp_ev.kind}, pos=({lp_ev.x},{lp_ev.y}), "
        f"duration={lp_ev.duration}ms [PASS]"
    )
    assert lp_ev.kind == "long_press" and lp_ev.duration >= 1200

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_sm = StateManager(tmpdir, cooldown_seconds=3600)
        tmp_sm.record_monument_opened("瓦肯纪念碑", timestamp=time.time() - 120)
        p1 = tmp_sm.pick_unused_path()
        tmp_sm.mark_path_used(p1, "瓦肯纪念碑")
        p2 = tmp_sm.pick_unused_path()
        tmp_sm.mark_path_used(p2, "以斯拉纪念碑")
        assert p1 != p2

        for jf in (tmp_sm.timers_path, tmp_sm.round_path):
            raw_bytes = jf.read_bytes()
            assert not raw_bytes.startswith(b"\xef\xbb\xbf")

        reloaded = StateManager(tmpdir, cooldown_seconds=3600)
        rem_cd = reloaded.get_remaining_cooldown("瓦肯纪念碑")
        p3 = reloaded.pick_unused_path()
        assert 3400 <= rem_cd <= 3500 and p3 not in (p1, p2)
        print(
            f"  [4] UTF-8 无 BOM 与重启恢复验证: 已用路线={[p1, p2]} -> 下次分配={p3}, "
            f"剩余冷却={int(rem_cd)}s [PASS]"
        )

    mock_ctrl.set_image(img_b_done)
    mock_ctrl.clear_events()
    tasker.post_task("TestBossSingleStep").wait()
    lv = mock_ctrl.events[0]
    print(f"  [5] 纪念碑攻略完成页: 点击「离开纪念碑」@ ({lv.x}, {lv.y}) [PASS]")
    assert lv.kind == "click" and 240 <= lv.x <= 490 and 690 <= lv.y <= 785

    print("========== [TEST BOSS] 全部断言通过！ ==========\n")
    return True


def run_test_press_confirm(config: dict[str, Any]) -> bool:
    """单元测试（P0 三缺陷回归）：绿色「门之守护者」通用长按进战确认页、ScreenGuard 关卡内不静默退出、
    以及已进塔但停在「房间 2 OF 12」时仍能记录计时器并点「离开」返回大地图。
    """
    print("\n========== [TEST PRESS-TO-FIGHT & ENTRY FLOOR] 通用进战确认页 / 任意层进塔回归测试 ==========")
    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)

    img_guardian = read_image_unicode(sample_path("屏幕截图 2026-12-10 233429.png"))
    img_room2 = read_image_unicode(sample_path("屏幕截图 2026-12-10 233423.png"))

    # [1] 绿色「长按进入战斗」确认页必须被认作纪念碑关卡内部，而不是大地图进门双选项弹窗
    mock_ctrl.set_image(img_guardian)
    _, g_info = inspect_live_screen(tasker, mock_ctrl, hub)
    print(f"  [1] 门之守护者(绿色长按进入战斗) 画面自检 -> {g_info['screen']}:{g_info['sub_state']} [PASS]")
    assert g_info["screen"] == "monument_room" and g_info["sub_state"] == "press_to_fight", g_info

    # [2] ScreenGuard 在关卡内部必须明确返回 in_level 并打印原因，绝不静默退出进程
    guard_state = recover_to_clean_overworld(tasker, mock_ctrl, hub)
    print(f"  [2] ScreenGuard 关卡内保护: 返回状态={guard_state}（不静默退出）[PASS]")
    assert guard_state == "in_level", guard_state

    # [3] 通用确认页长按进战：不绑死按钮颜色，长按 >= 1600ms（与 12 层红色头目按钮同款）
    mock_ctrl.set_image(img_guardian)
    mock_ctrl.clear_events()
    job = tasker.post_task("TestPressToFightConfirm").wait()
    lp_events = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert job.succeeded and len(lp_events) == 1, f"未触发唯一长按进战动作: {mock_ctrl.events}"
    lp = lp_events[0]
    print(f"  [3] 通用确认页长按进战: pos=({lp.x},{lp.y}), duration={lp.duration}ms [PASS]")
    assert 470 <= lp.x <= 600 and 500 <= lp.y <= 600 and lp.duration >= 1600, lp

    # [4] 已进塔但停在「房间 2 OF 12」：必须记录计时器并点左上「离开」返回大地图
    mock_ctrl.set_image(img_room2)
    mock_ctrl.clear_events()
    with tempfile.TemporaryDirectory() as tmpdir:
        hub.state = StateManager(
            tmpdir,
            cooldown_seconds=hub.cooldown_seconds,
            monument_order=hub.monument_order,
            four_paths=hub.four_paths,
        )
        hub.session.target_monument_to_open = hub.monument_order[0]
        overworld = read_image_unicode(sample_path("屏幕截图 2026-12-10 121550.png"))
        confirm = read_image_unicode(sample_path("sample_leave_confirm.png"))
        floors = []
        def on_leave(x, y):
            floors.append(hub.floor.last_floor_num)
            return confirm if x < 100 else overworld
        mock_ctrl.on_click_hook = on_leave
        job4 = tasker.post_task("TestEntryRoomAnyFloor").wait()
        mock_ctrl.on_click_hook = None
        clicks = [ev for ev in mock_ctrl.events if ev.kind == "click"]
        remaining = hub.state.get_remaining_cooldown(hub.monument_order[0])
        entered_floor = floors[0]
        assert hub.floor.last_floor_num == 0 and len(clicks) == 2
        assert job4.succeeded, "「房间 2 OF 12」进塔识别节点执行失败"
        assert entered_floor == 2, f"楼层解析异常: {entered_floor}"
        assert clicks and abs(clicks[0].x - 53) <= 8 and abs(clicks[0].y - 148) <= 8, f"未点击左上「离开」: {clicks}"
        assert 3400 <= remaining <= 3600, f"未能记录 1 小时冷却计时器: remaining={remaining}"
    print(
        f"  [4] 房间 2 OF 12 进塔: 记录楼层={entered_floor}, 冷却剩余={int(remaining)}s, "
        f"点击「离开」=({clicks[0].x},{clicks[0].y}) [PASS]"
    )

    # [5] 「击倒头目!」守卫战战利品结算页（镇守者打完必经页）必须能点绿色「继续」回到房间
    loot_path = sample_path_opt("sample_boss_loot.png")
    if loot_path is not None:
        img_loot = read_image_unicode(loot_path)
        mock_ctrl.set_image(img_loot)
        _, loot_info = inspect_live_screen(tasker, mock_ctrl, hub)
        assert loot_info["screen"] == "combat" and loot_info["sub_state"] == "victory", (
            f"「击倒头目!」结算页自检分类异常，主循环会把它当 unknown 熔断退出: {loot_info}"
        )
        mock_ctrl.clear_events()
        job5 = tasker.post_task("TestCombatSingleStep").wait()
        cont = [ev for ev in mock_ctrl.events if ev.kind == "click"]
        assert job5.succeeded and cont, "「击倒头目!」战利品结算页未被识别，会导致守卫战打完卡死"
        print(f"  [5] 击倒头目战利品结算页: 点击绿色「继续」=({cont[-1].x},{cont[-1].y}) [PASS]")
        assert 240 <= cont[-1].x <= 480 and 1100 <= cont[-1].y <= 1210, cont[-1]
    else:
        print(f"  [5] 跳过「击倒头目!」战利品结算页断言：缺少样本 {loot_path}")

    # [6] 怪物名占两行时「胜利!」标题下移到 y≈235 的结算页，也必须能点继续（否则打完卡死）
    vic_low = sample_path_opt("sample_victory_low.png")
    if vic_low is not None:
        mock_ctrl.set_image(read_image_unicode(vic_low))
        mock_ctrl.clear_events()
        job6 = tasker.post_task("TestCombatSingleStep").wait()
        clicks6 = [ev for ev in mock_ctrl.events if ev.kind == "click"]
        assert job6.succeeded and clicks6, "低位置「胜利!」结算页未被识别，会导致战斗打完卡死"
        print(f"  [6] 低位置「胜利!」结算页: 点击「继续」=({clicks6[-1].x},{clicks6[-1].y}) [PASS]")
    else:
        print(f"  [6] 跳过低位置「胜利!」断言：缺少样本 {vic_low}")

    vic_perseus = sample_path_opt("sample_victory_perseus.png")
    if vic_perseus is not None:
        mock_ctrl.set_image(read_image_unicode(vic_perseus))
        mock_ctrl.clear_events()
        job7 = tasker.post_task("TestCombatSingleStep").wait()
        clicks7 = [ev for ev in mock_ctrl.events if ev.kind == "click"]
        assert job7.succeeded and clicks7, "y≈385「获得战利品:」低位胜利结算页未被识别"
        print(f"  [7] y≈385 低位战利品「胜利!」结算页: 点击「继续」=({clicks7[-1].x},{clicks7[-1].y}) [PASS]")

    vic_anguish = sample_path_opt("sample_victory_anguish_gear.png")
    if vic_anguish is not None:
        mock_ctrl.set_image(read_image_unicode(vic_anguish))
        _, ang_info = inspect_live_screen(tasker, mock_ctrl, hub)
        assert ang_info["screen"] == "combat" and ang_info["sub_state"] == "victory", ang_info
        mock_ctrl.clear_events()
        job8 = tasker.post_task("TestCombatSingleStep").wait()
        clicks8 = [ev for ev in mock_ctrl.events if ev.kind == "click"]
        assert job8.succeeded and clicks8, "「已获苦难装备!」战利品结算页未被识别"
        print(f"  [8] 「已获苦难装备!」稀有掉落结算页: 点击「继续」=({clicks8[-1].x},{clicks8[-1].y}) [PASS]")

    print("========== [TEST PRESS-TO-FIGHT & ENTRY FLOOR] 全部断言通过！ ==========\n")
    return True

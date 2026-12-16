"""自检调度。"""
from __future__ import annotations

import os
from tests.combat_rooms import (
    run_test_boss,
    run_test_chest,
    run_test_combat,
    run_test_floor,
    run_test_press_confirm,
)
from tests.entry import run_test_008, run_test_009, run_test_010, run_test_012
from tests.guardrails import run_test_004, run_test_fix11_speed
from tests.navigation import run_test_nav, run_test_platform_graph
from tests.regressions import run_test_013
from tests.settlement import run_settlement


def run_test_gui() -> None:
    """桌面 GUI 薄壳自检（013）：接口契约 / 配置隔离 / 子进程启停 / 关窗无心跳清理。

    由桌面客户端发起的 --test-all 会带 MAA_GUI_CHILD=1，此时跳过本轮以免自检递归拉起自己。
    """
    if os.environ.get("MAA_GUI_CHILD") == "1":
        print("\n[GUI] 当前自检由桌面客户端发起，跳过 GUI 薄壳自检（避免递归）。")
        return
    from gui.test_gui import run_gui_selftest

    assert run_gui_selftest() == 0, "GUI 薄壳自检未通过，详见上方 FAIL 项"


def run_selected(args, config):
    ran_any_test = False
    if args.test_combat or args.test_all:
        run_test_combat(config)
        ran_any_test = True
    if args.test_floor or args.test_all:
        run_test_floor(config)
        ran_any_test = True
    if args.test_chest or args.test_all:
        run_test_chest(config)
        ran_any_test = True
    if args.test_boss or args.test_all:
        run_test_boss(config)
        ran_any_test = True
    if args.test_confirm or args.test_all:
        run_test_press_confirm(config)
        ran_any_test = True
    if args.test_nav or args.test_all:
        run_test_nav(config)
        ran_any_test = True
    if args.test_platform or args.test_all:
        run_test_platform_graph(config)
        ran_any_test = True
    if args.test_fix11 or args.test_all:
        run_test_fix11_speed(config)
        ran_any_test = True
    if args.test_004 or args.test_all:
        run_test_004(config)
        ran_any_test = True
    if args.test_008 or args.test_all:
        run_test_008(config)
        ran_any_test = True
    if args.test_009 or args.test_all:
        run_test_009(config)
        ran_any_test = True
    if args.test_010 or args.test_all:
        run_test_010(config)
        ran_any_test = True
    if args.test_012 or args.test_all:
        run_test_012(config)
        ran_any_test = True
    if args.test_013 or args.test_all:
        run_test_013(config)
        run_settlement(config)
        from tests.monument_guard import run_guard_tests
        run_guard_tests(config)
        ran_any_test = True
    if args.test_raid or args.test_all:
        from tests.local_raid import run_local_raid
        run_local_raid()
        from tests.raid_guard import run_raid_guard
        run_raid_guard()
        from tests.run_plan import run_plans
        run_plans()
        from tests.supervision import run_supervision_tests
        run_supervision_tests()
        ran_any_test = True
    if args.test_all:
        from tests.regular import run_regular
        run_regular()
    if args.test_gui or args.test_all:
        run_test_gui()
        ran_any_test = True
    return ran_any_test

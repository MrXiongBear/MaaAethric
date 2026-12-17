"""《Hero of Aethric》活动纪念碑 MaaFramework 全自动挂机主入口。

支持模式：
1. 无人值守全自动 7 阶段挂机循环（含开机画面自检断点续打、防乱点护栏、Ctrl+C 与 STOP.txt 即时中断）：
   python main.py
   python main.py --reset-state
2. 受控单步实机验证（不进死循环，仅完成当前单碑开启或当前房间单步接管后安全退出）：
   python main.py --open-once 以斯拉纪念碑
3. 单模块实机/离线截图单元测试（走完整 MaaFramework Pipeline + Custom Recognition/Action 引擎）：
   python main.py --test-combat
   python main.py --test-floor
   python main.py --test-chest
   python main.py --test-boss
   python main.py --test-gui
   python main.py --test-all
4. 实机连接与实时画面探测：
   python main.py --probe-live
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from typing import Any, Optional
from custom.engine import (
    BASE_DIR,
    GracefulStopRequested,
    PROJECT_ROOT,
    build_maa_engine,
    check_stop_signal,
    classify_empty_round,
    inspect_live_screen,
    interruptible_sleep,
    load_config,
    ocr_screen_items,
    recover_to_clean_overworld,
    run_task_interruptible,
)
from custom.modes import DEFAULT_MODE, LOCAL_RAID, list_modes, load_mode
from custom.monument_entry import CARD_SELECT_RETRY_OFFSET_PX
from custom.monument_guard import GuardError, MonumentGuard
from custom.supervisor import STALLED, finish, pulse, recovering, run_id, run_supervised
from custom.runtime import RuntimeHub
from custom.screen_state import exit_monument_room_or_abort, is_wrong_monument_mode
from custom.vision_utils import imwrite_utf8, save_image_unicode


def run_probe_live(config: dict[str, Any]) -> bool:
    """实机连接 MuMu 12 探测：打印 ADB 端口、分辨率、开机画面自检分类、实时截屏 OCR 与状态摘要。"""
    print("\n========== [PROBE LIVE] MuMu 12 实机连接与画面自检 ==========")
    _, ctrl, tasker, hub = build_maa_engine(config, controller=None)
    img, info = inspect_live_screen(tasker, ctrl, hub)
    raw_res = ctrl.resolution
    out_file = PROJECT_ROOT / "logs" / "smoke" / "probe_live_720p.png"
    imwrite_utf8(out_file, img)

    print(f"  设备原始分辨率: {raw_res[0]}x{raw_res[1]}")
    print(f"  MaaFramework 720p 标准帧尺寸: {img.shape[1]}x{img.shape[0]}")
    print(f"  实时画面自检结果: screen={info['screen']}, sub_state={info['sub_state']}, floor={info['floor']}")
    print(f"  实时截屏已落盘: {out_file}")
    print(f"  当前画面 OCR 词条 ({len(info['texts'])} 条): {info['texts']}")
    print(f"  当前轮次状态 (round_state.json): {json.dumps(hub.state.round_state, ensure_ascii=False)}")
    print(f"  当前计时器状态: {hub.state.format_cooldown_line()}")
    print("========== [PROBE LIVE] 实机校验通过！ ==========\n")
    return True


def prepare_monument(tasker, ctrl, hub, info):
    """从地图开碑或接管日常槽位前核对职业并关闭副本显示。塔内续打先等回图。"""
    if hub.session.summoner_verified or info["screen"] in ("combat", "monument_room"):
        return info
    if info["screen"] != "overworld":
        result = recover_to_clean_overworld(tasker, ctrl, hub)
        if result == "in_level":
            return inspect_live_screen(tasker, ctrl, hub)[1]
        if result != "overworld":
            if hub.session.fatal_reason:
                raise GracefulStopRequested(hub.session.fatal_reason)
            raise GuardError("检查召唤师前未回到大地图")
    MonumentGuard(ctrl, hub, lambda im: ocr_screen_items(tasker, hub, im)).ensure_summoner()
    # 从日常弹窗启动的会话仍优先续打，由日常节点重新打开槽位。
    if info["screen"] == "daily_modal":
        return info
    return dict(info, screen="overworld", sub_state="", floor=None)


def run_open_once_controlled(config: dict[str, Any], target_monument: str) -> int:
    """受控单步实机验证（不开启无人值守死循环）：
    - 若当前已在战斗或纪念碑房间内：演示开机自检接管单步/单层后安全停止；
    - 若当前在大地图：只执行「寻路至指定纪念碑 -> 打开进门双选项 -> 选中下方活动卡 -> 长按进入看到房间 1 OF 12 -> 点离开回到大地图」即刻安全退出。
    """
    print(f"\n========== [CONTROLLED VERIFY] 受控单步实机验证 (目标={target_monument}) ==========")
    _, ctrl, tasker, hub = build_maa_engine(config, controller=None)
    img, info = inspect_live_screen(tasker, ctrl, hub)
    info = prepare_monument(tasker, ctrl, hub, info)
    print(f"[Startup Detector] 当前画面自检: screen={info['screen']}, sub_state={info['sub_state']}, floor={info['floor']}")

    if info["screen"] in ("combat", "monument_room"):
        print("[Controlled Verify] 检测到角色已在纪念碑关卡/战斗中，执行断点续打接管单步验证...")
        if info["sub_state"] == "minimap_open":
            ctrl.post_click(360, 1185).wait()
            interruptible_sleep(0.8, hub, tasker)
        # 覆写 ClearActiveMonument 各分支只执行 1 步即停，用于受控安全验收
        one_step_override = {
            node_name: {"next": []}
            for node_name in (
                "HandleMonumentComplete",
                "HandleCombatDefeat",
                "HandleCombatVictory",
                "HandleCombatReroll",
                "HandleCombatFight",
                "HandlePressToFightConfirm",
                "HandleRoomCompleteModal",
                "HandleChestSelection",
                "HandleBossConfirmModal",
                "HandleFloor1ChoosePath",
                "HandleFloor12Boss",
                "HandleNormalFloorExplore",
            )
        }
        ok, _ = run_task_interruptible(tasker, hub, "ClearActiveMonument", one_step_override)
        after_img, after_info = inspect_live_screen(tasker, ctrl, hub)
        out_p = PROJECT_ROOT / "logs" / "smoke" / "controlled_resume_verify.png"
        imwrite_utf8(out_p, after_img)
        print(f"[Controlled Verify] 断点接管单步结果: ok={ok}, 接管后画面={after_info['screen']}:{after_info['sub_state']}, 截图={out_p}")
        return 0 if ok else 1

    if info["screen"] != "overworld":
        guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
        if guard_state != "overworld":
            reason = {
                "in_level": "开机自检发现角色已进入纪念碑关卡内部（请改用断点续打验证）",
                "failed": "连续多次点击关闭仍无法退回干净大地图（防乱点熔断）",
            }.get(guard_state, guard_state)
            print(f"[Controlled Verify] 单碑开启前置条件不满足：{reason}，已安全中止（未做任何盲目点击）。")
            return 1

    hub.session.target_monument_to_open = target_monument
    print(f"[Controlled Verify] 开始单碑开启闭环: {target_monument} (只开不打，确认房间 1 OF {hub.expected_floors} 后立刻点离开回大地图并停机)...")
    ok, _ = run_task_interruptible(tasker, hub, "OpenSingleMonument")
    from custom.vision_utils import save_image_unicode as _save_u

    end_img, end_info = inspect_live_screen(tasker, ctrl, hub)
    out_p = PROJECT_ROOT / "logs" / "smoke" / "controlled_open_once_end.png"
    _save_u(out_p, end_img)
    print(
        f"[Controlled Verify] 单碑开启闭环结束: succeeded={ok}, "
        f"最终画面={end_info['screen']}:{end_info['sub_state']}, "
        f"计时器={hub.state.format_cooldown_line()}, 截图={out_p}"
    )
    return 0 if ok else 1


def run_clear_once_controlled(config: dict[str, Any], target_monument: str) -> int:
    """受控单座纪念碑完整实机通关验收（打通末层头目并点击「离开纪念碑」回到大地图后立即退出，零后台残留）：
    - 若开机已在关卡或战斗内：直接断点续打至末层通关回大地图；
    - 若开机在大地图：优先进入日常活动已有槽位，否则直接进入指定纪念碑并一口气打通至末层离塔。
    """
    print(f"\n========== [CLEAR ONCE] 受控单座纪念碑实机通关至末层离塔 (目标={target_monument}) ==========")
    _, ctrl, tasker, hub = build_maa_engine(config, controller=None)
    t_start = time.time()
    img, info = inspect_live_screen(tasker, ctrl, hub)
    info = prepare_monument(tasker, ctrl, hub, info)
    hub.state.begin_session(resume_active=info["screen"] in ("combat", "monument_room"),
                            lifetime_s=hub.monument_lifetime_s)
    print(f"[Startup Detector] 当前画面自检: screen={info['screen']}, sub_state={info['sub_state']}, floor={info['floor']}")

    if info["screen"] not in ("combat", "monument_room"):
        if info["screen"] != "overworld" and info["screen"] != "daily_modal":
            guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
            if guard_state == "failed":
                print("[ClearOnce] 无法退回干净大地图，安全中止。")
                return 1
        _, info = inspect_live_screen(tasker, ctrl, hub)
        if info["screen"] not in ("combat", "monument_room"):
            # 1. 先检查是否有未完成的日常活动槽位可续打
            ok_slot, _ = run_task_interruptible(tasker, hub, "EnterDailyActivitySlot")
            if ok_slot:
                # 槽位点击「继续」后必须真的进到关卡内，否则视为没进去，改走世界地图直开，避免空转/误判通关
                _, slot_info = inspect_live_screen(tasker, ctrl, hub)
                ok_slot = slot_info["screen"] in ("combat", "monument_room")
            if not ok_slot:
                if recover_to_clean_overworld(tasker, ctrl, hub) != "overworld":
                    print("[ClearOnce] 未能确认干净大地图，取消开碑。")
                    return 1
                hub.session.target_monument_to_open = target_monument
                print(f"[ClearOnce] 日常活动无待续槽位，直接开启并进入 {target_monument} 连续攻略至末层...")
                enter_override = {
                    "ConfirmEnteredRoomAndLeave": {
                        "action": "DoNothing",
                        "next": [],
                    }
                }
                ok_open, _ = run_task_interruptible(tasker, hub, "OpenSingleMonument", enter_override)
                if not ok_open:
                    print(f"[ClearOnce] 未能开启并进入 {target_monument}，安全退出。")
                    return 1
                hub.state.record_monument_opened(target_monument)
                hub.state.set_current_monument(target_monument)

    hub.state.set_phase("clearing")
    # 2. 循环驱动 ClearActiveMonument 直至点击「离开纪念碑」回到大地图（总挂钟保护 35 分钟）
    # 实机 1~12 层约 19~21 分钟（008 实测 94s/层），留足余量避免正常一轮被熔断误判为失败
    max_wall_sec = 35 * 60
    stall_rounds = 0
    entered_level = False
    overworld_rounds = 0
    while (time.time() - t_start) < max_wall_sec:
        check_stop_signal(hub, tasker)
        cur_img, cur_info = inspect_live_screen(tasker, ctrl, hub)
        if cur_info["screen"] in ("combat", "monument_room"):
            floor = cur_info.get("floor") or (0, 0)
            if is_wrong_monument_mode(floor[1], hub.expected_floors):
                print(f"[ClearOnce] 总层数 {floor[1]} 与当前模式不符，退塔并停止。")
                exit_monument_room_or_abort(ctrl, hub, ocr_items=lambda im: ocr_screen_items(tasker, hub, im))
                return 1
            entered_level = True
            overworld_rounds = 0
        # 必须先真正进过关卡，才允许把「回到大地图」当成通关，防止没进去就宣告通关
        if cur_info["screen"] == "overworld" and entered_level:
            if hub.session.defeated or not hub.session.completed:
                print("[ClearOnce] 已返回地图，但没有末层通关记录，不计为成功。")
                return 1
            out_p = PROJECT_ROOT / "logs" / "smoke" / "live_clear_12f_complete_overworld.png"
            save_image_unicode(out_p, cur_img)
            total_sec = time.time() - t_start
            print(
                f"\n[ClearOnce] >>> 实机通关完成！角色已点击「离开纪念碑」安全回到大地图 "
                f"(screen={cur_info['screen']}:{cur_info['sub_state']}, 总耗时={total_sec:.1f}s) <<<"
            )
            print(f"[ClearOnce] 通关后大地图截图已落盘: {out_p}")
            return 0
        if cur_info["screen"] == "overworld" and not entered_level:
            overworld_rounds += 1
            if overworld_rounds >= 3:
                print(
                    f"[ClearOnce] 连续 {overworld_rounds} 轮停在大地图、从未进入关卡，"
                    f"判定本次没进去，安全中止（不宣告通关）。"
                )
                return 1

        if cur_info["sub_state"] == "minimap_open":
            ctrl.post_click(360, 1185).wait()
            interruptible_sleep(0.85, hub, tasker)

        ok_clear, _ = run_task_interruptible(tasker, hub, "ClearActiveMonument")
        # 卡死可见化：连续多轮「无任何节点命中」时打印画面自检与 OCR 摘要并落盘现场图
        if ok_clear:
            stall_rounds = 0
        else:
            stall_rounds += 1
            if stall_rounds >= 3:
                diag_img, diag_info = inspect_live_screen(tasker, ctrl, hub)
                diag_p = PROJECT_ROOT / "logs" / "smoke" / "live_clear_once_stall.png"
                save_image_unicode(diag_p, diag_img)
                print(
                    f"[ClearOnce][Stall] 连续 {stall_rounds} 轮 ClearActiveMonument 无节点命中："
                    f"screen={diag_info['screen']}:{diag_info['sub_state']} floor={diag_info['floor']} "
                    f"texts={diag_info['texts'][:8]} 现场图={diag_p}"
                )
        interruptible_sleep(0.8, hub, tasker)

    print("[ClearOnce] 超过 35 分钟挂钟保护上限，主动停止进程。")
    return 1


# ==================== 7 阶段全自动无人值守主循环 ====================


def print_state_banner(hub: RuntimeHub) -> None:
    rs = hub.state.round_state
    print("--------------------------------------------------------------")
    print(
        f"[State] round_id={rs.get('round_id')} | phase={rs.get('phase')} | "
        f"opened={rs.get('opened_monuments')} | completed={rs.get('completed_monuments')} | "
        f"failed={rs.get('failed_monuments')} | used_paths={rs.get('used_paths')}"
    )
    print(f"[Timers] {hub.state.format_cooldown_line()}")
    print("--------------------------------------------------------------")


def sanitize_stale_round_state_on_overworld(hub: RuntimeHub) -> None:
    """当启动确认处于大地图时，自动修复因上次异常退出残留的空/过期 round_state，防止一启动就跳过 Phase 1。"""
    rs = hub.state.round_state
    phase = rs.get("phase", "opening")
    opened = rs.get("opened_monuments", [])
    updated_str = rs.get("updated_at", "")

    is_expired = False
    if updated_str:
        try:
            dt = datetime.fromisoformat(updated_str)
            # 纪念碑存在时长最多 2 小时 (7200s)，超时旧轮次必然已失效
            if (datetime.now() - dt).total_seconds() > 7200:
                is_expired = True
        except Exception:
            pass

    if is_expired:
        print(f"[State] 检测到上次轮次状态 ({updated_str}) 已超过 2 小时有效期，自动重置为新一轮 opening！")
        hub.state.start_new_round()
    elif phase in ("clearing", "cooldown") and not opened:
        print(f"[State] 检测到残留 phase={phase} 但本轮 opened_monuments 为空，自动重置回 Phase 1 (opening)！")
        hub.state.set_phase("opening")


def run_unattended_loop(config: dict[str, Any], reset_state: bool = False, one_round: bool = False) -> str:
    """执行完整 7 阶段《Hero of Aethric》活动纪念碑无人值守挂机闭环。

    所有退出路径都必须返回一句中文停机原因（由 main 统一打印），杜绝进程无声退出。
    """
    _, ctrl, tasker, hub = build_maa_engine(config, controller=None, quiet_stdout=True)

    if hub.stop_file.exists():
        print(f"[Notice] 启动前发现根目录存在 {hub.stop_file}，请先删除该文件后再启动（或用于测试停机）。")
        return f"根目录存在停机文件 {hub.stop_file}，未启动挂机循环"

    if reset_state:
        print("[State] 收到 --reset-state 参数，已重置本轮 round_state.json 为全新 Phase 1！")
        hub.state.start_new_round()
    # 每次新起 bot 进程 = 新一次挂机会话：轮次从「第 1 轮」重新计数、本次通关次数清零。
    # 冷却计时器（monument_timers.json）与历史累计通关次数保持不变，重启不丢真实冷却。
    _, boot_info = inspect_live_screen(tasker, ctrl, hub)
    boot_info = prepare_monument(tasker, ctrl, hub, boot_info)
    boot_scr = boot_info["screen"]
    boot_floor = boot_info.get("floor") or (0, 0)
    wrong_mode = is_wrong_monument_mode(boot_floor[1], hub.expected_floors)
    restricted = bool(hub.state.entry_limit or hub.state.round_limit or hub.state.preferred_paths or
                      hub.monument_order != config["mode"]["monument_order"])
    if restricted and boot_scr in ("combat", "monument_room") and (
            wrong_mode or hub.state.round_state.get("current_monument") not in hub.monument_order):
        return "当前关卡未确认属于已选纪念碑，请回地图再启动"
    resumed = recovering() and hub.state.round_state.get("run_id") == run_id()
    if resumed:
        print("[托管] 恢复同一任务，沿用已进场次数、路线、战败与通关记录")
        if hub.state.round_state.get("current_monument") and boot_scr == "overworld":
            hub.state.set_phase("clearing")
    else:
        hub.state.begin_session(
            resume_active=boot_scr in ("combat", "monument_room") and not wrong_mode,
            lifetime_s=hub.monument_lifetime_s,
        )
        if run_id():
            hub.state.round_state["run_id"] = run_id()
            hub.state.save_round_state()
    pulse("已确认起始画面")

    print("==============================================================")
    print(" 《Hero of Aethric》纪念碑全自动脚本已启动 (MaaFramework)")
    print(f" 模式 {hub.expected_floors} 层 · {'全部打' if hub.clear_policy == 'all_monsters' else '只打活动怪'}")
    print(f" 纪念碑顺序: {hub.monument_order}")
    print(f" 召唤物下限: {hub.min_summons} (最大重随 {hub.max_rerolls} 次)")
    print(f" 宝箱优先级: {' > '.join(hub.chest_priority)} > 中间兜底")
    print(" 紧急停机方式: 按下 Ctrl+C (0.2s 响应) 或在根目录新建 STOP.txt")
    print_state_banner(hub)

    # ---------- 开机画面自检与断点续打 (Startup Screen Detector) ----------
    print(
        f"[Startup Detector] 开机画面识别结果: screen={boot_scr}, "
        f"sub_state={boot_info['sub_state']}, floor={boot_info['floor']}"
    )

    if boot_scr in ("combat", "monument_room"):
        current = hub.state.round_state.get("current_monument")
        if restricted and current not in hub.monument_order:
            return "未确认续打的纪念碑，已停止"
        hub.state.count_entry(current)
        print("[Startup Detector] >>> 角色已在纪念碑关卡/战斗画面内！立即启动断点续打接管当前纪念碑 <<<")
        if boot_info["sub_state"] == "minimap_open":
            ctrl.post_click(360, 1185).wait()
            interruptible_sleep(0.85, hub, tasker)
        if wrong_mode or boot_info["sub_state"] == "leave_confirm":
            print("[Startup Detector] 检测到其他模式或退塔确认框，先核实退出结果。")
            if not exit_monument_room_or_abort(ctrl, hub, ocr_items=lambda im: ocr_screen_items(tasker, hub, im)):
                return hub.session.fatal_reason
            hub.state.set_current_monument(None)
        else:
            run_task_interruptible(tasker, hub, "ClearActiveMonument")
            if hub.session.fatal_reason:
                return hub.session.fatal_reason
        # 当前纪念碑打完退回大地图后，优先进入 Phase 2 检查日常活动槽位是否还有剩余未打纪念碑
        guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
        if guard_state != "overworld":
            if guard_state == "in_level":
                print("[Startup Detector] 断点续打后仍停留在关卡内部，改由 Phase 2 继续接管。")
            else:
                return "开机断点续打后连续多次点击关闭仍无法退回干净大地图（防乱点熔断）"
        hub.state.set_phase("clearing")
    elif boot_scr == "daily_modal":
        print("[Startup Detector] 检测到当前已打开「日常活动」槽位弹窗，直接切入 Phase 2 接管！")
        hub.state.set_phase("clearing")
    else:
        if boot_scr != "overworld":
            guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
            if guard_state == "failed":
                return "开机自检画面非大地图且连续多次点击关闭仍无法退回干净大地图（防乱点熔断）"
            if guard_state == "in_level":
                print("[Startup Detector] 遮挡页关闭过程中角色已进入关卡内部，转入断点续打。")
                hub.state.set_phase("clearing")
        if not resumed:
            sanitize_stale_round_state_on_overworld(hub)

    empty_round_streak = 0
    missing_checks = 0
    # ITEM-007：13 层纪念碑变体下楼层号 OCR 不稳时，ClearActiveMonument 会在「已在内部」
    # 分支里快速返回而不推进（实测空转 2 小时），用连续快速返回次数做卡死熔断
    fast_return_streak = 0
    # 退塔二次确认框的 OCR 兜底：模板 leave_confirm_yes.png 漏检时靠它找「确认」按钮
    ocr_fn = lambda im: ocr_screen_items(tasker, hub, im)  # noqa: E731

    def leave_room_or_stop() -> Optional[str]:
        """退塔；失败则返回停机原因（调用方直接 return 它），成功返回 None。"""
        if exit_monument_room_or_abort(ctrl, hub, ocr_items=ocr_fn):
            return None
        return hub.session.fatal_reason

    while True:
        check_stop_signal(hub, tasker)
        if one_round and hub.state.round_state["session_round"] > 1:
            return "已切到第 2 轮，按单轮限制停止，未开启新碑"
        if hub.session.fatal_reason:
            return hub.session.fatal_reason
        opened_before = len(hub.state.round_state.get("opened_monuments", []))
        opened_this_round = 0
        entered_slots_this_round = 0

        # ---------- 阶段 1：麦若普斯大地图跑图全开 4 座纪念碑 ----------
        if hub.state.round_state.get("phase") == "opening":
            opened_set = set(hub.state.round_state.get("opened_monuments", []))
            for m_name in hub.monument_order:
                check_stop_signal(hub, tasker)
                if hub.state.at_limit():
                    break
                if m_name in opened_set or hub.state.is_monument_done_or_skipped(m_name):
                    continue

                # 每次跑图前执行防乱点界面确认
                guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
                if guard_state == "failed":
                    return f"Phase 1 前往 {m_name} 前连续多次点击关闭仍无法退回干净大地图（防乱点熔断）"
                if guard_state == "in_level":
                    print(
                        f"[Phase 1] 画面已在某座纪念碑关卡内部（当前目标 {m_name}），"
                        f"跳过跑图开启，直接转入 Phase 2 断点续打！"
                    )
                    break

                rem = hub.state.get_remaining_cooldown(m_name)
                if rem > 0:
                    # 一座还在冷却就把整轮卡在原地（实测白等 25 分钟，期间别的碑明明能打）。
                    # 改为本轮跳过，交给 Phase 7 等到最早到期后开下一轮。
                    print(
                        f"[Phase 1] {m_name} 尚在独立冷却中 (剩余 {int(rem)}s)，本轮先跳过；"
                        f"Phase 7 会等到最早到期再开下一轮。当前 {hub.state.format_cooldown_line()}"
                    )
                    continue

                if not hub.session.summoner_verified:
                    prepare_monument(tasker, ctrl, hub, {"screen": "overworld"})
                print(f"\n[Phase 1] >>> 前往开启纪念碑: {m_name} <<<")
                hub.session.target_monument_to_open = m_name
                # 开启失败（误进 13 层普通模式 / 门前浮窗没扫到）时换一个卡片落点重试一次，
                # 而不是整座碑直接跳过一整轮（2026-12-12 010 首轮：瓦肯、以斯拉就这样被白扔）
                hub.session.card_select_offset_px = 0
                hub.session.drawer_cooldown_hit = False
                ok = False
                entered_level = False
                for open_try in range(2):
                    ok, _ = run_task_interruptible(tasker, hub, "OpenSingleMonument")
                    # 进塔后 ModeCheck 发现误进普通模式且退塔失败时，hub 会记下 fatal_reason：
                    # 直接停机，绝不再落进 Phase 2 → Phase 7 无限重开同一座碑
                    if hub.session.fatal_reason:
                        return hub.session.fatal_reason
                    if ok:
                        opened_this_round += 1
                        pulse(f"已开启{m_name}")
                        break
                    if hub.session.drawer_cooldown_hit:
                        print(f"[Phase 1] {m_name} 抽屉显示仍在冷却，本次不再重试。")
                        break
                    guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
                    if guard_state == "failed":
                        return f"{m_name} 开启失败后连续多次点击关闭仍无法退回干净大地图（防乱点熔断）"
                    if guard_state == "in_level":
                        print(f"[Phase 1] {m_name} 开启后角色已进入关卡内部，转入 Phase 2 断点续打。")
                        entered_level = True
                        break
                    if open_try == 0:
                        hub.session.card_select_offset_px = CARD_SELECT_RETRY_OFFSET_PX
                        print(
                            f"[Phase 1] {m_name} 第 1 次开启失败，卡片落点下移 "
                            f"{CARD_SELECT_RETRY_OFFSET_PX}px 重试一次..."
                        )
                hub.session.card_select_offset_px = 0
                if ok is False and not entered_level:
                    print(f"[Phase 1] {m_name} 两次开启均未成功，安全复位大地图后继续下一座。")
                if entered_level:
                    break

            hub.state.set_phase("clearing")

        # ---------- 阶段 2 ~ 6：日常活动槽位逐个进入 + 4路不重复 + 全清 + 选箱 + Boss ----------
        if hub.state.round_state.get("phase") == "clearing":
            max_slot_attempts = len(hub.monument_order) + 2
            no_slot_on_map = False
            for slot_try in range(max_slot_attempts):
                check_stop_signal(hub, tasker)
                if hub.state.all_monuments_finished_this_round():
                    break

                # 若不在 daily_modal 则确保处于干净大地图再找右侧日常活动圆标
                _, cur_info = inspect_live_screen(tasker, ctrl, hub)
                if not hub.session.summoner_verified:
                    cur_info = prepare_monument(tasker, ctrl, hub, cur_info)
                if cur_info["screen"] in ("combat", "monument_room"):
                    cur_m = hub.state.round_state.get("current_monument")
                    if restricted and not hub.state.slot_allowed(cur_m) and not hub.state.is_monument_done_or_skipped(cur_m):
                        return "当前关卡不在本次计划内，已停止"
                    hub.state.count_entry(cur_m)
                    # 断点续打也必须是活动模式：13 层是普通纪念碑（大纪念碑·默认模式），
                    # 在里面清完既耗掉整个窗口、又会被 11/13 的标题字形误读拖死（008 实测空转 2 小时）
                    cur_floor = cur_info.get("floor") or (0, 0)
                    if is_wrong_monument_mode(cur_floor[1], hub.expected_floors):
                        print(
                            f"[Phase 2-6][ModeCheck] 当前在 {cur_floor[1]} 层纪念碑内"
                            f"（本模式应为 {hub.expected_floors} 层），立即退塔并记为失败，换下一座。"
                        )
                        if cur_m:
                            hub.state.mark_monument_failed(cur_m)
                        fatal = leave_room_or_stop()
                        if fatal:
                            return fatal
                        hub.state.set_current_monument(None)
                        recover_to_clean_overworld(tasker, ctrl, hub)
                        continue
                    if cur_m and hub.state.is_monument_done_or_skipped(cur_m):
                        # ITEM-2：阵亡/失败过的碑绝不再「直接继续攻略」，强制退塔后换下一座
                        print(
                            f"[Phase 2-6] 当前关卡所属纪念碑 [{cur_m}] 本轮已记为失败/跳过，"
                            f"强制点击「离开」退塔，绝不无限重进同一座碑。"
                        )
                        fatal = leave_room_or_stop()
                        if fatal:
                            return fatal
                        hub.state.set_current_monument(None)
                        recover_to_clean_overworld(tasker, ctrl, hub)
                        continue
                    print("[Phase 2-6] 检测到已在纪念碑内部，直接继续攻略...")
                    entered_slots_this_round += 1
                    run_task_interruptible(tasker, hub, "ClearActiveMonument")
                    _, after_info = inspect_live_screen(tasker, ctrl, hub)
                    stalled = (
                        after_info["screen"] in ("combat", "monument_room")
                        and not hub.session.defeated
                    )
                    fast_return_streak = fast_return_streak + 1 if stalled else 0
                    if fast_return_streak >= 6:
                        cur_name = hub.state.round_state.get("current_monument") or cur_m
                        print(
                            f"[Phase 2-6][卡死熔断] {cur_name} 连续 {fast_return_streak} 次在"
                            f"纪念碑内部空转未推进，强制退塔并记为失败跳过。"
                        )
                        if cur_name:
                            hub.state.mark_monument_failed(cur_name)
                        fatal = leave_room_or_stop()
                        if fatal:
                            return fatal
                        hub.state.set_current_monument(None)
                        recover_to_clean_overworld(tasker, ctrl, hub)
                        fast_return_streak = 0
                        continue
                    continue
                if cur_info["screen"] != "daily_modal":
                    guard_state = recover_to_clean_overworld(tasker, ctrl, hub)
                    if guard_state == "failed":
                        return "Phase 2 进入日常活动槽位前连续多次点击关闭仍无法退回干净大地图（防乱点熔断）"
                    if guard_state == "in_level":
                        print("[Phase 2] 画面已在纪念碑关卡内部，回到循环顶部继续断点续打。")
                        continue

                print(f"\n[Phase 2] >>> 检查「日常活动」进入下一座纪念碑 (尝试 {slot_try + 1}) <<<")
                ok_enter, _ = run_task_interruptible(tasker, hub, "EnterDailyActivitySlot")
                if not ok_enter:
                    print("[Phase 2] 当前无可用的「日常活动」纪念碑槽位（右侧无圆标或槽位已清空），本轮清理阶段结束。")
                    no_slot_on_map = recover_to_clean_overworld(tasker, ctrl, hub) == "overworld"
                    break

                missing_checks = 0
                entered_slots_this_round += 1
                _, slot_info = inspect_live_screen(tasker, ctrl, hub)
                slot_floor = slot_info.get("floor") or (0, 0)
                if is_wrong_monument_mode(slot_floor[1], hub.expected_floors):
                    slot_m = hub.state.round_state.get("current_monument")
                    print(
                        f"[Phase 2-6][ModeCheck] 日常槽位进成了 {slot_floor[1]} 层纪念碑"
                        f"（本模式应为 {hub.expected_floors} 层），立即退塔并记为失败，换下一座。"
                    )
                    if slot_m:
                        hub.state.mark_monument_failed(slot_m)
                    fatal = leave_room_or_stop()
                    if fatal:
                        return fatal
                    hub.state.set_current_monument(None)
                    recover_to_clean_overworld(tasker, ctrl, hub)
                    continue
                print(f"[Phase 3-6] >>> 开始攻略当前纪念碑 (1~{hub.expected_floors}层) <<<")
                hub.state.count_entry(hub.state.round_state.get("current_monument"))
                run_task_interruptible(tasker, hub, "ClearActiveMonument")

            if hub.session.fatal_reason:
                return hub.session.fatal_reason
            unfinished = [n for n in hub.state.round_state["counted_monuments"]
                          if not hub.state.is_monument_done_or_skipped(n)]
            if unfinished and no_slot_on_map and (resumed or hub.state.entry_limit or hub.state.round_limit):
                missing_checks += 1
                pause = 5 if missing_checks < 3 else hub.state.reconcile_missing_slots(
                    hub.monument_lifetime_s, time.time())
                if pause:
                    pause = min(pause, 60)
                    print(f"[托管] 日常暂无可续打槽位，{pause:.0f} 秒后复查，保留已进场次数")
                    pulse("等待日常槽位", pause)
                    interruptible_sleep(pause, hub, tasker)
                    continue
            if hub.state.plan_complete():
                if hub.state.round_limit:
                    return finish(f"已完成指定的 {hub.state.round_limit} 轮纪念碑")
                return finish(f"本次已处理 {hub.state.entry_limit} 座纪念碑")
            unfinished = [n for n in hub.state.round_state["counted_monuments"]
                          if not hub.state.is_monument_done_or_skipped(n)]
            if unfinished and (resumed or hub.state.entry_limit or hub.state.round_limit):
                raise GuardError("没有确认续打槽位，保留进度，未重复开碑：" + "、".join(unfinished))
            if hub.state.round_limit and not hub.state.all_monuments_finished_this_round():
                missing = [n for n in hub.monument_order if not hub.state.is_monument_done_or_skipped(n)]
                pause = min(hub.state.get_remaining_cooldown(n) for n in missing)
                if pause <= 0:
                    empty_round_streak += 1
                    if empty_round_streak >= 3:
                        return "连续 3 轮全败无任何可刷纪念碑，保留本轮记录"
                    pause = 30
                else:
                    empty_round_streak = 0
                hub.state.set_phase("opening")
                print(f"[托管] 本轮仍有 {'、'.join(missing)} 待处理，等待 {int(pause)} 秒")
                pulse("等待本轮剩余纪念碑", pause)
                interruptible_sleep(pause, hub, tasker)
                continue
            hub.state.set_phase("cooldown")

        # ---------- Phase 7 防空转死循环护栏 ----------
        total_opened_recorded = len(hub.state.round_state.get("opened_monuments", []))
        made_progress = (
            opened_this_round > 0
            or entered_slots_this_round > 0
            or total_opened_recorded > opened_before
        )
        if not made_progress:
            # 只有「全部四座都在冷却」才算正常等待（交给 Phase 7 睡到最早到期）。
            # 用 any() 会漏掉致命组合：一座在冷却 + 另一座就绪却一直开不进去（落败/13 层残留）时，
            # 计数被反复清零，而 Phase 7 又因为「有碑就绪」0 秒 break，整夜满速空转。
            waiting_cds = hub.state.get_all_cooldowns()
            if classify_empty_round(waiting_cds) == "wait":
                print(
                    f"\n[Guardrail] 本轮无碑可开，且四碑全部在冷却中 → 不算空转，转 Phase 7 等最早到期。"
                    f" {hub.state.format_cooldown_line()}"
                )
                empty_round_streak = 0
            else:
                empty_round_streak += 1
                print(
                    f"\n[Guardrail 防空转警告] 本轮开启 0 座纪念碑、进入 0 个日常槽位，"
                    f"但仍有碑就绪却打不出去 "
                    f"(连续无进展轮次: {empty_round_streak}/3)！"
                )
                if empty_round_streak >= 3:
                    print("[Guardrail 停机] 连续 3 轮全败无任何可刷纪念碑，为防止无限空转刷屏已安全退出！")
                    return "连续 3 轮无任何可刷纪念碑（全部冷却/槽位空），防空转护栏主动停机"
                print("[Guardrail 退避] 强制等待 30 秒退避后再重试（按 Ctrl+C 或新建 STOP.txt 可随时停机）...")
                interruptible_sleep(30.0, hub, tasker)
                hub.state.start_new_round()
                continue
        else:
            empty_round_streak = 0

        # ---------- 阶段 7：独立冷却计时器与无人值守循环 ----------
        print("\n[Phase 7] 本轮纪念碑已处理完毕，进入独立冷却监控...")
        pulse("等待纪念碑冷却", min(hub.state.get_all_cooldowns().values()))
        while True:
            cds = hub.state.get_all_cooldowns()
            # 只要有任何一座到期就开新一轮：原来只盯 monument_order[0]，
            # 实测以斯拉/狄蜜特都就绪了还要陪着瓦肯再等 33 分钟（010 实跑 19:20 卡在这）。
            ready_names = [n for n, rem in cds.items() if rem <= 0.0]
            sys.stdout.write(f"\r[Phase 7 冷却倒计时] {hub.state.format_cooldown_line()}   ")
            sys.stdout.flush()
            if ready_names:
                print(f"\n[Phase 7] {'、'.join(ready_names)} 冷却已到期！自动启动新一轮循环！")
                break
            interruptible_sleep(3.0, hub, tasker)

        hub.state.start_new_round()
        pulse("冷却结束")

    return "主循环已退出"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Hero of Aethric 活动纪念碑 MaaFramework 全自动挂机脚本"
    )
    parser.add_argument("--test-combat", action="store_true", help="运行战斗与开局召唤物重随模块测试")
    parser.add_argument("--test-floor", action="store_true", help="运行普通层/进门双选项跨高度/开机自检测试")
    parser.add_argument("--test-chest", action="store_true", help="运行砥砺前行 4 级优先级选宝箱测试")
    parser.add_argument("--test-boss", action="store_true", help="运行第 12 层最终头目与计时器/状态持久化测试")
    parser.add_argument(
        "--test-confirm",
        action="store_true",
        help="运行通用「长按进入战斗」确认页 / 任意楼层进塔 / ScreenGuard 不静默退出回归测试",
    )
    parser.add_argument(
        "--test-nav",
        action="store_true",
        help="运行真实位移校验 / 小地图玩家与绿怪定位 / 步数熔断与重定位护栏测试",
    )
    parser.add_argument(
        "--test-platform",
        action="store_true",
        help="运行小地图石台连通图提取 / 玩家与残怪映射 / 石台级 BFS 最短路测试",
    )
    parser.add_argument(
        "--test-fix11",
        action="store_true",
        help="运行房间11误读纠正 / 玩家阈值0.45 / 逃跑重进不重复开图 / 单场唯一权威召唤物检测 / 提速轮询测试",
    )
    parser.add_argument(
        "--test-004",
        action="store_true",
        help="运行世界地图偏移/默认关闭召唤物检测/纪念类黑名单/石台连清队列/点击抖动边界测试",
    )
    parser.add_argument(
        "--test-012",
        action="store_true",
        help="运行体检修复回归（空转判定 / 中文路径 IO / 模式合并优先级 / 层数双向校验 / 去重函数）",
    )
    parser.add_argument(
        "--test-013",
        action="store_true",
        help="运行 v1.1.3 回归（下卡定位 / 退塔确认框 OCR 兜底 / 退塔失败熔断停机 / 小时级冷却解析）",
    )
    parser.add_argument(
        "--test-gui",
        action="store_true",
        help="运行桌面 GUI 薄壳自检（HTTP 接口 / 配置隔离 / 子进程启停 / 关窗无心跳自动清理）",
    )
    parser.add_argument("--test-raid", action="store_true", help="离线回放本地副本")
    parser.add_argument("--test-all", action="store_true", help="依次运行全部单模块单元测试")
    parser.add_argument("--one-round", action="store_true", help="实机只跑一轮，切换到第 2 轮时停止")
    parser.add_argument("--probe-live", action="store_true", help="连接实机 MuMu 12 探测分辨率与实时画面自检")
    parser.add_argument("--reset-state", action="store_true", help="重置 state/round_state.json 后从 Phase 1 全新启动")
    parser.add_argument(
        "--open-once",
        type=str,
        default="",
        metavar="MONUMENT",
        help="受控单步实机验证：若在房间内则断点接管单步；若在大地图则只开启指定纪念碑并退回大地图后立即退出",
    )
    parser.add_argument(
        "--clear-once",
        type=str,
        default="",
        metavar="MONUMENT",
        help="受控单座纪念碑完整实机通关：打通末层头目并点击离开纪念碑回到大地图后立即退出",
    )
    parser.add_argument(
        "--test-008",
        action="store_true",
        help="运行误进普通模式校验 / 动态总层数（OF N）/ 楼层单调递增护栏测试",
    )
    parser.add_argument(
        "--test-009",
        action="store_true",
        help="运行左侧地点抽屉冷却粗筛测试",
    )
    parser.add_argument(
        "--test-010",
        action="store_true",
        help="运行长按进战 3 次熔断（已是战斗面板不补按 / 熔断期内不再识别）测试",
    )
    parser.add_argument(
        "--mode",
        type=str,
        default="",
        metavar="MODE_ID",
        help=f"选择玩法模式（配置文件在 config/modes/<MODE_ID>.json，默认 {DEFAULT_MODE}）；"
        "不带该参数时行为与 v1.0 完全一致",
    )
    parser.add_argument(
        "--list-modes",
        action="store_true",
        help="列出 config/modes/ 下所有可用模式后退出",
    )

    parser.add_argument("--run-plan", help="本次运行的次数、纪念碑和路线")
    args = parser.parse_args()
    if args.list_modes:
        print(f"可用模式（默认 {DEFAULT_MODE}）：")
        for mid in list_modes(BASE_DIR):
            try:
                m = load_mode(BASE_DIR, mid)
                if mid == LOCAL_RAID:
                    print(f"  - {mid}: {m['display_name']}（麦若普斯）")
                    continue
                print(f"  - {mid}: {m.get('display_name', '')} 层数={m.get('expected_floors')}")
            except Exception as exc:  # noqa: BLE001
                print(f"  - {mid}: 配置有误 -> {exc}")
        return 0
    try:
        config = load_config(args.mode)
        if args.run_plan is not None:
            from custom.modes import apply_plan
            apply_plan(config, json.loads(args.run_plan))
    except (FileNotFoundError, ValueError) as exc:
        print(f"[Mode] 模式加载失败：{exc}")
        return 2

    from tests.runner import run_selected
    raid = config["mode_id"] == LOCAL_RAID
    if raid and (args.open_once or args.clear_once or args.reset_state or args.one_round):
        print("本地副本不接受纪念碑专用指令。")
        return 2
    ran_any_test = run_selected(args, load_config(DEFAULT_MODE) if config["mode_id"] != DEFAULT_MODE else config)
    if args.probe_live:
        if raid:
            from custom.local_raid import run_raid
            return run_raid(config, probe=True)
        run_probe_live(config)
        ran_any_test = True

    if ran_any_test:
        return 0
    plan = config.get("run_plan", {})
    if (not run_id() and not (args.open_once or args.clear_once or args.reset_state or args.one_round)
            and (plan.get("watch_minutes") or plan.get("shutdown"))):
        return run_supervised(plan, config)
    if run_id():
        # 自动重启时只允许回到指定实例，绝不切到另一台在线设备。
        config["adb"]["auto_detect"] = False
    if raid:
        from custom.local_raid import run_raid
        return run_raid(config)

    try:
        if args.clear_once:
            return run_clear_once_controlled(config, args.clear_once.strip())
        if args.open_once:
            return run_open_once_controlled(config, args.open_once.strip())
        exit_reason = run_unattended_loop(config, reset_state=args.reset_state, one_round=args.one_round)
        print(f"\n[Exit] 无人值守主循环结束：{exit_reason}。状态已安全保存至 state/ 目录。")
        if "现场=" in exit_reason or "连续 3 轮" in exit_reason:
            return STALLED
    except GuardError as exc:
        print(f"[Guard] 检查未通过，已停机。{exc}")
        return 1
    except (KeyboardInterrupt, GracefulStopRequested) as exc:
        print(f"\n[Exit] 脚本已优雅停机 ({exc})，状态已安全保存至 state/ 目录。")
        if "现场=" in str(exc) and not (PROJECT_ROOT / "STOP.txt").exists():
            return STALLED
        if args.clear_once:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

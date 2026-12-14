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
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
from maa.controller import AdbController, CustomController
from maa.define import LoggingLevelEnum, MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
from maa.pipeline import JOCR, JRecognitionType
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from custom.floor_navigator import FloorNavigator
from custom.maa_custom import (
    CombatRerollEscapeAct,
    CARD_SELECT_RETRY_OFFSET_PX,
    EVENT_MONUMENT_FLOORS,
    ExploreNormalFloorAct,
    PressToFightConfirmAct,
    RuntimeHub,
    SelectEventCardAndOpenAct,
    classify_screen_state,
    collect_drawer_cd,
    correct_room1_misread,
    daily_slot_remaining,
    detect_world_map_ui,
    drawer_row_is_ready,
    exit_monument_room,
    exit_monument_room_or_abort,
    find_enter_button_point,
    find_lower_card_text_point,
    find_leave_confirm_click_point,
    find_close_x_button,
    floor1_evidence,
    has_leave_room_button,
    install_click_jitter,
    is_clean_overworld_image,
    is_wrong_monument_mode,
    parse_drawer_cd_minutes,
    register_all_custom_components,
    texts_hint_leave_confirm,
)
from custom.mock_controller import MockScreenshotController
from custom.modes import DEFAULT_MODE, apply_mode, describe_mode, list_modes, load_mode
from custom.state_manager import StateManager, load_json_utf8
from custom.vision_utils import (
    count_left_summon_bars,
    detect_background_shift,
    detect_dpad_passable,
    detect_minimap_green_monsters,
    detect_minimap_player,
    detect_selected_chest_slot,
    DPAD_ROIS,
    ensure_720p,
    extract_minimap_platform_graph,
    has_leave_confirm,
    imread_utf8,
    imwrite_utf8,
    is_minimap_open,
    MINIMAP_PLAYER_MIN_SCORE,
    parse_minimap_navigation,
    parse_room_floor,
    player_score_accepted,
    render_minimap_navigation_debug,
    save_image_unicode,
    select_best_chest,
)


PROJECT_ROOT = Path(__file__).resolve().parent
# 运行根目录：整目录搬迁/换机器后所有路径都基于它（011 路径相对化）
BASE_DIR = PROJECT_ROOT
# 单元测试样本图搜索顺序：发布包自带 → 开发机 logs/smoke 缓存 → 原始截图目录（仅开发机存在）
SAMPLE_DIRS = (
    BASE_DIR / "resource" / "samples",
    BASE_DIR / "logs" / "smoke",
)


def sample_path(name: str) -> Path:
    """按 SAMPLE_DIRS 顺序找单元测试用的截图样本；找不到时抛出带搜索路径的报错。"""
    for d in SAMPLE_DIRS:
        p = d / name
        if p.is_file():
            return p
    raise FileNotFoundError(
        f"未找到测试样本 {name}（已搜索：{[str(d) for d in SAMPLE_DIRS]}）；"
        "发布包应自带 resource/samples/ 下的样本"
    )


def sample_path_opt(name: str) -> Optional[Path]:
    """可选样本：找不到返回 None（用于「有就测、没有就跳过」的断言）。"""
    for d in SAMPLE_DIRS:
        p = d / name
        if p.is_file():
            return p
    return None


def classify_empty_round(cooldowns: dict[str, float]) -> str:
    """零进展轮次判定：'wait'=全部碑都在冷却（正常等）；'stall'=有碑就绪却打不出去（计入空转）。

    必须用 all()：只要还有一座就绪，Phase 7 就会 0 秒开新一轮；这时若按「正常等待」把
    empty_round_streak 清零，护栏永远不会触发，整夜满速空转刷屏。
    """
    if cooldowns and all(rem > 0.0 for rem in cooldowns.values()):
        return "wait"
    return "stall"


class GracefulStopRequested(Exception):
    """由 Ctrl+C 或根目录 STOP.txt 触发的即时优雅停机信号。"""


def load_config(mode_id: str = "") -> dict[str, Any]:
    """读 config.json → 合并 config/modes/<mode>.json → 合并 config/user.json 用户覆盖层。"""
    cfg_path = BASE_DIR / "config.json"
    raw = load_json_utf8(cfg_path, {})
    return apply_mode(raw, BASE_DIR, mode_id or None)


def read_image_unicode(path: Path | str) -> np.ndarray:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"未找到图像文件: {p}")
    img = imread_utf8(p)
    if img is None:
        raise RuntimeError(f"解码图像失败: {p}")
    return ensure_720p(img)


# ==================== 非阻塞轮询等待与 MaaFramework 失败节点诊断 ====================


def check_stop_signal(hub: RuntimeHub, tasker: Optional[Tasker] = None) -> None:
    """检查 STOP.txt 或 stop_requested，若触发则通知 Tasker 停止并抛出 GracefulStopRequested。"""
    if hub.fatal_reason:
        raise GracefulStopRequested(hub.fatal_reason)
    if hub.should_stop():
        reason = f"检测到停机文件 {hub.stop_file}" if hub.stop_file.exists() else "收到中断指令"
        if tasker is not None and tasker.running:
            tasker.post_stop()
        raise GracefulStopRequested(reason)


def interruptible_sleep(seconds: float, hub: RuntimeHub, tasker: Optional[Tasker] = None) -> None:
    """主线程非阻塞可中断睡眠（每 0.2s 响应一次 Ctrl+C 与 STOP.txt）。"""
    end_t = time.time() + max(0.0, seconds)
    try:
        while time.time() < end_t:
            check_stop_signal(hub, tasker)
            rem = end_t - time.time()
            time.sleep(min(0.2, max(0.01, rem)))
    except KeyboardInterrupt as exc:
        hub.stop_requested = True
        if tasker is not None and tasker.running:
            tasker.post_stop()
        raise GracefulStopRequested("用户按下 Ctrl+C") from exc


def diagnose_task_failure(tasker: Tasker, job: Any, entry: str) -> str:
    """提取并格式化 MaaFramework 任务失败的具体节点名与失败环节，严禁吞报错。"""
    try:
        detail = job.get()
    except Exception as exc:
        return f"entry={entry}, 无法获取 TaskDetail: {exc}"

    if detail is None:
        return f"entry={entry}, TaskDetail=None (任务未能启动或已被中断)"

    st_obj = getattr(detail, "status", None)
    status_str = (
        "Succeeded"
        if getattr(st_obj, "succeeded", False)
        else ("Failed" if getattr(st_obj, "failed", False) else repr(st_obj))
    )
    nodes = getattr(detail, "nodes", None) or []
    if not nodes:
        return f"entry={entry}, status={status_str}, 执行节点数=0 (入口识别未命中或超时)"

    chain_parts: list[str] = []
    for nd in nodes[-5:]:
        n_name = getattr(nd, "name", "?")
        comp = getattr(nd, "completed", False)
        reco = getattr(nd, "recognition", None)
        act = getattr(nd, "action", None)
        r_hit = getattr(reco, "hit", None) if reco else None
        a_ok = getattr(act, "success", None) if act else None
        chain_parts.append(f"{n_name}(completed={comp}, reco_hit={r_hit}, act_ok={a_ok})")

    last_nd = nodes[-1]
    last_name = getattr(last_nd, "name", "?")
    last_comp = getattr(last_nd, "completed", False)
    last_act = getattr(last_nd, "action", None)
    if not last_comp:
        if last_act is not None and not getattr(last_act, "success", True):
            cause = f"节点 [{last_name}] 的动作 (Action) 返回失败 (False)"
        else:
            cause = f"节点 [{last_name}] 执行未完成"
    else:
        nxt_cfg = tasker.resource.get_node_data(last_name) or {}
        nxt_list = nxt_cfg.get("next", [])
        cause = f"节点 [{last_name}] 完成后，其后续节点 next={nxt_list} 在超时时间内均未识别命中"

    return f"entry={entry} | status={status_str} | 根因: {cause} | 最近节点链: {' -> '.join(chain_parts)}"


def run_task_interruptible(
    tasker: Tasker,
    hub: RuntimeHub,
    entry: str,
    pipeline_override: Optional[dict[str, Any]] = None,
    poll_interval: float = 0.2,
) -> tuple[bool, Any]:
    """以非阻塞 0.2s 轮询方式执行 MaaFramework 任务，支持 Ctrl+C 与 STOP.txt 即时中断，并在失败时打印节点级原因。"""
    check_stop_signal(hub, tasker)
    job = tasker.post_task(entry, pipeline_override or {})
    try:
        while not job.done:
            if hub.should_stop():
                print(f"\n[Stop] 检测到 STOP.txt / 停机请求，正在中止任务 [{entry}]...")
                tasker.post_stop()
                t0 = time.time()
                while not job.done and (time.time() - t0) < 2.5:
                    time.sleep(0.1)
                raise GracefulStopRequested(f"检测到停机文件 {hub.stop_file}")
            time.sleep(poll_interval)
    except KeyboardInterrupt as exc:
        hub.stop_requested = True
        print(f"\n[Stop] 捕获 Ctrl+C，正在立刻通知 MaaFramework 停止当前任务 [{entry}]...")
        tasker.post_stop()
        t0 = time.time()
        while not job.done and (time.time() - t0) < 2.5:
            time.sleep(0.1)
        raise GracefulStopRequested("用户按下 Ctrl+C") from exc

    ok = bool(job.succeeded)
    if not ok:
        diag = diagnose_task_failure(tasker, job, entry)
        print(f"[MaaFramework 任务失败诊断] {diag}")
    return ok, job


# ==================== 开机画面自检与安全复位护栏 ====================


def ocr_screen_items(
    tasker: Tasker, hub: RuntimeHub, img: np.ndarray
) -> list[tuple[str, list[int], float]]:
    """跑一次全屏 OCR，返回 [(text, [x,y,w,h], score), ...]（供退塔确认框兜底共用）。"""
    ocr_job = tasker.post_recognition(JRecognitionType.OCR, JOCR(roi=(0, 0, 720, 1280)), img)
    while not ocr_job.done:
        check_stop_signal(hub, tasker)
        time.sleep(0.1)

    items: list[tuple[str, list[int], float]] = []
    det = ocr_job.get()
    if det and det.nodes:
        for nd in det.nodes:
            if nd.recognition and nd.recognition.all_results:
                for r in nd.recognition.all_results:
                    if r.text:
                        items.append((r.text, list(r.box), float(r.score)))
    return items


def inspect_live_screen(tasker: Tasker, ctrl: Any, hub: RuntimeHub) -> tuple[np.ndarray, dict[str, Any]]:
    """截取当前画面并运行全屏 OCR + 模板分类，返回 (720p图像, classify_screen_state结果)。"""
    img = ensure_720p(ctrl.post_screencap().wait().get())
    info = classify_screen_state(img, ocr_screen_items(tasker, hub, img), hub.templates_dir)
    return img, info


def recover_to_clean_overworld(tasker: Tasker, ctrl: Any, hub: RuntimeHub, max_tries: int = 4) -> str:
    """当画面停留在世界地图/进门弹窗/日常活动/图鉴等大地图二级遮挡页时，安全退回干净大地图。

    返回三态字符串，每条分支都必须打印原因，严禁静默返回导致进程无声退出：
      - "overworld" : 已确认处于干净大地图
      - "in_level"  : 画面实际已在纪念碑关卡/战斗内部，不属于退回大地图范畴，交给断点续打接管
      - "failed"    : 连续 max_tries 次仍无法退回大地图（已落盘现场截图并熔断）
    """
    for attempt in range(1, max_tries + 1):
        img, info = inspect_live_screen(tasker, ctrl, hub)
        scr = info["screen"]
        if scr == "overworld":
            return "overworld"
        if scr in ("combat", "monument_room"):
            # 已在战斗或关卡内，不属于退回大地图范畴，交给断点续打接管
            print(
                f"[ScreenGuard] 当前画面已在纪念碑关卡/战斗内部 "
                f"({scr}:{info['sub_state']}, floor={info['floor']})，不属于退回大地图范畴，交回断点续打接管。"
            )
            return "in_level"

        close_pt = info.get("close_pt") or find_close_x_button(img, hub.templates_dir)
        if scr == "world_map" and close_pt is None:
            close_pt = (359, 1195)

        if close_pt is not None:
            print(
                f"[ScreenGuard] 检测到二级界面 ({scr}:{info['sub_state']})，"
                f"点击底部关闭 X {close_pt} (尝试 {attempt}/{max_tries})..."
            )
            ctrl.post_click(int(close_pt[0]), int(close_pt[1])).wait()
            # 等待 1.25s 让世界地图/弹窗彻底收起且大地图底部 HUD 圆钮淡入完毕
            interruptible_sleep(1.25, hub, tasker)
            continue

        if scr in ("other_modal", "daily_modal", "monument_modal"):
            # 如「图鉴」等界面可通过 Android 返回键 (KEYCODE_BACK = 4) 安全关闭而不误点屏幕元素
            print(
                f"[ScreenGuard] 检测到遮挡菜单 ({scr}:{info['sub_state']})，"
                f"发送 Android 返回键退回大地图 (尝试 {attempt}/{max_tries})..."
            )
            ctrl.post_click_key(4).wait()
            interruptible_sleep(1.1, hub, tasker)
            continue

        # unknown 界面不盲目点击任何坐标，仅短暂等待加载动画结束再复检
        print(f"[ScreenGuard] 画面暂未就绪 ({scr}:{info['sub_state']})，等待 1.2s 后复检 ({attempt}/{max_tries})...")
        interruptible_sleep(1.2, hub, tasker)

    img_end, info_end = inspect_live_screen(tasker, ctrl, hub)
    if info_end["screen"] == "overworld":
        return "overworld"
    if info_end["screen"] in ("combat", "monument_room"):
        print(
            f"[ScreenGuard] 最后一次复检发现画面已在关卡/战斗内部 "
            f"({info_end['screen']}:{info_end['sub_state']})，交回断点续打接管。"
        )
        return "in_level"
    abort_shot = PROJECT_ROOT / "logs" / "smoke" / "guardrail_abort.png"
    imwrite_utf8(abort_shot, img_end)
    print(
        f"[Guardrail 停机保护] 连续 {max_tries} 次未能退回预期大地图界面 "
        f"(当前={info_end['screen']}:{info_end['sub_state']}, OCR={info_end['texts'][:10]})！"
        f"现场截图已保存至 {abort_shot}，为防止盲目乱点已停止操作。"
    )
    return "failed"


# ==================== MuMu 12 / ADB 端口自动探测 ====================


def resolve_adb_tools(adb_cfg: dict[str, Any]) -> tuple[str, str]:
    """定位 adb.exe 与 MuMuManager.exe：配置优先，其次 MaaFramework 探测、MuMu 常见安装位置、PATH。

    发布包里 config.json 的两个路径默认留空（不写死某台机器的 F:\\ 路径），靠这里自动找；
    本机特殊路径请写进不进包的 `config/user.json`。
    """
    adb_path = str(adb_cfg.get("adb_path", "") or "")
    mumu_mgr = str(adb_cfg.get("mumu_manager_path", "") or "")

    if mumu_mgr and not Path(mumu_mgr).exists():
        mumu_mgr = ""
    if not mumu_mgr and adb_path:
        sibling = Path(adb_path).resolve().parent / "MuMuManager.exe"
        if sibling.is_file():
            mumu_mgr = str(sibling)

    if not adb_path or not Path(adb_path).exists():
        try:
            devs = Toolkit.find_adb_devices()
        except Exception:  # noqa: BLE001
            devs = []
        if devs:
            adb_path = str(devs[0].adb_path)

    if not adb_path or not Path(adb_path).exists():
        if mumu_mgr:
            candidate = Path(mumu_mgr).resolve().parent / "adb.exe"
            if candidate.is_file():
                adb_path = str(candidate)

    if not adb_path or not Path(adb_path).exists():
        found = shutil.which("adb")
        adb_path = found or "adb"
    return adb_path, mumu_mgr


def detect_adb_endpoint(config: dict[str, Any]) -> tuple[str, str]:
    """自动探测 MuMu 12 ADB 路径与连接地址（优先尝试 MuMuManager.exe 与 127.0.0.1:16384）。"""
    adb_cfg = config.get("adb", {})
    adb_path, mumu_mgr = resolve_adb_tools(adb_cfg)
    configured_addr = str(adb_cfg.get("address", "127.0.0.1:16384"))
    auto_detect = bool(adb_cfg.get("auto_detect", True))

    if not auto_detect:
        return adb_path, configured_addr

    candidates: list[str] = []

    if mumu_mgr and Path(mumu_mgr).exists():
        try:
            proc = subprocess.run(
                [mumu_mgr, "adb", "-v", "all"],
                capture_output=True,
                text=True,
                timeout=8,
                encoding="utf-8",
                errors="ignore",
            )
            out = proc.stdout.strip()
            for m in re.finditer(r'"adb_host"\s*:\s*"([^"]+)"[\s\S]*?"adb_port"\s*:\s*(\d+)', out):
                addr = f"{m.group(1)}:{m.group(2)}"
                if addr not in candidates:
                    candidates.append(addr)
        except Exception as exc:
            print(f"[ADB] MuMuManager 探测跳过: {exc}")

    for default_addr in ("127.0.0.1:16384", configured_addr):
        if default_addr and default_addr not in candidates:
            candidates.append(default_addr)

    online_devices: list[str] = []
    if Path(adb_path).exists():
        for addr in candidates:
            try:
                subprocess.run([adb_path, "connect", addr], capture_output=True, timeout=5)
            except Exception:
                pass
        try:
            proc = subprocess.run([adb_path, "devices"], capture_output=True, text=True, timeout=5)
            for line in proc.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == "device":
                    online_devices.append(parts[0])
        except Exception:
            pass

    for c in candidates:
        if c in online_devices:
            return adb_path, c
    if online_devices:
        return adb_path, online_devices[0]
    return adb_path, configured_addr


def build_adb_controller(config: dict[str, Any], adb_path: str, address: str) -> AdbController:
    """按 MuMu 12 EmulatorExtras 优先构造控制器。

    MaaFramework 默认 input_methods 不含 EmulatorExtras（见 MaaAdbInputMethodEnum.Default = All & ~EmulatorExtras），
    且 extras 需要在 config 里显式给出模拟器根目录才会加载 external_renderer_ipc.dll，
    否则全程退回 adb exec-out screencap（实测单帧 150~160ms）。
    """
    adb_cfg = config.get("adb", {})
    use_extras = bool(adb_cfg.get("use_mumu_extras", True))
    mumu_root = Path(adb_path).resolve().parent.parent
    extras_config: Optional[dict[str, Any]] = None
    if use_extras and (mumu_root / "nx_main" / "sdk" / "external_renderer_ipc.dll").exists():
        extras_config = {
            "extras": {
                "mumu": {
                    "enable": True,
                    "path": str(mumu_root),
                    "index": int(adb_cfg.get("mumu_index", 0)),
                }
            }
        }
        print(f"[ADB] 启用 MuMu 12 EmulatorExtras: root={mumu_root}, index={adb_cfg.get('mumu_index', 0)}")
    else:
        print(f"[ADB] 未启用 EmulatorExtras（use_mumu_extras={use_extras}, root={mumu_root}），使用 adb 截图")

    return AdbController(
        adb_path=adb_path,
        address=address,
        screencap_methods=MaaAdbScreencapMethodEnum.Default,
        input_methods=MaaAdbInputMethodEnum.All,
        config=extras_config,
    )


def offline_hub(config):
    # 隔离模拟计时、模拟通关和故障截图，避免自检篡改实机状态或覆盖取证图。
    sandbox = tempfile.TemporaryDirectory(prefix="MaaAethric-")
    hub = RuntimeHub(sandbox.name, config)
    hub._test_sandbox = sandbox
    hub.templates_dir = PROJECT_ROOT / "resource" / "image"
    hub.is_live = False
    return hub


def build_maa_engine(
    config: dict[str, Any],
    controller: Optional[Any] = None,
    quiet_stdout: bool = True,
) -> tuple[Resource, Any, Tasker, RuntimeHub]:
    """初始化 MaaFramework Resource、Controller、Tasker 并注册全部自定义识别器与动作。"""
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    Tasker.set_log_dir(log_dir)
    if quiet_stdout:
        Tasker.set_stdout_level(LoggingLevelEnum.Error)

    hub = offline_hub(config) if isinstance(controller, CustomController) else RuntimeHub(PROJECT_ROOT, config)
    resource = Resource()
    register_all_custom_components(resource, hub)

    res_job = resource.post_bundle(PROJECT_ROOT / "resource").wait()
    if not res_job.succeeded or not resource.loaded:
        raise RuntimeError("加载 MaaFramework resource bundle 失败，请检查 resource/pipeline 与 model/ocr。")

    if controller is None:
        adb_path, address = detect_adb_endpoint(config)
        print(f"[ADB] 正在连接模拟器: {address} (adb={adb_path})")
        ctrl = build_adb_controller(config, adb_path, address)
        ctrl.set_screenshot_target_short_side(720)
        conn_job = ctrl.post_connection().wait()
        if not conn_job.succeeded:
            raise RuntimeError(f"连接 ADB 设备失败: {address}")
        controller = ctrl
    else:
        controller.set_screenshot_target_short_side(720)
        controller.post_connection().wait()

    tasker = Tasker()
    if not tasker.bind(resource, controller) or not tasker.inited:
        raise RuntimeError("绑定 MaaFramework Tasker 失败。")

    # tasker.controller 只会返回通用 Controller 包装器，实机/离线必须在这里按原始对象打标
    hub.is_live = not isinstance(controller, CustomController)
    hub.apply_interaction_jitter(live=hub.is_live)
    if hub.is_live:
        install_click_jitter(controller)
    return resource, controller, tasker, hub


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
        f"reroll_count={hub.reroll_count} [PASS]"
    )
    assert 30 <= ex <= 350 and 1150 <= ey <= 1265 and hub.reroll_count == 1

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
        f"reroll_count={hub.reroll_count}（零逃跑重随）[PASS]"
    )
    assert 30 <= nx <= 350 and 1020 <= ny <= 1145, f"应为技能点击而非逃跑: ({nx}, {ny})"
    assert hub.reroll_count == 0, "默认关闭时不得触发逃跑重随"

    mock_ctrl.set_image(img_vic)
    mock_ctrl.clear_events()
    tasker.post_task("TestCombatSingleStep").wait()
    vx, vy = mock_ctrl.events[-1].x, mock_ctrl.events[-1].y
    print(f"  [4] 胜利结算页检测: 点击绿色「继续」@ ({vx}, {vy}), reroll_count={hub.reroll_count} [PASS]")
    assert hub.reroll_count == 0 and 200 <= vx <= 520 and 1100 <= vy <= 1200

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
    hub.navigator.reset(5)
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
    mock_ctrl.set_image_sequence([img_ezra_modal, img_ezra_modal, img_ezra_modal, img_f1])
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
        hub.target_monument_to_open = hub.monument_order[0]
        overworld = read_image_unicode(sample_path("屏幕截图 2026-12-10 121550.png"))
        confirm = read_image_unicode(sample_path("sample_leave_confirm.png"))
        floors = []
        def on_leave(x, y):
            floors.append(hub.last_floor_num)
            return confirm if x < 100 else overworld
        mock_ctrl.on_click_hook = on_leave
        job4 = tasker.post_task("TestEntryRoomAnyFloor").wait()
        mock_ctrl.on_click_hook = None
        clicks = [ev for ev in mock_ctrl.events if ev.kind == "click"]
        remaining = hub.state.get_remaining_cooldown(hub.monument_order[0])
        entered_floor = floors[0]
        assert hub.last_floor_num == 0 and len(clicks) == 2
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
    hub.navigator.reset(2)
    mock_ctrl.set_image(before_still)
    mock_ctrl.clear_events()
    mock_ctrl.on_click_hook = lambda x, y: after_still
    act._step_direction(mock_ctrl, before_still, "up")
    assert hub.navigator.pos == (0, 0), f"撞墙后坐标不得漂移: {hub.navigator.pos}"
    assert ((0, 0), "up") in hub.navigator.blocked_edges
    blocked_pos = hub.navigator.pos

    hub.navigator.reset(2)
    mock_ctrl.on_click_hook = lambda x, y: after_move
    act._step_direction(mock_ctrl, before_move, "up")
    assert hub.navigator.pos == (0, -1), f"真实位移未推进坐标: {hub.navigator.pos}"
    assert len(mock_ctrl.events) >= 2
    print(
        f"  [7] 动作级位移判定: 撞墙后坐标={blocked_pos} 且已标记受阻边; "
        f"真实位移后坐标={hub.navigator.pos} [PASS]"
    )
    mock_ctrl.on_click_hook = None

    # [8] 小地图重定位动作级：开图 -> 解析 -> 关图，并把方向优先级写入 hub
    room_frame = before_still
    mock_ctrl.set_image_sequence([img_mm_a, room_frame])
    mock_ctrl.clear_events()
    hub.nav_priority = None
    hub.relocalize_pending = True
    hub.steps_since_battle = 9
    hub.navigator.blocked_streak = 4
    refreshed = act._relocalize_minimap(mock_ctrl)
    clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click"]
    assert clicks[:2] == [(415, 1068), (360, 1185)], f"小地图开关点击异常: {clicks}"
    assert hub.nav_priority == ["right", "up", "down", "left"], hub.nav_priority
    assert hub.steps_since_battle == 0 and hub.relocalize_pending is False
    assert hub.navigator.blocked_streak == 0 and refreshed.shape[:2] == (1280, 720)
    print(
        f"  [8] 小地图重定位: 开图点击={clicks[0]} 关图点击={clicks[1]} "
        f"优先级={'>'.join(hub.nav_priority)} 计数已复位 [PASS]"
    )

    # [9] 护栏：无进展步数 / 连续撞墙 / 新层开局 都必须触发重定位，正常行走不得每步开图
    hub.relocalize_pending = False
    hub.steps_since_battle = 0
    hub.navigator.blocked_streak = 0
    assert act._need_relocalize() is False
    hub.steps_since_battle = hub.max_no_progress_steps
    assert act._need_relocalize() is True
    hub.steps_since_battle = 0
    hub.navigator.blocked_streak = hub.max_blocked_streak
    assert act._need_relocalize() is True
    hub.navigator.blocked_streak = 0
    hub.relocalize_pending = True
    assert act._need_relocalize() is True
    print(
        f"  [9] 重定位触发条件: 常态=False, 连续 {hub.max_no_progress_steps} 步无战斗=True, "
        f"连续 {hub.max_blocked_streak} 次撞墙=True, 新层开局=True [PASS]"
    )

    # [10] 步数熔断：小地图 0 残怪 -> 跳过探索直走门；仍有残怪 -> 放弃本层点「离开」
    hub.max_floor_steps = 3
    hub.navigator.reset(3)
    hub.navigator.steps_taken = 5
    hub.floor_step_overflow_handled = False
    mock_ctrl.set_image_sequence([img_mm_c])
    mock_ctrl.clear_events()
    assert act._handle_step_overflow(mock_ctrl, room_frame) is True
    assert hub.navigator.minimap_verified_clear is True
    assert (53, 148) not in [(e.x, e.y) for e in mock_ctrl.events], "0 残怪时不该放弃本层"
    print("  [10a] 步数熔断(0 残怪): 中检通过 -> 直接走「开启之门」，未点离开 [PASS]")

    hub.navigator.reset(3)
    hub.navigator.steps_taken = 5
    hub.floor_step_overflow_handled = False
    mock_ctrl.set_image_sequence([img_mm_a, room_frame, room_frame,
        read_image_unicode(sample_path("sample_leave_confirm.png")),
        read_image_unicode(sample_path("屏幕截图 2026-12-10 121550.png"))])
    mock_ctrl.clear_events()
    assert act._handle_step_overflow(mock_ctrl, room_frame) is False
    assert not hub.fatal_reason
    leave_clicks = [(e.x, e.y) for e in mock_ctrl.events if e.kind == "click" and (e.x, e.y) == (53, 148)]
    assert leave_clicks, f"仍有残怪时必须点「离开」安全放弃本层: {mock_ctrl.events}"
    assert hub.navigator.steps_taken == 0, "放弃本层后步数计数必须清零"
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
    hub.navigator.reset(2)
    hub.navigator.update_passable({"up": True, "down": True, "left": True, "right": True})
    pick_seek = hub.navigator.next_exploration_move(["down", "left", "right", "up"])
    pick_default = hub.navigator.next_exploration_move(None)
    assert pick_seek == "down" and pick_default == "up", (pick_seek, pick_default)
    hub.navigator.mark_step_blocked("down")
    pick_blocked = hub.navigator.next_exploration_move(["down", "left", "right", "up"])
    assert pick_blocked == "left", pick_blocked
    print(
        f"  [13] 方向优先级参与探索排序: 默认={pick_default}, 朝怪方位={pick_seek}, "
        f"首选受阻后={pick_blocked} [PASS]"
    )

    # [14] 幻影回弹：点击后画面与两步前一致且两方向非逆向 -> 不推进坐标；互逆返回则算真实位移
    frame_a = before_move  # 两步前的画面
    frame_b = after_move
    hub.navigator.reset(2)
    hub.prev_step_frame = frame_a
    hub.prev_step_dir = "left"
    hub.last_success_dir = None
    mock_ctrl.on_click_hook = lambda x, y: frame_a
    act._step_direction(mock_ctrl, frame_b, "down")
    assert hub.navigator.pos == (0, 0), f"幻影回弹后坐标不得漂移: {hub.navigator.pos}"
    assert ((0, 0), "down") in hub.navigator.blocked_edges

    hub.navigator.reset(2)
    hub.prev_step_frame = frame_a
    hub.prev_step_dir = "left"
    hub.last_success_dir = None
    mock_ctrl.on_click_hook = lambda x, y: frame_a
    act._step_direction(mock_ctrl, frame_b, "right")
    assert hub.navigator.pos == (1, 0), f"互逆方向返回原画面应算真实位移: {hub.navigator.pos}"
    mock_ctrl.on_click_hook = None
    print("  [14] 幻影回弹校验: 垂直方向回到两步前画面 -> 判受阻不漂移；原路返回 -> 正常推进 [PASS]")

    # [15] 连续交替回弹：A 方向有效 / B 方向回弹 -> 撤销 A 的幻影位移并把 A 标记受阻，打破死循环
    hub.navigator.reset(2)
    hub.prev_step_frame = None
    hub.prev_step_dir = None
    hub.last_success_dir = None
    mock_ctrl.set_image_sequence([frame_b, frame_a])
    act._step_direction(mock_ctrl, frame_a, "down")
    assert hub.navigator.pos == (0, 1) and hub.last_success_dir == "down", hub.navigator.pos
    act._step_direction(mock_ctrl, frame_b, "left")
    assert hub.navigator.pos == (0, 0), f"回弹后应撤销上一步幻影位移: {hub.navigator.pos}"
    assert ((0, 0), "down") in hub.navigator.blocked_edges, "回弹后应把上一步方向标记为受阻"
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
    hub.navigator.sync_from_minimap_graph(nav_f3)
    # 3 步非闭合路径 (up -> right -> down, 净位移=(1,0)!=0) 却回到 3 步前的起点画面 frame_origin -> 6帧回弹拦截
    mock_ctrl.set_image(frame_mid)
    act._step_direction(mock_ctrl, frame_origin, "up")
    mock_ctrl.set_image(frame_third)
    act._step_direction(mock_ctrl, frame_mid, "right")
    steps_before_bounce = hub.navigator.steps_taken
    assert steps_before_bounce == 2, steps_before_bounce
    mock_ctrl.set_image(frame_origin)
    act._step_direction(mock_ctrl, frame_third, "down")
    assert hub.relocalize_pending is True, "石台模式下触发 6 帧回弹必须立即请求小地图权威校偏"
    assert hub.navigator.steps_taken < steps_before_bounce, "6 帧回弹应拦截并回退幻影步数"

    south_sample = sample_path_opt("sample_south_guardian.png")
    if south_sample is not None:
        img_south = read_image_unicode(south_sample)
        hub.sync_floor(2, 12)
        hub.relocalize_pending = False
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
        hub.relocalize_pending = False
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
    hub.last_floor_num = 0
    res_f1 = tasker.post_task("HandleFloor1ChoosePath", {"HandleFloor1ChoosePath": {"next": []}}).wait()
    assert not res_f1.succeeded, "房间 11 误读为 1 时绝不允许进入第 1 层选路节点"
    assert hub.last_floor_num == 11, f"应纠正为第 11 层，实际 {hub.last_floor_num}"
    print(f"  [a3] 管线: HandleFloor1ChoosePath 未命中，楼层纠正为 {hub.last_floor_num} [PASS]")

    # 真正的第 1 层样本必须仍能正常选路（零回归）
    img_room1 = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 122744.png")))
    mock_ctrl.set_image(img_room1)
    mock_ctrl.clear_events()
    hub.last_floor_num = 0
    res_r1 = tasker.post_task("HandleFloor1ChoosePath", {"HandleFloor1ChoosePath": {"next": []}}).wait()
    r1_clicks = [e for e in mock_ctrl.events if e.kind == "click"]
    assert hub.last_floor_num == 1 and r1_clicks, (hub.last_floor_num, r1_clicks)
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
    hub.relocalize_pending = True
    hub.steps_since_battle = hub.max_no_progress_steps
    hub.navigator.blocked_streak = hub.max_blocked_streak
    assert explore._need_relocalize() is True
    esc.on_escaped_back_to_room()
    assert hub.relocalize_pending is False and hub.steps_since_battle == 0
    assert hub.navigator.blocked_streak == 0
    assert explore._need_relocalize() is False, "逃跑重进同一地块后不得再触发小地图重定位"
    print("  [c1] 逃跑重进: 重定位标志/步数/受阻计数全部清零，_need_relocalize()=False [PASS]")

    # ---------- (d) SPEED-1：单场唯一权威召唤物检测 ----------
    # ITEM-2 默认关闭召唤物检测后，本段专门回归「数一次就够」的历史能力，必须显式打开开关
    hub.enable_summon_check = True
    import custom.maa_custom as maa_mod

    call_count = {"n": 0}
    orig_count = maa_mod.count_left_summon_bars

    def _counting(image):
        call_count["n"] += 1
        return orig_count(image)

    img_combat = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 123045.png")))
    maa_mod.count_left_summon_bars = _counting
    try:
        hub.reset_battle_state()
        hub.skill_cached_box = None
        mock_ctrl.set_image(img_combat)
        tasker.post_task("TestCombatFight", {"TestCombatFight": {"next": []}}).wait()
        first_calls = call_count["n"]
        assert first_calls == 1, f"首回合应只做 1 次召唤物检测，实际 {first_calls}"
        assert hub.skill_cached_box is not None, "首回合必须缓存「堡垒」坐标"
        assert hub.in_battle_verified is True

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
        f"  [d1] 召唤物权威检测: 首回合 {first_calls} 次 + 缓存坐标 {hub.skill_cached_box}；"
        f"后续回合 {second_calls} 次（直接点击） [PASS]"
    )

    img_confirm = ensure_720p(read_image_unicode(sample_path("屏幕截图 2026-12-10 233429.png")))
    hub.reset_battle_state()
    hub.verified_summon_count = -1
    mock_ctrl.set_image(img_confirm)
    mock_ctrl.clear_events()
    tasker.post_task("TestPressToFightConfirm", {"TestPressToFightConfirm": {"next": []}}).wait()
    lp = [e for e in mock_ctrl.events if e.kind == "long_press"]
    assert lp, "长按进战动作未执行"
    assert hub.verified_summon_count == -1, "PressToFight 不得再做召唤物检测（交由战斗首回合唯一权威检测）"
    print("  [d2] PressToFight: 只长按进战、不再重复数召唤物（verified_summon_count 保持 -1） [PASS]")

    # [d3] 回归：战斗已结束回到房间时，缓存快路径绝不允许对旧坐标盲点（否则会静默空转）
    hub.in_battle_verified = True
    hub.skill_cached_box = (145, 1099, 91, 28)
    mock_ctrl.set_image(img_room11)
    mock_ctrl.clear_events()
    res_stale = tasker.post_task("HandleCombatFight", {"HandleCombatFight": {"next": []}}).wait()
    stale_clicks = [e for e in mock_ctrl.events if e.kind == "click"]
    assert not res_stale.succeeded and not stale_clicks, f"房间画面禁止走缓存快路径盲点: {stale_clicks}"
    print("  [d3] 缓存快路径安全性: 回到房间画面时不命中、不盲点 [PASS]")

    # ---------- (e) SPEED-2 / SPEED-4 ----------
    hub.navigator.reset(2)
    hub.in_battle_verified = False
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
    from custom.maa_custom import (
        MAP_MATCH_SCALES,
        PIN_CLICK_Y_MAX,
        MONUMENT_MAP_META,
        avoid_bottom_buttons,
        configure_interaction_jitter,
        ctrl_long_press,
        install_click_jitter,
        is_monster_tag_text,
        jitter_offset,
        match_map_template,
        scale_click_offset,
    )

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
    assert ezra["click_offset"] == (-60, -60), "以斯拉首选是 2.0x 重标定后的 (-60,-60)"
    assert (-20, 220) in ezra["candidate_offsets"], "红圈等价点 (-20,220) 必须保留为第 2 候选"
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
    hub.relocalize_pending = False
    hub.steps_since_battle = 0
    hub.navigator.blocked_streak = 0
    hub.navigator.steps_since_new_cell = 0
    assert explore._need_relocalize() is False, "打完怪后不应立即重开小地图"
    hub.steps_since_battle = hub.max_no_progress_steps
    assert explore._need_relocalize() is True, "步数达阈值必须重新校准"
    hub.steps_since_battle = 0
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
    hub.opens_without_progress = hub.max_opens_without_progress
    assert hub.opens_without_progress >= hub.max_opens_without_progress, "连续无进展阈值必须能触发脱困"
    hub.opens_without_progress = 0
    hub.minimap_opens_this_floor = 30
    assert hub.minimap_opens_this_floor < hub.hard_minimap_opens_per_floor, "正常清层 30 次开图不应触发硬上限"
    hub.minimap_opens_this_floor = 0
    # 同点位误点拉黑：24px 容差内累计 2 次（仅在点击后没进战时计入）
    hub.note_tag_point_miss(441, 447)
    assert hub.tag_point_blacklisted(441, 447) is False, "1 次误点不应立刻拉黑"
    hub.note_tag_point_miss(455, 460)
    assert hub.tag_point_blacklisted(441, 447) is True, "24px 容差内第 2 次应拉黑"
    assert hub.tag_point_blacklisted(700, 200) is False, "无关坐标不得被拉黑"
    hub.ignored_tag_points.clear()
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


def run_test_008(config: dict[str, Any]) -> bool:
    """[TEST-008] 误进普通模式校验 / 动态总层数（OF N）/ 楼层单调递增护栏。"""
    print("\n========== [TEST-008] 模式校验·动态总层数·单调递增护栏 ==========")
    from custom.maa_custom import (
        EVENT_MONUMENT_FLOORS,
        apply_monotonic_floor_guard,
        apply_total_floors_lock,
        correct_room1_misread,
        is_wrong_monument_mode,
    )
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
    hub_g.last_floor_num = 3
    frames, secs = hub_g.note_floor_reading(11)
    assert frames == 1 and secs >= 0.0, (frames, secs)
    assert hub_g.note_floor_reading(11)[0] == 2, "同一读数连续出现必须累加"
    assert hub_g.note_floor_reading(3)[0] == 1, "换了读数必须从 1 重新计数"
    hub_g.forget_floor_context()
    assert hub_g.last_floor_num == 0 and hub_g.floor_reading_frames == 0 and hub_g.floor_reading_value == 0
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
    from custom.maa_custom import (
        DRAWER_READY_MAX_CD_MIN,
        drawer_row_is_ready,
        monster_targets_within_one_hop,
        parse_drawer_cd_minutes,
    )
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
    nav = hub.navigator
    nav.reset(2)
    room_frame = ensure_720p(read_image_unicode(sample_path("nav_still_before.png")))
    # 合成「同层清完怪」的小地图帧：把 123032 的绿描边整块 inpaint 掉，石台与玩家位置不变
    cleared_frame = ensure_720p(
        read_image_unicode(sample_path("synth_floor_cleared.png"))
    )
    assert detect_minimap_green_monsters(cleared_frame)["green_pixels"] == 0

    hub.post_battle_check_pending = False
    assert act._should_verify_after_battle(nav, None) is False, "没打完怪不该开图"
    hub.post_battle_check_pending = True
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
    assert hub.post_battle_check_pending is False, "核图后必须清掉待核标记，避免反复开图"
    mock_ctrl.on_click_hook = None
    print("  [4] 战后核图：开图 2 次（首帧 0 怪就地补第 2 帧）即确认清层，不再横跳 [PASS]")

    print("========== [TEST-009] 全部断言通过！ ==========\n")
    return True


def run_test_010(config: dict[str, Any]) -> bool:
    """[TEST-010] 长按进战熔断：已是战斗面板不补按、连续 3 次未就绪即中止长按、熔断期内不再识别。"""
    print("\n========== [TEST-010] 长按进战 3 次熔断 / v1.0 稳定基线 ==========")
    from custom.maa_custom import (
        PRESS_TO_FIGHT_MAX_NOT_READY,
        PRESS_TO_FIGHT_SUPPRESS_SEC,
    )

    assert PRESS_TO_FIGHT_MAX_NOT_READY == 3, PRESS_TO_FIGHT_MAX_NOT_READY
    assert 0 < PRESS_TO_FIGHT_SUPPRESS_SEC <= 15, PRESS_TO_FIGHT_SUPPRESS_SEC
    print(f"  [1] 熔断阈值＝连续 {PRESS_TO_FIGHT_MAX_NOT_READY} 次，抑制 {PRESS_TO_FIGHT_SUPPRESS_SEC:.0f}s [PASS]")

    mock_ctrl = MockScreenshotController()
    _, _, tasker, hub = build_maa_engine(config, controller=mock_ctrl)
    img_confirm = read_image_unicode(sample_path("屏幕截图 2026-12-10 233429.png"))
    img_combat = read_image_unicode(sample_path("ut_combat_2summons.png"))

    # [2] 长按其实已生效、画面已是战斗指令面板：绝不再补按（009 run2 第 5 层在这里连按 42 次）
    hub.press_to_fight_not_ready_streak = 2
    hub.press_to_fight_suppressed_until = 0.0
    mock_ctrl.set_image(img_combat)
    mock_ctrl.clear_events()
    job_guard = tasker.post_task("TestPressToFightGuard").wait()
    lp_guard = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert job_guard.succeeded and not lp_guard, f"已在战斗面板时不得补按: {mock_ctrl.events}"
    assert hub.press_to_fight_not_ready_streak == 0, "进了战斗面板必须清零连击计数"
    print("  [2] 画面已是战斗指令面板 -> 0 次补按，连击计数清零 [PASS]")

    # [3] 连续 3 次长按后技能栏仍未就绪（mock 下 wait_for_combat_panel 立即返回 False）：第 3 次必须中止
    hub.press_to_fight_not_ready_streak = 0
    hub.press_to_fight_suppressed_until = 0.0
    hub.relocalize_pending = False
    mock_ctrl.set_image(img_confirm)
    press_count = 0
    for i in range(1, PRESS_TO_FIGHT_MAX_NOT_READY + 1):
        mock_ctrl.clear_events()
        job = tasker.post_task("TestPressToFightConfirm").wait()
        lp = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
        assert job.succeeded and len(lp) == 1, f"第 {i} 次应恰好长按 1 次: {mock_ctrl.events}"
        press_count += len(lp)
        if i < PRESS_TO_FIGHT_MAX_NOT_READY:
            assert hub.press_to_fight_not_ready_streak == i, hub.press_to_fight_not_ready_streak
            assert hub.press_to_fight_suppressed_until == 0.0, "未到上限不得熔断"
    assert press_count == PRESS_TO_FIGHT_MAX_NOT_READY, press_count
    assert hub.press_to_fight_suppressed_until > time.time(), "第 3 次后必须进入熔断抑制"
    assert hub.press_to_fight_not_ready_streak == 0, "熔断后连击计数必须清零"
    assert hub.relocalize_pending is True, "熔断后必须请求重定位，退回房间重扫标签"
    assert hub.press_to_fight_suppress_sec == PRESS_TO_FIGHT_SUPPRESS_SEC * 2, (
        f"熔断后抑制时长必须递进，实际 {hub.press_to_fight_suppress_sec}"
    )
    print(
        f"  [3] 连按 {PRESS_TO_FIGHT_MAX_NOT_READY} 次未进战 -> 立即熔断、请求重定位、"
        f"抑制时长递进到 {hub.press_to_fight_suppress_sec:.0f}s [PASS]"
    )

    # [4] 熔断期内识别器直接不命中：绝不再长按（把抑制窗口拉长到超过单次任务重试窗口）
    hub.press_to_fight_suppressed_until = time.time() + 40.0
    mock_ctrl.clear_events()
    t_supp = time.time()
    tasker.post_task("TestPressToFightConfirm").wait()
    lp_after = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert not lp_after, f"熔断期内不得再长按: {mock_ctrl.events}"
    print(f"  [4] 熔断期内「长按进入战斗」识别器不命中 -> 0 次长按（{time.time() - t_supp:.1f}s 空转）[PASS]")

    # [5] 抑制到期后恢复识别，长按照常发生
    hub.press_to_fight_suppressed_until = 0.0
    hub.press_to_fight_suppress_sec = PRESS_TO_FIGHT_SUPPRESS_SEC
    mock_ctrl.clear_events()
    job_resume = tasker.post_task("TestPressToFightConfirm").wait()
    lp_resume = [ev for ev in mock_ctrl.events if ev.kind == "long_press"]
    assert job_resume.succeeded and len(lp_resume) == 1, "抑制到期后必须恢复长按"
    hub.press_to_fight_suppressed_until = 0.0
    hub.press_to_fight_not_ready_streak = 0
    print(f"  [5] 抑制到期后恢复识别：长按 ({lp_resume[0].x},{lp_resume[0].y}) {lp_resume[0].duration}ms [PASS]")

    # [6] 双选项卡片落点：开启失败重试时下移，且不越出面板底部
    from custom.maa_custom import CARD_SELECT_RETRY_OFFSET_PX, apply_card_select_offset

    assert CARD_SELECT_RETRY_OFFSET_PX == 90, CARD_SELECT_RETRY_OFFSET_PX
    assert apply_card_select_offset(880) == 880
    assert apply_card_select_offset(880, offset_px=CARD_SELECT_RETRY_OFFSET_PX) == 970, "重试必须下移落到活动卡"
    assert apply_card_select_offset(880, attempt=1) == 910
    assert apply_card_select_offset(980, offset_px=CARD_SELECT_RETRY_OFFSET_PX) == 990, "不得越过面板底部"
    assert apply_card_select_offset(700, offset_px=-90) == 740, "不得高于面板顶部"
    print("  [6] 卡片落点 880 -> 重试 970（钳制 740..990），首次开启不受影响 [PASS]")

    # [7] 门前浮窗配对：碑名必须和「点击进入」在同一块浮窗里，右侧活动挂件上的碑名不算
    from custom.maa_custom import pick_floating_tag_center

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
    applied = apply_mode({}, BASE_DIR)
    assert applied["mode_id"] == "event_monument_12f", applied.get("mode_id")
    assert applied["monument"]["monument_order"] == mode["monument_order"], applied["monument"]
    assert hub.expected_floors == 12 and hub.total_floors == 12, (hub.expected_floors, hub.total_floors)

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

    from custom import maa_custom as mc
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


def run_open_once_controlled(config: dict[str, Any], target_monument: str) -> int:
    """受控单步实机验证（不开启无人值守死循环）：
    - 若当前已在战斗或纪念碑房间内：演示开机自检接管单步/单层后安全停止；
    - 若当前在大地图：只执行「寻路至指定纪念碑 -> 打开进门双选项 -> 选中下方活动卡 -> 长按进入看到房间 1 OF 12 -> 点离开回到大地图」即刻安全退出。
    """
    print(f"\n========== [CONTROLLED VERIFY] 受控单步实机验证 (目标={target_monument}) ==========")
    _, ctrl, tasker, hub = build_maa_engine(config, controller=None)
    img, info = inspect_live_screen(tasker, ctrl, hub)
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

    hub.target_monument_to_open = target_monument
    print(f"[Controlled Verify] 开始单碑开启闭环: {target_monument} (只开不打，确认房间 1 OF 12 后立刻点离开回大地图并停机)...")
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
    """受控单座纪念碑 1~12 层完整实机通关验收（打通第 12 层头目并点击「离开纪念碑」回到大地图后立即退出，零后台残留）：
    - 若开机已在关卡或战斗内：直接断点续打至第 12 层通关回大地图；
    - 若开机在大地图：优先进入日常活动已有槽位，否则直接进入指定纪念碑并一口气打通至第 12 层离塔。
    """
    print(f"\n========== [CLEAR ONCE] 受控单座纪念碑实机通关至第 12 层离塔 (目标={target_monument}) ==========")
    _, ctrl, tasker, hub = build_maa_engine(config, controller=None)
    t_start = time.time()
    img, info = inspect_live_screen(tasker, ctrl, hub)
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
                recover_to_clean_overworld(tasker, ctrl, hub)
                hub.target_monument_to_open = target_monument
                print(f"[ClearOnce] 日常活动无待续槽位，直接开启并进入 {target_monument} 连续攻略 1~12 层...")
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
            entered_level = True
            overworld_rounds = 0
        # 必须先真正进过关卡，才允许把「回到大地图」当成通关，防止没进去就宣告通关
        if cur_info["screen"] == "overworld" and entered_level:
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
    boot_scr = boot_info["screen"]
    boot_floor = boot_info.get("floor") or (0, 0)
    wrong_mode = is_wrong_monument_mode(boot_floor[1], hub.expected_floors)
    hub.state.begin_session(
        resume_active=boot_scr in ("combat", "monument_room") and not wrong_mode,
        lifetime_s=hub.monument_lifetime_s,
    )

    print("==============================================================")
    print(" 《Hero of Aethric》活动纪念碑全自动脚本已启动 (MaaFramework)")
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
        print("[Startup Detector] >>> 角色已在纪念碑关卡/战斗画面内！立即启动断点续打接管当前纪念碑 <<<")
        if boot_info["sub_state"] == "minimap_open":
            ctrl.post_click(360, 1185).wait()
            interruptible_sleep(0.85, hub, tasker)
        if wrong_mode or boot_info["sub_state"] == "leave_confirm":
            print("[Startup Detector] 检测到其他模式或退塔确认框，先核实退出结果。")
            if not exit_monument_room_or_abort(ctrl, hub, ocr_items=lambda im: ocr_screen_items(tasker, hub, im)):
                return hub.fatal_reason
            hub.state.set_current_monument(None)
        else:
            run_task_interruptible(tasker, hub, "ClearActiveMonument")
            if hub.fatal_reason:
                return hub.fatal_reason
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
        sanitize_stale_round_state_on_overworld(hub)

    empty_round_streak = 0
    # ITEM-007：13 层纪念碑变体下楼层号 OCR 不稳时，ClearActiveMonument 会在「已在内部」
    # 分支里快速返回而不推进（实测空转 2 小时），用连续快速返回次数做卡死熔断
    fast_return_streak = 0
    # 退塔二次确认框的 OCR 兜底：模板 leave_confirm_yes.png 漏检时靠它找「确认」按钮
    ocr_fn = lambda im: ocr_screen_items(tasker, hub, im)  # noqa: E731

    def leave_room_or_stop() -> Optional[str]:
        """退塔；失败则返回停机原因（调用方直接 return 它），成功返回 None。"""
        if exit_monument_room_or_abort(ctrl, hub, ocr_items=ocr_fn):
            return None
        return hub.fatal_reason

    while True:
        check_stop_signal(hub, tasker)
        if one_round and hub.state.round_state["session_round"] > 1:
            return "已切到第 2 轮，按单轮限制停止，未开启新碑"
        if hub.fatal_reason:
            return hub.fatal_reason
        opened_before = len(hub.state.round_state.get("opened_monuments", []))
        opened_this_round = 0
        entered_slots_this_round = 0

        # ---------- 阶段 1：麦若普斯大地图跑图全开 4 座纪念碑 ----------
        if hub.state.round_state.get("phase") == "opening":
            opened_set = set(hub.state.round_state.get("opened_monuments", []))
            for m_name in hub.monument_order:
                check_stop_signal(hub, tasker)
                if m_name in opened_set:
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

                print(f"\n[Phase 1] >>> 前往开启纪念碑: {m_name} <<<")
                hub.target_monument_to_open = m_name
                # 开启失败（误进 13 层普通模式 / 门前浮窗没扫到）时换一个卡片落点重试一次，
                # 而不是整座碑直接跳过一整轮（2026-12-12 010 首轮：瓦肯、以斯拉就这样被白扔）
                hub.card_select_offset_px = 0
                hub.drawer_cooldown_hit = False
                ok = False
                entered_level = False
                for open_try in range(2):
                    ok, _ = run_task_interruptible(tasker, hub, "OpenSingleMonument")
                    # 进塔后 ModeCheck 发现误进普通模式且退塔失败时，hub 会记下 fatal_reason：
                    # 直接停机，绝不再落进 Phase 2 → Phase 7 无限重开同一座碑
                    if hub.fatal_reason:
                        return hub.fatal_reason
                    if ok:
                        opened_this_round += 1
                        break
                    if hub.drawer_cooldown_hit:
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
                        hub.card_select_offset_px = CARD_SELECT_RETRY_OFFSET_PX
                        print(
                            f"[Phase 1] {m_name} 第 1 次开启失败，卡片落点下移 "
                            f"{CARD_SELECT_RETRY_OFFSET_PX}px 重试一次..."
                        )
                hub.card_select_offset_px = 0
                if ok is False and not entered_level:
                    print(f"[Phase 1] {m_name} 两次开启均未成功，安全复位大地图后继续下一座。")
                if entered_level:
                    break

            hub.state.set_phase("clearing")

        # ---------- 阶段 2 ~ 6：日常活动槽位逐个进入 + 4路不重复 + 全清 + 选箱 + Boss ----------
        if hub.state.round_state.get("phase") == "clearing":
            max_slot_attempts = len(hub.monument_order) + 2
            for slot_try in range(max_slot_attempts):
                check_stop_signal(hub, tasker)
                if hub.state.all_monuments_finished_this_round():
                    break

                # 若不在 daily_modal 则确保处于干净大地图再找右侧日常活动圆标
                _, cur_info = inspect_live_screen(tasker, ctrl, hub)
                if cur_info["screen"] in ("combat", "monument_room"):
                    cur_m = hub.state.round_state.get("current_monument")
                    # 断点续打也必须是活动模式：13 层是普通纪念碑（大纪念碑·默认模式），
                    # 在里面清完既耗掉整个窗口、又会被 11/13 的标题字形误读拖死（008 实测空转 2 小时）
                    cur_floor = cur_info.get("floor") or (0, 0)
                    if is_wrong_monument_mode(cur_floor[1], hub.expected_floors):
                        print(
                            f"[Phase 2-6][ModeCheck] 当前在 {cur_floor[1]} 层普通纪念碑内"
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
                    t_clear = time.time()
                    run_task_interruptible(tasker, hub, "ClearActiveMonument")
                    clear_secs = time.time() - t_clear
                    _, after_info = inspect_live_screen(tasker, ctrl, hub)
                    stalled = (
                        clear_secs < 60.0
                        and after_info["screen"] in ("combat", "monument_room")
                    )
                    fast_return_streak = fast_return_streak + 1 if stalled else 0
                    if fast_return_streak >= 6:
                        cur_name = hub.state.round_state.get("current_monument") or cur_m
                        print(
                            f"[Phase 2-6][卡死熔断] {cur_name} 连续 {fast_return_streak} 次在"
                            f"纪念碑内部 <60s 空转未推进（楼层号疑似无法识别），强制退塔并记为失败跳过。"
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
                    recover_to_clean_overworld(tasker, ctrl, hub)
                    break

                entered_slots_this_round += 1
                _, slot_info = inspect_live_screen(tasker, ctrl, hub)
                slot_floor = slot_info.get("floor") or (0, 0)
                if is_wrong_monument_mode(slot_floor[1], hub.expected_floors):
                    slot_m = hub.state.round_state.get("current_monument")
                    print(
                        f"[Phase 2-6][ModeCheck] 日常槽位进成了 {slot_floor[1]} 层普通纪念碑"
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
                print("[Phase 3-6] >>> 开始攻略当前纪念碑 (1~12层) <<<")
                run_task_interruptible(tasker, hub, "ClearActiveMonument")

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

        # ---------- 阶段 7：1 小时独立冷却计时器与无人值守循环 ----------
        print("\n[Phase 7] 本轮纪念碑已处理完毕，进入独立冷却监控...")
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

    return "主循环已退出"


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
        # 进门面板用来定卡片落点；点中卡片后画面切到房间（判定进塔成功）
        mock_ctrl.set_image(sample)
        mock_ctrl.on_click_hook = lambda x, y: room_img
        mock_ctrl.clear_events()
        ok_m, _ = run_task_interruptible(
            tasker, hub, "SelectEventCardAndLongPress", {"SelectEventCardAndLongPress": {"next": []}}
        )
        mock_ctrl.on_click_hook = None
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
    hub.fatal_reason = ""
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
    hub.fatal_reason = ""
    fatal_png = hub.project_root / "logs" / "smoke" / "leave_room_failed.png"
    assert exit_monument_room_or_abort(mock_ctrl, hub, max_tries=1, ocr_items=ocr_fn) is False
    assert hub.fatal_reason, "退塔失败必须写出停机原因"
    assert fatal_png.exists(), "退塔失败必须落盘现场截图"
    print(f"  [7] 退塔熔断停机: 现场截图已落盘 + 停机原因「{hub.fatal_reason[:28]}…」[PASS]")
    hub.fatal_reason = ""

    # [8] 弹窗动画竞态：前 2 帧空白 / 只有标题动画中，第 3 帧才渲染出完整双卡面板
    blank_frame = np.zeros_like(hi_modal)
    title_only = hi_modal.copy()
    title_only[620:, :] = 0  # 只剩顶部「大纪念碑」标题，下半截活动卡与按钮还没画出来
    mock_ctrl.set_image_sequence([blank_frame, title_only, hi_modal, hi_modal])
    mock_ctrl.on_click_hook = lambda x, y: room_img
    mock_ctrl.clear_events()
    ok_w, _ = run_task_interruptible(
        tasker, hub, "SelectEventCardAndLongPress", {"SelectEventCardAndLongPress": {"next": []}}
    )
    mock_ctrl.on_click_hook = None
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
    hub.last_floor_num = 12
    hub.total_floors = 12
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

    from custom.maa_custom import resume_journey_point, ExploreNormalFloorAct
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
    hub.navigator.current_platform_id = 2
    for _ in range(2):
        hub.note_tag_point_miss(328, 523)
    assert hub.tag_point_blacklisted(328, 523)
    assert not hub.tag_point_blacklisted(328, 382)
    hub.navigator.current_platform_id = 3
    assert not hub.tag_point_blacklisted(328, 523)
    hub.navigator.current_platform_id = 2
    guard = read_image_unicode(sample_path("guard_20261213.png"))
    mock_ctrl.clear_events()
    mock_ctrl.set_image_sequence([guard, new_confirm, overworld_img])
    hub.state.set_current_monument("瓦肯纪念碑")
    with patch("custom.maa_custom.run_ocr_items", return_value=[]):
        assert not ExploreNormalFloorAct(hub)._escape_floor_when_navigation_stuck(
            SimpleNamespace(), mock_ctrl, guard
        )
    assert [(ev.x, ev.y) for ev in mock_ctrl.events] == [(53, 148), hit["pos"]]
    assert not hub.fatal_reason and "瓦肯纪念碑" in hub.state.round_state["failed_monuments"]
    print("  [17] 第七层误点仅屏蔽同台同位置，退塔两次点击后退出探索 [PASS]")
    print("========== [TEST-013] 全部断言通过！ ==========")
    return True


def run_test_gui() -> None:
    """桌面 GUI 薄壳自检（013）：接口契约 / 配置隔离 / 子进程启停 / 关窗无心跳清理。

    由桌面客户端发起的 --test-all 会带 MAA_GUI_CHILD=1，此时跳过本轮以免自检递归拉起自己。
    """
    if os.environ.get("MAA_GUI_CHILD") == "1":
        print("\n[GUI] 当前自检由桌面客户端发起，跳过 GUI 薄壳自检（避免递归）。")
        return
    from gui.test_gui import run_gui_selftest

    assert run_gui_selftest() == 0, "GUI 薄壳自检未通过，详见上方 FAIL 项"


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
        help="受控单座纪念碑 1~12 层完整实机通关：打通第 12 层头目并点击离开纪念碑回到大地图后立即退出",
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

    args = parser.parse_args()
    if args.list_modes:
        print(f"可用模式（默认 {DEFAULT_MODE}）：")
        for mid in list_modes(BASE_DIR):
            try:
                m = load_mode(BASE_DIR, mid)
                print(f"  - {mid}: {m.get('display_name', '')} 层数={m.get('expected_floors')}")
            except Exception as exc:  # noqa: BLE001
                print(f"  - {mid}: 配置有误 -> {exc}")
        return 0
    try:
        config = load_config(args.mode)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[Mode] 模式加载失败：{exc}")
        return 2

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
        ran_any_test = True
    if args.test_gui or args.test_all:
        run_test_gui()
        ran_any_test = True
    if args.probe_live:
        run_probe_live(config)
        ran_any_test = True

    if ran_any_test:
        return 0

    try:
        if args.clear_once:
            return run_clear_once_controlled(config, args.clear_once.strip())
        if args.open_once:
            return run_open_once_controlled(config, args.open_once.strip())
        exit_reason = run_unattended_loop(config, reset_state=args.reset_state, one_round=args.one_round)
        print(f"\n[Exit] 无人值守主循环结束：{exit_reason}。状态已安全保存至 state/ 目录。")
    except (KeyboardInterrupt, GracefulStopRequested) as exc:
        print(f"\n[Exit] 脚本已优雅停机 ({exc})，状态已安全保存至 state/ 目录。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

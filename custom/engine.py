"""控制器、任务引擎、恢复与停机。"""
from __future__ import annotations

import numpy as np
import re
import shutil
import subprocess
import tempfile
import time
from maa.controller import AdbController, CustomController
from maa.define import LoggingLevelEnum, MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum
from maa.pipeline import JOCR, JRecognitionType
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit
from pathlib import Path
from typing import Any, Optional
from custom.maa_custom import register_all_custom_components
from custom.modals import unknown_modal
from custom.modes import apply_mode
from custom.runtime import RuntimeHub, install_click_jitter
from custom.screen_state import classify_screen_state, find_close_x_button
from custom.state_manager import load_json_utf8
from custom.vision_utils import ensure_720p, imwrite_utf8


PROJECT_ROOT = Path(__file__).resolve().parents[1]


# 运行根目录：整目录搬迁/换机器后所有路径都基于它（011 路径相对化）
BASE_DIR = PROJECT_ROOT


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


# ==================== 非阻塞轮询等待与 MaaFramework 失败节点诊断 ====================


def check_stop_signal(hub: RuntimeHub, tasker: Optional[Tasker] = None) -> None:
    """检查 STOP.txt 或 stop_requested，若触发则通知 Tasker 停止并抛出 GracefulStopRequested。"""
    if hub.session.fatal_reason:
        raise GracefulStopRequested(hub.session.fatal_reason)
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
        hub.session.stop_requested = True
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
        hub.session.stop_requested = True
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
        if hub.session.is_live and hub.session.fatal_reason and "现场=" in hub.session.fatal_reason:
            raise GracefulStopRequested(hub.session.fatal_reason)
        # 无节点命中时框架本身已有超时。不要再用“小于 60 秒”过滤超时结果。
        if entry == "ClearActiveMonument" and hub.session.is_live and not hub.should_stop() and not hub.session.fatal_reason:
            img = ensure_720p(tasker.controller.post_screencap().wait().get())
            unknown_modal(hub, img, lambda im: ocr_screen_items(tasker, hub, im), "清碑任务超时或动作未完成")
            raise GracefulStopRequested(hub.session.fatal_reason)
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

        if scr == "unknown" and info["sub_state"] == "daily_reward":
            interruptible_sleep(1.2, hub, tasker)
            continue
        close_pt = info.get("close_pt") or find_close_x_button(img, hub.templates_dir)
        if scr == "world_map" and close_pt is None:
            close_pt = (359, 1195)

        if close_pt is not None:
            print(
                f"[ScreenGuard] 检测到二级界面 ({scr}:{info['sub_state']})，"
                f"点击{'继续' if scr == 'daily_reward' else '关闭'} {close_pt} (尝试 {attempt}/{max_tries})..."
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
    if hub.session.is_live and info_end["screen"] == "unknown":
        unknown_modal(hub, img_end, lambda im: [(t, None, 0) for t in info_end["texts"]], "开机页面无法识别")
    abort_shot = hub.project_root / "logs" / "smoke" / "guardrail_abort.png"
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
    if not mumu_mgr and Path(adb_path).is_file():
        sibling = Path(adb_path).resolve().parent / "MuMuManager.exe"
        if sibling.is_file():
            mumu_mgr = str(sibling)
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
    hub.session.is_live = False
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
    hub.session.is_live = not isinstance(controller, CustomController)
    hub.apply_interaction_jitter(live=hub.session.is_live)
    if hub.session.is_live:
        install_click_jitter(controller)
    return resource, controller, tasker, hub

"""MaaAethric 桌面 GUI 后端：纯标准库本地 HTTP 服务 + 子进程托管 + 页面心跳看门狗。

职责边界（013 任务单）：本文件只做「读状态 / 写 config/user.json / 起停子进程 / 转发日志 /
拉起 Edge app 窗口」，**不 import cv2、maa，也不碰 main.py 的探索/战斗/进碑逻辑**。

命令行：
  python gui/server.py                # 起服务并拉起 Edge app 独立窗口
  python gui/server.py --no-browser   # 只起服务（调试 / 单测）
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from urllib.parse import parse_qs
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

GUI_DIR = Path(__file__).resolve().parent
BASE_DIR = GUI_DIR.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

APP_VERSION = "1.5.10-fix1"
STATIC_DIR = GUI_DIR / "static"
STATE_DIR = BASE_DIR / "state"
LOGS_DIR = BASE_DIR / "logs"
CONFIG_PATH = BASE_DIR / "config.json"
USER_CONFIG_PATH = BASE_DIR / "config" / "user.json"

# 心跳超时只作为「拿不到浏览器进程句柄」时的孤儿清理兜底，且 bot 运行中永不生效。
HEARTBEAT_TIMEOUT_SEC = 300.0
# 窗口进程退出收尾：Edge 启动器可能先把活移交给别的进程再自己退出，所以刚启动的 GRACE 秒内不认；
# 页面还在心跳（后台节流已用 --disable-*-throttling 关掉）就说明窗口没关，同样不收尾。
BROWSER_EXIT_GRACE_SEC = 12.0
BROWSER_EXIT_STALE_SEC = 6.0
BROWSER_EXIT_CONFIRM_SEC = 3.0
# pagehide/beacon 只是「窗口卸载」提示：按 F5 刷新也会触发，所以只记提示，
# 等心跳真空 + 浏览器句柄消失才收尾，绝不因为一次刷新把服务端关掉。
UNLOAD_HINT_STALE_SEC = 4.0
STOP_GRACE_SEC = 8.0
LOG_KEEP = 3000

DEFAULT_MONUMENTS = ["瓦肯纪念碑", "以斯拉纪念碑", "索尔纪念碑", "狄蜜特纪念碑"]
RESERVED_LABELS = {
    "tower": "塔模式",
    "wrb": "W/R/B 模式",
}

# 允许写入 config/user.json 的字段白名单：GUI 永远不碰只读的 config.json 与 config/modes/*.json
ALLOWED_USER_KEYS: dict[str, tuple[str, ...]] = {
    "adb": ("adb_path", "mumu_manager_path", "address", "auto_detect", "use_mumu_extras", "mumu_index"),
    "combat": ("skill_keyword",),
    "exploration": ("chest_priority",),
}
TOP_LEVEL_STRING_KEYS = ("mode_id",)

# ---------------------------------------------------------------- 日志缓冲

_LOG_LOCK = threading.Lock()
_LOG_LINES: deque[dict[str, Any]] = deque(maxlen=LOG_KEEP)
_LOG_SEQ = 0
_LOG_FILE_LOCK = threading.Lock()


def _log_file_path() -> Path:
    return LOGS_DIR / f"gui-{time.strftime('%Y%m%d')}.log"


_NOISE_SUBSTRINGS: tuple[str, ...] = (
    "after convert, x_point:",
    "nemu_connect",
    "connect not same day",
    "product: mumuplayer",
)
_NOISE_DEVICE_RE = re.compile(
    r"^\s*x:\s*\d+,\s*y:\s*\d+,\s*width:\s*\d+,\s*height:\s*\d+", re.IGNORECASE
)


def should_push_to_frontend(text: str) -> bool:
    """判断一行日志是否推给前端：只挡 MaaFramework 底层坐标噪音，业务行一律保留。"""
    line = str(text).replace("\r", "").strip()
    if not line:
        return False
    low = line.lower()
    for needle in _NOISE_SUBSTRINGS:
        if needle in low:
            return False
    if _NOISE_DEVICE_RE.match(line):
        return False
    return True


def append_log(kind: str, text: str) -> None:
    """日志落盘保持全量；内存环形缓冲（给前端）只收非噪音行。"""
    global _LOG_SEQ
    line = str(text).replace("\r", "").rstrip()
    if not line.strip():
        return
    push = should_push_to_frontend(line)
    with _LOG_LOCK:
        _LOG_SEQ += 1  # seq 对每一行都递增，过滤只影响是否入缓冲，since 增量拉取不受影响
        if push:
            _LOG_LINES.append(
                {"seq": _LOG_SEQ, "t": time.strftime("%H:%M:%S"), "kind": kind, "text": line}
            )
    try:
        with _LOG_FILE_LOCK:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            with _log_file_path().open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{kind}] {line}\n")
    except Exception:  # 日志落盘失败不能影响主流程
        pass


def log_lines_since(since: int) -> tuple[list[dict[str, Any]], int]:
    with _LOG_LOCK:
        out = [dict(item) for item in _LOG_LINES if item["seq"] > since]
        return out, _LOG_SEQ


# ---------------------------------------------------------------- JSON / 状态读取


def read_json(path: Path, default: Any) -> Any:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data
    except Exception as exc:  # noqa: BLE001
        append_log("gui", f"[GUI] 读取 {path.name} 失败：{exc}")
    return json.loads(json.dumps(default))


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".gui-tmp")
    tmp.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    os.replace(tmp, path)


def app_version() -> str:
    try:
        vf = BASE_DIR / "VERSION.txt"
        if vf.is_file():
            m = re.search(r"v(\d+(?:\.\d+)*)", vf.read_text(encoding="utf-8", errors="ignore"))
            if m:
                return m.group(1)
    except Exception:  # noqa: BLE001
        pass
    return APP_VERSION


def python_executable() -> Path:
    """与 start.cmd 同序：包内 runtime → 项目 .venv → custom/.venv → 当前解释器。"""
    for cand in (
        BASE_DIR / "runtime" / "python.exe",
        BASE_DIR / ".venv" / "Scripts" / "python.exe",
        BASE_DIR / "custom" / ".venv" / "Scripts" / "python.exe",
    ):
        if cand.is_file():
            return cand
    return Path(sys.executable)


def mode_catalog() -> dict[str, Any]:
    """动态读 custom/modes.py:list_modes()；模块不可用时退回直接解析 json，GUI 不因此白屏。"""
    modes: list[dict[str, Any]] = []
    reserved: list[dict[str, str]] = []
    default = "event_monument_12f"
    try:
        from custom.modes import DEFAULT_MODE, RESERVED_MODES, list_modes, load_mode  # noqa: PLC0415

        default = DEFAULT_MODE
        reserved = [
            {"id": mid, "display_name": f"{RESERVED_LABELS.get(mid, mid)}（后续版本预留）"}
            for mid in RESERVED_MODES
        ]
        for mid in list_modes(BASE_DIR):
            try:
                m = load_mode(BASE_DIR, mid)
                modes.append(
                    {
                        "id": mid,
                        "display_name": m.get("display_name", mid),
                        "expected_floors": m.get("expected_floors"),
                        "description": m.get("description", ""),
                        "paths": m.get("four_paths", []),
                        "max_fights": m.get("max_fights"),
                        "available": True,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                modes.append({"id": mid, "display_name": mid, "available": False, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        append_log("gui", f"[GUI] 无法导入 custom.modes（{exc}），改用直接解析 config/modes/。")
        mdir = BASE_DIR / "config" / "modes"
        for p in sorted(mdir.glob("*.json")) if mdir.is_dir() else []:
            data = read_json(p, {})
            modes.append(
                {
                    "id": p.stem,
                    "display_name": data.get("display_name", p.stem),
                    "expected_floors": data.get("expected_floors"),
                    "description": data.get("description", ""),
                    "available": True,
                }
            )
        reserved = [
            {"id": mid, "display_name": f"{label}（后续版本预留）"}
            for mid, label in RESERVED_LABELS.items()
        ]
        default = modes[0]["id"] if modes else default
    user = read_json(USER_CONFIG_PATH, {})
    chosen = user.get("mode_id") or default
    if chosen not in [m["id"] for m in modes]:
        chosen = default
    return {"modes": modes, "reserved": reserved, "default": chosen}


def user_config() -> dict[str, Any]:
    data = read_json(USER_CONFIG_PATH, {})
    return data if isinstance(data, dict) else {}


def merged_setting(section: str, key: str) -> Any:
    """读配置时按 user.json → config.json 的优先级取有效值（只读，不写回）。"""
    base = read_json(CONFIG_PATH, {})
    sec = dict((base or {}).get(section) or {})
    over = user_config().get(section) or {}
    if isinstance(over, dict):
        sec.update(over)
    return sec.get(key)


def effective_settings() -> dict[str, Any]:
    out: dict[str, Any] = {"mode_id": mode_catalog()["default"]}
    for section, keys in ALLOWED_USER_KEYS.items():
        out[section] = {k: merged_setting(section, k) for k in keys}
    return out


# ---------------------------------------------------------------- 子进程托管


def _no_window_kwargs() -> dict[str, Any]:
    """pythonw 起的后端没有控制台；子进程必须显式无窗口，否则双击后会闪黑框。"""
    kw: dict[str, Any] = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw["startupinfo"] = si
    return kw


class ChildRunner:
    """同一时刻只允许一个挂机/自检子进程（防止两个进程抢同一个模拟器）。"""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.stop_file = base_dir / "STOP.txt"
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self.kind = ""
        self.argv: list[str] = []
        self.started_at = 0.0
        self.exit_code: Optional[int] = None
        self.ended_at = 0.0
        self._created_stop_file = False

    # -- 状态 --
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            alive = proc is not None and proc.poll() is None
            if proc is not None and not alive and self.exit_code is None:
                self.exit_code = proc.returncode
            return {
                "running": alive,
                "kind": self.kind,
                "pid": proc.pid if (proc is not None and alive) else None,
                "started_at": self.started_at,
                "elapsed": round(time.time() - self.started_at, 1) if (proc and alive) else 0.0,
                "exit_code": self.exit_code,
                "ended_at": self.ended_at,
                "argv": self.argv,
            }

    # -- 起 --
    def start(self, argv: list[str], kind: str) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("已有任务在运行，请先停止")
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
            env["MAA_GUI_CHILD"] = "1"
            append_log("gui", f"[GUI] 启动 {kind}：{' '.join(Path(a).name if i == 0 else a for i, a in enumerate(argv))}")
            proc = subprocess.Popen(
                argv,
                cwd=str(self.base_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **_no_window_kwargs(),
            )
            self._proc = proc
            self.kind = kind
            self.argv = argv
            self.started_at = time.time()
            self.exit_code = None
            self.ended_at = 0.0
            self._created_stop_file = False
            threading.Thread(target=self._pump, args=(proc, kind), daemon=True).start()
            return {"pid": proc.pid}

    def _pump(self, proc: subprocess.Popen[str], kind: str) -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                append_log(kind, raw.replace("\r", ""))
        except Exception as exc:  # noqa: BLE001
            append_log("gui", f"[GUI] 读子进程输出失败：{exc}")
        code = proc.wait()
        with self._lock:
            if self._proc is proc:
                self.exit_code = code
                self.ended_at = time.time()
                self._proc = proc  # 保留对象以便 status 展示 exit_code
        append_log("gui", f"[GUI] {kind} 子进程已退出，退出码 {code}")
        if code != 0:
            append_log("gui", f"[GUI] 警告：{kind} 退出码非 0（{code}），请查看上方日志。")

    # -- 停 --
    def request_stop(self) -> None:
        if self.running():
            try:
                if not self.stop_file.exists():
                    self.stop_file.write_text(
                        f"gui stop {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8"
                    )
                    self._created_stop_file = True
                    append_log("gui", "[GUI] 已写入 STOP.txt，等待子进程优雅停机…")
            except Exception as exc:  # noqa: BLE001
                append_log("gui", f"[GUI] 写 STOP.txt 失败：{exc}")

    def wait_exit(self, timeout: float) -> bool:
        with self._lock:
            proc = self._proc
        if proc is None:
            return True
        try:
            proc.wait(timeout=max(0.1, timeout))
            self._refresh_exit(proc)
            return True
        except subprocess.TimeoutExpired:
            return False

    def _refresh_exit(self, proc: subprocess.Popen[str]) -> None:
        """进程刚退出时读流线程可能还没回填 exit_code，这里按 returncode 兜一次。"""
        if proc.poll() is None:
            return
        with self._lock:
            if self.exit_code is None:
                self.exit_code = proc.returncode
                self.ended_at = self.ended_at or time.time()

    def force_kill(self) -> bool:
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        append_log("gui", f"[GUI] 强制终止子进程 {proc.pid}")
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    **_no_window_kwargs(),
                )
            else:
                proc.kill()
        except Exception as exc:  # noqa: BLE001
            append_log("gui", f"[GUI] 强杀失败：{exc}")
        return True

    def stop(self, grace: float = STOP_GRACE_SEC) -> dict[str, Any]:
        if not self.running():
            self._cleanup_stop_file()
            return {"ok": True, "already": True, "exit_code": self.exit_code}
        self.request_stop()
        exited = self.wait_exit(grace)
        if not exited:
            append_log("gui", f"[GUI] {grace:.0f} 秒内未退出，改为强制终止。")
            self.force_kill()
            self.wait_exit(3.0)
        with self._lock:
            proc = self._proc
        if proc is not None:
            self._refresh_exit(proc)
        self._cleanup_stop_file()
        return {"ok": True, "already": False, "exit_code": self.exit_code}

    def shutdown_child(self) -> None:
        try:
            if self.running():
                self.stop()
            else:
                self._cleanup_stop_file()
        except Exception as exc:  # noqa: BLE001
            append_log("gui", f"[GUI] 退出清理子进程异常：{exc}")

    def _cleanup_stop_file(self) -> None:
        try:
            if self._created_stop_file and self.stop_file.exists():
                self.stop_file.unlink()
                self._created_stop_file = False
                append_log("gui", "[GUI] 已删除本次创建的 STOP.txt")
        except Exception as exc:  # noqa: BLE001
            append_log("gui", f"[GUI] 删除 STOP.txt 失败：{exc}")


# ---------------------------------------------------------------- 单实例与窗口


def pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def instance_alive(port: int, timeout: float = 0.6) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def edge_executable() -> Optional[str]:
    for cand in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(cand).is_file():
            return cand
    found = shutil.which("msedge")
    return found


# 桌面窗口进程句柄：watchdog 靠它判断「窗口还在不在」，不靠浏览器心跳。
_BROWSER_LOCK = threading.Lock()
_BROWSER_PROC: Optional[subprocess.Popen[Any]] = None
_BROWSER_MODE = "none"


def _record_browser(proc: subprocess.Popen[Any], mode: str) -> None:
    global _BROWSER_PROC, _BROWSER_MODE
    with _BROWSER_LOCK:
        _BROWSER_PROC = proc
        _BROWSER_MODE = mode


def find_app_window_pid(needle: str = "") -> Optional[int]:
    """枚举顶层窗口，返回标题含 needle 的可见窗口所属进程号（找不到返回 None）。

    为什么不只看 msedge 进程句柄：实机 2026-12-12 验证到 Edge 启动器会把活移交给已有
    browser 进程后自己退出（poll() 立刻非 None），窗口却明明还在——只看句柄会误判「窗口已关」。
    窗口标题来自页面 <title>（MaaAethric v1.1.4），比启动器进程更接近用户看到的事实。

    needle 可用 MAA_GUI_WINDOW_NEEDLE 覆盖：自检用独有探针，免得把桌面上真实打开的另一份
    GUI 窗口当成自己这个实例的窗口（否则「关窗即停机」的断言永远等不到后端退出）。
    """
    if os.name != "nt":
        return None
    needle = needle or os.environ.get("MAA_GUI_WINDOW_NEEDLE", "").strip() or f"MaaAethric v{APP_VERSION}"
    user32 = ctypes.windll.user32
    found: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _visit(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if needle in buf.value:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append(int(pid.value))
        return True

    user32.EnumWindows(enum_proc(_visit), 0)
    return found[0] if found else None


def browser_process() -> Optional[subprocess.Popen[Any]]:
    with _BROWSER_LOCK:
        return _BROWSER_PROC


def browser_snapshot() -> dict[str, Any]:
    """给 /api/status 用的窗口进程状态；没有句柄（--no-browser / 回落默认浏览器）时 alive=False。"""
    with _BROWSER_LOCK:
        proc = _BROWSER_PROC
        mode = _BROWSER_MODE
    window_pid = find_app_window_pid()
    alive = window_pid is not None or (proc is not None and proc.poll() is None)
    return {
        "browser": mode,
        "browser_alive": alive,
        "browser_pid": proc.pid if (proc is not None and proc.poll() is None) else None,
        "window_pid": window_pid,
    }


def _split_env_command(cmd: str) -> list[str]:
    """拆 MAA_GUI_BROWSER_CMD：支持双引号包住带空格的路径，不做反斜杠转义。"""
    tokens: list[str] = []
    buf: list[str] = []
    in_quote = False
    for ch in cmd:
        if ch == '"':
            in_quote = not in_quote
            continue
        if ch.isspace() and not in_quote:
            if buf:
                tokens.append("".join(buf))
                buf = []
            continue
        buf.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def matching_edge_core(launcher: Path) -> Optional[Path]:
    """系统入口缺少并行程序集清单时，只接受同一安装目录下逐字节相同的 Edge。"""
    if launcher.parent.name != "Application" or launcher.parent.parent.name != "Edge":
        return None
    core = launcher.parents[2] / "EdgeCore"
    try:
        for version in core.iterdir():
            if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version.name):
                continue
            candidate = version / "msedge.exe"
            if (version / (version.name + ".manifest")).is_file() and candidate.is_file():
                if launcher.read_bytes() == candidate.read_bytes():
                    return candidate
    except OSError:
        return None
    return None


def open_app_window(url: str) -> str:
    """用 Edge app 模式弹无地址栏独立窗口；MAA_GUI_BROWSER_CMD 存在时改用测试替身命令。"""
    fake_cmd = os.environ.get("MAA_GUI_BROWSER_CMD", "").strip()
    if fake_cmd:
        argv = _split_env_command(fake_cmd)
        if argv:
            try:
                proc = subprocess.Popen(
                    [*argv, url],
                    cwd=str(BASE_DIR),
                    close_fds=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_no_window_kwargs(),
                )
                _record_browser(proc, "fake")
                append_log("gui", f"[GUI] 已用 MAA_GUI_BROWSER_CMD 拉起浏览器替身（pid={proc.pid}）。")
                return "fake"
            except Exception as exc:  # noqa: BLE001
                append_log("gui", f"[GUI] MAA_GUI_BROWSER_CMD 启动失败（{exc}），回落默认浏览器。")
        else:
            append_log("gui", "[GUI] MAA_GUI_BROWSER_CMD 为空，回落默认浏览器。")
    edge = edge_executable()
    if not edge:
        webbrowser.open(url)
        return "browser"
    profile = Path(os.environ.get("LOCALAPPDATA", str(BASE_DIR / "state"))) / "MaaAethric" / "edge-profile"
    try:
        profile.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        profile = BASE_DIR / "state" / "edge-profile"
        profile.mkdir(parents=True, exist_ok=True)
    def launch(exe: str):
        return subprocess.Popen([
            exe,
            f"--app={url}",
            "--window-size=1020,700",
            "--window-position=140,70",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-features=msEdgeSidebarV3",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
        ], close_fds=True)

    try:
        proc = launch(edge)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 14001:
            raise
        alternate = matching_edge_core(Path(edge))
        if alternate is None:
            raise
        proc = launch(str(alternate))
        append_log("gui", f"[GUI] Edge 入口缺少组件清单，已从相同版本的 EdgeCore 启动 {alternate.parent.name}")
    _record_browser(proc, "edge-app")
    return "edge-app"


# ---------------------------------------------------------------- 服务端状态

_RUNNER: Optional[ChildRunner] = None
_HTTPD: Optional[ThreadingHTTPServer] = None
_STOP_EVENT = threading.Event()
_EXIT_LOCK = threading.Lock()
_SHUTDOWN_STARTED = False
_HB_LOCK = threading.Lock()
_HEARTBEAT = {"seen": False, "last": 0.0, "count": 0}
_UNLOAD_HINT = {"ts": 0.0}
_START_TS = time.time()
_LOCK_PATH = STATE_DIR / "gui.lock"
_WATCHDOG_ENABLED = True
_PORT = 0


def heartbeat_age() -> Optional[float]:
    with _HB_LOCK:
        if not _HEARTBEAT["seen"]:
            return None
        return round(time.time() - _HEARTBEAT["last"], 2)


def note_heartbeat() -> None:
    with _HB_LOCK:
        _HEARTBEAT["seen"] = True
        _HEARTBEAT["last"] = time.time()
        _HEARTBEAT["count"] += 1


def note_unload_hint() -> None:
    """记录一次 pagehide/beforeunload 的 sendBeacon 提示（不解散服务，刷新也会触发）。"""
    with _HB_LOCK:
        _UNLOAD_HINT["ts"] = time.time()


def unload_hint_age() -> Optional[float]:
    with _HB_LOCK:
        ts = float(_UNLOAD_HINT["ts"] or 0.0)
    return None if ts <= 0 else round(time.time() - ts, 2)


def collect_monuments() -> dict[str, Any]:
    from custom.state_manager import remaining_seconds
    timers = read_json(STATE_DIR / "monument_timers.json", {})
    rnd = read_json(STATE_DIR / "round_state.json", {})
    cat = mode_catalog()
    mode = {}
    for m in cat["modes"]:
        if m["id"] == cat["default"]:
            mode = m
    cooldown = int(timers.get("cooldown_seconds", 3600) or 3600)
    names: list[str] = []
    try:
        from custom.modes import load_mode  # noqa: PLC0415

        names = list(load_mode(BASE_DIR, "event_monument_12f")["monument_order"])
    except Exception:  # noqa: BLE001
        names = list((timers.get("monuments") or {}).keys())
    names = names or list(DEFAULT_MONUMENTS)

    completed = list(rnd.get("completed_monuments") or [])
    failed = list(rnd.get("failed_monuments") or [])
    current = rnd.get("current_monument")
    path_map = rnd.get("monument_path_map") or {}
    session_counts = dict(rnd.get("session_clear_counts") or {})
    total_counts = dict(rnd.get("total_clear_counts") or {})
    now = time.time()
    out = []
    for name in names:
        info = (timers.get("monuments") or {}).get(name) or {}
        opened_at = float(info.get("opened_at") or 0.0)
        remaining = remaining_seconds(info, cooldown, now)
        if name == current:
            status = "running"
        elif name in completed:
            status = "completed"
        elif name in failed:
            status = "failed"
        elif remaining > 0:
            status = "cooldown"
        else:
            status = "ready"
        out.append(
            {
                "name": name,
                "short": name.replace("纪念碑", ""),
                "opened_this_round": name in (rnd.get("opened_monuments") or []),
                "status": status,
                "remaining": round(remaining, 1),
                "cooldown_source": info.get("source", "estimate"),
                "cooldown_seconds": max(cooldown, float(info.get("synced_remaining") or 0)),
                "opened_iso": (info.get("opened_iso") or "") if 0 < opened_at <= now else "",
                "path": path_map.get(name) or "",
                "session_clears": int(session_counts.get(name, 0) or 0),
                "total_clears": int(total_counts.get(name, 0) or 0),
            }
        )
    return {
        "monuments": out,
        "cooldown_seconds": cooldown,
        "round": {
            "round_id": rnd.get("round_id", 0),
            "session_round": int(rnd.get("session_round", 1) or 1),
            "phase": rnd.get("phase", ""),
            "opened": len(rnd.get("opened_monuments") or []),
            "entries": int(rnd.get("session_entries", 0)),
            "completed": len(completed),
            "failed": len(failed),
            "total": len(names),
            "current_monument": current,
            "used_paths": list(rnd.get("used_paths") or []),
            "updated_at": rnd.get("updated_at", ""),
        },
        "mode": mode,
    }


def api_status() -> dict[str, Any]:
    snap = _RUNNER.snapshot() if _RUNNER else {}
    mon = collect_monuments()
    return {
        "ok": True,
        "version": app_version(),
        "now": time.time(),
        "server": {
            "pid": os.getpid(),
            "port": _PORT,
            "uptime": round(time.time() - _START_TS, 1),
            "python": str(python_executable()),
            "heartbeat_age": heartbeat_age(),
            "heartbeat_count": _HEARTBEAT["count"],
            "watchdog": _WATCHDOG_ENABLED,
            "heartbeat_timeout": HEARTBEAT_TIMEOUT_SEC,
            **browser_snapshot(),
        },
        "runner": snap,
        "mode": mon["mode"],
        "raid": read_json(STATE_DIR / "local_raid.json", {}),
        "monument": {
            "items": mon["monuments"],
            "cooldown_seconds": mon["cooldown_seconds"],
            "round": mon["round"],
        },
    }


# ---------------------------------------------------------------- 请求处理


def _validate_user_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("配置必须是 JSON 对象")
    clean: dict[str, Any] = {}
    for section, keys in ALLOWED_USER_KEYS.items():
        raw = payload.get(section)
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise ValueError(f"{section} 必须是对象")
        sec: dict[str, Any] = {}
        for key in keys:
            if key not in raw:
                continue
            val = raw[key]
            if section == "adb" and key in ("auto_detect", "use_mumu_extras"):
                sec[key] = bool(val)
            elif section == "adb" and key == "mumu_index":
                idx = int(val)
                if not 0 <= idx <= 20:
                    raise ValueError("模拟器序号必须在 0~20 之间")
                sec[key] = idx
            elif section == "adb" and key == "address":
                text = str(val).strip()
                if text and not re.fullmatch(r"[A-Za-z0-9._\-]+:\d{1,5}", text):
                    raise ValueError("ADB 地址格式应为 host:port（例如 127.0.0.1:16384）")
                sec[key] = text
            elif section == "exploration" and key == "chest_priority":
                items = val if isinstance(val, list) else str(val).split(",")
                cleaned = [str(x).strip() for x in items if str(x).strip()]
                if not cleaned:
                    raise ValueError("宝箱优先级至少要保留 1 项")
                sec[key] = cleaned[:6]
            else:
                sec[key] = str(val).strip()
        if sec:
            clean[section] = sec
    for key in TOP_LEVEL_STRING_KEYS:
        if key in payload:
            mode_id = str(payload[key]).strip()
            ids = [m["id"] for m in mode_catalog()["modes"]]
            if mode_id and mode_id not in ids:
                raise ValueError(f"未知模式 {mode_id}（可用：{ids}）")
            if mode_id:
                clean[key] = mode_id
    if not clean:
        raise ValueError("没有可保存的字段")
    return clean


def save_user_config(payload: Any) -> dict[str, Any]:
    clean = _validate_user_payload(payload)
    current = user_config()
    merged = json.loads(json.dumps(current))
    for key, val in clean.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key].update(val)
        else:
            merged[key] = val
    write_json_atomic(USER_CONFIG_PATH, merged)
    append_log("gui", f"[GUI] 已保存 config/user.json：{sorted(clean)}")
    return {"ok": True, "saved": clean, "user": merged, "path": str(USER_CONFIG_PATH.relative_to(BASE_DIR))}


class Handler(BaseHTTPRequestHandler):
    server_version = f"MaaAethricGUI/{APP_VERSION}"
    protocol_version = "HTTP/1.1"

    # -- 输出工具 --
    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: Any, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _error(self, code: int, message: str) -> None:
        self._json({"ok": False, "error": message}, code)

    def _body(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _static(self, rel: str) -> None:
        target = (STATIC_DIR / rel).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            self._error(404, "文件不存在")
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".woff2": "font/woff2",
        }.get(target.suffix.lower(), "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    # -- 路由 --
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            if path in ("/", "/index.html"):
                self._static("index.html")
                return
            if path.startswith("/static/"):
                self._static(path[len("/static/") :])
                return
            if path == "/api/ping":
                self._json({"ok": True, "name": "MaaAethric", "version": app_version(), "pid": os.getpid()})
                return
            if path == "/api/status":
                self._json(api_status())
                return
            if path == "/api/modes":
                self._json({"ok": True, **mode_catalog(),
                            "plans": read_json(STATE_DIR / "run_preferences.json", {})})
                return
            if path == "/api/config":
                self._json(
                    {
                        "ok": True,
                        "user": user_config(),
                        "effective": effective_settings(),
                        "paths": {"config": "config.json", "user": "config/user.json"},
                    }
                )
                return
            if path == "/api/logs":
                since = 0
                if "?" in self.path:
                    for part in self.path.split("?", 1)[1].split("&"):
                        if part.startswith("since="):
                            try:
                                since = int(part.split("=", 1)[1])
                            except ValueError:
                                since = 0
                lines, seq = log_lines_since(since)
                self._json({"ok": True, "lines": lines, "next": seq})
                return
            self._error(404, f"未知接口 {path}")
        except Exception as exc:  # noqa: BLE001
            append_log("gui", f"[GUI] GET {path} 异常：{exc}")
            self._error(500, str(exc))

    def do_POST(self) -> None:  # noqa: N802
        raw_path, _, query = self.path.partition("?")
        path = raw_path
        try:
            if path == "/api/heartbeat":
                note_heartbeat()
                self._json({"ok": True, "age": heartbeat_age(), "server_time": time.time()})
                return
            payload = self._body() if path != "/api/heartbeat" else {}
            if path == "/api/config":
                self._json(save_user_config(payload))
                return
            if path == "/api/start":
                assert _RUNNER is not None
                cat = mode_catalog()
                mode_id = str((payload or {}).get("mode") or cat["default"]).strip()
                if mode_id not in [m["id"] for m in cat["modes"] if m.get("available")]:
                    raise ValueError(f"未知模式 {mode_id}")
                if _RUNNER.running():
                    self._error(409, "已有任务在运行，请先停止")
                    return
                argv = build_child_argv("bot", mode_id)
                if "plan" in payload:
                    from custom.modes import load_mode, validate_plan
                    plan = validate_plan(load_mode(BASE_DIR, mode_id), payload["plan"])
                    argv.extend(["--run-plan", json.dumps(plan, ensure_ascii=False, separators=(",",":"))])
                    prefs = STATE_DIR / "run_preferences.json"
                    plans = read_json(prefs,{})
                    if not payload.get("temporary"):
                        plans[mode_id] = plan
                        write_json_atomic(prefs,plans)
                self._json({"ok": True, **_RUNNER.start(argv, "bot")})
                return
            if path == "/api/stop":
                assert _RUNNER is not None
                self._json(_RUNNER.stop())
                return
            if path == "/api/kill":
                assert _RUNNER is not None
                killed = _RUNNER.force_kill()
                self._json({"ok": True, "killed": killed, "exit_code": _RUNNER.exit_code})
                return
            if path == "/api/action/open-once":
                assert _RUNNER is not None
                names = [m["name"] for m in collect_monuments()["monuments"]]
                monument = str((payload or {}).get("monument") or "").strip()
                if monument not in names:
                    raise ValueError(f"未知纪念碑 {monument}")
                if _RUNNER.running():
                    self._error(409, "已有任务在运行，请先停止")
                    return
                mode_id = payload.get("mode", "event_monument_12f")
                if mode_id not in ("regular_monument_mixed", "event_monument_12f"):
                    raise ValueError("请选择纪念碑模式")
                self._json(
                    {
                        "ok": True,
                        **_RUNNER.start(
                            build_child_argv("open_once", mode_id, monument), "open_once"
                        ),
                    }
                )
                return
            if path == "/api/action/test-all":
                assert _RUNNER is not None
                if _RUNNER.running():
                    self._error(409, "已有任务在运行，请先停止")
                    return
                self._json({"ok": True, **_RUNNER.start(build_child_argv("test_all"), "test_all")})
                return
            if path == "/api/shutdown":
                # sendBeacon 走 ?src=unload：只记提示，交给 watchdog 等心跳真空再收尾
                if (parse_qs(query).get("src") or [""])[0] == "unload":
                    note_unload_hint()
                    self._json({"ok": True, "hint": "unload"})
                    return
                self._json({"ok": True, "bye": True})
                request_exit("前端请求退出")
                return
            if path == "/api/open":
                target = str((payload or {}).get("target") or "")
                opened = open_target(target)
                self._json({"ok": True, "target": target, "path": opened})
                return
            self._error(404, f"未知接口 {path}")
        except ValueError as exc:
            self._error(400, str(exc))
        except RuntimeError as exc:
            self._error(409, str(exc))
        except Exception as exc:  # noqa: BLE001
            append_log("gui", f"[GUI] POST {path} 异常：{exc}")
            self._error(500, str(exc))

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默默认访问日志
        return


def build_child_argv(kind: str, mode_id: str = "", monument: str = "") -> list[str]:
    """自检替身仅用于 --test-gui；正常路径永远是 python -u main.py ..."""
    fake = os.environ.get("MAA_GUI_SELFTEST_CHILD")
    if fake:
        return [str(python_executable()), fake]
    py = python_executable()
    if kind == "bot":
        return [str(py), "-u", "main.py", "--mode", mode_id]
    if kind == "open_once":
        return [str(py), "-u", "main.py", "--mode", mode_id, "--open-once", monument]
    if kind == "test_all":
        return [str(py), "-u", "main.py", "--test-all"]
    raise ValueError(f"未知任务类型 {kind}")


def open_target(target: str) -> str:
    mapping = {
        "logs": LOGS_DIR,
        "readme": BASE_DIR / "README.md",
        "arch": BASE_DIR / "docs" / "ARCHITECTURE.md",
        "config": BASE_DIR / "config",
        "state": STATE_DIR,
        "root": BASE_DIR,
    }
    if target not in mapping:
        raise ValueError(f"不支持打开 {target}")
    path = mapping[target]
    if not path.exists():
        raise ValueError(f"{path.name} 不存在")
    try:
        os.startfile(str(path))  # noqa: S606 - 本地受控路径
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"打开失败：{exc}") from exc
    return str(path)


# ---------------------------------------------------------------- 生命周期


def write_lock(port: int) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            _LOCK_PATH,
            {"pid": os.getpid(), "port": port, "started_at": time.time(), "version": app_version()},
        )
    except Exception as exc:  # noqa: BLE001
        append_log("gui", f"[GUI] 写单实例锁失败：{exc}")


def release_lock() -> None:
    try:
        if _LOCK_PATH.is_file():
            data = read_json(_LOCK_PATH, {})
            if int(data.get("pid") or 0) == os.getpid():
                _LOCK_PATH.unlink()
    except Exception as exc:  # noqa: BLE001
        append_log("gui", f"[GUI] 释放单实例锁失败：{exc}")


def request_exit(reason: str) -> None:
    global _SHUTDOWN_STARTED
    with _EXIT_LOCK:
        if _SHUTDOWN_STARTED:
            return
        _SHUTDOWN_STARTED = True
    append_log("gui", f"[GUI] 开始退出：{reason}")
    if _RUNNER is not None:
        _RUNNER.shutdown_child()
    _STOP_EVENT.set()
    release_lock()

    def _shutdown() -> None:
        if _HTTPD is not None:
            _HTTPD.shutdown()

    threading.Thread(target=_shutdown, daemon=True).start()


def watchdog_loop() -> None:
    """收尾规则（v1.1.1）：
    1. bot 子进程在跑：绝不退出（窗口最小化 / 后台节流 / 心跳断掉都不算收工）；
    2. 桌面窗口还在（标题可枚举）或浏览器进程还活：继续跑；
    3. 页面心跳还新鲜：继续跑（句柄移交 / 旧浏览器被节流都不误杀）；
    4. 三者都消失并连续确认 BROWSER_EXIT_CONFIRM_SEC 秒：才优雅收尾。"""
    global _WINDOW_GONE_SINCE
    while not _STOP_EVENT.wait(1.0):
        if not _WATCHDOG_ENABLED:
            continue
        if _RUNNER is not None and _RUNNER.running():
            # 挂机是主业：窗口最小化 / 后台节流 / 心跳断掉都不能杀掉 bot 子进程。
            _WINDOW_GONE_SINCE = 0.0
            continue
        now = time.time()
        age = heartbeat_age()  # None = 本次启动后还没收到过心跳
        window_pid = find_app_window_pid()
        if window_pid is not None:
            _WINDOW_GONE_SINCE = 0.0
            continue
        proc = browser_process()
        if proc is not None and proc.poll() is None:
            _WINDOW_GONE_SINCE = 0.0
            continue
        if age is not None and age < BROWSER_EXIT_STALE_SEC:
            _WINDOW_GONE_SINCE = 0.0
            continue
        mode = browser_snapshot()["browser"]
        if mode == "none" and age is None and unload_hint_age() is None:
            continue  # --no-browser 开发模式且从没有页面：不靠猜收尾
        if age is not None and age > HEARTBEAT_TIMEOUT_SEC:
            request_exit(f"界面窗口已关闭（{HEARTBEAT_TIMEOUT_SEC:.0f} 秒无心跳）")
            return
        if now - _START_TS < BROWSER_EXIT_GRACE_SEC:
            continue  # 启动宽限：Edge 启动器移交 + 页面加载都需要时间
        if _WINDOW_GONE_SINCE <= 0.0:
            _WINDOW_GONE_SINCE = now
            append_log("gui", "[GUI] 桌面窗口与页面心跳都已消失，等待确认后收尾...")
            continue
        if now - _WINDOW_GONE_SINCE >= BROWSER_EXIT_CONFIRM_SEC:
            request_exit("桌面窗口已关闭（窗口与心跳均已消失）")
            return


def retire_idle_window(lock):
    """仅关闭上次启动的同一桌面程序。正在运行的任务留给原窗口管理。"""
    old = lock.get("version")
    if os.name != "nt" or not old or old == app_version():
        return False
    try:
        url = f"http://127.0.0.1:{int(lock['port'])}/api/status"
        with urllib.request.urlopen(url,timeout=2) as resp:
            status = json.load(resp)
        server = status["server"]
        if (status["version"] != old or server["pid"] != lock["pid"]
                or status["runner"]["running"] is not False or server["browser"] != "edge-app"
                or not server["window_pid"]):
            return False
        user = ctypes.windll.user32
        matches = []
        @ctypes.WINFUNCTYPE(wintypes.BOOL,wintypes.HWND,wintypes.LPARAM)
        def visit(hwnd,_):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
            if user.IsWindowVisible(hwnd) and pid.value==server["window_pid"]:
                title = ctypes.create_unicode_buffer(256)
                user.GetWindowTextW(hwnd,title,256)
                if title.value in [f"MaaAethric v{old}"+s for s in (""," · 参数设置"," · 关于")]:
                    matches.append(hwnd)
            return True
        user.EnumWindows(visit,0)
        if len(matches)!=1 or not user.PostMessageW(matches[0],0x10,0,0):
            return False
        for _ in range(64):
            if not _LOCK_PATH.exists():
                return True
            time.sleep(.25)
    except (OSError,ValueError,KeyError,TypeError):
        pass
    return False


def main(argv: Optional[list[str]] = None) -> int:
    global _RUNNER, _HTTPD, _WATCHDOG_ENABLED, _PORT
    ap = argparse.ArgumentParser(description="MaaAethric 桌面 GUI 后端")
    ap.add_argument("--port", type=int, default=0, help="监听端口（0=随机空闲端口）")
    ap.add_argument("--no-browser", action="store_true", help="不自动拉起桌面窗口（调试/单测用）")
    ap.add_argument("--no-watchdog", action="store_true", help="关闭「界面关闭即停机」看门狗")
    ap.add_argument("--instance-file", default="", help="单实例锁文件路径（默认 state/gui.lock）")
    args = ap.parse_args(argv)

    global _LOCK_PATH
    if args.instance_file:
        _LOCK_PATH = Path(args.instance_file)
    _WATCHDOG_ENABLED = not args.no_watchdog

    if not args.instance_file and _LOCK_PATH.is_file():
        lock = read_json(_LOCK_PATH, {})
        pid = int(lock.get("pid") or 0)
        port = int(lock.get("port") or 0)
        if (pid and pid != os.getpid() and pid_alive(pid) and port and instance_alive(port)
                and (args.no_browser or not retire_idle_window(lock))):
            append_log("gui", f"[GUI] 已有一个 GUI 在运行（pid={pid} http://127.0.0.1:{port}），切换到那个窗口。")
            url = f"http://127.0.0.1:{port}/"
            if args.no_browser:
                print(f"GUI_URL={url}")
            else:
                open_app_window(url)
            print(f"ALREADY_RUNNING pid={pid} port={port}")
            return 0

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    _RUNNER = ChildRunner(BASE_DIR)
    _HTTPD = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    _HTTPD.daemon_threads = True
    _PORT = _HTTPD.server_address[1]
    write_lock(_PORT)
    url = f"http://127.0.0.1:{_PORT}/"
    append_log("gui", f"[GUI] MaaAethric v{app_version()} 桌面客户端已启动：{url}")
    print(f"GUI_URL={url}", flush=True)
    print(f"GUI_PID={os.getpid()}", flush=True)

    threading.Thread(target=watchdog_loop, daemon=True).start()
    if not args.no_browser:
        mode = open_app_window(url)
        append_log("gui", f"[GUI] 已拉起桌面窗口（{mode}）")

    try:
        _HTTPD.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        request_exit("收到 Ctrl+C")
    finally:
        try:
            _HTTPD.server_close()
        except Exception:  # noqa: BLE001
            pass
        release_lock()
        append_log("gui", "[GUI] 服务已退出。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

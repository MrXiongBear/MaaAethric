"""桌面 GUI 薄壳自检（`main.py --test-gui`）。

不连 MuMu、不 import cv2/maa：用替身子进程验证「起进程 → 收日志 → 优雅停止 → 强杀 →
关窗无心跳自动清理」整条链路，并核对 /api/status、/api/modes、/api/config 的契约，
以及 config/user.json 之外的文件字节不变。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
FAKE_CHILD = '''\
import os, sys, time

stop_file = os.path.join(os.getcwd(), "STOP.txt")
started = time.time()
print("fake-child start", flush=True)
tick = 0
while time.time() - started < 300:
    if os.path.exists(stop_file):
        print("fake-child saw STOP.txt, exiting 0", flush=True)
        sys.exit(0)
    tick += 1
    print(f"fake-child tick {tick}", flush=True)
    time.sleep(0.25)
print("fake-child timeout", flush=True)
sys.exit(3)
'''

_failures: list[str] = []
_passes = 0


def check(ok: bool, name: str, detail: str = "") -> bool:
    global _passes
    if ok:
        _passes += 1
        print(f"  PASS  {name}")
    else:
        _failures.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())
    return ok


def request(base: str, path: str, method: str = "GET", payload=None, timeout: float = 8.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"ok": False, "error": body}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wait_until(fn, timeout: float, interval: float = 0.25) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    return False


def pid_alive(pid: int) -> bool:
    from gui.server import pid_alive as _alive  # noqa: PLC0415

    return _alive(pid)


def run_gui_selftest() -> int:
    from gui.server import APP_VERSION  # noqa: PLC0415

    print("\n================ GUI 薄壳自检 ================")
    tmp_dir = Path(tempfile.mkdtemp(prefix="maa-gui-test-"))
    fake_child = tmp_dir / "fake_child.py"
    fake_child.write_text(FAKE_CHILD, encoding="utf-8")
    instance_file = tmp_dir / "gui.lock"

    user_json = BASE_DIR / "config" / "user.json"
    original_user = user_json.read_bytes() if user_json.is_file() else None
    # 发布包里没有 user.json：先放一份带哨兵值的覆盖层，才能验证「保存时不丢其它键」这条不变量
    seeded_adb_path = "S:/sentinel/adb.exe"
    if original_user is None:
        user_json.parent.mkdir(parents=True, exist_ok=True)
        user_json.write_text(
            json.dumps({"_comment": "gui selftest seed", "adb": {"adb_path": seeded_adb_path}}, ensure_ascii=False),
            encoding="utf-8",
        )
    else:
        seeded_adb_path = json.loads(original_user.decode("utf-8-sig")).get("adb", {}).get("adb_path") or ""
    config_files = [BASE_DIR / "config.json"] + sorted((BASE_DIR / "config" / "modes").glob("*.json"))
    before_hashes = {p: sha256(p) for p in config_files}

    env = dict(os.environ)
    env["MAA_GUI_SELFTEST_CHILD"] = str(fake_child)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    server = subprocess.Popen(
        [
            sys.executable,
            str(BASE_DIR / "gui" / "server.py"),
            "--no-browser",
            "--port",
            "0",
            "--instance-file",
            str(instance_file),
        ],
        cwd=str(BASE_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )

    base = ""
    deadline = time.time() + 20
    try:
        while time.time() < deadline:
            line = server.stdout.readline() if server.stdout else ""
            if not line:
                if server.poll() is not None:
                    break
                continue
            if line.startswith("GUI_URL="):
                base = line.strip().split("=", 1)[1]
                break
        check(bool(base), "后端启动并报告 GUI_URL", f"base={base!r}")
        if not base:
            out = server.stdout.read() if server.stdout else ""
            print(out[-2000:])
            return 1

        hb_stop = threading.Event()

        def heartbeat_loop() -> None:
            while not hb_stop.is_set():
                try:
                    request(base, "/api/heartbeat", "POST", {}, timeout=2.0)
                except Exception:  # noqa: BLE001
                    return
                hb_stop.wait(1.2)

        hb_thread = threading.Thread(target=heartbeat_loop, daemon=True)
        hb_thread.start()

        # 1) 基础接口
        code, ping = request(base, "/api/ping")
        check(code == 200 and ping.get("ok"), "/api/ping 返回 ok", str(ping))
        check(ping.get("version") == APP_VERSION, "/api/ping 版本号一致", f"{ping.get('version')} != {APP_VERSION}")

        code, status = request(base, "/api/status")
        items = (status.get("monument") or {}).get("items") or []
        check(code == 200 and status.get("ok"), "/api/status 返回 ok", str(status)[:200])
        check(len(items) == 4, "/api/status 返回 4 座纪念碑", f"got {len(items)}")
        check(items and all(k in items[0] for k in ("name", "status", "remaining")), "/api/status 卡片字段齐全")
        check(((status.get("runner") or {}).get("running")) is False, "/api/status 初始为空闲")

        code, modes = request(base, "/api/modes")
        ids = [m["id"] for m in (modes.get("modes") or [])]
        check(code == 200 and "event_monument_12f" in ids, "/api/modes 读出自定义模式", str(ids))
        check(len(modes.get("reserved") or []) == 3, "/api/modes 返回 3 个预留模式")

        # 2) 配置读写隔离
        code, cfg = request(base, "/api/config")
        check(code == 200 and "effective" in cfg, "/api/config 返回有效配置")
        payload = {
            "adb": {"address": "127.0.0.1:16384", "auto_detect": False, "mumu_index": 1},
            "combat": {"skill_keyword": "测试关键词"},
            "exploration": {"chest_priority": ["钥匙", "欧币"]},
        }
        code, saved = request(base, "/api/config", "POST", payload)
        check(code == 200 and saved.get("ok"), "POST /api/config 保存成功", str(saved)[:200])
        written = json.loads(user_json.read_text(encoding="utf-8")) if user_json.is_file() else {}
        check(written.get("combat", {}).get("skill_keyword") == "测试关键词", "user.json 写入战斗关键词")
        check(written.get("adb", {}).get("mumu_index") == 1, "user.json 写入模拟器序号")
        check(
            written.get("adb", {}).get("adb_path") == seeded_adb_path,
            "保存时保留原有 adb_path",
            f"{written.get('adb', {}).get('adb_path')!r} != {seeded_adb_path!r}",
        )
        changed = [p.name for p in config_files if sha256(p) != before_hashes[p]]
        check(not changed, "config.json 与 config/modes/*.json 未被改写", str(changed))
        bad_code, bad = request(base, "/api/config", "POST", {"mode_id": "not_a_mode"})
        check(bad_code == 400 and not bad.get("ok"), "非法模式被拒绝（400）", f"{bad_code} {bad}")

        # 3) 子进程启停
        code, started = request(base, "/api/start", "POST", {"mode": "event_monument_12f"})
        check(code == 200 and started.get("pid"), "POST /api/start 拉起子进程", str(started))
        pid = int(started.get("pid") or 0)
        check(wait_until(lambda: request(base, "/api/status")[1]["runner"]["running"], 5.0), "子进程状态变为运行中")
        check(
            wait_until(lambda: "fake-child tick" in json.dumps(request(base, "/api/logs?since=0")[1], ensure_ascii=False), 6.0),
            "子进程 stdout 实时进入日志缓冲",
        )
        code, stopped = request(base, "/api/stop", "POST")
        check(code == 200 and stopped.get("ok"), "POST /api/stop 优雅停止", str(stopped))
        check(stopped.get("exit_code") == 0, "优雅停止后子进程退出码为 0", str(stopped.get("exit_code")))
        check(not (BASE_DIR / "STOP.txt").exists(), "退出后 STOP.txt 已自动清理")
        check(not pid_alive(pid), "优雅停止后无残留子进程")

        # 4) 强杀
        code, started2 = request(base, "/api/start", "POST", {"mode": "event_monument_12f"})
        pid2 = int(started2.get("pid") or 0)
        check(code == 200 and pid2 > 0, "再次拉起子进程用于强杀测试")
        time.sleep(0.6)
        code, killed = request(base, "/api/kill", "POST")
        check(code == 200 and killed.get("killed"), "POST /api/kill 强制终止")
        check(wait_until(lambda: not pid_alive(pid2), 6.0), "强杀后无残留子进程")

        # 5) 关窗无心跳自动清理
        request(base, "/api/heartbeat", "POST", {})
        code, started3 = request(base, "/api/start", "POST", {"mode": "event_monument_12f"})
        pid3 = int(started3.get("pid") or 0)
        check(code == 200 and pid3 > 0, "第三次拉起子进程用于关窗测试")
        hb_stop.set()
        time.sleep(0.2)
        exited = wait_until(lambda: server.poll() is not None, 25.0, interval=0.4)
        check(exited, "6 秒无心跳后后端自动退出", f"returncode={server.poll()}")
        check(not pid_alive(pid3), "关窗退出后无残留子进程", f"pid={pid3}")
        check(server.poll() == 0, "后端退出码为 0", str(server.poll()))
    finally:
        hb_stop_local = locals().get("hb_stop")
        if hb_stop_local is not None:
            hb_stop_local.set()
        if server.poll() is None:
            server.kill()
            server.wait(timeout=10)
        if original_user is not None:
            user_json.write_bytes(original_user)
        elif user_json.is_file():
            user_json.unlink()
        for item in sorted(tmp_dir.rglob("*"), reverse=True):
            try:
                item.unlink() if item.is_file() else item.rmdir()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
        after = {p: sha256(p) for p in config_files if p.is_file()}
        if after != before_hashes:
            print("  FAIL  自检收尾后配置文件哈希发生变化")
            _failures.append("配置文件哈希被改动")

    print(f"---- GUI 自检：{_passes} 项通过，{len(_failures)} 项失败 ----")
    for item in _failures:
        print(f"  未通过：{item}")
    return 0 if not _failures else 1


if __name__ == "__main__":
    sys.exit(run_gui_selftest())

"""桌面 GUI 薄壳自检（`main.py --test-gui`）。

不连 MuMu、不 import cv2/maa：用替身子进程验证「起进程 → 收日志 → 优雅停止 → 强杀 →
bot 运行中停心跳不误杀 → 显式关闭收尾 → 浏览器进程退出自动收尾」整条链路，
并核对 /api/status、/api/modes、/api/config 的契约、日志噪音过滤，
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
# 噪音样本：只允许落盘，不允许推给前端（由 server.should_push_to_frontend 过滤）
print("NOISE_ONLY after convert, x_point: 1", flush=True)
print("x: 7101, y: 8901, width: 720, height: 1280, rotation: 0", flush=True)
print("NOISE_ONLY nemu_connect retry", flush=True)
print("NOISE_ONLY connect not same day", flush=True)
print("NOISE_ONLY product: MuMuPlayer 12", flush=True)
# 业务行：必须保留并推到前端
print("[Minimap] selftest-business-line 开始探索", flush=True)
print("[Floor] selftest-business-line 第 1 层", flush=True)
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


def kill_pid(pid: int) -> None:
    """强杀本机进程（测试收尾用，失败不抛）。"""
    if pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            os.kill(pid, 9)
    except Exception:  # noqa: BLE001
        pass


def launch_server(
    instance_file: Path, extra_env: dict[str, str], no_browser: bool = True
) -> tuple[subprocess.Popen[str], str]:
    """拉起一个后端实例并等它打印 GUI_URL，返回 (进程, base)。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # 自检独占的窗口标题探针：桌面上可能同时开着用户真实的 GUI，靠 "MaaAethric" 枚举窗口
    # 会把它当成「自己这个实例的窗口还在」，关窗即停机的断言就永远等不到退出。
    env["MAA_GUI_WINDOW_NEEDLE"] = f"MaaAethricSELFTEST-{os.getpid()}"
    env.update(extra_env)
    argv = [
        sys.executable,
        str(BASE_DIR / "gui" / "server.py"),
        "--port",
        "0",
        "--instance-file",
        str(instance_file),
    ]
    if no_browser:
        argv.insert(2, "--no-browser")
    proc = subprocess.Popen(
        argv,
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
    while time.time() < deadline:
        line = proc.stdout.readline() if proc.stdout else ""
        if not line:
            if proc.poll() is not None:
                break
            continue
        if line.startswith("GUI_URL="):
            base = line.strip().split("=", 1)[1]
            break
    return proc, base


def run_gui_selftest() -> int:
    # 测试会创建 STOP.txt 和写配置，必须与正在挂机的目录隔离。
    import shutil
    global BASE_DIR
    source = BASE_DIR
    with tempfile.TemporaryDirectory(prefix="maa-gui-") as td:
        root = Path(td)
        for folder in ("gui", "custom", "config"):
            shutil.copytree(source / folder, root / folder,
                            ignore=shutil.ignore_patterns("__pycache__", "user.json"))
        for name in ("config.json", "main.py"):
            shutil.copy2(source / name, root / name)
        try:
            BASE_DIR = root
            return _run_isolated_gui_selftest()
        finally:
            BASE_DIR = source


def _run_isolated_gui_selftest() -> int:
    from gui.server import APP_VERSION, matching_edge_core  # noqa: PLC0415

    print("\n================ GUI 薄壳自检 ================")
    tmp_dir = Path(tempfile.mkdtemp(prefix="maa-gui-test-"))
    launcher = tmp_dir / "Edge" / "Application" / "msedge.exe"
    alternate = tmp_dir / "EdgeCore" / "159.0.4402.55" / "msedge.exe"
    launcher.parent.mkdir(parents=True)
    alternate.parent.mkdir(parents=True)
    launcher.write_bytes(b"current")
    alternate.write_bytes(b"current")
    check(matching_edge_core(launcher) is None, "组件清单缺失时拒绝备用入口")
    (alternate.parent / "159.0.4402.55.manifest").write_bytes(b"test")
    check(matching_edge_core(launcher)==alternate, "同版组件清单完整时找到备用窗口")
    alternate.write_bytes(b"another")
    check(matching_edge_core(launcher) is None, "拒绝内容不同的浏览器入口")
    fake_child = tmp_dir / "fake_child.py"
    fake_child.write_text(FAKE_CHILD, encoding="utf-8")
    instance_file = tmp_dir / "gui.lock"
    log_path = BASE_DIR / "logs" / f"gui-{time.strftime('%Y%m%d')}.log"
    log_tail_start = log_path.stat().st_size if log_path.is_file() else 0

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

        # 走和桌面窗口相同的静态资源路由，含缓存版本参数。
        import re
        from xml.etree import ElementTree

        def asset(path):
            with urllib.request.urlopen(base + path, timeout=5) as resp:
                return resp.read().decode("utf-8")

        html = asset("/")
        ids = re.findall(r'\bid="([^"]+)"', html)
        check(len(set(ids)) == len(ids), "桌面界面控件标识唯一")
        js, css = [asset(re.search(r'/static/' + name + r'\?v=\d+', html).group())
                   for name in (r'app\.js', r'style\.css')]
        selectors = set(re.findall(r"\$\('#([\w-]+)'\)", js))
        check(selectors <= set(ids), "脚本引用的界面控件齐全", str(selectors - set(ids)))
        check({"brief", "full", "monument-grid", "btn-stop", "btn-more"} <= set(ids)
              and "#page-home" in css, "主控台含四碑表、启停按钮和两种日志视图")
        for filename, symbols in [("icons", {"running", "check", "pending", "clock", "play", "close"}),
                                  ("stones", {"fire", "ice", "storm", "leaf"}), ("mark", set())]:
            svg = ElementTree.fromstring(asset("/static/" + filename + ".svg"))
            check(svg.tag.endswith("}svg") and symbols <= {s.get("id") for s in svg},
                  f"界面图标 {filename}.svg 可用")

        code, status = request(base, "/api/status")
        items = (status.get("monument") or {}).get("items") or []
        check(code == 200 and status.get("ok"), "/api/status 返回 ok", str(status)[:200])
        check(len(items) == 4, "/api/status 返回 4 座纪念碑", f"got {len(items)}")
        check(items and all(k in items[0] for k in ("name", "status", "remaining", "opened_this_round",
              "opened_iso", "session_clears", "total_clears", "path")), "/api/status 四碑表字段齐全")
        check(((status.get("runner") or {}).get("running")) is False, "/api/status 初始为空闲")

        code, modes = request(base, "/api/modes")
        ids = [m["id"] for m in (modes.get("modes") or [])]
        check(code == 200 and "event_monument_12f" in ids, "/api/modes 读出自定义模式", str(ids))
        check(any(m["id"] == "local_raid" and m.get("available") for m in modes["modes"]),
              "本地副本可独立选择")
        check(isinstance(status.get("raid"), dict), "本地副本进度独立返回")
        check({m["id"] for m in modes.get("reserved", [])} == {"tower","wrb"},
              "/api/modes 只保留爬塔和世界首领两个预留模式")
        check(any(m["id"]=="regular_monument_mixed" and m.get("available") and
                  m.get("expected_floors")==13 for m in modes["modes"]),
              "普通纪念碑已开放，层数为 13")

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
        for selected in ("local_raid", "event_monument_12f"):
            request(base, "/api/config", "POST", {"mode_id": selected})
            _, current = request(base, "/api/status")
            check(current["mode"]["id"] == selected and len(current["monument"]["items"]) == 4,
                  f"切换到 {selected} 后保留四碑记录")
        check(json.loads(user_json.read_text(encoding="utf-8"))["combat"] == written["combat"],
              "切换玩法后保留纪念碑技能")

        # 3) 子进程启停
        for mode_id, plan in (("event_monument_12f",{"routes":{}, "limit":1}),
                              ("local_raid",{"limit":-1})):
            code, _ = request(base, "/api/start", "POST", {"mode":mode_id, "plan":plan})
            check(code == 400 and not request(base,"/api/status")[1]["runner"]["running"],
                  f"{mode_id} 无效选项不启动")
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

        # 5) 日志噪音过滤：纯函数断言 + /api/logs 与原始 .log 的端到端对照
        from gui.server import should_push_to_frontend  # noqa: PLC0415

        for sample in (
            "after convert, x_point: 320",
            "x: 71, y: 890, width: 720, height: 1280, rotation: 0",
            "nemu_connect: try 3",
            "connect not same day, reconnect",
            "product: MuMuPlayer",
        ):
            check(not should_push_to_frontend(sample), "噪音行不推前端", sample)
        for sample in (
            "[Minimap] 开始探索",
            "[Floor] 第 1 层",
            "[GUI] 已保存 config/user.json",
            "[PressToFight] 进入战斗",
        ):
            check(should_push_to_frontend(sample), "业务行保留", sample)

        code, logs = request(base, "/api/logs?since=0")
        blob = json.dumps(logs, ensure_ascii=False)
        check(code == 200 and logs.get("ok"), "/api/logs 返回 ok")
        check("NOISE_ONLY" not in blob, "/api/logs 不返回噪音行")
        check("x: 7101, y: 8901" not in blob, "/api/logs 不返回设备坐标噪音行")
        check("selftest-business-line" in blob, "/api/logs 保留业务行")
        seqs = [int(line.get("seq") or 0) for line in (logs.get("lines") or [])]
        check(
            seqs == sorted(seqs) and len(set(seqs)) == len(seqs),
            "过滤后 seq 仍单调递增",
            str(seqs[-5:]),
        )
        if log_path.is_file():
            raw_tail = log_path.read_bytes()[log_tail_start:].decode("utf-8", "replace")
        else:
            raw_tail = ""
        for needle in (
            "NOISE_ONLY after convert, x_point:",
            "x: 7101, y: 8901",
            "NOISE_ONLY nemu_connect",
            "NOISE_ONLY connect not same day",
            "NOISE_ONLY product: MuMuPlayer",
        ):
            check(needle in raw_tail, "原始日志全量落盘", needle)

        # 6) bot 运行中停掉心跳：后端不得自杀，只有显式 /api/shutdown 才收尾
        code, started3 = request(base, "/api/start", "POST", {"mode": "event_monument_12f"})
        pid3 = int(started3.get("pid") or 0)
        check(code == 200 and pid3 > 0, "第三次拉起子进程用于心跳停摆测试", str(started3))
        hb_stop.set()
        time.sleep(0.2)
        survived = True
        end = time.time() + 10.0
        while time.time() < end:
            if server.poll() is not None:
                survived = False
                break
            try:
                alive_code, _alive = request(base, "/api/ping", timeout=2.0)
            except Exception:  # noqa: BLE001
                alive_code = 0
            if alive_code != 200:
                survived = False
                break
            time.sleep(0.5)
        check(survived, "心跳停掉 10 秒内后端仍存活（bot 在跑不误杀）", f"returncode={server.poll()}")
        check(server.poll() is None, "心跳停摆后后端进程未退出")
        code, bye = request(base, "/api/shutdown", "POST", {})
        check(code == 200 and bye.get("ok"), "POST /api/shutdown 显式收尾", str(bye))
        exited = wait_until(lambda: server.poll() is not None, 15.0, interval=0.4)
        check(exited, "显式 /api/shutdown 后后端退出", f"returncode={server.poll()}")
        check(not pid_alive(pid3), "收尾后无残留 bot 子进程", f"pid={pid3}")
        check(not (BASE_DIR / "STOP.txt").exists(), "收尾后 STOP.txt 已清理")
        check(server.poll() == 0, "后端退出码为 0", str(server.poll()))

        # 7) 浏览器进程消失 -> 后端自动收尾（MAA_GUI_BROWSER_CMD 替身，非 --no-browser）
        fake_browser = tmp_dir / "fake_browser.py"
        marker = tmp_dir / "browser-marker.txt"
        fake_browser.write_text(
            "import os, sys, time\n"
            f"marker = {str(marker)!r}\n"
            "with open(marker, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(f'PID={os.getpid()}\\n')\n"
            "    fh.write('ARGS=' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "time.sleep(300)\n",
            encoding="utf-8",
        )
        browser_cmd = f'"{sys.executable}" "{fake_browser}"'
        srv2, base2 = launch_server(
            tmp_dir / "gui-browser.lock",
            {"MAA_GUI_SELFTEST_CHILD": str(fake_child), "MAA_GUI_BROWSER_CMD": browser_cmd},
            no_browser=False,
        )
        check(bool(base2), "浏览器替身模式后端启动并报告 GUI_URL", f"base={base2!r}")
        marker_ok = wait_until(lambda: marker.is_file(), 8.0)
        check(marker_ok, "浏览器替身已启动")
        marker_text = marker.read_text(encoding="utf-8") if marker.is_file() else ""
        fake_pid = int(marker_text.split("PID=", 1)[1].splitlines()[0].strip()) if "PID=" in marker_text else 0
        if base2:
            check(base2 in marker_text, "浏览器替身收到 GUI_URL 参数", marker_text[:200])
        if base2 and marker_ok and fake_pid > 0:
            code, st2 = request(base2, "/api/status")
            srv_status = st2.get("server") or {}
            check(code == 200 and srv_status.get("browser") == "fake", "/api/status server.browser == fake", str(srv_status))
            check(srv_status.get("browser_alive") is True, "/api/status server.browser_alive 为 true", str(srv_status))
            pid_from_status = int(srv_status.get("browser_pid") or 0)
            if pid_from_status:
                fake_pid = pid_from_status
            check(pid_alive(fake_pid), "浏览器替身进程存活", f"pid={fake_pid}")
            check(((st2.get("runner") or {}).get("running")) is False, "浏览器替身模式下初始为空闲")

            code, started_b = request(base2, "/api/start", "POST", {"mode": "event_monument_12f"})
            pid_b = int(started_b.get("pid") or 0)
            check(code == 200 and pid_b > 0, "浏览器替身模式下可拉起子进程", str(started_b))
            code, stopped_b = request(base2, "/api/stop", "POST")
            check(code == 200 and stopped_b.get("exit_code") == 0, "浏览器替身模式下子进程优雅退出", str(stopped_b))
            check(not pid_alive(pid_b), "浏览器替身模式下无残留 bot 子进程", f"pid={pid_b}")

            # pagehide/sendBeacon 只是提示：按 F5 刷新也会发，绝不能在窗口还活着时收尾
            code, hint = request(base2, "/api/shutdown?src=unload", "POST", {})
            check(code == 200 and hint.get("hint") == "unload", "pagehide 提示只记录不收尾", str(hint))
            time.sleep(1.6)
            check(srv2.poll() is None, "收到 pagehide 提示后后端仍存活（窗口还在）", f"returncode={srv2.poll()}")

            kill_pid(fake_pid)
            check(wait_until(lambda: not pid_alive(fake_pid), 5.0), "浏览器替身进程已被终止", f"pid={fake_pid}")
            # 启动宽限 BROWSER_EXIT_GRACE_SEC=12s（防启动器进程移交误判），留 20s 窗口
            exited2 = wait_until(lambda: srv2.poll() is not None, 20.0, interval=0.3)
            check(exited2, "浏览器进程退出后 20 秒内后端自动退出", f"returncode={srv2.poll()}")
            check(srv2.poll() == 0, "浏览器替身模式后端退出码为 0", str(srv2.poll()))
            check(not (BASE_DIR / "STOP.txt").exists(), "浏览器替身收尾后 STOP.txt 未残留")
    finally:
        hb_stop_local = locals().get("hb_stop")
        if hb_stop_local is not None:
            hb_stop_local.set()
        srv2_local = locals().get("srv2")
        if srv2_local is not None and srv2_local.poll() is None:
            srv2_local.kill()
            try:
                srv2_local.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        fake_pid_local = int(locals().get("fake_pid") or 0)
        if not fake_pid_local:
            marker_local = locals().get("marker")
            try:
                if marker_local is not None and marker_local.is_file():
                    marker_text = marker_local.read_text(encoding="utf-8")
                    if "PID=" in marker_text:
                        fake_pid_local = int(marker_text.split("PID=", 1)[1].splitlines()[0].strip())
            except Exception:  # noqa: BLE001
                fake_pid_local = 0
        if fake_pid_local and pid_alive(fake_pid_local):
            kill_pid(fake_pid_local)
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

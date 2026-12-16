"""只控制配置指定的 MuMu 实例和已安装的游戏。"""
import json
from pathlib import Path
import subprocess
import time

GAME = "com.avalon.rpg"


class Cancelled(Exception):
    pass


class MuMu:
    def __init__(self, config, stopped=lambda: False):
        from custom.engine import resolve_adb_tools
        settings = config["adb"]
        self.adb, self.manager = resolve_adb_tools(settings)
        self.address = settings.get("address")
        self.index = str(settings.get("mumu_index", 0))
        self.stopped = stopped
        if (not self.index.isdecimal() or not Path(self.manager).is_file()
                or not Path(self.adb).is_file() or not str(self.address).startswith("127.0.0.1:")):
            raise RuntimeError("无法确认指定的 MuMu 实例，拒绝执行电源操作")

    def run(self, *args):
        if self.stopped():
            raise Cancelled
        p = subprocess.run(args, capture_output=True, timeout=18,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if p.returncode:
            raise RuntimeError(f"MuMu 命令失败 {args[1:]} ({p.returncode})")
        return p.stdout.decode("utf-8-sig", errors="replace").strip()

    def info(self):
        data = json.loads(self.run(self.manager, "info", "-v", self.index))
        if str(data.get("index")) != self.index or data.get("error_code", 0) or "is_process_started" not in data:
            raise RuntimeError("MuMu 实例信息不完整")
        if data["is_process_started"] and data.get("is_android_started"):
            endpoint = f"{data.get('adb_host_ip')}:{data.get('adb_port')}"
            if endpoint != self.address:
                raise RuntimeError("实例端口与配置不一致，拒绝关闭其他模拟器")
        return data

    def control(self, *args):
        out = self.run(self.manager, "control", "-v", self.index, *args)
        if out.startswith("{") and json.loads(out).get("error_code", 0):
            raise RuntimeError(out[:200])

    def wait_for(self, predicate, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.stopped():
                raise Cancelled
            if predicate():
                return
            time.sleep(1)
        raise TimeoutError("MuMu 未在规定时间内就绪")

    def shutdown(self):
        if not self.info()["is_process_started"]:
            return
        print(f"[托管] 正在关闭游戏和 MuMu 实例 {self.index}", flush=True)
        try:
            self.control("app", "close", "-pkg", GAME)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"[托管] 游戏未响应，关闭指定模拟器实例。{exc}", flush=True)
        self.control("shutdown")
        self.wait_for(lambda: not self.info()["is_process_started"], 50)
        print("[托管] 已确认模拟器关闭", flush=True)

    def launch(self):
        print(f"[托管] 正在启动 MuMu 实例 {self.index}", flush=True)
        self.control("launch")
        self.wait_for(lambda: self.info().get("is_android_started"), 110)
        def android_ready(*args):
            try:
                self.run(self.adb, "connect", self.address)
                return self.run(self.adb, "-s", self.address, "shell", *args)
            except (RuntimeError, subprocess.TimeoutExpired):
                # 模拟器已报告启动，ADB 仍可能离线几秒。沿用本次有上限的等待。
                return ""
        self.wait_for(lambda: android_ready("getprop", "sys.boot_completed") == "1", 45)
        self.control("app", "launch", "-pkg", GAME)
        def foreground():
            acts = android_ready( "dumpsys", "activity", "activities")
            return any(GAME + "/" in row and "ResumedActivity" in row for row in acts.splitlines())
        self.wait_for(foreground, 40)
        print("[托管] 已确认游戏进入前台", flush=True)

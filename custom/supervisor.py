"""独立进程看护任务。只认业务进展和有截止时间的等待，不拿输出日志当进度。"""
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from custom.emulator import MuMu, Cancelled
from custom.state_manager import load_json_utf8, save_json_utf8_nobom

ROOT = Path(__file__).resolve().parents[1]
STATUS = ROOT / "state" / "task_progress.json"
STOP = ROOT / "STOP.txt"
STALLED = 75
MAX_RESTARTS = 2


def run_id():
    return os.environ.get("MAA_RUN_KEY", "")


def recovering():
    return bool(run_id() and os.environ.get("MAA_RECOVERY") == "1")


def pulse(stage, wait=0, *, done=False):
    if run_id():
        save_json_utf8_nobom(STATUS, dict(key=run_id(), attempt=int(os.environ["MAA_ATTEMPT"]),
                              stage=stage, at=time.monotonic(), wait=max(0,wait), done=done))


def finish(message):
    pulse(message, done=True)
    print(f"[托管] {message}", flush=True)
    return message


def read_progress(key, attempt, start):
    record = load_json_utf8(STATUS, {})
    if record.get("key") != key or record.get("attempt") != attempt:
        return dict(stage="启动", at=start, wait=0, done=False)
    return record


def deadline(record, seconds):
    return record["at"] + record["wait"] + seconds


def wait_for_worker(proc, key, attempt, seconds, stopped):
    start = time.monotonic()
    reported = False
    while True:
        code = proc.poll()
        if stopped():
            if code is None:
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)
            raise Cancelled
        record = read_progress(key, attempt, start)
        if code is not None and (code != STALLED or not seconds):
            return code, bool(code == 0 and record["done"])
        if code == STALLED and not reported:
            print("[托管] 现场已保存，等待无进展时限。手动停止可取消恢复。", flush=True)
            reported = True
        if seconds and time.monotonic() >= deadline(record, seconds):
            print(f"[托管] 无进展超时，最后阶段为{record['stage']}", flush=True)
            if code is None:
                proc.kill()
                proc.wait(timeout=8)
            return STALLED, False
        time.sleep(.4)


def supervise(plan, device, worker, stopped):
    """正常完成、人工停止、保护停机、卡死分别处理。重启失败也占用一次预算。"""
    attempts = 0
    while True:
        if stopped():
            raise Cancelled
        if attempts:
            try:
                print(f"[托管] 正在恢复，第 {attempts}/{MAX_RESTARTS} 次重启", flush=True)
                device.shutdown()
                device.launch()
                # 进程进入前台时通常仍在片头加载。此处不向游戏发送点击。
                for _ in range(36):
                    if stopped():
                        raise Cancelled
                    time.sleep(.5)
            except Cancelled:
                raise
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
                print(f"[托管] 重启失败，{e}", flush=True)
                if attempts >= MAX_RESTARTS:
                    device.shutdown()
                    return 1
                attempts += 1
                continue
        if stopped():
            raise Cancelled
        code, done = worker(attempts)
        if stopped():
            raise Cancelled
        if done:
            if plan.get("shutdown") and plan["limit"]:
                print("[托管] 指定任务已完成，关闭游戏和模拟器", flush=True)
                device.shutdown()
            return 0
        if code != STALLED or not plan.get("watch_minutes"):
            return code
        if attempts >= MAX_RESTARTS:
            print("[托管] 已重启两次仍卡死，关闭模拟器，等待人工处理", flush=True)
            device.shutdown()
            return 1
        attempts += 1


def run_supervised(plan, config):
    key = uuid.uuid4().hex
    def worker(attempt):
        env = dict(os.environ, MAA_RUN_KEY=key, MAA_RECOVERY=str(int(attempt>0)),
                   MAA_ATTEMPT=str(attempt))
        cmd = [sys.executable, "-u", str(ROOT/"main.py"), *sys.argv[1:]]
        # Windows 无窗口进程不会默认继承 GUI 的输出管道，显式转交两个标准流。
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=sys.stdout, stderr=sys.stderr,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            return wait_for_worker(proc, key, attempt, plan.get("watch_minutes", 0)*60, STOP.exists)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    try:
        device = MuMu(config, STOP.exists)
        if not device.info().get("is_android_started"):
            raise RuntimeError("目标模拟器未启动，请先打开游戏")
        return supervise(plan, device, worker, STOP.exists)
    except (Cancelled, KeyboardInterrupt):
        print("[托管] 用户已停止，取消自动重启和完成后关闭")
        return 0
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
        print(f"[托管] 操作失败，{e}")
        return 1

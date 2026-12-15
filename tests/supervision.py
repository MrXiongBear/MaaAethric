"""仅使用模拟的进程和设备，任何自检都不关闭用户的游戏。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import time
import subprocess
import sys
from custom.engine import load_config
from custom.modes import apply_plan, validate_plan
from custom.runtime import RuntimeHub
from custom.local_raid import Raid
from custom.supervisor import STALLED, Cancelled, supervise, wait_for_worker
from custom.emulator import MuMu


def check_worker_output():
    """复现无窗口启动时子进程向桌面日志传递中文输出。设备和实际游戏均不参与。"""
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory() as td:
        startup = f"""import sys, os
from pathlib import Path
sys.path.insert(0, {str(root)!r})
from custom import supervisor as s
s.ROOT = Path.cwd()
s.STATUS = s.ROOT / 'state' / 'task_progress.json'
s.STOP = s.ROOT / 'STOP.txt'
"""
        script = startup + """
from unittest.mock import Mock
device = Mock()
s.MuMu = Mock(return_value=device)
assert s.run_supervised(dict(limit=2, shutdown=True, watch_minutes=5), {}) == 0
device.shutdown.assert_called_once()
device.launch.assert_not_called()
"""
        (Path(td)/"main.py").write_text(startup + "s.finish('中文日志回传成功')", encoding="utf8")
        import os
        result = subprocess.run([sys.executable, "-u", "-c", script], cwd=td,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                capture_output=True, encoding="utf8", timeout=20,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert result.returncode == 0 and "中文日志回传成功" in result.stdout, result.stderr
        print("[PASS] 无窗口托管进程传回中文日志与完成标记")


def run_supervision_tests():
    check_worker_output()
    plan = dict(limit=2, watch_minutes=5, shutdown=True)
    device = Mock()
    online = lambda: False
    assert supervise(plan,device,lambda n:(0,False),online)==0
    assert not device.mock_calls
    assert supervise(plan,device,lambda n:(0,True),online)==0
    device.shutdown.assert_called_once()
    device.reset_mock()
    assert supervise(dict(plan,limit=0),device,lambda n:(0,True),online)==0
    assert not device.mock_calls
    with patch("custom.supervisor.time.sleep"):
        worker = Mock(return_value=(STALLED,False))
        assert supervise(plan,device,worker,online)==1
        assert device.launch.call_count==2 and device.shutdown.call_count==3
        assert [c.args[0] for c in worker.call_args_list]==[0,1,2]
        device.reset_mock()
        try:
            supervise(plan,device,worker,lambda:True)
            raise AssertionError("手动停止未退出")
        except Cancelled:
            assert not device.mock_calls
        device.launch.side_effect = TimeoutError()
        assert supervise(plan,device,worker,online)==1
        assert device.launch.call_count==2 and device.shutdown.call_count==3
    proc = Mock()
    proc.poll.side_effect = [None,0]
    with patch("custom.supervisor.read_progress",return_value=dict(at=time.monotonic()-400, wait=800, done=False)), patch("custom.supervisor.time.sleep"):
        assert wait_for_worker(proc,"test",0,300,online)==(0,False)
        assert not proc.kill.called
    proc.poll.side_effect = [None]
    with patch("custom.supervisor.read_progress",return_value=dict(at=time.monotonic()-400, wait=0, done=False, stage="测试卡死")):
        assert wait_for_worker(proc,"test",0,300,online)==(STALLED,False)
        proc.kill.assert_called_once()
    emu = object.__new__(MuMu)
    emu.index, emu.manager, emu.address = "0","fake","127.0.0.1:16384"
    emu.run = Mock(return_value='{"index": "0","is_process_started":true,"is_android_started":true,"adb_host_ip":"127.0.0.1","adb_port":16999}')
    try:
        emu.shutdown()
        raise AssertionError("禁止操作其他模拟器")
    except RuntimeError:
        assert emu.run.call_count==1
    print("[PASS] 完成后关闭、人工停止、冷却等待、死进程、两次重启与第三次关闭、实例端口保护")

    cfg=load_config("event_monument_12f")
    a,b=cfg["mode"]["monument_order"][:2]
    quota=dict(plan,unit="rounds",routes={a:"",b:""})
    for bad in (dict(unit="xxx"),dict(watch_minutes=-1),dict(watch_minutes=True),dict(shutdown=1)):
        try:
            validate_plan(cfg["mode"],{**quota, **bad})
            raise AssertionError("自动关闭参数校验失败")
        except ValueError:
            pass
    apply_plan(cfg,quota)
    with TemporaryDirectory() as td:
        state=RuntimeHub(Path(td),cfg).state
        state.begin_session()
        state.round_state["run_id"]="same"
        for i in range(2):
            state.record_monument_opened(a)
            assert not state.plan_complete()
            state.mark_monument_failed(a)
            assert not state.plan_complete()
            state.record_monument_opened(b)
            assert state.mark_monument_completed(b,12,12)
            assert state.plan_complete()==bool(i)
            if not i:
                state.start_new_round()
                state=RuntimeHub(Path(td),cfg).state
                assert state.round_state["run_id"]=="same"
        assert state.round_state["session_entries"]==4
        from custom.overworld import slot_deadline
        items=[("结束于: 12 分钟",[181,230,163,25],0.96), ("结束于: 9 分钟",[181,460,163,25],0.95)]
        assert slot_deadline(items,187,372,1000)==1780
        assert slot_deadline(items,480,600,1000) is None
        state.begin_session()
        state.record_monument_opened(a, 1000)
        state.timers["monuments"][a].update(slot_until=1780,cooldown_until=1200)
        assert state.reconcile_missing_slots(7200,1500)==280
        assert not state.is_monument_done_or_skipped(a)
        assert state.reconcile_missing_slots(7200,1781)==0
        assert state.is_monument_done_or_skipped(a)
        assert state.round_state["session_entries"]==1 and not state.round_state["completed_monuments"]
    cfg=load_config("local_raid")
    apply_plan(cfg,dict(plan,limit=0))
    bot=Raid(cfg)
    assert bot.unlimited and bot.deadline==float("inf") and not cfg["run_plan"]["shutdown"]
    bot.report=Mock()
    bot.wait=Mock()
    bot.sleep=Mock()
    assert bot.wait_for_retry()
    bot.sleep.assert_called_once_with(60)
    print("[PASS] 两轮指定碑进度跨重启保留，副本 0 场无限、无怪休眠后重查")

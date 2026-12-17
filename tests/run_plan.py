"""单次运行计划，使用临时目录隔离真实进度。"""
from pathlib import Path
from tempfile import TemporaryDirectory

from custom.engine import load_config
from custom.modes import apply_plan, validate_plan
from custom.runtime import RuntimeHub


def run_plans():
    from unittest.mock import patch
    from custom.state_manager import save_json_utf8_nobom, load_json_utf8
    import os
    with TemporaryDirectory() as temp:
        dest = Path(temp)/"副本进度.json"
        save_json_utf8_nobom(dest, {"turn":1})
        replace = os.replace
        busy = PermissionError("reader")
        busy.winerror = 5
        def blocked(src, dst):
            assert src.parent==dst.parent and load_json_utf8(dst,{})=={"turn":1}
            if swap.call_count<=3:
                raise busy
            replace(src,dst)
        with patch("custom.state_manager.os.replace", side_effect=blocked) as swap:
            save_json_utf8_nobom(dest, {"turn":2})
            assert swap.call_count==4
        with patch("custom.state_manager.os.replace",side_effect=busy) as swap, patch("custom.state_manager.time.sleep"):
            try:
                save_json_utf8_nobom(dest, {"turn":3})
                raise AssertionError("持续占用未报错")
            except PermissionError:
                assert swap.call_count==7
        assert load_json_utf8(dest,{})=={"turn":2} and list(dest.parent.iterdir())==[dest]
        print("[PASS] 进度短时占用自动重试，持续占用保留完整旧文件并报错")
    cfg = load_config("event_monument_12f")
    a,b,c,d = cfg["mode"]["monument_order"]
    p,q,r,s = cfg["mode"]["four_paths"]
    for bad in ({"limit":1,"routes":{}}, {"limit":1,"routes":{a:"其他"}},
                {"limit":True,"routes":{a:""}}, {"limit":1,"routes":{"未知":p}}):
        try:
            validate_plan(cfg["mode"],bad)
            raise AssertionError("不应接受无效计划")
        except ValueError:
            pass
    apply_plan(cfg, {"limit":2,"routes":{c:s,a:"",d:q}})
    assert cfg["monument"]["monument_order"] == [a,c,d]
    assert cfg["mode"]["monument_order"] == [a,b,c,d]
    with TemporaryDirectory() as tmp:
        st = RuntimeHub(Path(tmp),cfg).state
        st.begin_session()
        assert not st.slot_allowed(b) and not st.slot_allowed(None)
        assert set(st.get_all_cooldowns()) == {a,c,d}
        st.record_monument_opened(a)
        st.count_entry(a)
        st.set_current_monument(a)
        assert st.pick_unused_path([q,s,r]) == r
        assert st.round_state["session_entries"] == 1 and not st.at_limit()
        st.start_new_round()
        st.record_monument_opened(c)
        assert st.at_limit() and st.slot_allowed(c) and not st.slot_allowed(d)
        st.set_current_monument(c)
        assert st.pick_unused_path([q,p]) == s
        st.mark_monument_failed(c)
        assert not st.slot_allowed(c) and st.at_limit()
        st.begin_session()
        assert not st.at_limit()
    raid = load_config("local_raid")
    apply_plan(raid,{"limit":5})
    assert raid["mode"]["max_fights"]==5 and raid["mode"]["max_defeats"]==2
    apply_plan(raid,{"limit":0})
    assert raid["mode"]["max_fights"] == 0
    for n in (-1,True,1.5,61):
        try:
            apply_plan(raid,{"limit":n})
            raise AssertionError("副本次数越界")
        except ValueError:
            pass
    print("[PASS] 按碑选路、自动避让、过滤未选碑、跨轮计次、续打不重复计数、独立副本次数")

"""以斯拉普通碑实机回放。测试计数只写临时目录。"""
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from custom.engine import build_maa_engine, load_config, ocr_screen_items, PROJECT_ROOT
from custom.floor_explore import MonsterTagReco
from custom.mock_controller import MockScreenshotController
from custom.modes import apply_plan, validate_plan, REGULAR
from custom.monument_entry import regular_controls
from custom.runtime import RuntimeHub
from custom.screen_state import classify_screen_state
from custom.vision_utils import imread_utf8, parse_minimap_navigation, select_best_chest


def run_regular():
    cfg = load_config(REGULAR)
    name = "以斯拉纪念碑"
    plan = dict(routes={name:"野兽之路"},limit=1)
    assert validate_plan(cfg["mode"],plan)["monsters"] == "all"
    for mode, value in [(REGULAR,"other"),("event_monument_12f","all")]:
        try:
            validate_plan(load_config(mode)["mode"],dict(plan,monsters=value))
        except ValueError:
            continue
        raise AssertionError("不合法的清怪范围")
    with TemporaryDirectory() as tmp:
        state = RuntimeHub(tmp,cfg).state
        state.begin_session()
        assert not state.mark_monument_completed(name,12,12)
        assert not state.mark_monument_completed(name,12,13)
        assert state.mark_monument_completed(name,13,13)
        assert not state.mark_monument_completed(name,13,13)
    apply_plan(cfg,dict(plan,monsters="event"))
    ctrl = MockScreenshotController()
    _,_,t,h = build_maa_engine(cfg,ctrl)
    def shot(n):
        return imread_utf8(PROJECT_ROOT/"resource/samples/regular"/(n+".png"))
    def read(a):
        return ocr_screen_items(t,h,a)
    assert h.expected_floors==13 and h.regular_policy=="minimap_green_monsters"
    door=shot("door")
    items=read(door)
    card, btn=regular_controls(items)
    assert not card and 630 < btn[1] < 690
    assert regular_controls([i for i in items if "钥匙" not in i[0]]) == (None,None)
    ctrl.set_image(door)
    t.post_task("TestSelectEventCard").wait()
    holds=[e for e in ctrl.events if e.kind=="long_press"]
    assert len(holds)==1 and abs(holds[0].y-btn[1])<10
    assert not [e for e in ctrl.events if e.kind=="click"]
    h.entry_card="event_lower"
    ctrl.clear_events()
    t.post_task("TestSelectEventCard").wait()
    assert not [e for e in ctrl.events if e.kind=="long_press"]
    room=shot("room150")
    assert classify_screen_state(room,read(room),h.templates_dir)["floor"]==(1,13)
    for filename, counts in [("f2greenMap",(3,4)),("f2whiteMap",(3,4)),("f3map150",(1,5))]:
        im=shot(filename)
        for policy,count in zip(("minimap_green_monsters","all_monsters"),counts):
            g=parse_minimap_navigation(im,h.templates_dir,regular_policy=policy)
            assert g["player"] and g["monster_count"]==count,(filename,g["monsters"])
            if filename=="f3map150":
                continue
            h.sync_floor(2,13)
            h.regular_policy=policy
            h.floor.navigator.sync_from_minimap_graph(g,force_rebuild=True)
            green=filename=="f2greenMap"
            raw=shot("f2greenst" if green else "f2white")
            words=read(raw)
            with patch("custom.floor_explore.run_ocr_items",return_value=words):
                hit=MonsterTagReco(h).analyze(None,SimpleNamespace(image=raw))
            assert bool(hit)==(green or policy=="all_monsters"),(filename,policy,words)
    from custom.regular import confirmed_guard
    from custom.floor_explore import regular_policy
    assert confirmed_guard(read(shot("greenEntry150")))
    assert not confirmed_guard(read(shot("whiteEntry150")))
    def graph(n, policy):
        return parse_minimap_navigation(shot(n),h.templates_dir,regular_policy=policy)
    h.regular_policy="minimap_green_monsters"
    # 同版图实拍拼接，只替换角色和被遮挡的起点。旧版到中台后把 (275,964) 判成空门。
    bottom = shot("demeter4")
    center = bottom.copy()
    center[740:985,210:340] = shot("compact_center")[740:985,210:340]
    nav = h.floor.navigator
    nav.reset(4)
    for img, path in ((bottom,["up","up"]), (center,["up"]), (center,["up"])):
        g = parse_minimap_navigation(img,h.templates_dir,regular_policy=regular_policy(h))
        assert not g["open_gates"] and g["required_guard"] == (240,574), g["open_gates"]
        assert g["monsters"] == [g["required_guard"]] and g["bfs_path_dirs"] == path
        nav.sync_from_minimap_graph(g)
        assert not nav.minimap_verified_clear and nav.replan_platform_bfs() == path
        assert parse_minimap_navigation(img,h.templates_dir,regular_policy="all_monsters")["monster_count"]==5
    print("[PASS] 狄蜜特第 4 层起点砖纹排除，换台后仍锁定同一必要守卫，全部打保留五组")
    overlap = graph("demeter3_overlap",regular_policy(h))
    assert not overlap["open_gates"] and overlap["required_guard"] == (110,589)
    assert overlap["bfs_path_dirs"] == ["left"]
    assert len(graph("demeter3_overlap","all_monsters")["monsters"]) == 3
    print("[PASS] 狄蜜特第 3 层实拍，橙色门卫被玩家遮住时不当成宝箱，活动策略仍只选一个守卫")
    from custom.combat import CombatCastFortressAct, monument_damage, damaging_statuses
    from custom.raid_vision import Frame
    from unittest.mock import Mock
    clear, hurt = shot("no_damage"), shot("rot_burn")
    safe, danger = read(clear), read(hurt)
    assert monument_damage(Frame(hurt,danger), read) in ("燃烧","腐败")
    other = safe + [("中毒",[510,580,40,20],1),("流血",[230,770,40,20],1)]
    assert not monument_damage(Frame(clear,other),read)
    for status in damaging_statuses():
        assert monument_damage(Frame(clear,safe+[(status,[260,615,44,20],1)]),read)
    act = CombatCastFortressAct(h)
    bag = imread_utf8(PROJECT_ROOT/"resource/samples/local_raid/items_settled.png")
    bag_words = read(bag)
    # 灰色为敌方行动。用同一场战斗的亮起面板模拟下次玩家回合。
    turn = hurt.copy()
    turn[900:] = clear[900:]
    turn_items = read(turn)
    for frames,expected in (([hurt],0),([clear],0),([turn,bag],2),([turn,turn],1)):
        h.reset_battle_state()
        device = Mock()
        device.post_screencap.return_value.wait.return_value.get.side_effect = frames
        def words(_,img):
            return bag_words if img is bag else turn_items if img is turn else safe if img is clear else read(img)
        with patch("custom.combat.run_ocr_items",side_effect=words), patch.object(h,"sleep",return_value=True), patch(
                "custom.combat.save_image_unicode"):
            result = act._protect(None,device)
        assert device.post_click.call_count == expected, (expected,result,device.post_click.call_args_list)
        if expected == 2:
            assert result and device.post_click.call_args.args == Frame(bag,bag_words).potion()
        elif expected == 1:
            assert not result and h.session.fatal_reason
            h.session.fatal_reason = ""
        elif frames[0] is clear:
            assert result is None
        else:
            assert result is True
    h.reset_battle_state()
    device = Mock()
    device.post_screencap.return_value.wait.return_value.get.return_value = turn
    with patch("custom.combat.run_ocr_items",side_effect=words), patch.object(h,"sleep",return_value=True), patch.object(
            Frame,"potion",return_value=(264,881)):
        for _ in range(4):
            assert act._protect(None,device)
        assert not act._protect(None,device) and device.post_click.call_count==4
        assert "连续四次" in h.session.fatal_reason
        h.session.fatal_reason = ""
    h.reset_battle_state()
    print("[PASS] 普通碑燃烧腐败优先小蓝瓶，敌方与召唤物状态排除，灰色面板及未知物品栏不点药")
    locked=graph("white_only",regular_policy(h))
    assert locked["required_guard"] and len(locked["monsters"])==1
    from custom.regular import event_tag
    close=graph("adjacent",regular_policy(h))
    assert close["required_guard"] and len(graph("adjacent","all_monsters")["monsters"])==3
    assert len(graph("floor8","all_monsters")["monsters"])==3
    h.floor.navigator.reset(8)
    h.floor.navigator.sync_from_minimap_graph(close)
    assert event_tag(h.floor.navigator,shot("edge"),391,190)
    assert not event_tag(h.floor.navigator,shot("edge"),264,835)
    h.floor.navigator.reset(9)
    h.floor.navigator.sync_from_minimap_graph(graph("right_map",regular_policy(h)))
    assert event_tag(h.floor.navigator,shot("right"),455,380)
    assert not event_tag(h.floor.navigator,shot("right"),200,800)
    for policy in ("minimap_green_monsters","all_monsters"):
        covered = graph("occluded_map",policy)
        px,py = covered["player"]
        assert abs(px-123)<=3 and abs(py-846)<=4, covered["player"]
        if policy=="minimap_green_monsters":
            h.floor.navigator.reset(5)
            h.floor.navigator.sync_from_minimap_graph(covered)
            assert event_tag(h.floor.navigator,shot("occluded_room"),352,453)
            assert not event_tag(h.floor.navigator,shot("occluded_room"),673,453)
    print("[PASS] 绿边怪遮挡头像仍能定位角色，右侧金箱不在攻击范围")
    for sample, expected in (("feet_green",(422,608)),("feet_white",(251,605))):
        greens = graph(sample,"minimap_green_monsters")
        all_targets = graph(sample,"all_monsters")
        assert greens["player"] == expected == all_targets["player"]
        assert len(greens["monsters"])==1 and len(all_targets["monsters"])==5, all_targets["monsters"]
        assert not greens["required_guard"]
    print("[PASS] 第九层遮挡时脚部与衣摆定位一致，只打活动怪选一组，全部打保留重叠白边怪")
    for sample,expected in (("shadow10",(263,628)),("shadow8",(121,626))):
        xy=graph(sample,"minimap_green_monsters")["player"]
        assert xy and abs(xy[0]-expected[0])<4 and abs(xy[1]-expected[1])<4,xy
    print("[PASS] 索尔第 8、10 层排除小地图后方透出的角色残影")
    # 以斯拉第 2 层左右石台外观几乎相同。实际已跨台，但相位相关给出零平移。
    from custom.floor_explore import ExploreNormalFloorAct
    from unittest.mock import Mock
    explore = ExploreNormalFloorAct(h)
    for change, check in ((.181,True),(.003,False)):
        nav = h.floor.navigator
        nav.reset(2)
        nav.sync_from_minimap_graph(graph("f2greenMap",regular_policy(h)))
        h.floor.relocalize_pending = False
        shift = dict(moved=False,mask_ratio=change,reason="无平移")
        with patch("custom.floor_explore.wait_scene_steady",return_value=room), patch(
                "custom.floor_explore.detect_background_shift",return_value=shift), patch(
                "custom.floor_explore.render_shift_debug_image"), patch("custom.floor_explore.save_image_unicode"):
            explore._step_direction(Mock(),room,"left")
        assert h.floor.relocalize_pending is check and nav.steps_taken == 0
        if check:
            assert not event_tag(nav,shot("f2greenst"),391,325)
            assert nav.last_player_mm_xy is None and not nav.minimap_verified_clear
    print("[PASS] 相似石台位移不明先核图，真实撞墙封边，不沿用旧位置选怪")
    from custom.screen_state import RoomFloorReco
    from custom.vision_utils import parse_room_floor
    assert parse_room_floor(["房间ⅡOF13"]) == (11,13)
    for title, continued, expected in [("房间1OF13",False,10),("房间1OF13",True,11),("房间六OF13",True,11)]:
        h.sync_floor(10,13)
        h.floor.continued_room = continued
        args = SimpleNamespace(image=room, custom_recognition_param='{"kind":"normal"}')
        with patch("custom.screen_state.has_leave_room_button",return_value=True), patch(
            "custom.screen_state.run_ocr_items",side_effect=[[(title,[],1)], [("开启之门",[],1)], []]):
            assert RoomFloorReco(h).analyze(None,args).detail["current_floor"] == expected
        assert h.floor.exit_unlocked
        h.sync_floor(12,13)
        assert not h.floor.exit_unlocked and not h.floor.continued_room
    for sample in ("gate10","gate11"):
        free = graph(sample,regular_policy(h))
        assert free["open_gates"] and not free["monsters"] and not free["required_guard"]
    assert not locked["open_gates"]
    h.floor.exit_unlocked=True
    assert not graph("white_only",regular_policy(h))["monsters"]
    h.floor.exit_unlocked=False
    unlocked=graph("open",regular_policy(h))
    assert not unlocked["monsters"] and len(unlocked["open_gates"])==2
    assert len(graph("white_only","all_monsters")["monsters"])==4
    assert not graph("empty_chest","all_monsters")["monsters"]
    assert len(graph("chest_and_two","all_monsters")["monsters"])==2
    assert len(graph("floor7","all_monsters")["monsters"])==6
    assert len(graph("floor7",regular_policy(h))["monsters"])==1
    nav=h.floor.navigator
    nav.reset(5)
    nav.sync_from_minimap_graph(graph("chest_and_two","all_monsters"))
    for expected in (False,True):
        nav.sync_from_minimap_graph(graph("empty_chest","all_monsters"))
        assert nav.minimap_verified_clear is expected
    print("[PASS] 全白层只清一个必要门卫，有门不加打，第五层金箱排除与连续两帧确认")
    print("[PASS] 13 层单卡、误入阻断、混合怪筛选、目标标签定位、末层只计一次")
    for dy in (0,84,-56):
        titles=[(title,[x,500+dy,95,36],.98) for title,x in
                (("钥匙宝箱",90),("欧币宝箱",310),("华 丽宝箱",520))]
        assert select_best_chest(titles,["钥匙","欧币"],offset_y=dy)["slot"]=="right"
        assert select_best_chest(titles[:2],offset_y=dy)["slot"]=="left"
    print("[PASS] 华丽优先、移位和普通宝箱回退（模拟识别文字）")
    # 回归测试（Antigravity / Gemini Helium, 2026-12-19）：
    # 瓦肯纪念碑第 3 层 P1 火盆拱门误判为 open_gates，压制 P0/P3 堵门守卫，叠加失忆与 6 帧回弹死锁。
    vulcan = shot("vulcan3_brazier_arch")
    g_raw = parse_minimap_navigation(vulcan, h.templates_dir, regular_policy="minimap_green_monsters")
    assert g_raw["open_gates"] and g_raw["blocked_gates"] and not g_raw["required_guard"], g_raw
    h.sync_floor(3, 13)
    h.regular_policy = "minimap_green_monsters"
    nav = h.floor.navigator
    nav.reset(3)
    nav.sync_from_minimap_graph(g_raw)
    nav.sync_from_minimap_graph(g_raw)
    assert nav.minimap_verified_clear and nav.open_gate_platform_points and nav.last_blocked_gates
    fake_pid = next(iter(nav.open_gate_platform_points.keys()))
    nav.current_platform_id = fake_pid
    nav.mark_current_platform_no_gate()
    # 跨开图同步后仍须保留已搜无门石台记录（不再清空）
    nav.sync_from_minimap_graph(g_raw)
    assert fake_pid in nav.gate_searched_platforms, nav.gate_searched_platforms
    # 模拟在假空门台首帧未见「开启之门」，但二次 OCR 复核命中真门 -> 点击过层且不拉黑
    fake_ctrl = Mock()
    fake_ctx = SimpleNamespace(tasker=SimpleNamespace(controller=fake_ctrl))
    argv = SimpleNamespace(image=vulcan, box=(0, 0, 720, 1280), task_detail=None, node_name="Explore")
    nav.reset(3)
    nav.sync_from_minimap_graph(g_raw)
    nav.sync_from_minimap_graph(g_raw)
    nav.current_platform_id = fake_pid
    h.floor.relocalize_pending = False
    h.floor.steps_since_battle = 0
    fake_ctrl.post_screencap.return_value.wait.return_value.get.return_value = vulcan
    with patch("custom.floor_explore.run_ocr_items", side_effect=[[], [("开启之门", [300, 350, 100, 40], 0.99)]]), patch.object(
        h, "sleep", return_value=True
    ), patch("custom.floor_explore.time.sleep"), patch.object(explore, "_need_relocalize", return_value=False):
        assert explore.run(fake_ctx, argv)
    assert fake_ctrl.post_click.call_args.args == (350, 370)
    assert not nav.rejected_open_gates
    # 模拟在假空门台连续两帧 OCR 均无「开启之门」-> 剔除假空门并切回打堵门守卫
    fake_ctrl.reset_mock()
    h.floor.relocalize_pending = False
    with patch("custom.floor_explore.run_ocr_items", side_effect=[[], []]), patch.object(
        h, "sleep", return_value=True
    ), patch.object(explore, "_need_relocalize", return_value=False):
        assert explore.run(fake_ctx, argv)
    assert nav.rejected_open_gates and not nav.minimap_verified_clear and h.floor.relocalize_pending
    g_fixed = parse_minimap_navigation(
        vulcan,
        h.templates_dir,
        regular_policy="minimap_green_monsters",
        excluded_open_gates=nav.rejected_open_gates,
    )
    assert not g_fixed["open_gates"] and g_fixed["required_guard"] == (313, 595) and g_fixed["monster_count"] == 1, g_fixed
    nav.sync_from_minimap_graph(g_fixed)
    assert not nav.minimap_verified_clear and nav.monster_platforms
    # 搜门阶段（minimap_verified_clear=True）允许合法巡检折返，不误判 6 帧回弹
    nav.reset(3)
    nav.sync_from_minimap_graph(g_raw)
    nav.sync_from_minimap_graph(g_raw)
    nav.recent_step_frames.extend([(vulcan, "up"), (vulcan, "left"), (vulcan, "right")])
    h.floor.prev_step_frame = None
    h.floor.prev_step_dir = None
    h.floor.relocalize_pending = False
    moved_shift = dict(moved=True, mask_ratio=0.45, mag=312.0, reason="背景平移")
    rewind_hit = dict(moved=False, mask_ratio=0.007, mag=0.0, reason="画面一致")
    with patch("custom.floor_explore.wait_scene_steady", return_value=vulcan), patch(
        "custom.floor_explore.detect_background_shift", side_effect=[moved_shift, rewind_hit]
    ), patch("custom.floor_explore.render_shift_debug_image"), patch("custom.floor_explore.save_image_unicode"):
        explore._step_direction(Mock(), vulcan, "left")
    assert not h.floor.relocalize_pending
    # 换新楼层清空假空门排查记录
    nav.reset(4)
    assert not nav.rejected_open_gates and not nav.gate_miss_counts
    print("[PASS] 瓦肯第 3 层火盆假空门证伪：跨开图保留已搜台、二次复核保护真门、剔除后回退打堵门守卫、搜门阶段不误触发6帧回弹")

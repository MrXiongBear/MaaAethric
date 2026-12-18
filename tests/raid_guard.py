"""本地副本实机停机回放，所有操作留在内存。"""
import time
from unittest.mock import Mock
from custom.engine import PROJECT_ROOT, load_config, build_maa_engine, ocr_screen_items
from custom.mock_controller import MockScreenshotController
from custom.local_raid import Raid, Frame, Uncertain, choose_turn, resume_local
from custom.modes import apply_plan
from custom.vision_utils import imread_utf8


def run_raid_guard():
    conf = load_config("local_raid")
    for invalid in (-1,True,501):
        try:
            apply_plan(conf,dict(limit=0,potion_limit=invalid))
            raise AssertionError("禁止提升药水上限")
        except ValueError:
            pass
    stricter = load_config("local_raid")
    apply_plan(stricter,dict(limit=0,potion_limit=94))
    assert stricter["mode"]["max_potions"]==94 and conf["mode"]["max_potions"] is None
    rest = Raid(stricter)
    rest.report = Mock()
    remaining = []
    rest.sleep = lambda s: remaining.append(rest.data["retry_at"]-time.time())
    rest.wait = Mock()
    spot = rest.map.remember((302,682),"斯芬克斯",900)
    assert rest.wait_for_retry()
    assert 59 < remaining[0] <= 60 and "retry_at" not in rest.data
    assert rest.map.spots == [spot] and rest.map.blocked((302,682))
    assert not rest.map.blocked((515,682))
    print("[PASS] 不限场巡完无目标只等一分钟，保留原怪冷却，其他目标仍可挑战")
    for bad_minutes in (-1, True, 1441):
        try:
            apply_plan(conf, dict(limit=0,duration_minutes=bad_minutes))
            raise AssertionError("无效时限未拒绝")
        except ValueError:
            pass
    apply_plan(conf, dict(limit=0,duration_minutes=120))
    bot = Raid(conf)
    assert 7190 < bot.deadline-time.monotonic() <= 7200
    _,_,tasker,hub=build_maa_engine(load_config("event_monument_12f"),MockScreenshotController())
    def read(im):
        return ocr_screen_items(tasker,hub,im)
    def shot(name):
        a=imread_utf8(PROJECT_ROOT/"resource/samples"/(name+".png"))
        return Frame(a,read(a))
    f = shot("local_raid/no_ward")
    mode=conf["mode"]
    assert f.ready() and f.number(699)==552 and f.boss_health()==(3591394,6564960)
    f.refine_status(read)
    assert choose_turn(f,mode,{"欧坦尼护盾"})==("小魔力药水","厄运")
    # 12/15 的掉盾帧仍有厄运。只有图标和文字都消失，才允许按血量决定是否补盾。
    from copy import copy
    cleared = copy(f)
    cleared.words = [row for row in f.words if "厄运" not in row[0]]
    assert cleared.damage(mode["damage_statuses"])=="厄运"
    cleared.im = f.im.copy()
    cleared.im[431:463,220:266] = 0
    assert choose_turn(cleared,mode,{"欧坦尼护盾"})[0]=="魔像的坚韧"
    assert choose_turn(cleared,mode,{"狂暴"})[1]=="低血保护"
    mixed = shot("raid_route/doom_rot")
    assert choose_turn(mixed,mode,set())[0]=="小魔力药水"
    wet = shot("local_raid/wilt552")
    wet.refine_status(read)
    assert choose_turn(wet,mode,set())==("小魔力药水","枯萎")
    bare = Frame(f.im.copy(),[])
    bare.im[270:686,220:266] = 0
    bare.words = [("斯卡蒂个个个",323,669),("斯卡蒂个个个",323,670),("Res个个",580,649)]
    assert bare.damage(mode["damage_statuses"])=="状态栏不明"
    bare.words.append(("Res个个",300,649))
    assert bare.damage(mode["damage_statuses"])==""
    bare.words.append(("枯菱",283,549))
    assert bare.damage(mode["damage_statuses"])=="枯萎"
    print("[PASS] 无暗行者与护盾时核对状态列末两行，重复行与敌方无效，掉血状态仍优先")
    bot.fight=Mock(return_value="胜利")
    bot.report=Mock()
    last=dict(target="南瓜头-无头骑士",turn=11,phase="暂停",updated=time.time(),potions=5,fights=1)
    dash=shot("raid_route/resume_dash")
    from custom.local_raid import same_battle
    assert dash.ready() and same_battle(last,dash)
    assert not same_battle(dict(last,target="南瓜头"),dash)
    # 开启副本后火焰会压住地名，复核只接受标题正中的完整城名。
    outside = shot("local_raid/outside")
    hidden = Frame(outside.im.copy(),[("地图",[621,1200,55,40],1),("物品",[485,1200,55,40],1)])
    hidden.im[16:132,240:475] = 0
    assert not hidden.world()
    for title,score in (("麦若普斯之门",1),("麦若普斯",.45),("以斯拉纪念碑",1)):
        hidden.refine_town(lambda _: [(title,[162,100,394,95],score)])
        assert not hidden.world()
    hidden.refine_town(lambda _: [("麦若普斯",[162,100,394,95],.997)])
    assert hidden.world()
    print("[PASS] 副本遮挡地名时复核标题，拒绝其他区域与低置信度文字")
    lost = Raid(conf)
    lost.report = Mock()
    lost.selected = (322,1012)
    lost.data.update(last,in_fight=True,fights=4,losses=3)
    lost.interrupted_on_map()
    lost.interrupted_on_map()
    assert lost.data["fights"]==4 and lost.data["losses"]==3 and lost.data["wins"]==0
    assert lost.data["interrupted"]==1 and not lost.data["in_fight"]
    assert lost.selected is None and lost.map.blocked((322,1012))
    assert not same_battle(lost.data,dash)
    lost.data.update(fights=5,in_fight=True)
    assert same_battle(lost.data,dash) and not same_battle(dict(lost.data,interrupted=0),dash)
    print("[PASS] 重启只回到地图时，中断场次不算胜负、不返还次数，不影响下一场核验")
    from unittest.mock import patch
    pending=Raid(conf)
    pending.pending_battle=dict(last,in_fight=True)
    with patch("custom.local_raid.save_json_utf8_nobom") as save:
        pending.report("暂停","核对失败")
        saved=save.call_args.args[1]
        assert saved["potions"]==5 and saved["turn"]==11 and saved["updated"]==last["updated"]
    for bad in [dict(last,target="斯芬克斯"),dict(last,updated=0),dict(last,wins=1),dict(last,in_fight=False)]:
        try:
            resume_local(bot,bad,f)
            raise AssertionError("误接管")
        except Uncertain:
            assert not bot.fight.called
    assert resume_local(bot,last,f)=="胜利" and bot.data["potions"]==5 and bot.data["turn"]==11
    # 西侧同名目标 A 冷却中，B 进战后暂停。普通续打和托管恢复均不能忘记 A 或 B。
    import json
    original = Raid(conf)
    original.map.home_tag = (450,650)
    original.map.area = "公会西侧"
    original.selected = (540,665)
    original.data.update(last,in_fight=True,area=original.map.area,run_id="same")
    original.map.remember((130,535),last["target"],780)
    with patch("custom.local_raid.save_json_utf8_nobom") as save:
        original.report("暂停","模拟中断")
        previous = json.loads(json.dumps(save.call_args.args[1]))
    manual = Raid(conf)
    manual.fight,manual.report = Mock(return_value="战败"),Mock()
    resume_local(manual,previous,f)
    with patch("custom.local_raid.recovering",return_value=True), patch(
            "custom.local_raid.run_id",return_value="same"), patch(
            "custom.local_raid.load_json_utf8",return_value=previous):
        automatic = Raid(conf)
    for restored in (manual,automatic):
        assert restored.selected == (540,665) and restored.map.area=="公会西侧"
        assert restored.map.blocked((130,535)) and not restored.map.blocked(restored.selected)
        restored.report=Mock()
        restored.cooldown(restored.selected,last["target"],900)
        assert restored.map.blocked((540,665)) and len(restored.map.spots)==2
        restored.map.area="公会东侧"
        assert not restored.map.blocked((540,665))
    manual.map.area="公会周边"
    manual.map.remember((155,470),"斯芬克斯",90)
    manual.map.remember((565,840),"已过期",-2)
    snapshot = manual.map.snapshot(None)
    assert len(snapshot["spots"])==3
    snapshot["spots"][0]["expires"]=time.time()-1
    manual.map.restore(snapshot)
    assert len(manual.map.spots)==2
    home = Mock(im=f.im)
    home.guild_tag.return_value=(642,650)
    manual.map.bind_home(home)
    assert manual.map.blocked((347,470)) and not manual.map.blocked((155,470))
    manual.map.area="公会西侧"
    assert manual.map.blocked((540,665)) and not manual.map.blocked((130,535))
    print("[PASS] 同一战斗续打和托管恢复保留冷却与进场位置，东西侧同名目标互不影响")
    print("[PASS] 552 血厄运优先、枯萎与掉盾区分、按名称确认副本续打、用药和时限保护")
    notice=shot("local_raid/notice")
    second=shot("monument_class/banner_close")
    world=shot("local_raid/guild")
    assert notice.notice_map() and not notice.world()
    assert not f.notice_map()
    gate_banner=shot("raid_route/banner_gate")
    assert gate_banner.notice_map() and gate_banner.world()
    town_banner=shot("raid_route/banner_town")
    assert "麦若普斯" not in town_banner.text and town_banner.world() and town_banner.notice_map()
    for keep_out in ("继续旅程","物品","地图","世界副本已完成"):
        assert not Frame(town_banner.im,[i for i in town_banner.items if keep_out not in i[0]]).notice_map()
    no_town=town_banner.im.copy()
    no_town[16:132,240:475]=0
    assert not Frame(no_town,town_banner.items).notice_map()
    settlement=Raid(conf)
    settlement.manage_notices=True
    settlement.data.update(in_fight=True,target="南瓜头-无头骑士",fights=2,wins=1)
    settlement.tap,settlement.sleep,settlement.save,settlement.report=Mock(),Mock(),Mock(),Mock()
    settlement.read_frame=Mock(side_effect=[town_banner,world,world,world])
    assert settlement.settle(shot("local_raid/sam6"))=="胜利"
    assert settlement.data["wins"]==2 and not settlement.data["in_fight"]
    assert settlement.tap.call_count==2 and settlement.tap.call_args.args[0]==(657,60)
    print("[PASS] 胜利回图地名被遮挡时核对城名图像、侧栏和通知，缺一拒点，结算只记一次")
    from custom.emulator import MuMu
    vm=MuMu.__new__(MuMu)
    vm.stopped=lambda: False
    vm.index,vm.adb,vm.address="0","adb","127.0.0.1:16384"
    vm.control=Mock()
    vm.info=Mock(return_value={"is_android_started":True})
    vm.run=Mock(side_effect=["",RuntimeError("offline"),"","1","","ResumedActivity com.avalon.rpg/"])
    with __import__("unittest.mock").mock.patch("custom.emulator.time.sleep"):
        vm.launch()
    assert vm.control.call_count==2 and vm.run.call_count==6
    bot.read_frame=Mock(side_effect=[notice,second,world,world])
    bot.tap=Mock()
    bot.sleep=Mock()
    bot.manage_notices=True
    assert bot.see().world() and bot.tap.call_count==2
    assert all(c.args[0][0]>600 and c.args[0][1]<105 for c in bot.tap.call_args_list)
    bot.read_frame=Mock(side_effect=[notice,notice])
    bot.tap.reset_mock()
    try:
        bot.see()
        raise AssertionError("重复点击")
    except Uncertain:
        assert bot.tap.call_count==1
    print("[PASS] 顶部奖励翻页、移除、回图和重复帧保护")
    daily = shot("local_raid/daily_1216")
    assert not daily.world() and daily.daily_continue()==(359,1181)
    for word in ("支付", "确认", "购买", "落败"):
        blocked = Frame(daily.im,daily.items+[(word,[210,840,80,30],1)])
        assert not blocked.daily_continue()
    partial = Frame(daily.im,[i for i in daily.items if "继续" not in i[0]])
    assert not partial.daily_continue() and not partial.world()
    bot.data["in_fight"] = False
    bot.tap.reset_mock()
    bot.read_frame=Mock(side_effect=[partial,daily,daily,world])
    assert bot.see().world()
    bot.tap.assert_called_once_with(daily.daily_continue(),.8)
    bot.tap.reset_mock()
    bot.read_frame=Mock(return_value=daily)
    try:
        bot.see()
        raise AssertionError("重复奖励未停止")
    except Uncertain:
        assert bot.tap.call_count==1
    print("[PASS] 冷启动每日奖励、半截弹窗、已到账继续、拒绝付费和重复点击")
    edge,drawer,jump,focus,detail = [shot("local_raid/travel_"+s)
                                    for s in ("edge","drawer","jump","focus","guild")]
    assert not edge.guild_pin() and not edge.guild_row() and not edge.guild_travel()
    assert drawer.guild_row() and not drawer.guild_pin() and not jump.guild_pin()
    assert not focus.guild_travel() and detail.guild_travel() and not detail.guild_pin()
    assert not Frame(detail.im,detail.items+[("支付",[210,840,80,30],1)]).guild_travel()
    for steps, count in (([edge,drawer,jump,focus],3),([edge,drawer,focus,focus],2),([focus],0)):
        bot.tap.reset_mock()
        bot.read_frame = Mock(side_effect=steps)
        assert bot.locate_guild().guild_pin()==focus.guild_pin()
        assert bot.tap.call_count==count
    print("[PASS] 公会在地图外、地点列表跳转、自动收起、手动收起与目的地复核")
    overlap = shot("local_raid/guild_overlap")
    gate = shot("local_raid/demeter_start")
    assert not gate.world() and gate.monument_start() and not overlap.monument_start()
    for word in ("点击进入","狄蜜特纪念碑","物品","地图","任务"):
        assert not Frame(gate.im,[item for item in gate.items if word not in item[0]]).monument_start()
    assert not Frame(gate.im,[(t,b,c) for t,b,c in gate.items if t!="狄蜜特纪念碑" or b[1]>85]).monument_start()
    assert not Frame(gate.im,gate.items+[("地图选项",[88,153,72,32],1)]).monument_start()
    startup = Raid(conf)
    startup.sleep = startup.report = Mock()
    startup.tap = Mock()
    steps = iter([gate,gate,edge,drawer,jump,focus,detail,overlap])
    def read_gate():
        startup.last = next(steps)
        return startup.last
    startup.read_frame = read_gate
    startup.layers, startup.change_class, startup.bind_guild = Mock(), Mock(), Mock()
    startup.prepare()
    assert startup.tap.call_args_list[0].args[0]==gate.at("地图",exact=True)
    assert startup.tap.call_args_list[-1].args==(detail.guild_travel(),.9,1600)
    startup.layers.assert_called_once_with(overlap)
    print("[PASS] 狄蜜特门口先确认公会免费旅行，抵达才开副本，错名、缺入口和付费拒绝")
    assert overlap.world() and Raid.guild_entry(overlap)==(423,158)
    for word in ("点击进入","纪念碑公会","图鉴","物品","地图"):
        missing = Frame(overlap.im,[item for item in overlap.items if word not in item[0]])
        assert not missing.world() and not Raid.guild_entry(missing)
    print("[PASS] 公会浮标遮住城名时仍确认地图，缺少关键标识不进门")
    from custom.raid_map import RaidMap
    start = shot("local_raid/guild_depart")
    revived = shot("local_raid/guild_respawn")
    for after in (revived, Frame(revived.im,[])):
        tracker = RaidMap()
        tracker.bind_home(start)
        tracker.remember((162,1158),"斯芬克斯",840)
        tracker.respawn(after)
        assert tracker.offset==(64,-320), tracker.offset
        # 实机第二次到同一区域时，从复活位置累计向右 64、向下 640 像素。
        tracker.offset = (tracker.offset[0]+64,tracker.offset[1]+640)
        assert tracker.blocked((61,826)) and not tracker.blocked((445,826))
    print("[PASS] 公会复活后校正五格偏移，入口漏字时地形兜底，冷却目标不重复点")
    from custom.raid_vision import raid_targets
    from custom.local_raid import SWEEP_DONE, SIDE_OFFSETS
    def route(name):
        return shot("raid_route/"+name)
    clipped, moved = route("clip12"), route("clip15")
    tracker = RaidMap()
    tracker.remember((61,873),"斯芬克斯",900)
    assert tracker.blocked(raid_targets(clipped.im)[0])
    tracker.advance(clipped.im,moved.im,(215,386))
    # 日志 08:51:36 的实际点击点，采样时人物动画已变帧。
    assert tracker.blocked((170,986)),tracker.offset
    assert not tracker.blocked((530,820))
    tracker.area = "公会西侧"
    assert not tracker.blocked((170,986))
    wrong = route("east143pin")
    assert not wrong.field_travel() and wrong.guild_travel()
    gate = route("portal")
    assert not gate.field_travel() and not gate.guild_pin() and not gate.guild_travel()
    for name,area,pin,dest,expected in (("west","公会西侧","atlas","target",(164,714)),
                                        ("east","公会东侧","map","pin4",(658,763))):
        atlas = route(name+"143"+pin)
        target = route(name+"143"+dest)
        land = route(name+"143"+("end" if name=="west" else "exit"))
        detail = route(name+"143raid")
        assert land.world() and len(raid_targets(land.im))>=3 and detail.enter()
        nav = Raid(conf)
        nav.last = revived
        nav.sleep = nav.report = Mock()
        nav.tap = Mock()
        nav.read_frame = Mock(side_effect=[edge,drawer,jump,atlas,target,land,land])
        assert nav.visit_side(area) and nav.map.area==area
        assert nav.tap.call_args_list[1].args[0]==(41,652)
        assert nav.tap.call_args_list[-2].args[0]==expected,nav.tap.call_args_list
        assert nav.tap.call_args_list[-1].args==((359,1056),2.4,1660)
        assert not Frame(target.im,target.items+[("购买",[210,840,80,30],1)]).field_travel()
    assert len(SIDE_OFFSETS) == len(set(SIDE_OFFSETS.values())) == 7
    for area, sample in zip(list(SIDE_OFFSETS)[:3]+list(SIDE_OFFSETS)[4:6],
                            ("se","south1","swest","east4","east1")):
        target = route("field_"+sample)
        assert target.field_travel() and not target.guild_travel()
        nav.last = revived
        nav.tap.reset_mock()
        nav.read_frame = Mock(side_effect=[edge,drawer,jump,atlas,target,land,land])
        assert nav.visit_side(area) and nav.map.area == area
        assert nav.tap.call_args_list[-1].args==((359,1056),2.4,1660)
    nav.last = revived
    nav.tap.reset_mock()
    nav.read_frame = Mock(side_effect=[edge,drawer,jump,atlas,atlas,atlas,revived])
    assert not nav.visit_side(area) and not any(len(c.args)>2 for c in nav.tap.call_args_list)
    nav.visit_side = Mock(return_value=True)
    nav.return_to_guild = Mock()
    nav.explore = Mock(side_effect=[SWEEP_DONE,"复活"]+[SWEEP_DONE]*(len(SIDE_OFFSETS)-1))
    assert nav.circuit()==SWEEP_DONE and nav.explore.call_count==len(SIDE_OFFSETS)+1
    assert [c.args[0] for c in nav.visit_side.call_args_list] == list(SIDE_OFFSETS)
    nav.return_to_guild.assert_called_once()
    nav.explore = Mock(return_value="达到本次场数上限")
    assert nav.circuit()=="达到本次场数上限" and nav.explore.call_count==1
    print("[PASS] 麦若普斯七个落点及公会巡查、空地跳过、错城拒绝、冷却去重与限次")
    # 模拟连续同一帧，确认在第五次用药之前停下。读不到敌方血量时仍检查重复。
    import numpy as np
    guard = Raid(conf)
    guard.report = guard.save = guard.sleep = guard.checkpoint = Mock()
    guard.tap = Mock()
    guard.grab = Mock(return_value=np.zeros_like(f.im))
    turn = Mock()
    turn.outcome.return_value = None
    turn.damage.return_value = "流血"
    turn.potion_turns.return_value = [None,None]
    turn.number.side_effect = {699:1,726:1200,754:80000}.get
    turn.potion.return_value = (225,862)
    guard.wait = Mock(return_value=turn)
    for initial, health, taps, reason in ((0,(6789,10000),4,"连续四次"), (101,None,4,"连续四次")):
        guard.tap.reset_mock()
        guard.data["potions"] = initial
        turn.boss_health.return_value = health
        try:
            guard.fight()
            raise AssertionError("用药保护未生效")
        except Uncertain as exc:
            assert reason in str(exc), exc
        assert guard.data["potions"] == initial+taps and guard.tap.call_count == taps
    print("[PASS] 四次无进展停止消耗，默认可超过 100 瓶，漏读血量仍有保护")
    # 南瓜头第 22 至 26 回合，双方血蓝均未变，但厄运倒计时与护盾回合在推进。
    from custom.raid_vision import same_potion_state
    turn.damage.return_value = "厄运"
    def counters(ward,dot):
        frame = copy(f)
        frame.words = [("回合：8",580,430),("厄运：6回合",294,202),("厄运",290,491)]
        if ward:
            frame.words.append((f"回合：{ward}",294,671))
        if dot:
            frame.words.append((f"厄运：{dot}回合",320,490))
        assert frame.potion_turns("厄运")==[ward,dot]
        return [ward,dot]
    sequence = [counters(2,4),counters(1,3),counters(None,2),counters(2,None),counters(1,None)]
    turn.potion_turns.side_effect = sequence+[sequence[-1]]*4
    guard.tap.reset_mock()
    try:
        guard.fight()
        raise AssertionError("停在同一帧未触发保护")
    except Uncertain as exc:
        assert "连续四次" in str(exc)
    assert guard.tap.call_count==8
    base=["厄运",1769,2629,3998752]
    assert same_potion_state(base,base+[2,4])
    assert same_potion_state(base+[2,None],base+[None,3])
    assert not same_potion_state(base+[2,4],base+[2,3])
    assert counters(None,None)==[None,None]
    print("[PASS] 厄运与护盾回合推进时继续用药，漏读和重复帧不解除保护")

"""本地副本离线回放，所有画面来自 720×1280 的 MuMu。"""
from copy import copy
from pathlib import Path
from tempfile import TemporaryDirectory

from custom.engine import (PROJECT_ROOT, GracefulStopRequested, build_maa_engine,
                           load_config, ocr_screen_items)
from custom.local_raid import Raid, Uncertain, choose_turn
from custom.mock_controller import MockScreenshotController
from custom.raid_vision import Frame, raid_targets, finish_class_change
from custom.vision_utils import imread_utf8


def run_local_raid():
    config = load_config("local_raid")
    mon = load_config("event_monument_12f")
    assert set(config) == {"mode_id", "mode", "adb"}
    assert mon["mode"]["expected_floors"] == 12 and "max_potions" not in mon["mode"]
    mode = config["mode"]
    bot = Raid(config)
    _, _, tasker, hub = build_maa_engine(mon, MockScreenshotController())
    frames = {}
    for path in sorted((PROJECT_ROOT/"resource/samples/local_raid").glob("*.png")):
        image = imread_utf8(path)
        assert image.shape[:2] == (1280, 720), path
        frames[path.stem] = Frame(image, ocr_screen_items(tasker, hub, image))

    def extra(frame, *words):
        out = copy(frame)
        out.words = frame.words + list(words)
        out.text = "|".join(w for w, _, _ in out.words)
        return out

    assert frames["options"].layer() is False and frames["enabled"].layer() is True
    assert frames["guild"].layer() is None
    assert bot.correct_class(frames["hpstatus"])
    assert frames["class_list"].class_card()
    def previous(key):
        im = imread_utf8(PROJECT_ROOT/"resource/samples/monument_class"/(key+".png"))
        return Frame(im,ocr_screen_items(tasker,hub,im))
    summoner, top = previous("mon_next"), previous("mon_list")
    split = frames["beo_split"]
    assert summoner.class_arrow("beowulf")== (55,72) and not summoner.class_card()
    assert split.class_arrow("summoner")== (665,72) and split.class_card()[0]>390
    assert not split.class_card("summoner") and not frames["class_detail"].class_page()
    seq = iter([summoner,top,split])
    events = []
    def wait_page(test,*_):
        f = next(seq)
        assert test(f),f.words
        return f
    nav = Raid(config)
    nav.wait,nav.report=wait_page,lambda *_:None
    nav.tap=lambda pt,*_:events.append(pt)
    nav.swipe=lambda start,end:events.append((start,end))
    assert nav.find_beowulf()==split.class_card()
    assert events==[(55,72),((488,980),(488,320))]
    assert frames["class_stats"].class_continue() and not frames["guild"].class_continue()
    seq=iter([previous("mon_chosen"),frames["beo_stats"],frames["class_list"]])
    events.clear()
    assert finish_class_change(wait_page,nav.tap,"beowulf")==frames["class_list"]
    assert len(events)==2 and all(900<y<1050 for x,y in events)
    guild=Frame(frames["map_dim"].im,[])
    gx,gy=guild.guild_pin()
    assert abs(gx-407)<8 and abs(gy-725)<8 and not guild.guild_travel()
    assert frames["guild_detail"].guild_travel() and not frames["guild_detail"].guild_pin()
    assert not frames["guild"].guild_pin() and not frames["beo_split"].guild_pin()
    print("  [实机回放] 左右切换、下滑、强袭者换行、动画继续、公会地图漏字和旅行详情通过")
    detail = frames["class_detail"]
    assert not detail.conversion()
    offer = extra(detail, ("转换", 340, 773))
    assert offer.conversion() and not extra(offer, ("消耗", 260, 550)).conversion()
    assert not extra(frames["class_list"], ("转换", 340, 773)).conversion()
    pending = frames["beo_pending"]
    assert pending.conversion()
    nav.sleep = lambda _:None
    events.clear()
    seq=iter([pending,pending,frames["class_list"]])
    pages=iter([pending,pending,pending,frames["beo_stats"]])
    nav.see=lambda:next(pages)
    nav.convert_beowulf()
    assert events==[pending.conversion()]*2
    events.clear()
    seq=iter([pending])
    pages=iter([extra(pending,("消耗",265,550))])
    try:
        nav.convert_beowulf()
        raise AssertionError("付费页面不应转换")
    except Uncertain:
        assert not events
    print("  [实机回放] 免费转职失效只补一次，复核出现消耗不点 [PASS]")
    assert bot.guild_entry(frames["outside"]) and bot.guild_entry(frames["guild"])
    assert frames["hall"].hall_exit() and not frames["fading"].hall_exit()
    assert frames["dim_exit"].hall_exit()[1] < 130
    assert frames["no_banner"].hall_exit()[1] > 550
    assert not frames["fading"].hall_exit(allow_approach=True)
    assert not frames["hall1237"].hall_exit() and frames["graytap"].hall_exit()
    clicks = []
    hall = iter([frames["graytap"], frames["outside"]])
    def see_hall():
        bot.last = next(hall)
        return bot.last
    bot.see = see_hall
    bot.report = bot.save = lambda *_: None
    bot.tap = lambda pt,*_: clicks.append(pt)
    bot.exit_hall(frames["hall1237"])
    assert clicks == [frames["hall1237"].hall_exit(allow_approach=True),frames["graytap"].hall_exit()]
    assert clicks[0] and clicks[0] != clicks[1] and bot.last.world()
    assert not frames["loading"].detail_ready() and frames["afterlose"].detail_ready()
    assert frames["cluster"].world() and raid_targets(frames["cluster"].im)
    assert not raid_targets(frames["guild"].im)
    assert frames["east2"].world() and raid_targets(frames["east2"].im)
    assert frames["golementry"].enter() and not frames["golementry"].world()
    assert any(abs(x-464)<35 and abs(y-810)<45 for x,y in raid_targets(frames["south2"].im))
    assert frames["raid1"].enter() and frames["sphinx"].enter()
    from custom.raid_map import RaidMap, retry_delay
    assert retry_delay(frames["cdwest"]) == 780
    assert retry_delay(frames["cdeast"]) is None
    assert retry_delay(extra(Frame(detail.im,[]),("再次挑战：1分钟",325,550))) == 120
    tracker = RaidMap()
    west = raid_targets(frames["cd2"].im)[0]
    spot = tracker.remember(west, "斯芬克斯", 780)
    assert tracker.blocked(west)
    assert tracker.walk_point((74,705),frames["cd2"].im) != (74,705)
    tracker.advance(frames["cd2"].im, frames["cd3"].im, (318,977))
    assert tracker.blocked((156,338)) and not tracker.blocked((291,913))
    tracker.advance(frames["cd3"].im, frames["cd4"].im,(588,826))
    assert not tracker.blocked((604,594)) and frames["cdeast"].enter()
    tracker.advance(frames["cd4"].im, frames["cd3"].im,(198,542))
    assert tracker.blocked((156,338))
    spot.until = 0
    assert not tracker.blocked((156,338))
    assert not frames["afterlose"].enter() and not extra(frames["raid1"],("再次挑战",333,455)).enter()
    assert not extra(frames["guild"], ("长按进入战斗", 320, 553)).enter()
    for initial,expected in (("options",3),("enabled",2)):
        steps = [initial] + (["enabled"] if initial == "options" else []) + ["outside"]
        queue = iter(frames[k] for k in steps)
        clicks = []
        bot.tap = lambda pt,*_: clicks.append(pt)
        bot.report = lambda *_: None
        def see_layer():
            bot.last = next(queue)
            return bot.last
        bot.see = see_layer
        bot.layers(frames["guild"])
        assert len(clicks) == expected and all(clicks)
    menu = extra(Frame(frames["outside"].im,[]), ("更换职业",158,929), ("状态",360,1040))
    ok = extra(Frame(detail.im,[]), ("职业更换成功",360,101), ("继续",360,1100))
    queue = iter((frames["class_list"],frames["class_list"],offer,offer,ok,ok,frames["outside"]))
    clicks = []
    checks = iter((False,True))
    bot.check_class = lambda: next(checks)
    bot.menu = lambda: menu
    bot.change_class()
    assert clicks == [(158,929),frames["class_list"].class_card(),(340,773),(360,1100)]
    print("  [本地副本] 图层、职业、淡入防抢点、公会往返、进场与冷却通过")

    first, ward, high = (frames[k] for k in ("first_turn","hpward","fort5"))
    assert first.ready() and first.number(699) == ward.number(699) == 1
    assert choose_turn(first,mode,set())[0] == "欧坦尼护盾"
    assert choose_turn(ward,mode,set())[0] != "狂暴"
    assert choose_turn(high,dict(mode,allow_redline_defeat=True),set())[0] != "狂暴"
    assert choose_turn(high,mode,set())[0] != "狂暴"
    low = copy(high)
    low.words = [(("949" if abs(x-189)<32 and abs(y-699)<11 else t),x,y)
                 for t,x,y in high.words]
    assert low.number(699) == 949
    assert choose_turn(low,dict(mode,allow_redline_defeat=False),{"狂暴"})[1] == "低血保护"
    assert choose_turn(low,dict(mode,allow_redline_defeat=True),set())[0] != "狂暴"
    assert frames["skills"].at("狂暴") and not frames["skills"].ready()
    order = ("魔像的坚韧","斯卡蒂的呼召","飞龙之速","飞龙之歌","魔法增幅","狂暴")
    used = {"欧坦尼护盾"}
    for buff in order:
        assert choose_turn(first,mode,used)==(buff,"强化")
        used.add(buff)
    assert choose_turn(first,mode,used)[0]=="堡垒"
    ready=set(order[:-1])
    assert choose_turn(high,mode,ready)==("狂暴","强化")
    assert choose_turn(high,mode,set(order))[0]!="狂暴"
    no_shield=copy(first)
    no_shield.words=[i for i in first.words if "欧坦尼护盾" not in i[0]]
    assert choose_turn(no_shield,mode,set())[0]==order[0]
    assert choose_turn(no_shield,mode,ready)==("狂暴","强化")
    from unittest.mock import Mock
    caster=Raid(config)
    caster.tap=Mock()
    caster.cast(high,"狂暴")
    caster.tap.assert_called_once_with(high.at("狂暴"),.18)
    caster.tap.reset_mock()
    caster.wait=Mock(return_value=frames["skills"])
    hidden=copy(high)
    hidden.words=[i for i in high.words if "狂暴" not in i[0]]
    caster.cast(hidden,"狂暴")
    assert [call.args[0] for call in caster.tap.call_args_list]==[high.at("法术",exact=True),frames["skills"].at("狂暴")]
    print("  [本地副本] 狂暴最后开，1 血无盾可用，快捷栏及法术菜单定位、续打不重复通过")
    for label in ("流血","中毒","出血","燃烧","厄运"):
        assert choose_turn(extra(first,(label,282,423)),mode,set()) == ("小魔力药水",label)
        assert choose_turn(extra(first,(label,282,423)),mode,ready) == ("小魔力药水",label)
        assert not extra(ward,(label,580,413),(label,290,187)).damage(mode["damage_statuses"])
    for k in ("wilt","rot","burn"):
        f = frames[k]
        assert f.ready() and choose_turn(f,mode,set())[0] == "小魔力药水", k
        assert f.potion(quick=True), k
    assert frames["burn"].number(699) == 1
    assert frames["items_settled"].potion() and not frames["items_settled"].potion(True)
    assert frames["overlap"].potion() and not frames["overlap"].potion(True)
    empty = Frame(ward.im,[])
    assert choose_turn(empty,mode,set())[0] == "停机"
    assert not extra(empty,("小魔力药水",520,877)).potion(True)
    assert not extra(empty,("大魔力药水",264,881)).potion(True)
    print("  [本地副本] 1 血、护盾、不主动压血、模拟流血中毒、实拍枯萎腐败燃烧、小蓝瓶核对通过")

    assert mode["max_potions"] is None
    bot.mode = dict(mode,max_potions=100)
    bot.data["potions"] = 100
    try:
        bot.use_potion(ward)
        raise AssertionError("超过药水上限仍允许使用")
    except Uncertain as exc:
        assert "上限" in str(exc)
    with TemporaryDirectory() as tmp:
        bot.stop_file = Path(tmp)/"STOP.txt"
        bot.stop_file.touch()
        try:
            bot.check()
            raise AssertionError("停机无效")
        except GracefulStopRequested:
            pass

    for name,result in (("one","战败"),("sam6","胜利")):
        bot = Raid(dict(config,mode=dict(mode,max_turns=1)))
        clicks = []
        queue = iter([first,frames[name],frames["afterlose"],frames["outside"]])
        def see():
            bot.last = next(queue)
            return bot.last
        bot.see = see
        bot.sleep = lambda *_: None
        bot.grab = lambda: frames["one"].im
        actions = []
        bot.cast = lambda f,skill: actions.append(skill)
        bot.save = lambda *_: None
        bot.report = lambda *_: None
        bot.tap = lambda pt,*_: clicks.append(pt)
        assert bot.fight() == result
        assert actions == ["欧坦尼护盾"]
        assert len(clicks) == 2 and all(clicks) and bot.last.world()
        assert bot.data["wins"] == int(result=="胜利")
        assert bot.data["losses"] == int(result=="战败")
    # 巡查中第一只仍在冷却，下一只可进入。胜利后继续巡查到场数上限。
    bot = Raid(dict(config,mode=dict(mode,max_fights=2,patrol=[[395,980]])))
    bot.last = frames["south2"]
    queue = iter(frames[k] for k in ("loading","afterlose","south2","loading","sphinx","outside",
                                     "east2","loading","golementry"))
    bot.see, bot.tap, bot.sleep = see, lambda pt,*args: clicks.append((pt,args)), lambda *_: None
    bot.report = bot.save = lambda *_: None
    def win():
        bot.data["fights"] += 1
        bot.last = frames["outside"]
        return "胜利"
    bot.fight = win
    clicks = []
    assert "场数上限" in bot.explore()
    assert [pt for pt,args in clicks if len(args)>1] == [frames["sphinx"].enter(),
                                                       frames["golementry"].enter()]
    bot = Raid(dict(config,mode=dict(mode,patrol=[])))
    clicks = []
    bot.last = frames["cd2"]
    queue = iter((frames["cdwest"],frames["cd2"]))
    bot.see = see
    bot.tap = lambda pt,*args: clicks.append(pt)
    bot.report = bot.save = lambda *_: None
    assert "巡查结束" in bot.explore()
    for _ in range(6):
        bot.explore()
    assert len(clicks)==2 and len(bot.map.spots)==1 and not bot.data["fights"]
    delays = []
    bot.sleep = delays.append
    queue = iter([frames["cd2"]])
    assert bot.wait_for_retry() and 750 < delays[0] <= 780
    assert bot.map.focus and not bot.map.blocked(west)
    assert bot.data["records"][bot.map.focus.name] == dict(wins=0,losses=0)
    assert "retry_at" not in bot.data
    for limit, expected in ((0,"复活"),(5,"达到战败保护上限")):
        bot = Raid(dict(config,mode=dict(mode,max_fights=limit)))
        bot.last = frames["south2"]
        bot.data.update(fights=1,losses=1)
        queue = iter([frames["sphinx"]])
        bot.see = see
        bot.tap = bot.report = bot.save = lambda *_: None
        def lose():
            bot.data.update(fights=2,losses=2)
            bot.cooldown(bot.selected,bot.data["target"],900)
            bot.last = frames["outside"]
            return "战败"
        bot.fight = lose
        delays = []
        bot.sleep = delays.append
        assert bot.explore(landing=True)==expected
        assert not delays and bot.map.blocked(bot.selected)
    print("[PASS] 不限场两败后立刻继续巡查，保留单怪冷却和限场两败保护")
    print("  [冷却] 七次复查仅一次开详情，移动识别、同名异怪、等待到期通过")
    print(f"  [本地副本] {len(frames)} 帧回放、胜负结算、停机与药水上限通过 [PASS]")

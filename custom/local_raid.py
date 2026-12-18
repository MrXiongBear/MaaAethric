"""本地副本专用调度。只复用连接、OCR 和停机文件，不创建纪念碑 StateManager。"""
import time
from types import SimpleNamespace
from maa.define import LoggingLevelEnum
from maa.resource import Resource
from maa.tasker import Tasker

from custom.engine import (PROJECT_ROOT, build_adb_controller, detect_adb_endpoint,
                           GracefulStopRequested, ocr_screen_items)
from custom.raid_vision import Frame, raid_targets, finish_class_change, same_potion_state
from custom.raid_map import RaidMap, Spot, retry_delay, map_edges, map_motion
from custom.state_manager import save_json_utf8_nobom, load_json_utf8
from custom.supervisor import STALLED, pulse, finish, run_id, recovering
from custom.vision_utils import imwrite_utf8
from custom.monument_guard import banner_action
from custom.rules import DAILY_REWARD_TITLE


class Uncertain(RuntimeError):
    pass


# 720×1280 实测。抽屉聚焦公会后，按图钉相对位置点普通区域，不点其他城镇。
# 720×1280 的地点列表把公会图钉居中到 (368,637)。各落点独立记录冷却。
SIDE_OFFSETS = {
    "东南远郊": (190,324), "南部远郊": (6,419), "西南郊外": (-180,205),
    "公会西侧": (-204,77), "东北郊外": (97,-121), "东部郊外": (295,-84),
    "公会东侧": (294,129),
}
CENTRE = "公会周边"
SWEEP_DONE = "本轮麦若普斯巡查结束"
RAID_BUFFS = ("魔像的坚韧","斯卡蒂的呼召","飞龙之速","飞龙之歌","魔法增幅","狂暴")


def choose_turn(frame, mode, used):
    """未知回合绝不出招。危险状态先于护盾和增益。"""
    dot = frame.damage(mode["damage_statuses"])
    if dot:
        return ("停机" if dot == "状态栏不明" else "小魔力药水"), dot
    hp, mp, ward = (frame.number(y) for y in (699, 726, 754))
    if hp is None:
        return "停机", "血量不明"
    if mp is not None and mp < 220:
        return "小魔力药水", "补充魔力"
    # 复活后常驻 1 血，不能仅因狂暴已开启就一直喝蓝瓶。异常状态仍优先处理。
    if "狂暴" in used and 1 < hp <= 1500:
        return "小魔力药水", "低血保护"
    # 有快捷键时可先开一次盾。强化期间不为补盾打断，最后开狂暴。
    shield = frame.at("欧坦尼护盾",(15,950,358,1130))
    needs_shield = not ward or not frame.at("回合",(235,275,428,684))
    if shield and needs_shield and "欧坦尼护盾" not in used and not used.intersection(RAID_BUFFS):
        return "欧坦尼护盾", "开盾"
    for buff in RAID_BUFFS:
        if buff not in used and mp and mp > 450:
            return buff, "强化"
    if hp > 1 and shield and needs_shield:
        return "欧坦尼护盾", "开盾"
    if hp > 1 and ward and ward < 45000:
        return "护盾转移", "恢复护盾"
    return "堡垒", "维持护盾"


class Raid:
    def __init__(self, config):
        self.conf = config
        self.mode = config["mode"]
        self.stop_file = PROJECT_ROOT / "STOP.txt"
        self.session = SimpleNamespace(fatal_reason="")
        self.unlimited = self.mode["max_fights"] == 0
        self.deadline = float("inf") if self.unlimited else time.monotonic() + self.mode["max_minutes"] * 60
        self.path = PROJECT_ROOT / "logs/smoke/raid"
        self.path.mkdir(parents=True, exist_ok=True)
        self.last = None
        self.map = RaidMap()
        self.selected = None
        self.manage_notices = False
        self.pending_battle = None
        self.data = dict(fights=0, wins=0, losses=0, potions=0, turn=0, hp=None, target="", records={},
                         phase="准备", message="", started=time.time(), run_id=run_id())
        if recovering():
            prev = load_json_utf8(PROJECT_ROOT / "state/local_raid.json", {})
            if prev.get("run_id") == run_id():
                self.data.update(prev)
                self.selected = self.map.restore(prev.get("patrol_state"))
                if not self.unlimited:
                    self.deadline -= max(0, time.time()-prev["started"])

        minutes = config.get("run_plan",{}).get("duration_minutes",0)
        if minutes:
            elapsed = max(0,time.time()-self.data["started"])
            self.deadline = min(self.deadline, time.monotonic()+minutes*60-elapsed)

    def connect(self):
        self.check()
        Tasker.set_log_dir(PROJECT_ROOT / "logs")
        Tasker.set_stdout_level(LoggingLevelEnum.Error)
        self.resource = Resource()
        if not self.resource.post_bundle(PROJECT_ROOT / "resource").wait().succeeded:
            raise Uncertain("识别资源加载失败")
        self.ctrl = build_adb_controller(self.conf, *detect_adb_endpoint(self.conf))
        self.ctrl.set_screenshot_target_short_side(720)
        if not self.ctrl.post_connection().wait().succeeded:
            raise Uncertain("无法连接模拟器")
        self.tasker = Tasker()
        if not self.tasker.bind(self.resource, self.ctrl):
            raise Uncertain("无法绑定模拟器")

    def report(self, phase, message):
        if phase not in ("等待新怪","等待冷却"):
            self.data.pop("retry_at",None)
        if self.pending_battle and phase in ("暂停","停止"):
            # 新任务首次识别未通过时保留旧任务的回合、原始时间和药量，不延长可接管时限。
            self.data.update(self.pending_battle)
            self.data.update(phase=phase, message=message)
        else:
            self.data.update(phase=phase, message=message, updated=time.time())
            self.data["patrol_state"] = self.map.snapshot(self.selected)
        save_json_utf8_nobom(PROJECT_ROOT / "state/local_raid.json", self.data)
        if phase in ("胜利", "战败", "公会", "进场", "战斗", "到达"):
            pulse("本地副本"+phase)
        print(f"[本地副本] {phase} · {message}", flush=True)

    def should_stop(self):
        return self.stop_file.exists()

    def check(self):
        if self.should_stop():
            raise GracefulStopRequested("收到停止请求")
        if time.monotonic() >= self.deadline:
            raise GracefulStopRequested("达到本次时长上限")

    def sleep(self, seconds):
        end = time.monotonic()+seconds
        while (remaining := end-time.monotonic()) > 0:
            self.check()
            time.sleep(min(.1, remaining))

    def grab(self):
        self.check()
        img = self.ctrl.post_screencap().wait().get()
        if img is None or img.shape[:2] != (1280,720):
            raise Uncertain("需要 720×1280 竖屏")
        return img

    def read_frame(self):
        img = self.grab()
        read = lambda im: ocr_screen_items(self.tasker,self,im)
        self.last = Frame(img, read(img))
        self.last.refine_town(read)
        if self.last.ready() and self.last.damage(self.mode["damage_statuses"]) in ("","状态栏不明"):
            self.last.refine_status(read)
        return self.last

    def see(self):
        f = self.read_frame()
        if not self.manage_notices:
            return f
        if DAILY_REWARD_TITLE in f.text and not self.data.get("in_fight"):
            f = self.clear_daily_reward(f)
        if not f.at("世界副本已完成",(0,0,365,118)):
            return f
        if not f.notice_map():
            if f.world():
                raise Uncertain("世界副本通知遮挡，未确认安全的地图操作区")
            return f
        previous = None
        for _ in range(12):
            action = banner_action(f)
            signature = tuple(sorted(t for t,x,y in f.words if y<166))
            if not action or previous == signature or not f.notice_map():
                raise Uncertain("世界副本通知未确认翻页，停止重复点击")
            previous = signature
            label,pt = action
            self.report("通知","处理世界副本奖励 · "+label)
            self.tap(pt,.9)
            f = self.read_frame()
            if not f.at("世界副本已完成",(0,0,365,118)):
                self.sleep(.25)
                f = self.read_frame()
                if not f.at("世界副本已完成",(0,0,365,118)):
                    return f
        raise Uncertain("世界副本通知过多，暂停操作")

    def clear_daily_reward(self, f):
        # 冷启动会先出现地图，再弹奖励。只点已到账的结算，动画未结束时不连点。
        tapped = False
        for _ in range(9):
            if DAILY_REWARD_TITLE not in f.text:
                return f
            pt = f.daily_continue()
            if pt and not tapped:
                self.report("通知", "每日奖励已到账，点击继续")
                self.tap(pt,.8)
                tapped = True
            else:
                self.sleep(.25)
            f = self.read_frame()
        if DAILY_REWARD_TITLE not in f.text:
            return f
        raise Uncertain("每日奖励仍遮挡地图，未确认已到账或继续未生效")

    def wait(self, predicate, why, timeout=5):
        end = time.monotonic()+timeout
        while time.monotonic()<end:
            f = self.see()
            if predicate(f):
                return f
            self.sleep(.17)
        raise Uncertain(why)

    def save(self, name):
        if self.last is not None:
            imwrite_utf8(self.path/(name+".png"),self.last.im)

    def tap(self, point, pause=.36, hold=0):
        self.check()
        if not point:
            raise Uncertain("未确认操作目标")
        x,y = point
        job = self.ctrl.post_swipe(x,y,x,y,hold) if hold else self.ctrl.post_click(x,y)
        if not job.wait().succeeded:
            raise Uncertain("模拟器未接受操作")
        self.sleep(pause)

    def swipe(self, start, end):
        self.check()
        if not self.ctrl.post_swipe(*start,*end,380).wait().succeeded:
            raise Uncertain("无法滚动列表")
        self.sleep(.7)

    def use_potion(self, f):
        limit = self.mode["max_potions"]
        if limit is not None and self.data["potions"] >= limit:
            raise Uncertain("已到小魔力药水使用上限")
        pt = f.potion(quick=True)
        if not pt:
            self.tap(f.at("物品",(380,1130,690,1260),True))
            bag = self.wait(lambda s: not s.ready() and any(k in s.text for k in
                            ("药水","药剂","秘药","蘑菇")), "无法确认战斗物品栏")
            pt = bag.potion()
            if not pt or pt[1]>1235:
                self.swipe((320,1020),(320,330))
                bag = self.wait(lambda s:not s.ready() and s.potion() and s.potion()[1] < 1235,
                                "未同时确认小魔力药水名称与蓝瓶图标",4)
                pt = bag.potion()
            if not pt or bag.ready():
                raise Uncertain("未同时确认小魔力药水名称与蓝瓶图标")
        self.data["potions"] += 1
        self.checkpoint()
        self.tap(pt,.18)

    def checkpoint(self):
        if run_id() or self.manage_notices:
            save_json_utf8_nobom(PROJECT_ROOT / "state/local_raid.json", self.data)

    def cast(self, f, skill):
        if skill in ("堡垒","欧坦尼护盾"):
            pt = f.at(skill,(15,950,358,1130))
        else:
            pt = f.at(skill,(20,810,699,901))
            if not pt:
                self.tap(f.at("法术",(376,1020,690,1145),True))
                menu = self.wait(lambda s: s.at("欧坦尼护盾",(20,120,690,810)) and
                                 not s.ready(), "未确认法术列表",3)
                pt = menu.at(skill,(20,120,699,1125))
                if not pt:
                    raise Uncertain(f"当前预设没有识别到「{skill}」，未修改配装")
        self.tap(pt,.18)

    def settle(self, f):
        result = f.outcome()
        if not result or "复活" in f.text:
            raise Uncertain("结算页包含未确认选项")
        self.save("last_"+("win" if result=="胜利" else "loss"))
        self.tap(f.at("继续",(135,800,590,1260),True),1.6)
        # 胜利继续后游戏会短暂重现刚才的进场按钮，必须关闭详情，禁止原位置连按。
        back = self.wait(lambda s: s.world() or s.at("本地副本活动"),"未返回副本详情或地图",9)
        if self.selected and result == "战败":
            self.cooldown(self.selected, self.data["target"], retry_delay(back) or 900)
        if not back.world():
            self.close()
        self.wait(Frame.world,"未确认返回麦若普斯",10)
        self.data["wins" if result=="胜利" else "losses"] += 1
        rec = self.data["records"].setdefault(self.data["target"],dict(wins=0,losses=0))
        rec["wins" if result=="胜利" else "losses"] += 1
        self.data["in_fight"] = False
        self.selected = None
        if result == "战败":
            self.map.respawn(self.last)
            print(f"[本地副本] 复活定位 · 相对公会起点偏移 {self.map.offset}",flush=True)
        self.report(result, "已确认回到麦若普斯")
        return result

    def interrupted_on_map(self):
        """重启只回到地图时，保留进场额度，不能把未看到的结算猜成胜负。"""
        if not self.data.get("in_fight"):
            return
        if not one_pending(self.data):
            raise Uncertain("重启后进场与结算记录不符，请从麦若普斯地图重新启动")
        if self.selected:
            self.cooldown(self.selected,self.data["target"],900)
        self.selected = None
        count = self.data.get("interrupted",0)+1
        self.data.update(in_fight=False,interrupted=count)
        self.report("中断",f"重启后已回到地图，{self.data['target']} 未见结算，保留进场次数")

    def fight(self, resume=False):
        used = set(self.data.get("skills", ())) if resume else set()
        if not resume:
            self.data.update(fights=self.data["fights"]+1,turn=0,hp=None,skills=[],
                             unchanged=0,last_skip=None,in_fight=True)
            self.report("进场", self.data["target"])
        # 最后一次出招后仍须接收结算，不能额外出招。
        for turn in range(self.data["turn"]+1,self.mode["max_turns"]+2):
            f = self.wait(lambda s: s.outcome() or s.ready(), "未确认玩家回合或副本结算",16)
            if f.outcome():
                return self.settle(f)
            if turn > self.mode["max_turns"]:
                raise Uncertain("已到单场回合上限")
            action, reason = choose_turn(f,self.mode,used)
            if action=="停机":
                self.sleep(.45)
                f = self.wait(lambda s:s.ready() or s.outcome(),"无法确认战斗画面",4)
                if f.outcome():
                    return self.settle(f)
                action,reason = choose_turn(f,self.mode,used)
                if action=="停机":
                    raise Uncertain(reason+"，请保持状态文字展开")
            hp = f.number(699)
            self.data.update(turn=turn,hp=hp,ward=f.number(754),in_fight=True)
            if action=="小魔力药水":
                health = f.boss_health()
                signature = [reason,hp,f.number(726),health[0] if health else None,*f.potion_turns(reason)]
                unchanged = same_potion_state(self.data.get("last_skip"),signature)
                self.data["unchanged"] = self.data.get("unchanged",0)+1 if unchanged else 0
                if self.data["unchanged"]>=4:
                    raise Uncertain("连续四次用药后双方血量、魔力及状态均未变，停止消耗药水")
                self.data["last_skip"] = signature
            else:
                self.data.update(unchanged=0,last_skip=None)
            self.report("战斗", f"第 {turn} 回合 · 血量 {hp or '待确认'} · {reason} · {action}")
            if hp == 1 and turn == 1:
                self.save("one_hp")
            if action=="小魔力药水":
                self.save("potion_turn")
                self.use_potion(f)
            else:
                self.cast(f,action)
                used.add(action)
                self.data["skills"] = sorted(used)
            # 保留已消耗药水、已施放技能，避免重启后重放。
            self.checkpoint()
            # 动画完成前不可重复点击。回合必须从亮到暗或出现结算。
            end = time.monotonic()+3
            while time.monotonic()<end:
                if (self.grab()[1070:1130,466:598].min(2)>220).sum()<50:
                    break
                self.sleep(.1)
            else:
                raise Uncertain("出招后未确认回合切换")
            self.sleep(.67)

    def close(self):
        from custom.screen_state import find_close_x_button
        self.tap(find_close_x_button(self.last.im, PROJECT_ROOT/"resource/image"), .6)

    def layers(self, f):
        if not f.world():
            raise Uncertain("请先回到麦若普斯地图")
        self.tap(f.layer_button())
        panel = self.wait(lambda s:s.layer() is not None,"未确认显示副本复选框")
        if panel.layer() is False:
            self.tap(panel.raid_label())
            self.wait(lambda s:s.layer() is True,"显示副本未成功开启")
        self.close()
        self.wait(Frame.world,"未返回麦若普斯")
        self.report("准备","已确认显示副本")

    @staticmethod
    def correct_class(f):
        return any("御夫座" in t and "贝奥武夫" in t and "强袭者" in t
                   for t,x,y in f.words if 250<y<640)

    def menu(self):
        if not self.last.world():
            raise Uncertain("角色菜单必须从地图打开")
        self.tap((360,1176))
        return self.wait(lambda s:s.at("更换职业") and s.at("状态",(240,920,477,1150)),
                         "未确认角色菜单")

    def back_to_world(self):
        for _ in range(3):
            if self.last.world():
                return
            self.close()
            self.see()
        if not self.last.world():
            raise Uncertain("未能关闭角色菜单")

    def check_class(self):
        self.tap(self.menu().at("状态",(240,920,477,1150),True),.75)
        f = self.wait(lambda s:s.at("更换法术") and s.at("更换职业"),"无法确认角色状态")
        ready = self.correct_class(f)
        self.back_to_world()
        return ready

    def convert_beowulf(self):
        # 弹窗动画中按钮先出现，点击可能不生效。仅在两次核对免费目标后允许补一次。
        for attempt in range(2):
            self.wait(Frame.conversion,"未确认免费转换到目标职业")
            self.sleep(.55)
            f = self.see()
            if not f.conversion():
                if attempt:
                    break
                raise Uncertain("职业或免费转换按钮已变化，未点转换")
            self.tap(f.conversion(),1.25)
            if not self.see().conversion():
                break
            if attempt:
                raise Uncertain("两次免费转换均未生效，停止重试")
            self.report("准备","仍在同一免费转换页，复核后重试一次")
        finish_class_change(self.wait,self.tap,"beowulf")

    def change_class(self):
        if not self.check_class():
            self.tap(self.menu().at("更换职业"),2.0)
            self.tap(self.find_beowulf())
            self.convert_beowulf()
            self.back_to_world()
            if not self.check_class():
                raise Uncertain("转换后职业复核失败")
        self.report("准备","已确认御夫座-贝奥武夫 / 强袭者")

    def find_beowulf(self):
        f = self.wait(Frame.class_page, "未确认职业分类，未点击转换")
        if f.class_page()=="summoner":
            arrow = f.class_arrow("beowulf")
            if not arrow:
                raise Uncertain("职业列表左上角未确认瓦尔哈拉")
            self.report("准备","从召唤师之路向左切换至驯兽师之路")
            self.tap(arrow,1.25)
        for attempt in range(9):
            f = self.wait(lambda s:s.class_page()=="beowulf", "未确认驯兽师职业分类")
            pt = f.class_card()
            if pt:
                return pt
            if attempt < 8:
                self.swipe((488,980),(488,320))
        raise Uncertain("职业列表没有找到御夫座-贝奥武夫 / 强袭者")

    @staticmethod
    def guild_entry(f):
        if f.world():
            return f.guild_tag()

    def locate_guild(self, center=False):
        f = self.wait(Frame.on_travel_map,"未确认世界地图")
        if not center and f.guild_pin():
            return f
        if not f.travel_drawer():
            if f.at("旅行至此") or f.at("传送至此"):
                raise Uncertain("世界地图有其他旅行详情，未点出发")
            self.report("公会","从地点列表定位纪念碑公会")
            # 麦若普斯之门可能盖在箭头正中，点实测无遮挡的右上沿。
            self.tap((41,652),.85)
        f = self.wait(Frame.guild_row,"地点列表没有确认纪念碑公会，未选择其他地点")
        self.tap(f.guild_row(),1.9)
        f = self.wait(lambda s:s.travel_drawer() or s.guild_pin(),"未确认公会地图或地点列表")
        if f.travel_drawer():
            self.tap((327,699),.85)
        return self.wait(Frame.guild_pin,"公会定位后未确认图钉，未出发")

    def return_to_guild(self):
        entry = self.guild_entry(self.last)
        if not entry:
            self.tap(self.last.at("地图",(590,1175,715,1265),True),.8)
            f = self.locate_guild()
            self.report("公会",f"地图定位到纪念碑公会 {f.guild_pin()}，复核旅行目的地")
            self.tap(f.guild_pin())
            f = self.wait(Frame.guild_travel,"未确认公会目的地")
            self.tap(f.guild_travel(),.9,1600)
            self.wait(self.guild_entry,"未抵达纪念碑公会",40)
            entry = self.guild_entry(self.last)
        self.map.respawn(self.last)
        return entry

    def bind_guild(self):
        entry = self.return_to_guild()
        self.tap(entry,1.2)
        f = self.wait(lambda s:s.hall_exit(allow_approach=True), "未确认纪念碑公会大厅", 12)
        self.save("guild_inside")
        self.exit_hall(f)
        self.report("公会","已进入大厅并回到麦若普斯")

    def visit_side(self, area):
        if not self.last.world():
            raise Uncertain("出发前未确认麦若普斯")
        self.report("导航",f"前往{area}查找私人副本")
        self.tap(self.last.at("地图",(590,1175,715,1265),True),.9)
        atlas = self.locate_guild(center=True)
        gx,gy = atlas.guild_pin()
        if abs(gx-366)>20 or abs(gy-636)>20:
            self.report("导航","地图未聚焦，重新从列表核对一次公会位置")
            atlas = self.locate_guild(center=True)
            gx,gy = atlas.guild_pin()
            if abs(gx-366)>20 or abs(gy-636)>20:
                self.report("导航",f"公会位置不可靠，跳过{area}落点")
                self.close()
                self.wait(Frame.world,"未回到麦若普斯")
                return False
        dx,dy = SIDE_OFFSETS[area]
        self.tap((gx+dx,gy+dy),.85)
        destination = self.wait(lambda s:s.field_travel() or s.guild_travel() or s.guild_pin(),
                                "未确认麦若普斯区域，未启程")
        if destination.guild_pin():
            # 落在无响应的地块时再等一次。只有仍停留在原地图上才收图跳过。
            self.sleep(.65)
            destination = self.see()
            if destination.guild_pin():
                self.report("导航",f"{area}未显示旅行详情，跳过该落点")
                self.close()
                self.wait(Frame.world,"未回到麦若普斯")
                return False
        pt = destination.field_travel()
        if not pt:
            if not destination.guild_travel():
                raise Uncertain("未确认麦若普斯区域，未启程")
            # 地图缩放变化时游戏可能吸附到公会，关闭详情和地图，保留原巡查路径。
            self.report("导航",f"{area}选中了公会，取消本次跳转")
            self.close()
            self.wait(lambda s:s.on_travel_map() and not s.at("旅行至此"),"地图详情未收起")
            self.close()
            self.wait(Frame.world,"未回到麦若普斯")
            return False
        self.tap(pt,2.4,1660)
        first = self.wait(Frame.world,"导航后未确认麦若普斯",16)
        for _ in range(12):
            self.sleep(.48)
            after = self.see()
            if after.world() and first.world() and map_motion(map_edges(first.im),map_edges(after.im))==(0,0):
                self.map.area = area
                self.map.offset = (0,0)
                self.report("到达",f"{area}已停稳，开始核对目标")
                return True
            first = after
        raise Uncertain("导航后未确认角色停稳")

    def circuit(self):
        if not self.mode.get("side_patrol"):
            return self.explore()
        # 各落点只看停稳后的可见目标，巡完再回公会补查步行路线。
        before = self.data["fights"]
        for area in SIDE_OFFSETS:
            self.check()
            if not self.visit_side(area):
                continue
            end = self.explore(landing=True)
            if end not in (SWEEP_DONE,"复活"):
                return end
        self.return_to_guild()
        end = self.explore()
        if end==SWEEP_DONE and self.data["fights"]>before:
            return "继续巡查"
        return end

    def exit_hall(self, f):
        pt = f.hall_exit()
        if not pt:
            # 横幅遮住左上角出口时，灰色的回图按钮只会让角色走向出口。
            self.report("公会", "走近出口，等待回图按钮亮起")
            self.tap(f.hall_exit(allow_approach=True), 1.2)
            f = self.wait(lambda s:self.guild_entry(s) or s.hall_exit(),
                          "未确认角色抵达公会出口", 12)
            if self.guild_entry(f):
                self.save("guild_outside")
                return
            pt = f.hall_exit()
        self.report("公会", "离开区域" if pt[1] < 160 else "回到地图")
        self.tap(pt,1.8)
        self.wait(self.guild_entry,"未确认从公会返回麦若普斯",10)
        self.save("guild_outside")

    def prepare(self):
        # 上次停在地图/职业列表时先安全退回，再完整复核图层与职业。
        f = self.see()
        if f.conversion():
            self.close()
            f = self.wait(lambda s:s.class_page()=="beowulf","未确认退回驯兽师列表")
        if f.class_continue():
            self.tap(f.class_continue(),1.15)
            f = self.see()
        for _ in range(4):
            if not (f.on_travel_map() or f.class_page() or
                    (f.at("更换职业") and (f.at("主菜单") or f.at("更换法术")))):
                break
            self.close()
            f = self.see()
        f = self.wait(lambda s:s.world() or s.hall_exit(allow_approach=True) or s.monument_start(),
                      "请从麦若普斯地图、纪念碑门口或纪念碑公会大厅启动",8)
        if not f.world() and f.monument_start():
            self.report("公会","已确认纪念碑门口，先返回麦若普斯纪念碑公会")
            self.return_to_guild()
            f = self.last
        elif not f.world():
            self.exit_hall(f)
            f = self.last
        self.layers(f)
        self.change_class()
        self.bind_guild()
        self.map.bind_home(self.last)

    def cooldown(self, pt, name, seconds):
        spot = self.map.remember(pt,name,seconds)
        when = time.strftime("%H:%M:%S",time.localtime(time.time()+seconds))
        self.report("冷却",f"{spot.area} · {name} · 地图位置 {spot.xy} · {when} 再查，先找其他目标")

    def rest(self, phase, message, seconds):
        self.data["retry_at"] = time.time()+seconds
        self.report(phase,message)
        pulse(phase,seconds)
        self.sleep(seconds)
        self.data.pop("retry_at",None)

    def wait_for_retry(self):
        if not self.map.spots:
            if not self.unlimited:
                return False
            self.rest("等待新怪", "麦若普斯暂无目标，稍后再巡查",60)
            self.wait(Frame.world,"等待结束后未确认麦若普斯地图")
            self.map.focus = Spot((390,670),"公会",0)
            return True
        spot = min(self.map.spots,key=lambda s:s.until)
        if self.unlimited and spot.until-time.monotonic() > 60:
            # 本轮已巡完，单怪冷却不能阻止下轮发现其他目标，也不能提前清掉冷却。
            self.rest("等待新怪","本轮未找到可打目标，60 秒后复查，保留单怪冷却",60)
            self.wait(Frame.world,"复查前未确认麦若普斯地图")
            return True
        self.map.focus = spot if spot.area==CENTRE else None
        self.data["retry_at"] = time.time()+max(0,spot.until-time.monotonic())
        when = time.strftime("%H:%M:%S",time.localtime(self.data["retry_at"]))
        record = self.data["records"].setdefault(spot.name,dict(wins=0,losses=0))
        record["retry_at"] = self.data["retry_at"]
        self.report("等待冷却",f"{spot.area} · {spot.name} 预计 {when} 再查")
        pulse("等待副本冷却", max(0,spot.until-time.monotonic()))
        self.sleep(max(0,spot.until-time.monotonic()))
        self.check()
        self.data.pop("retry_at",None)
        record.pop("retry_at",None)
        self.wait(Frame.world,"等待结束后未确认麦若普斯地图")
        self.map.spots.remove(spot)
        return True

    def moves(self):
        # 到期先回到冷却怪附近，再补查周边。每一步都用最新地图修正方向。
        yield None
        if self.map.focus:
            for _ in range(7):
                pt = self.map.towards(self.map.focus)
                if not pt:
                    break
                yield pt
            self.map.focus = None
        yield from self.mode["patrol"]

    def explore(self, landing=False):
        for step, move in enumerate((None,) if landing else self.moves()):
            self.check()
            if not self.last.world():
                raise Uncertain("巡查前未确认麦若普斯")
            if move:
                move = self.map.walk_point(move,self.last.im)
            if move:
                prev = self.last.im
                self.tap(move,1.9)
                if self.see().world():
                    self.map.advance(prev,self.last.im,move,self.last.guild_tag())
            self.report("巡查",f"{self.map.area} · 第 {step+1} 处 · 已进场 {self.data['fights']}/{self.mode['max_fights'] or '不限'}")
            pt = move
            tried = []
            for _ in range(7):
                f = self.last
                if f.world():
                    candidates = [p for p in raid_targets(f.im) if not self.map.blocked(p) and
                                  all((p[0]-x)**2+(p[1]-y)**2>105**2 for x,y in tried)]
                    if not candidates:
                        break
                    pt = candidates[0]
                    tried.append(pt)
                    self.tap(pt,.76)
                    f = self.see()
                    if f.world():
                        self.sleep(.75)
                        f = self.see()
                        if f.world():
                            continue
                # 详情可能先只加载背景与叉号，再出现标题、召唤者和长按按钮。
                if not f.detail_ready():
                    f = self.wait(lambda s:s.detail_ready() or s.world(),
                                  "未确认私人副本进战按钮或冷却状态，未长按",10)
                    if f.world():
                        continue
                _,ty = f.at("本地副本活动")
                name = next((t for t,x,y in f.words if 205<x<610 and ty+15<y<ty+70),"本地副本").strip("-")
                if f.at("再次挑战") or f.at("公开"):
                    if f.at("再次挑战") and f.at("私人"):
                        self.cooldown(pt,name,retry_delay(f))
                    else:
                        self.report("跳过","非私人目标或未确认归属")
                    self.close()
                    self.wait(Frame.world,"未退回地图")
                    continue
                if not f.enter():
                    raise Uncertain("未同时确认本地副本标题、私人标记和进战按钮")
                self.selected = pt
                self.map.forget(pt)
                self.data.update(target=name,area=self.map.area,turn=0,hp=None,ward=None)
                self.report("准备进场", name)
                self.save("entry")
                self.tap(f.enter(),1.25,1650)
                result = self.fight()
                if not self.unlimited and self.data["fights"] >= self.mode["max_fights"]:
                    return "达到本次场数上限"
                if not self.unlimited and self.data["losses"] >= self.mode["max_defeats"]:
                    return "达到战败保护上限"
                if result == "战败":
                    return "复活"
                self.sleep(.8)
                self.wait(Frame.world,"结算后地图未就绪")
            if not self.last.world():
                raise Uncertain("巡查中遇到未知弹窗")
        return SWEEP_DONE


def one_pending(data):
    return data.get("fights",0)==data.get("wins",0)+data.get("losses",0)+data.get("interrupted",0)+1


def same_battle(previous, frame):
    target = previous.get("target","")
    # 同一怪名在动画结束后可能被 OCR 多读一个尾部短横线，只容忍这个差异。
    title = target.rstrip("-－")
    match = any(t.rstrip("-－")==title for t,x,y in frame.words if 0<=x<=332 and 115<=y<=211)
    return bool(title and title!="本地副本" and match
                and previous.get("in_fight",True)
                and one_pending(previous))


def resume_local(bot, previous, frame):
    """普通启动也允许接管本工具刚暂停的同一私人副本，不接管陌生战斗。"""
    target = previous.get("target","")
    if not (frame.ready() and same_battle(previous, frame) and
            previous.get("phase") in ("暂停","战斗","进场","停止") and
            0 <= time.time()-previous.get("updated",0) <= 7200 and
            previous.get("turn",0)>0):
        raise Uncertain("当前战斗未能核对上次本地副本记录，请从麦若普斯地图启动")
    bot.pending_battle = None
    bot.selected = bot.map.restore(previous.get("patrol_state"))
    bot.data.update(fights=1,target=target,area=previous.get("area"),turn=previous["turn"],hp=previous.get("hp"),
                    unchanged=previous.get("unchanged",0),last_skip=previous.get("last_skip"),
                    skills=previous.get("skills",[]),in_fight=True,potions=previous.get("potions",0))
    bot.report("战斗",f"续打 {target}，保留回合和用药")
    return bot.fight(resume=True)


def run_raid(config, probe=False):
    bot = Raid(config)
    try:
        bot.connect()
        if probe:
            f = bot.see()
            bot.save("probe")
            print(f"[本地副本] 地图={f.world()} 战斗={f.ready()} 本地副本={bool(f.enter())}")
            return 0
        bot.manage_notices = True
        if not recovering():
            prev = load_json_utf8(PROJECT_ROOT / "state/local_raid.json",{})
            if prev.get("in_fight"):
                bot.pending_battle = prev
            frame = bot.see()
            if frame.ready():
                resume_local(bot,prev,frame)
                if bot.mode["max_fights"] == 1:
                    finish("本地副本场数已完成")
                    return 0
            bot.pending_battle = None
        if recovering() and bot.data["fights"]:
            f = bot.wait(lambda s: s.ready() or s.outcome() or s.world() or s.hall_exit(True),
                         "重启后未确认游戏画面", 35)
            if f.ready() or f.outcome():
                if (not bot.data.get("in_fight") or not one_pending(bot.data) or
                        (f.ready() and not same_battle(bot.data, f))):
                    raise Uncertain("重启后无法核对正在进行的副本，请从麦若普斯地图启动")
                bot.fight(resume=True)
            else:
                bot.interrupted_on_map()
            if not bot.unlimited and bot.data["fights"] >= bot.mode["max_fights"]:
                if bot.data["wins"]+bot.data["losses"] >= bot.data["fights"]:
                    finish("本地副本场数已完成")
                    return 0
                raise Uncertain("末场结算未确认，已到进场上限，未追加进场")
            if not bot.unlimited and bot.data["losses"] >= bot.mode["max_defeats"]:
                bot.report("结束", "达到战败保护上限")
                return 0
        bot.report("准备","检查麦若普斯地图")
        bot.prepare()
        while True:
            bot.check()
            end = bot.circuit()
            if end in ("复活","继续巡查"):
                continue
            if end == SWEEP_DONE and bot.wait_for_retry():
                continue
            break
        bot.report("结束",end)
        if end == "达到本次场数上限":
            if bot.data["wins"] + bot.data["losses"] == bot.data["fights"]:
                finish(end)
        elif bot.unlimited:
            return STALLED
        return 0
    except (KeyboardInterrupt, GracefulStopRequested) as exc:
        bot.report("停止",str(exc) or "用户停止")
        return 0
    except Exception as exc:
        bot.save("unknown")
        bot.report("暂停",str(exc))
        if bot.last is not None:
            print("[本地副本] 现场 logs/smoke/raid/unknown.png · "+bot.last.text[:220])
        if any(s in str(exc) for s in ("上限","未修改配装","复活","药水","状态文字","职业","免费","请从麦若普斯","请靠近公会")):
            return 1
        return STALLED

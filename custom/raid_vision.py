"""本地副本画面，每一帧独立判断，所有范围基于 MuMu 720×1280。"""
from functools import lru_cache
from pathlib import Path
import re
import cv2
import numpy as np
from custom.modals import compact, defeat_text
from custom.rules import DAILY_REWARD_TITLE
from custom.vision_utils import imread_utf8

ROOT = Path(__file__).resolve().parents[1] / "resource/image/local_raid"


@lru_cache(maxsize=32)
def template(key):
    im = imread_utf8(ROOT / (key + ".png"))
    if im is None:
        raise RuntimeError(f"缺少本地副本样本 {key}")
    return im


def match(img, key, bounds, minimum=.89):
    x, y, r, b = bounds
    crop = img[max(0, y):b, max(0, x):r]
    tpl = template(key)
    h, w = tpl.shape[:2]
    if crop.shape[0] < h or crop.shape[1] < w:
        return None
    _, score, _, (u, v) = cv2.minMaxLoc(cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED))
    if score >= minimum:
        return max(0, x) + u + w // 2, max(0, y) + v + h // 2


def raid_targets(im):
    """优先匹配已见的本地怪，其他外形按脚边的粉红火焰找候选。只有详情标题能授权进战。"""
    found = []
    def offer(x, y):
        if not (46 <= x <= 677 and 220 <= y <= 1028):
            return
        if (x < 115 and y < 511) or (x > 606 and 792 < y < 955):
            return
        if not any((x-a)**2 + (y-b)**2 < 135**2 for a,b in found):
            found.append((int(x), int(y)))

    for key in ("pumpkin", "sphinx"):
        tpl = template(key)
        h, w = tpl.shape[:2]
        scores = cv2.matchTemplate(im[170:1075], tpl, cv2.TM_CCOEFF_NORMED)
        for _ in range(8):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < .84:
                break
            offer(x+w//2, 170+y+h//2+26)
            scores[max(0,y-h):y+h, max(0,x-w):x+w] = 0

    # 红晕聚集在大号精灵边缘。排除角色、任务按钮，以及高饱和红色文字。
    b, g, r = cv2.split(im.astype(np.int16))
    mask = ((r > 222) & (g > 95) & (g < 226) & (r-g > 28) &
            (b > 78) & (g-b < 66) & (b-g < 18)).astype(np.uint8)
    mask[:205] = mask[1060:] = 0
    mask[550:723, 282:432] = 0
    mask[:520, :119] = mask[785:965, 605:] = 0
    mask[:285, 575:] = 0
    n, labels, stats, _ = cv2.connectedComponentsWithStats(cv2.dilate(mask, np.ones((21, 37), np.uint8)))
    for i in range(1, n):
        x, y, w, h, _ = map(int, stats[i])
        if w >= 58 and h >= 45 and np.count_nonzero((labels == i) & (mask > 0)) >= 460:
            offer(x+w//2, y+h//2-15)
    return found


def finish_class_change(wait, tap, page):
    """仅在已核准免费转换后使用。属性动画会提前显示继续，成功横幅也会淡出。"""
    def returned(s):
        return s.class_page()==page or (page=="beowulf" and (s.world() or s.at("主菜单")))
    for _ in range(3):
        f = wait(lambda s: returned(s) or s.class_continue(),
                 "职业转换后未确认属性结算或目标列表", 10)
        if returned(f):
            return f
        tap(f.class_continue(), 1.15)
    return wait(returned, "职业转换后未回到目标列表")


def same_potion_state(previous, current):
    """限玩家状态列，漏读或重现数字都不能单独证明战斗推进。"""
    if not previous or previous[:4] != current[:4]:
        return False
    if len(previous) == 4:  # 旧版暂停记录没有回合数。
        return True
    return all(a is None or b is None or a == b for a,b in zip(previous[4:],current[4:]))


class Frame:
    def __init__(self, image, items):
        self.im = image
        self.items = list(items)
        self.words = [(compact(t), x+w//2, y+h//2) for t,(x,y,w,h),score in self.items if score >= .53]
        self.text = "|".join(t for t,_,_ in self.words)

    def at(self, word, bounds=(0,0,720,1280), exact=False):
        l, u, r, b = bounds
        return next(((x,y) for t,x,y in self.words if l <= x <= r and u <= y <= b and
                     (t == word if exact else word in t)), None)

    def daily_continue(self):
        from custom.screen_state import classify_screen_state
        if not (self.at(DAILY_REWARD_TITLE,(155,65,565,420),True)
                and self.at("地图",(590,1175,715,1265),True)
                and self.at("物品",(430,1175,578,1265),True)):
            return None
        state = classify_screen_state(self.im, self.items, ROOT.parent)
        pt = self.at("继续",(185,960,535,1255),True)
        if state["screen"]=="daily_reward" and pt and state["close_pt"]==pt:
            return pt

    def guild_tag(self):
        point = self.at("纪念碑公会",(65,92,650,986),True)
        if point:
            x,y = point
            return self.at("点击进入",(x-90,y+10,x+90,y+80),True)

    def town_marker(self):
        return match(self.im,"town",(240,16,475,132),.87)

    def monument_start(self):
        """碑门口的区域名会变成碑名。只供启动时导航回公会，不放宽副本巡查的地图判断。"""
        from custom.screen_state import is_clean_overworld_image
        from custom.state_manager import DEFAULT_MONUMENTS
        if (not self.at("地图",(590,1175,715,1265),True)
                or not self.at("物品",(430,1175,578,1265),True)
                or not self.at("任务",(145,1175,278,1265),True)
                or any(k in self.text for k in (DAILY_REWARD_TITLE,"世界副本已完成","本地副本活动",
                                                 "主菜单","地图选项","回到地图","传送至此"))
                or not self.layer_button() or not is_clean_overworld_image(self.im,ROOT.parent)):
            return False
        for name in DEFAULT_MONUMENTS:
            if self.at(name,(310,45,410,86),True):
                tag = self.at(name,(60,90,660,985),True)
                if tag:
                    x,y = tag
                    return bool(self.at("点击进入",(x-90,y+10,x+90,y+80),True))
        return False

    def refine_town(self, read):
        """副本火焰压住地名时，只在大地图底栏和图层都可见时重读顶部地名。"""
        if (not self.at("地图",(590,1175,715,1265),True)
                or not self.at("物品",(430,1175,578,1265),True)
                or any(self.at(k) for k in ("地图选项","主菜单","本地副本活动","回到地图","世界副本已完成"))
                or self.world() or not self.layer_button()):
            return
        crop = cv2.resize(self.im[35:112,268:452], (720,302))
        for text,(x,y,w,h),score in read(crop):
            if (compact(text)=="麦若普斯" and score>=.90
                    and 310 <= x+w//2 <= 410 and 110 <= y+h//2 <= 190):
                self.words.append(("麦若普斯",360,74))
                self.text = "|".join(t for t,_,_ in self.words)
                return

    def world(self):
        if DAILY_REWARD_TITLE in self.text:
            return False
        town = self.at("麦若普斯", (190,25,535,124)) or self.town_marker()
        # 远离公会时入口标签会压在城名上。要求完整地点和入口，且图鉴栏、底栏、图层都仍在。
        if not town and self.at("图鉴",(5,240,124,409),True):
            town = self.guild_tag()
        return bool(town and not self.at("回到地图") and self.at("地图",(590,1175,715,1265))
                    and self.at("物品",(430,1175,578,1265)) and "地图选项" not in self.text
                    and "主菜单" not in self.text and self.layer_button())

    def notice_map(self):
        # 顶栏可能把城名完全挡住。必须同时有底栏、地图图层和侧栏。
        return bool(self.at("世界副本已完成",(0,0,365,118)) and
                    self.at("地图",(590,1175,715,1265),True) and
                    self.at("物品",(430,1175,578,1265),True) and
                    (self.at("图鉴",(5,240,124,409)) or self.at("星光树",(5,360,122,530)) or
                     (self.at("继续旅程",(0,395,132,634),True) and
                      (any(self.at(t,(198,25,530,125),True) for t in ("麦若普斯","麦若普斯之门"))
                       or self.town_marker()))) and
                    self.layer_button() and
                    not any(self.at(k) for k in ("主菜单","地图选项","本地副本活动","回到地图","更换职业")))

    def hall_exit(self, allow_approach=False):
        # 角色离出口稍远时，下方回图按钮持续半透明，此时左上角仍能离开。
        pt = self.at("回到地图", (60,550,623,1136), True)
        guild = self.at("纪念碑公", (144,16,571,140)) or match(self.im,"hall_title",(240,26,481,127),.86)
        if pt and guild and self.at("物品", (430,1175,578,1265)):
            x, y = pt
            if (self.im[y-18:y+18,x-52:x+52].min(2)>185).sum() > 75:
                return pt
            leave = self.at("离开区域", (10,40,118,140), True)
            if leave and self.at("地图",(590,1175,715,1265),True):
                return leave[0], leave[1]-35
            if allow_approach and self.at("地图",(590,1175,715,1265),True):
                return pt

    def detail_ready(self):
        return bool(self.at("本地副本活动",(125,75,620,480)) and
                    (self.at("再次挑战") or self.at("公开") or self.enter()))

    def layer_button(self):
        return match(self.im,"layers",(564,630,719,1100))

    def raid_label(self):
        if self.at("地图选项"):
            return self.at("显示副本", (65,230,385,1120), True)

    def layer(self):
        word = self.raid_label()
        if not word:
            return None
        x,y = word
        region = (x-103,y-20,x-48,y+21)
        tick = match(self.im,"checked",region,.94)
        blank = match(self.im,"unchecked",region,.94)
        if tick and self.im[tick[1],tick[0],:].mean() > 65:
            return True
        if blank and self.im[y-8:y+9,x-85:x-67].mean() < 90:
            return False
        return None

    def outcome(self):
        center = "|".join(t for t,x,y in self.words if 125<x<595 and 300<y<770)
        if defeat_text(center):
            return "战败"
        if "副本攻略完成" in center:
            return "胜利"

    def enter(self):
        if (not self.at("本地副本活动",(125,75,620,480)) or self.at("再次挑战")
                or not self.at("私人", (75,240,665,630))):
            return None
        return self.at("长按进入战斗",(118,315,650,1000),True)

    def class_page(self):
        """只读中间标题。左右是相邻分类，两页都有「御夫座」。"""
        if self.at("法术槽位") or self.at("世界副本已完成") or self.at("职业更换成功") or self.at("你已经达到"):
            return None
        for page, title, label in (("beowulf","驯兽师之路","瓦尔哈拉"),
                                   ("summoner","召唤师之路","净土之民")):
            if self.at(title,(216,25,505,80),True) or self.at(label,(215,78,510,134),True):
                return page

    def class_continue(self):
        if self.at("职业更换成功") or (self.at("你已经达到") and self.at("等级")
                                    and self.at("血量") and self.at("防御") and self.at("你已学习")):
            return self.at("继续",(105,650,640,1230),True)

    def class_arrow(self, target):
        page = self.class_page()
        if page == "summoner" and target == "beowulf" and self.at("瓦尔哈拉",(40,78,194,151),True):
            return 55,72
        if page == "beowulf" and target == "summoner" and self.at("净土之民",(533,78,700,151),True):
            return 665,72

    def class_card(self, page="beowulf"):
        if self.class_page() != page:
            return None
        name,spec = {"beowulf":("贝奥武夫","强袭者"),
                     "summoner":("冠位召唤师","重装守卫")}[page]
        for text,x,y in self.words:
            if not (395<x<673 and 172<y<1100 and "御夫座" in text and name in text):
                continue
            # 未选中时会换行成「强」和「袭者」，只拼同一张卡下方的文字。
            title = text + "".join(t for t,u,v in sorted(self.words,key=lambda a:(a[2],a[1]))
                                   if u>390 and abs(u-x)<125 and y<v<=y+78)
            if spec in title:
                return x,y

    def on_travel_map(self):
        return bool(match(self.im,"map_location",(488,1120,637,1274),.94))

    def travel_drawer(self):
        return bool(self.at("AETHRIC",(10,0,259,94),True) and self.on_travel_map()
                    and sum(x < 165 and 95 < y < 1180 for _,x,y in self.words) >= 4)

    def guild_row(self):
        if self.travel_drawer():
            return self.at("纪念碑公会",(25,135,155,1160),True)

    def guild_pin(self):
        if not self.on_travel_map() or self.travel_drawer() or self.at("旅行至此") or self.at("传送至此"):
            return None
        # 有雾或文字间距变宽时，整屏 OCR 会漏掉公会，改用实机字样定位。
        pt = self.at("纪念碑公会",(100,210,634,1080),True) or match(
            self.im,"guild_pin",(3,150,718,1110),.80)
        if pt and 100 <= pt[0] <= 634 and 210 <= pt[1] <= 1080:
            return pt[0]-35, pt[1]-48

    def guild_travel(self):
        if (self.on_travel_map() and self.at("纪念碑公会",(80,660,650,1025)) and self.at("公会大厅")
                and not any(k in self.text for k in ("购买","支付","消耗","花费","解锁"))):
            return self.at("旅行至此",(135,750,585,1170),True)

    def field_travel(self):
        # 世界地图不会显示私人副本。这里只许可普通区域，城镇和收费面板都不启程。
        if (self.on_travel_map() and self.at("麦若普斯",(155,760,565,980),True)
                and self.at("城镇之间的区域",(100,860,620,1040))
                and not any(k in self.text for k in ("购买","支付","消耗","花费","公会大厅","解锁"))):
            return self.at("旅行至此",(135,980,585,1170),True)

    def conversion(self):
        title = "".join(t for t,x,y in sorted(self.words,key=lambda a:a[2]) if 90<y<420)
        if (all(k in title for k in ("御夫座","贝奥武夫","强袭"))
                and self.at("法术槽位") and not any(k in self.text for k in
                    ("购买","解锁","消耗","支付","花费","不足","费用"))):
            return self.at("转换",(50,410,633,1085),True)

    def ready(self):
        if self.outcome() or not any(self.at(k,(0,128,222,306)) for k in ("暴怒","爆怒")):
            return False
        # 动画中指令文字仍可 OCR，但呈灰色。只接收已亮起的玩家回合。
        return (all(self.at(k,(0,925,715,1260),True) for k in ("攻击","法术","物品","逃跑"))
                and np.count_nonzero(self.im[1070:1130,466:598].min(2)>220) > 60)

    def number(self, y):
        if y == 699 and match(self.im,"hp_one",(124,681,256,713),.97):
            return 1
        for t,x,v in self.words:
            if abs(x-189) < 32 and abs(v-y) < 11:
                n = re.sub(r"[,，.]", "", t)
                if n.isdigit() and n.isascii() and 1 < int(n) < 1000000:
                    return int(n)

    def refine_status(self, read):
        """对同一帧只放大玩家状态列，不把敌方、战报和生命值数字并进来。"""
        crop = cv2.resize(self.im[260:686,220:460], (720,1280))
        for text,(x,y,w,h),score in read(crop):
            u,v = 220+(x+w//2)//3, 260+round((y+h//2)*426/1280)
            if score >= .53 and 246 <= u <= 402 and 275 <= v <= 680:
                self.words.append((compact(text),u,v))
        self.text = "|".join(t for t,_,_ in self.words)

    def boss_health(self):
        for text,x,y in self.words:
            if 195<x<525 and 66<y<132:
                pair = re.fullmatch(r"([0-9,，]+)/([0-9,，]+)",text)
                if pair:
                    a,b = (int(re.sub("[,，]","",n) or 0) for n in pair.groups())
                    if 0 < a <= b:
                        return a,b

    def potion_turns(self, reason):
        """盾的剩余回合和掉血状态倒计时。战报、敌方文字和图标动画均不计入。"""
        ward, dot = set(), set()
        for text,x,y in self.words:
            if not (246 <= x <= 402 and 275 <= y <= 680):
                continue
            left = re.fullmatch(r"回合[:：]([1-9][0-9]?)",text)
            if left:
                ward.add(int(left[1]))
            timer = re.fullmatch(re.escape(reason)+r"[:：]([1-9][0-9]?)回合",text)
            if timer:
                dot.add(int(timer[1]))
        return [next(iter(v)) if len(v)==1 else None for v in (ward,dot)]

    def damage(self, statuses):
        # 只认左侧玩家状态列。排除右上战报、右侧怪物和下方法术快捷栏。
        words = [t for t,x,y in self.words if 246 <= x <= 402 and 275 <= y <= 680]
        for name in statuses:
            if any(name in t for t in words):
                return "枯萎" if name == "枯菱" else name
        for key, label in (("wilt","枯萎"),("rot","腐败"),("burn","燃烧")):
            if match(self.im,key,(220,300,266,685),.87):
                return label
        # 多行状态相邻时经常拆成「厄」「运萎」或「危运」。只比对玩家侧的骷髅图标。
        if match(self.im,"doom",(220,270,266,685),.91):
            return "厄运"
        if any("暗行者" in t or "回合" in t or "50%" in t for t in words):
            return ""
        # 无盾且暗行者消失后，属性文字仍从 y=670 起每 20 像素向上排列。
        # 要求底部相邻两行明确命中，避免同一行放大前后被读两遍，或误读敌方战报。
        rows = {y for t,x,y in self.words if 263 <= x <= 370 and 646 <= y <= 674
                and re.fullmatch(r"(?:T\.)?(?:Def|Res|Att|Mag|Dex|All|斯卡蒂)(?:[个↑↓]+|\+\d+%)?", t)}
        expanded = all(any(abs(y-line)<=4 for y in rows) for line in (650,670))
        return "" if expanded else "状态栏不明"

    def potion(self, quick=False):
        region = (25,805,695,900) if quick else (15,55,705,1265)
        pt = self.at("小魔力药水",region,True)
        if pt:
            x,y = pt
            if match(self.im,"small_mana",(x-45,y-80,x+45,y-8),.88):
                return pt
        # 透明背包会把后方战报并入药名。仍要求整行药名字形和小蓝瓶同时命中。
        if not quick and self.at("小魔力药水",region):
            label = match(self.im,"mana_label",region,.91)
            if label:
                x,y = label
                if match(self.im,"small_mana",(x-45,y-80,x+45,y-8),.88):
                    return label
        return None

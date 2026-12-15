"""本地副本画面，每一帧独立判断，所有范围基于 MuMu 720×1280。"""
from functools import lru_cache
from pathlib import Path
import re
import cv2
import numpy as np
from custom.modals import compact, defeat_text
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


class Frame:
    def __init__(self, image, items):
        self.im = image
        self.words = [(compact(t), x+w//2, y+h//2) for t,(x,y,w,h),score in items if score >= .53]
        self.text = "|".join(t for t,_,_ in self.words)

    def at(self, word, bounds=(0,0,720,1280), exact=False):
        l, u, r, b = bounds
        return next(((x,y) for t,x,y in self.words if l <= x <= r and u <= y <= b and
                     (t == word if exact else word in t)), None)

    def world(self):
        town = self.at("麦若普斯", (190,25,535,124)) or match(self.im,"town",(240,16,475,132),.87)
        return bool(town and not self.at("回到地图") and self.at("地图",(590,1175,715,1265))
                    and self.at("物品",(430,1175,578,1265)) and "地图选项" not in self.text
                    and "主菜单" not in self.text and match(self.im,"layers",(564,630,719,1100)))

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

    def layer(self):
        word = self.at("显示副本", (65,230,385,1120), True)
        if not word or not self.at("地图选项"):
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

    def class_card(self):
        return next(((x,y) for t,x,y in self.words if "御夫座" in t and "贝奥武夫" in t
                     and self.at("强袭",(x-165,y-20,x+165,y+88))),None)

    def conversion(self):
        title = "".join(t for t,x,y in sorted(self.words,key=lambda a:a[2]) if 90<y<420)
        if (all(k in title for k in ("御夫座","贝奥武夫","强袭"))
                and self.at("法术槽位") and not any(k in self.text for k in
                    ("购买","解锁","消耗","支付","花费","不足"))):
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

    def damage(self, statuses):
        # 只认左侧玩家状态列。排除右上战报、右侧怪物和下方法术快捷栏。
        words = [t for t,x,y in self.words if 246 <= x <= 402 and 275 <= y <= 680]
        for name in statuses:
            if any(name in t for t in words):
                return "枯萎" if name == "枯菱" else name
        for key, label in (("wilt","枯萎"),("rot","腐败"),("burn","燃烧")):
            if match(self.im,key,(220,300,266,685),.87):
                return label
        if not any("暗行者" in t or "回合" in t or "50%" in t for t in words):
            return "状态栏不明"
        return ""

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

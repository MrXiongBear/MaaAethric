"""本地副本巡查坐标。将冷却目标记在地图上，不按怪名或屏幕坐标拉黑。"""
from dataclasses import dataclass
import re
import time

import cv2

from custom.raid_vision import raid_targets


def retry_delay(frame):
    """游戏显示整分钟时向下取整。额外留一分，不沿用纪念碑的 1 分钟就绪规则。"""
    point = frame.at("再次挑战")
    if not point:
        return None
    line = "".join(t for t,x,y in sorted(frame.words,key=lambda w:w[1]) if abs(y-point[1]) < 24)
    units = re.findall(r"(\d+)\s*(小时|分钟|秒)", line)
    if not units:
        return 90
    seconds = sum(int(n)*{"小时":3600, "分钟":60, "秒":1}[u] for n,u in units)
    return max(10, seconds + (3 if "秒" in line else 60))


def map_edges(image):
    small = cv2.resize(image, (180,320), interpolation=cv2.INTER_AREA)
    edges = cv2.Canny(small,48,118)
    # 只跟随地形移动，排除顶栏、人物和两侧固定菜单。
    edges[:44] = edges[269:] = 0
    edges[:143,:32] = edges[:72,143:] = edges[198:244,148:] = edges[139:186,67:116] = 0
    return edges


def map_motion(before, after, tap=None):
    # MuMu 实测地图每格 64px。限制在点击方向附近，防止把两只同名怪对齐。
    # 复活由游戏传送，不能套用步行的方向和距离约束。
    expected = [round((p-c)/64)*64 for p,c in zip(tap,(390,670))] if tap else None
    scores = cv2.matchTemplate(cv2.copyMakeBorder(after,128,128,128,128,0), before,
                               cv2.TM_CCORR_NORMED)
    choices = []
    for dx in range(-448,449,64):
        for dy in range(-448,449,64):
            if expected and (dx or dy) and ((dx-expected[0])**2+(dy-expected[1])**2 > 182**2):
                continue
            x,y = 128-dx//4,128-dy//4
            score = float(scores[y-3:y+4,x-3:x+4].max())
            choices.append((score,dx,dy))
    score,dx,dy = max(choices)
    if score < .28:
        return tuple(expected or (0,0))
    return dx,dy


@dataclass
class Spot:
    xy: tuple
    name: str
    until: float
    area: str = "公会周边"
    clipped: bool = False


class RaidMap:
    def __init__(self):
        self.area = "公会周边"
        self.offset = (0,0)
        self.home = None
        self.home_tag = None
        self.spots = []
        self.focus = None

    def world_point(self, pt):
        return tuple(p+d for p,d in zip(pt,self.offset))

    def screen_point(self, spot):
        return tuple(p-d for p,d in zip(spot.xy,self.offset))

    def bind_home(self, frame):
        self.home = map_edges(frame.im)
        tag = frame.guild_tag()
        if self.spots:
            # 续打后重新绑定公会，起点可能换格。只有中心区域依赖公会坐标。
            if self.align_guild(tag):
                for spot in self.spots:
                    if spot.area=="公会周边":
                        spot.xy = self.screen_point(spot)
            else:
                self.spots = [s for s in self.spots if s.area!="公会周边"]
        self.home_tag = tag
        self.area = "公会周边"
        self.offset = (0,0)

    def snapshot(self, selected):
        """跨进程只持久化绝对到期时间，不保存单调时钟或截屏。"""
        now = time.monotonic()
        epoch = time.time()-now
        return dict(area=self.area,offset=self.offset,home_tag=self.home_tag,selected=selected,
                    spots=[dict(xy=s.xy,name=s.name,expires=s.until+epoch,area=s.area,clipped=s.clipped)
                           for s in self.spots if s.until>now])

    def restore(self, snapshot):
        """只由已核对的同一任务或同一战斗调用。没有坐标的旧版记录仍可续打。"""
        if not snapshot:
            return None
        now = time.time()
        epoch = now-time.monotonic()
        self.area = snapshot["area"]
        self.offset = tuple(snapshot["offset"])
        self.home_tag = tuple(snapshot["home_tag"]) if snapshot.get("home_tag") else None
        self.spots = [Spot(tuple(s["xy"]),s["name"],s["expires"]-epoch,s["area"],s["clipped"])
                      for s in snapshot["spots"] if s["expires"]>now]
        if snapshot.get("selected"):
            return tuple(snapshot["selected"])

    def align_guild(self, tag):
        # 用同一入口的「点击进入」对齐，不以玩家每次都会站在同一格为前提。
        if not self.home_tag or not tag:
            return False
        self.offset = tuple(round((a-b)/64)*64 for a,b in zip(self.home_tag,tag))
        return True

    def advance(self, before, after, tap, tag=None):
        if self.align_guild(tag):
            return
        dx,dy = map_motion(map_edges(before), map_edges(after),tap)
        self.offset = (self.offset[0]+dx,self.offset[1]+dy)

    def respawn(self, frame):
        self.area = "公会周边"
        if not self.align_guild(frame.guild_tag()):
            self.offset = map_motion(self.home,map_edges(frame.im)) if self.home is not None else (0,0)

    def nearby(self, pt, radius=138):
        x,y = self.world_point(pt)
        nearest = None
        distance = float("inf")
        for spot in self.spots:
            if spot.area != self.area:
                continue
            dx,dy = abs(spot.xy[0]-x),abs(spot.xy[1]-y)
            # 左右裁边时点击的是火焰，转到下边缘时是头顶。实测同怪两点相差 83×143。
            clipped = spot.clipped or self.clipped(pt)
            d = dx*dx+dy*dy
            if d < distance and (d < radius**2 or (clipped and dx <= 128 and dy <= 192)):
                distance,nearest = d,spot
        return nearest

    @staticmethod
    def clipped(pt):
        return pt[0] < 96 or pt[0] > 624 or pt[1] > 960

    def remember(self, pt, name, seconds):
        spot = self.nearby(pt)
        if spot is None or spot.name != name:
            spot = Spot(self.world_point(pt),name,0,self.area,self.clipped(pt))
            self.spots.append(spot)
        spot.until = time.monotonic()+seconds
        return spot

    def blocked(self, pt):
        spot = self.nearby(pt)
        return spot is not None and spot.until > time.monotonic()

    def forget(self, pt):
        spot = self.nearby(pt)
        if spot:
            self.spots.remove(spot)

    def walk_point(self, pt, image):
        """巡查落点也可能直接碰怪。优先改点同方向的空地，不连点详情。"""
        targets = raid_targets(image)
        for dx,dy in ((0,0),(0,-160),(0,160),(160,0),(-160,0),(160,-128),(-160,-128)):
            x,y = pt[0]+dx,pt[1]+dy
            if not (65 <= x <= 640 and 230 <= y <= 1040):
                continue
            if (x<120 and y<565) or (x>590 and 774<y<956) or (x>570 and y<305):
                continue
            if self.nearby((x,y),175) or any((x-a)**2+(y-b)**2<165**2 for a,b in targets):
                continue
            return x,y

    def towards(self, spot):
        x,y = self.screen_point(spot)
        if 110 <= x <= 594 and 265 <= y <= 985:
            return None
        scale = max(abs(x-390)/245,abs(y-670)/315,1)
        return round(390+(x-390)/scale),round(670+(y-670)/scale)

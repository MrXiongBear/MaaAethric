"""普通碑小地图。只有光晕是怪群标记，房间里的「镇守者」文字不区分类型。"""
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np


@lru_cache(maxsize=8)
def _template(name):
    from custom.vision_utils import imread_utf8
    return imread_utf8(Path(__file__).resolve().parents[1]/"resource/image"/(name+".png"))


def _matches(image, name, threshold):
    tpl = _template(name)
    if tpl is None:
        return
    score = cv2.matchTemplate(image[480:1133],tpl,cv2.TM_CCOEFF_NORMED)
    for _ in range(8):
        _, value, _, (x,y) = cv2.minMaxLoc(score)
        if value < threshold:
            break
        yield x, y+480
        score[max(0,y-38):y+39,max(0,x-38):x+39] = 0


def exits(image, whites):
    """门楣露在守卫头顶。大小两种石台上以门楣位置反推守卫坐标。"""
    arches = []
    for name in ("regular_arch","regular_arch_small","regular_arch_compact","regular_arch_large"):
        for x,y in _matches(image,name,.55):
            if name == "regular_arch_compact":
                # 狄蜜特第 4 层起点空台边缘与整块门楣相似度 0.63。
                # 去掉外缘砖块后只对比拱弧和洞口，空台 0.08，真门仍有 0.49 以上。
                arch = _template(name)[15:,9:55]
                inside = image[y+15:y+37,x+9:x+55]
                if cv2.matchTemplate(inside,arch,cv2.TM_CCOEFF_NORMED)[0,0] < .35:
                    continue
            pt = x+24,y+72
            if not any(abs(pt[0]-a)<30 and abs(pt[1]-b)<30 for a,b in arches):
                arches.append(pt)
    # 空门露出完整门洞，玩家站在门前时门楣的明暗变化较大。第 11 层独立帧得分 0.796/0.916。
    for x,y in _matches(image,"regular_open",.70):
        pt = x+28,y+55
        if not any(abs(pt[0]-a)<30 and abs(pt[1]-b)<30 for a,b in arches):
            arches.append(pt)
    blocked, opened = [], []
    for x,y in sorted(arches,key=lambda p:(p[1]//30,p[0])):
        guardian = next(((a,b) for a,b in whites if (x-a)**2+(y-b)**2<34**2),None)
        if guardian:
            blocked.append(guardian)
        else:
            opened.append((x,y))
    return opened,blocked


def confirmed_guard(items):
    text = "".join("".join(t.split()) for t,_,_ in items)
    return ("门之守护者" in text and "保护着" in text and "出入口" in text
            and "可选" not in text and "并非" not in text)


def white_guardians(image, player, greens):
    # 实测白光从图标轮廓向黄褐色地砖衰减，留下略偏暖的灰色。排除纯灰的角色、装备像素。
    x0, y0 = 45, 480
    b, g, r = cv2.split(image[y0:1133, x0:675].astype(np.int16))
    halo = ((b >= 116) & (g-b >= 1) & (g-b <= 10) & (r >= g) & (r-g <= 4)).astype(np.uint8)
    # 第八层玩家紧挨门卫，两个白色光圈只隔几像素。先去掉玩家，再合并碎片。
    px,py = player[0]+8-x0,player[1]+2-y0
    halo[max(py-33,0):py+33,max(px-34,0):px+34] = 0
    joined = cv2.dilate(halo, cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(19,19)))
    _, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    chests = [(x+20,y+16) for x,y in _matches(image,"regular_chest",.86)]
    centers = []
    for x,y,w,h,_ in stats[1:]:
        if w<42 or h<42 or halo[y:y+h,x:x+w].sum()<65:
            continue
        cx, cy = int(x+w//2+x0), int(y+h//2+y0)
        if any((cx-u)**2+(cy-v)**2 < 42**2 for u,v in [*greens,*chests]):
            continue
        if (cx-player[0])**2+(cy-player[1])**2 < 42**2:
            # 第九层白边守卫和玩家重叠。仅保留玩家遮罩上方仍有完整宽度的独立白光。
            above = halo[y:min(y+h,max(y,py-33)),x:x+w]
            if h < 65 or above.sum() < 100 or np.count_nonzero(above.any(axis=0)) < 25:
                continue
        # 地面黄宝箱也有光，近矩形且只有半个守卫高。
        patch = image[cy-24:cy+24,cx-25:cx+25]
        bb,gg,rr = cv2.split(patch)
        if h <= 63 and np.count_nonzero((gg>140)&(rr>170)&(bb<65))>36:
            # 狄蜜特第 3 层，角色遮住橙色守卫下半身，白光只剩 62px 高。
            # 明确匹配的宝箱已在上面排除。这里只救回玩家正上方且与门洞重合的宽白光。
            if not (abs(cx-player[0])<30 and 35<=player[1]-cy<=65 and w>=76
                    and halo[y:y+h,x:x+w].sum()>=150 and exits(image,[(cx,cy)])[1]):
                continue
        centers.append((cx,cy))
    return centers


def event_tag(nav, image, x, y):
    """用停稳后的小地图投影验证当前标签。距离有歧义或玩家位置过期时不进战。"""
    if nav.hop_count_since_sync or nav.last_player_mm_xy is None:
        return False
    px,py = nav.last_player_mm_xy
    # 720×1280 实拍，标签在守卫上方约 120px。玩家模板参考点偏向左侧。
    # 靠近地图边缘时镜头会停，人物不在屏幕中心。用同一套召唤师头像核准实际站位。
    from custom.vision_utils import MINIMAP_PLAYER_TEMPLATE, MINIMAP_PLAYER_OFFSET, player_score_accepted
    tpl = _template(Path(MINIMAP_PLAYER_TEMPLATE).stem)
    if tpl is None:
        return False
    # 左右移动后朝向相反。排除底部操作栏，比较正反两套头像。
    _,score,_,(left,top) = max((cv2.minMaxLoc(cv2.matchTemplate(
        image[180:980], face, cv2.TM_CCOEFF_NORMED)) for face in (tpl,cv2.flip(tpl,1))),
        key=lambda hit:hit[1])
    if not player_score_accepted(score,.65):
        return False
    avatar_x,avatar_y = left+tpl.shape[1]/2, top+180+tpl.shape[0]/2
    u = px-MINIMAP_PLAYER_OFFSET[0]+(x-avatar_x)/3.4
    v = py-MINIMAP_PLAYER_OFFSET[1]+(y+120-avatar_y)/3.4
    return any((u-a)**2+(v-b)**2 < 43**2
               for points in nav.monster_platforms.values() for a,b in points)

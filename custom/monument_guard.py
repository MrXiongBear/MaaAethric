"""纪念碑进场前检查。只从干净大地图打开角色菜单，不接管副本战斗。"""
import time
from custom.raid_vision import Frame, finish_class_change
from custom.screen_state import find_close_x_button, is_clean_overworld_image
from custom.vision_utils import ensure_720p, imwrite_utf8

TARGET = "御夫座-冠位召唤师"
SPECIALTY = "重装守卫"


class GuardError(RuntimeError):
    pass


def has_banner(f):
    return f.at("世界副本已完成", (0, 0, 365, 118)) is not None


def banner_action(f):
    # 只能操作屏幕顶部已完成的通知，不能触碰右侧日常槽位里的移除。
    if not has_banner(f) or not f.at("查看", (475, 20, 590, 101), True):
        return None
    for label in ("下一页", "移除"):
        pt = f.at(label, (606, 20, 703, 101), True)
        if pt:
            return label, pt


def status_class(f):
    if not (f.at("更换职业", (20, 540, 255, 805), True) and f.at("更换法术")):
        return None
    title = "".join(t for t, x, y in sorted(f.words, key=lambda row: row[1])
                    if 75 <= x <= 650 and 455 <= y <= 535)
    if TARGET in title and SPECIALTY in title:
        return "summoner"
    if "御夫座-贝奥武夫" in title and "强袭者" in title:
        return "beowulf"


def summoner_card(f):
    return f.class_card("summoner")


def free_conversion(f):
    # 详情标题可能被拆成「/重」与「装守卫」，下层其他职业卡片也可能透出来。
    title = "".join(t for t, x, y in sorted(f.words, key=lambda row: (row[2], row[1]))
                    if 200 < x < 520 and 185 < y < 395)
    if (TARGET in title and SPECIALTY in title and f.at("法术槽位")
            and not any(k in f.text for k in ("购买", "解锁", "消耗", "支付", "花费", "不足", "费用"))):
        return f.at("转换", (65, 418, 636, 1085), True)


class MonumentGuard:
    def __init__(self, ctrl, hub, read):
        self.ctrl, self.hub, self.read = ctrl, hub, read
        self.frame = None

    def stop(self, reason):
        if self.frame and self.hub.session.is_live and not self.hub.should_stop():
            path = self.hub.project_root / "logs/smoke/monument_guard.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            imwrite_utf8(path, self.frame.im)
            print(f"[Guard] {reason}，现场={path}")
        raise GuardError(reason)

    def see(self, image=None):
        if self.hub.should_stop():
            raise GuardError("用户停止")
        im = ensure_720p(self.ctrl.post_screencap().wait().get()) if image is None else image
        self.items = self.read(im)
        self.frame = Frame(im, self.items)
        return self.frame

    def world(self, f):
        return is_clean_overworld_image(f.im, self.hub.templates_dir)

    def wait(self, predicate, reason, timeout=6):
        end = time.monotonic() + timeout
        for _ in range(24):
            f = self.see()
            if predicate(f):
                return f
            if time.monotonic() >= end or not self.hub.sleep(.22):
                break
        self.stop(reason)

    def tap(self, pt, delay=.6):
        if not pt or self.hub.should_stop():
            self.stop("未确认按钮或用户停止")
        self.ctrl.post_click(*pt).wait()
        if not self.hub.sleep(delay):
            raise GuardError("用户停止")

    def close(self, f):
        self.tap(find_close_x_button(f.im, self.hub.templates_dir))

    def clear_notices(self, f, *, class_list=False):
        previous = None
        for _ in range(13):
            if not has_banner(f):
                return f
            action = banner_action(f)
            if class_list:
                # 从状态页进入后才可能走此路径。横幅挡在职业页上方时，先核对当前职业卡和专精按钮。
                safe = (f.at("御夫座-贝奥武夫",(372,300,697,1090))
                        and f.at("强袭者",(372,300,697,1090))
                        and f.at("设定专精",(372,300,697,1130),True)
                        and f.at("通天等级",(372,300,697,1090))
                        and not f.at("法术槽位") and not f.at("转换"))
            else:
                safe = self.world(f) and f.at("地图", (575, 1160, 719, 1275), True)
            if not action or not safe:
                self.stop("副本通知遮挡，未确认安全的顶部按钮")
            signature = tuple(t for t, x, y in f.words if y < 165)
            if signature == previous:
                self.stop("副本通知没有翻页，停止重复点击")
            previous = signature
            label, pt = action
            print(f"[Guard] 清理顶部世界副本完成通知，{label} {pt}")
            self.tap(pt, .8)
            f = self.see()
            if not has_banner(f):
                if not self.hub.sleep(.25):
                    raise GuardError("用户停止")
                f = self.see()
        self.stop("副本通知过多，暂停进碑")

    @staticmethod
    def menu(f):
        return f.at("主菜单") and f.at("状态", (245, 930, 475, 1145), True) and f.at("更换职业")

    def hide_raids(self, f):
        """只从无遮挡的大地图进入图层，复核取消勾选后再跑图。"""
        button = f.layer_button() if self.world(f) else None
        if not button:
            self.stop("未确认大地图的图层按钮，暂停跑图")
        self.tap(button)
        panel = self.wait(lambda s: s.layer() is not None, "未确认显示副本复选框")
        if panel.layer() is True:
            self.tap(panel.raid_label())
            panel = self.wait(lambda s: s.layer() is False, "未确认显示副本已关闭")
        self.close(panel)
        self.clear_notices(self.wait(self.world, "关闭副本显示后未回到大地图"))
        print("[Guard] 已确认关闭显示副本")

    def ensure_summoner(self):
        f = self.clear_notices(self.see())
        if not self.world(f) or not f.at("物品", (420, 1160, 585, 1275), True):
            self.stop("未确认大地图，不能检查职业")
        self.tap((360, 1176))
        menu = self.wait(self.menu, "未确认角色菜单")
        self.tap(menu.at("状态", (245, 930, 475, 1145), True), .78)
        f = self.wait(status_class, "未确认当前职业，未开碑")
        if status_class(f) == "beowulf":
            print(f"[Guard] 检出贝奥武夫，准备切回{TARGET} / {SPECIALTY}")
            self.tap(f.at("更换职业", (20, 540, 255, 805), True), 1.6)
            f = self.wait(lambda s: s.class_page() or has_banner(s), "未确认职业列表")
            if has_banner(f):
                self.clear_notices(f,class_list=True)
                f = self.wait(Frame.class_page, "通知关闭后未确认职业列表")
            if f.class_page() == "beowulf":
                arrow = f.class_arrow("summoner")
                if not arrow:
                    self.stop("没有找到召唤师分类")
                self.tap(arrow, 1.35)
            for attempt in range(9):
                f = self.wait(lambda s: s.class_page()=="summoner", "未确认召唤师之路")
                pt = summoner_card(f)
                if pt:
                    break
                if attempt == 8:
                    self.stop("未找到御夫座冠位召唤师和重装守卫")
                if self.hub.should_stop():
                    raise GuardError("用户停止")
                self.ctrl.post_swipe(476, 984, 476, 336, 415).wait()
                self.hub.sleep(.85)
            else:
                self.stop("未找到御夫座冠位召唤师和重装守卫")
            self.tap(pt)
            f = self.wait(free_conversion, "未核实目标职业、专精或免费转换按钮")
            for attempt in range(2):
                if not self.hub.sleep(.55):
                    raise GuardError("用户停止")
                f = self.see()
                if not free_conversion(f):
                    if attempt:
                        break
                    self.stop("召唤师转换信息已变化，未点转换")
                self.tap(free_conversion(f), 1.25)
                if not free_conversion(self.see()):
                    break
                if attempt:
                    self.stop("两次召唤师免费转换均未生效")
                print("[Guard] 仍在召唤师免费转换页，复核后仅再试一次")
            self.close(finish_class_change(self.wait,self.tap,"summoner"))
            f = self.wait(lambda s: status_class(s) == "summoner", "转换后状态页职业不符，未开碑")
        self.close(f)
        self.close(self.wait(self.menu, "未回到角色菜单"))
        f = self.clear_notices(self.wait(self.world, "职业检查后未回到地图"))
        if not self.world(f):
            self.stop("通知关闭后地图未就绪")
        self.hide_raids(f)
        self.hub.session.summoner_verified = True
        print(f"[Guard] 状态页确认 {TARGET} / {SPECIALTY}，已回到大地图")

    def sync_door_timer(self, name):
        """只查看同名碑的刷新时间，绝不点继续、加钥匙或长按。"""
        from custom.overworld import pick_floating_tag_center
        for _ in range(6):
            f = self.clear_notices(self.see())
            pt = pick_floating_tag_center(self.items, name) if self.world(f) else None
            if pt:
                break
            if not self.hub.sleep(.25):
                raise GuardError("用户停止")
        if not pt:
            print(f"[Timer] {name} 未找到同名入口，剩余冷却为估算")
            return False
        self.tap(pt)
        for _ in range(8):
            f = self.see()
            minutes = refresh_minutes(f, name)
            if minutes and find_close_x_button(f.im, self.hub.templates_dir):
                break
            if not self.hub.sleep(.24):
                raise GuardError("用户停止")
        if minutes:
            self.hub.state.sync_remaining_from_game(name, minutes*60, source="detail")
            print(f"[Timer] {name} 详情确认刷新剩余 {minutes//60} 小时 {minutes%60} 分钟")
        else:
            print(f"[Timer] {name} 未读到完整刷新时间，剩余冷却为估算")
        if not self.world(f):
            if not f.at("大纪念碑") or not f.at(name):
                self.stop("刷新时间页面不明，未点击")
            self.close(f)
            self.wait(self.world, "查看刷新时间后未回到大地图")
        return bool(minutes)


def refresh_minutes(f, name):
    from custom.overworld import parse_drawer_cd_minutes
    anchor = f.at("刷新剩余时间", (30, 195, 650, 820))
    if not (anchor and f.at("大纪念碑") and f.at(name, (60, 65, 610, 480), True)):
        return None
    line = "".join(t for t, x, y in sorted(f.words, key=lambda row: row[1]) if abs(y-anchor[1]) <= 20)
    value = parse_drawer_cd_minutes(line)
    return value if value and 0 < value <= 720 else None

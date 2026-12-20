"""楼层探索、宝箱和通关。"""
from __future__ import annotations

import cv2
import numpy as np
import re
import time
from maa.context import Context
from maa.controller import Controller
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from typing import Any, Optional
from custom.combat import wait_for_combat_panel
from custom.modals import button_point, chest_layout, compact, defeat_text, unknown_modal
from custom.rules import BUTTONS, ROOM_TITLE_ROI, FLOOR_HEADER_ROI, COMPLETE_WORD
from custom.floor_navigator import DIR_DELTAS, OPPOSITE_DIR
from custom.runtime import (
    RuntimeHub,
    ctrl_long_press,
    parse_json_param,
    run_ocr_items,
    wait_scene_steady,
    wait_until,
)
from custom.screen_state import exit_monument_room_or_abort, find_press_to_fight_button, is_clean_overworld_image
from custom.vision_utils import (
    CHEST_CLICK_POINTS,
    DPAD_CLICK_POINTS,
    SHIFT_MIN_RATIO,
    detect_background_shift,
    detect_dpad_passable,
    detect_minimap_green_monsters,
    detect_selected_chest_slot,
    ensure_720p,
    has_leave_confirm,
    imread_utf8,
    is_minimap_open,
    parse_minimap_navigation,
    parse_room_floor,
    render_minimap_navigation_debug,
    render_shift_debug_image,
    save_image_unicode,
    select_best_chest,
)


def regular_policy(hub):
    if hub.regular_policy == "minimap_green_monsters" and hub.floor.exit_unlocked:
        return "event_exit_open"
    return hub.regular_policy


def target_info(hub, img):
    if not hub.regular_policy:
        return detect_minimap_green_monsters(img)
    # 同步排除已证伪的假空门（Antigravity / Gemini Helium, 2026-12-19），保证终检与常规重定位口径一致。
    excluded = hub.floor.navigator.rejected_open_gates or None
    graph = parse_minimap_navigation(
        img,
        hub.templates_dir,
        regular_policy=regular_policy(hub),
        excluded_open_gates=excluded,
    )
    return dict(graph, monster_count_est=graph["monster_count"],
                has_remaining=graph["player"] is None or bool(graph["monster_count"]))


def monster_targets_within_one_hop(nav: Any) -> bool:
    """剩余目标怪目标是否为空、或全在当前石台及一步可达的相邻石台上。

    用于「战后及时核图」：目标都在身边时，先开小地图核对权威残怪数，
    比在房间里左右上下盲扫便宜得多（一次开图约 2s，盲扫一轮要 3~8 步）。
    """
    remaining = getattr(nav, "monster_platforms", None)
    if not remaining:
        return True
    cur = getattr(nav, "current_platform_id", None)
    if cur is None:
        return False
    reach = {int(cur)}
    reach |= {int(v) for v in getattr(nav, "platform_graph", {}).get(cur, {}).values()}
    return {int(pid) for pid in remaining} <= reach


ROOM_SETTLED_HINTS: tuple[str, ...] = ("房间攻略完成", "获得战利品")


ROOM_COMPLETE_TITLE_ROI = ROOM_TITLE_ROI
ROOM_COMPLETE_CONTINUE_ROI = BUTTONS["continue"][1]


def texts_hint_room_settled(texts: list[str]) -> bool:
    """纯文本判定：画面是否为「房间攻略完成 / 获得战利品」结算层。"""
    joined = " ".join(str(t or "") for t in texts)
    return any(k in joined for k in ROOM_SETTLED_HINTS)


def find_bottom_continue_point(
    items: list[tuple[str, list[int], float]]
) -> Optional[tuple[int, int]]:
    """定位结算页底部继续按钮，无法确认则不点击。"""
    best: Optional[list[int]] = None
    for t, b, _ in items:
        if "继续" not in str(t).replace(" ", ""):
            continue
        if b[1] < ROOM_COMPLETE_CONTINUE_ROI[1]:
            continue
        if best is None or b[1] > best[1]:
            best = b
    if best is None:
        return None
    return (int(best[0] + best[2] / 2), int(best[1] + best[3] / 2))


class ResultTitleReco(CustomRecognition):
    """房间结算和纪念碑通关只认各自的完整标题。"""

    def __init__(self, hub, title):
        super().__init__()
        self.hub = hub
        self.title = title

    def analyze(self, context, argv):
        items = self.hub.result_text(context, argv.image)
        if defeat_text("".join(t for t, _, _ in items)):
            return None
        for text, box, _ in items:
            if self.title in compact(text):
                return CustomRecognition.AnalyzeResult(box=tuple(box), detail={"title": self.title})
        return None


class ChestPriorityReco(CustomRecognition):
    """「砥砺前行」过层三选一宝箱 4 级优先级识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        # 1. 先确认画面存在「砥砺前行」标题且不存在覆盖在上方的结算层。
        # v1.1.4：新版结算弹窗整体下移——「房间攻略完成 / 获得战利品」落在 y≈515/574，
        # 旧 ROI 只到 y=440 完全漏检，脚本会在结算页上重复选箱、点不中「继续」卡 41 秒。
        header_items = run_ocr_items(context, argv.image, roi=ROOM_COMPLETE_TITLE_ROI)
        layout = chest_layout(header_items)
        if layout is None:
            return None
        title_items = run_ocr_items(context, argv.image, roi=layout[0])
        if texts_hint_room_settled([t for t, _, _ in title_items]):
            print("[Chest] 画面已是「房间攻略完成」结算层（获得战利品），跳过宝箱选择。")
            return None
        choice = select_best_chest(title_items, self.hub.chest_priority, offset_y=layout[1])
        cx, cy = choice["click_point"]
        cy += layout[1]
        box = (cx - 55, cy - 55, 110, 110)
        return CustomRecognition.AnalyzeResult(box=box, detail=choice)


class MinimapMonsterReco(CustomRecognition):
    """纪念碑整层小地图绿边活动怪残留检测识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        param = parse_json_param(argv.custom_recognition_param)
        info = target_info(self.hub,argv.image)
        expect_clear = param.get("expect_clear", None)

        if expect_clear is True and info["has_remaining"]:
            return None
        if expect_clear is False and not info["has_remaining"]:
            return None

        return CustomRecognition.AnalyzeResult(box=(45, 480, 630, 515), detail=info)


class DpadPassableReco(CustomRecognition):
    """左下角十字方向键亮暗（可通行方向）识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        passable = detect_dpad_passable(argv.image, self.hub.templates_dir)
        self.hub.floor.navigator.update_passable(passable)
        nxt = self.hub.floor.navigator.next_exploration_move()
        pt = DPAD_CLICK_POINTS.get(nxt, (176, 1101)) if nxt else (176, 1101)
        detail = {
            "passable": passable,
            "pos": list(self.hub.floor.navigator.pos),
            "visited_count": len(self.hub.floor.navigator.visited),
            "next_move": nxt,
        }
        return CustomRecognition.AnalyzeResult(
            box=(pt[0] - 25, pt[1] - 25, 50, 50),
            detail=detail,
        )


class MonsterTagReco(CustomRecognition):
    """普通层当前房间活动怪头顶黑底白框标签识别器（默认跳过「宝箱」与「开启之门」）。"""

    IGNORE_KEYWORDS = (
        "开启之门",
        "离开",
        "聊天",
        "任务",
        "图鉴",
        "纪念碑",
        "物品",
        "房间",
        "Monument",
        "野兽之路",
        "战士之路",
        "法师之路",
        "盗贼之路",
        "最终头目",
        # 小地图/结算界面淡出残影，绝不能被当成怪物标签点掉
        "结束于",
        "分钟",
        "获得战利品",
        "砥砺前行",
        # ITEM-4：「瓦肯纪念裤！」等纪念碑装备/门牌 OCR 误读曾被当成怪物名点掉，导致提前进门跳怪
        "纪念",
        "瓦肯",
        "以斯拉",
        "索尔",
        "狄蜜特",
        # 实测误点：物品/战利品/UI 文案被当成怪物标签连点（X生命药水 / 月咖三 等）
        "药水",
        "卷轴",
        "钥匙",
        "欧币",
        "材料",
        "代币",
        "装备",
        "武器",
        "护甲",
        "饰品",
        "生命",
        "魔力",
        "经验",
        "金币",
        "任务",
        "图鉴",
        "物品",
    )

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        img = ensure_720p(argv.image)
        # 纵向覆盖 y=110..950、横向 x=20..700，完整覆盖双联石台南侧与 L 形大石台右下角 (x≈545,y≈885) 的镇守者标签，
        # 同时下界停在 y=950 以上，物理避开 y>=965 的左下十字方向键与底部功能圆钮
        items = run_ocr_items(context, img, roi=(20, 110, 680, 840))
        candidates: list[tuple[float, str, list[int]]] = []

        for text, box, _sc in items:
            t = text.strip()
            if not t:
                continue
            if "开启之门" in t:
                self.hub.floor.navigator.record_gate_here()
                continue
            if not is_monster_tag_text(t, self.hub.pickup_ground_chest):
                continue

            x, y, w, h = box
            cx, cy = x + w / 2.0, y + h / 2.0
            # 保护底线：绝不点击 y>935 的底部圆钮与十字方向键区
            if cy > 935:
                continue
            # 左侧 HUD 竖带（聊天/图鉴/星光树，x≈20~90, y≈110~400）实测会被 OCR 读成怪名，
            # 007 夜跑就因点到 (50,271) 打开面板导致无法退回大地图而熔断
            if cx < 95 and cy < 420:
                continue

            # 校验文字周围确实是黑底标签框（深色背景均值 < 80）
            px1, py1 = max(0, x - 8), max(0, y - 6)
            px2, py2 = min(720, x + w + 8), min(1280, y + h + 6)
            patch = img[py1:py2, px1:px2]
            gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
            dark_ratio = float(np.count_nonzero(gray < 60)) / float(max(1, gray.size))
            if dark_ratio < 0.35:
                continue

            # 距离角色中心 (360, 540) 越近的当前石台怪物优先级越高
            dist = abs(cx - 360.0) + abs(cy - 540.0)
            if self.hub.tag_point_blacklisted(int(cx), int(cy)):
                continue
            if self.hub.regular_policy:
                if "镇守者" not in t:
                    continue
                if self.hub.regular_policy == "minimap_green_monsters":
                    from custom.regular import event_tag
                    if not event_tag(self.hub.floor.navigator, img, cx, cy):
                        continue
            candidates.append((dist, t, box))

        if not candidates:
            return None

        # 同台会把人物像素读成「可年」等噪声，优先点有明确文案的怪。
        candidates.sort(key=lambda item: ("镇守者" not in item[1], item[0]))
        _, best_txt, best_box = candidates[0]
        return CustomRecognition.AnalyzeResult(
            box=tuple(best_box),
            detail={"tag": best_txt, "box": best_box},
        )


def is_monster_tag_text(text: str, pickup_ground_chest: bool = False) -> bool:
    """活动怪黑底标签的纯文本谓词（供离线单测）：排除门/宝箱/纪念碑与 OCR 噪点。"""
    t = str(text).strip()
    if not t:
        return False
    if "开启之门" in t:
        return False
    if "宝箱" in t and not pickup_ground_chest:
        return False
    if any(kw in t for kw in MonsterTagReco.IGNORE_KEYWORDS):
        return False
    meaningful = re.sub(r"[\s\W_0-9]+", "", t)
    return len(meaningful) >= 2


class ChooseUniquePathAct(CustomAction):
    """阶段 2：在「房间 1 OF 12」中选择本轮未使用的不重复之路并进入第 2 层。"""

    PATH_MOVE_HINT: dict[str, tuple[str, ...]] = {
        "野兽之路": ("up", "left"),
        "战士之路": ("up", "right"),
        "法师之路": ("down", "left"),
        "盗贼之路": ("down", "right"),
    }

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ctrl.post_screencap().wait().get()

        items = run_ocr_items(context, img, roi=(0, 150, 720, 760))
        visible_map: dict[str, list[int]] = {}
        for t, b, _ in items:
            for p in self.hub.four_paths:
                if p in t:
                    visible_map[p] = b

        target_path = self.hub.state.pick_unused_path(list(visible_map.keys()))
        print(
            f"[FourPaths] 本轮已用路线={self.hub.state.round_state.get('used_paths', [])} -> "
            f"本次选择路线: {target_path}"
        )

        for attempt in range(6):
            if self.hub.should_stop():
                return False
            if target_path in visible_map:
                b = visible_map[target_path]
                px, py = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                ctrl.post_click(px, py).wait()
                time.sleep(0.9)

                # 检查是否弹出路线确认框（「取消」/「继续」）或已弹出「房间攻略完成」
                chk = ctrl.post_screencap().wait().get()
                c_items = run_ocr_items(context, chk, roi=(120, 260, 520, 960))
                for ct, cb, _ in c_items:
                    if "继续" in ct and cb[0] >= 280:
                        ctrl.post_click(int(cb[0] + cb[2] / 2), int(cb[1] + cb[3] / 2)).wait()
                        self.hub.state.mark_path_used(target_path)
                        time.sleep(1.0)
                        # 若紧接着弹出「房间攻略完成」底部继续，一并点掉
                        chk2 = ctrl.post_screencap().wait().get()
                        c2_items = run_ocr_items(context, chk2, roi=(140, 1050, 440, 180))
                        for ct2, cb2, _ in c2_items:
                            if "继续" in ct2:
                                ctrl.post_click(
                                    int(cb2[0] + cb2[2] / 2), int(cb2[1] + cb2[3] / 2)
                                ).wait()
                                time.sleep(1.0)
                                break
                        return True

            # 若需靠近目标传送门，按该路所在象限的亮白方向键移动一步后再点
            passable = detect_dpad_passable(img, self.hub.templates_dir)
            moved = False
            for d in self.PATH_MOVE_HINT.get(target_path, ("up", "right", "left", "down")):
                if passable.get(d, False):
                    dx_pt, dy_pt = DPAD_CLICK_POINTS[d]
                    ctrl.post_click(dx_pt, dy_pt).wait()
                    time.sleep(0.85)
                    moved = True
                    break
            if not moved:
                for d, ok in passable.items():
                    if ok:
                        dx_pt, dy_pt = DPAD_CLICK_POINTS[d]
                        ctrl.post_click(dx_pt, dy_pt).wait()
                        time.sleep(0.85)
                        break

            img = ctrl.post_screencap().wait().get()
            items = run_ocr_items(context, img, roi=(0, 150, 720, 760))
            visible_map.clear()
            for t, b, _ in items:
                for p in self.hub.four_paths:
                    if p in t:
                        visible_map[p] = b

        return False


class ExploreNormalFloorAct(CustomAction):
    """阶段 3：普通层（房间 2 ~ 11）单步闭环动作：打怪 -> 十字键 BFS -> 小地图绿怪 0 残留校验 -> 开启之门。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _open_minimap(self, ctrl: Controller) -> tuple[bool, np.ndarray]:
        """点击右下「纪念碑」开图并确认真的打开了，返回 (是否打开, 小地图帧)。"""
        ctrl.post_click(415, 1068).wait()
        found, mm_img = wait_until(
            ctrl,
            self.hub,
            lambda im: is_minimap_open(im, self.hub.templates_dir)["found"],
            max_wait=1.2,
            interval=0.09,
        )
        # 普通碑关闭按钮先于白光和门洞出现。等面板淡入后重新确认，避免漏掉挡门守卫。
        if found and self.hub.regular_policy and self.hub.sleep(.18):
            mm_img = ctrl.post_screencap().wait().get()
            found = is_minimap_open(mm_img, self.hub.templates_dir)["found"]
        self.hub.floor.minimap_failures = 0 if found else self.hub.floor.minimap_failures + 1
        return found, mm_img

    def _close_minimap(self, ctrl: Controller) -> np.ndarray:
        """点击底部圆形 X 关闭小地图，返回关闭后的实时画面。"""
        ctrl.post_click(360, 1185).wait()
        _, img = wait_until(
            ctrl,
            self.hub,
            lambda im: not is_minimap_open(im, self.hub.templates_dir)["found"],
            max_wait=1.0,
            interval=0.09,
        )
        return img

    def _stable_minimap_parse(self, ctrl: Controller, first_img: np.ndarray) -> tuple[dict[str, Any], np.ndarray]:
        """小地图面板淡入期间解析会少台（实测首帧只出 2 台、真实 8 台），连采几帧取台数最多且定位有效的一次。"""
        excluded = self.hub.floor.navigator.rejected_open_gates or None
        best = parse_minimap_navigation(
            first_img,
            self.hub.templates_dir,
            regular_policy=regular_policy(self.hub),
            excluded_open_gates=excluded,
        )
        best_img = first_img
        prev_count = len(best.get("platforms", [])) if best.get("player") is not None else -1
        for _ in range(2):
            if prev_count >= 0 and len(best.get("platforms", [])) >= 6:
                break
            if not self.hub.sleep(0.18):
                break
            img = ctrl.post_screencap().wait().get()
            info = parse_minimap_navigation(
                img,
                self.hub.templates_dir,
                regular_policy=regular_policy(self.hub),
                excluded_open_gates=excluded,
            )
            cnt = len(info.get("platforms", []))
            if info.get("player") is not None and (best.get("player") is None or cnt > len(best.get("platforms", []))):
                best, best_img = info, img
            if cnt == prev_count and info.get("player") is not None:
                break
            prev_count = cnt
        return best, best_img

    def _relocalize_minimap(
        self,
        ctrl: Controller,
        context: Optional[Context] = None,
        confirm_zero: bool = True,
    ) -> np.ndarray:
        """打开整层小地图：提取离散石台连通图 + 权威 player_platform_id + 石台级 BFS 最短路径，随后关闭。"""
        print("[Minimap] 打开整层小地图提取石台连通图与权威玩家位置...")
        t_mm = time.time()
        opened, mm_img = self._open_minimap(ctrl)
        if not opened:
            print("[Minimap] 未能确认小地图已打开（关闭 X 按钮未命中），本步跳过重定位。")
            self.hub.floor.relocalize_pending = False
            self.hub.floor.steps_since_battle = 0
            return mm_img

        nav = self.hub.floor.navigator
        nav_info, mm_img = self._stable_minimap_parse(ctrl, mm_img)
        self.hub.floor.required_guard = bool(nav_info.get("required_guard"))
        if self.hub.floor.required_guard:
            print("[Minimap] 没有可走的出口，只定位一个挡门守卫，进战前复核说明")
        # 带目标怪的小地图原帧按层转储：009 聚类半径回归量测的实机样本来源
        if self.hub.session.is_live and nav_info.get("monster_count", 0) >= 1:
            self.hub.floor.minimap_frame_seq += 1
            save_image_unicode(
                self.hub.project_root
                / "logs"
                / "smoke"
                / "009"
                / (
                    f"mm_floor{self.hub.floor.last_floor_num:02d}"
                    f"_{self.hub.floor.minimap_frame_seq:02d}_mon{nav_info['monster_count']}.png"
                ),
                mm_img,
            )
        after_img = self._close_minimap(ctrl)
        # 关图后 HUD 还在淡入，四条方向键可能同时被判暗灰（实测会把所有方向都判成不可走 →
        # next_platform_move 返回 None → 又去开图，形成「开图↔关图」死循环）。这里等到至少一个方向亮白再交回寻路。
        _, after_img = wait_until(
            ctrl, self.hub, lambda im: any(detect_dpad_passable(im, self.hub.templates_dir).values()),
            first_frame=after_img, max_wait=0.90, interval=0.09,
        )

        # 当前画面是否还有怪标签（关图后的实时帧）：用于「0 怪 vs 队列非空」的仲裁
        room_has_monster_tag = False
        if self.hub.session.is_live and context is not None:
            for t, _b, _s in run_ocr_items(context, after_img, roi=(20, 110, 680, 840)):
                if self.hub.regular_policy == "minimap_green_monsters":
                    break
                if is_monster_tag_text(t, self.hub.pickup_ground_chest):
                    room_has_monster_tag = True
                    break
        self.hub.floor.minimap_opens_this_floor += 1
        self.hub.floor.opens_without_progress += 1
        nav.sync_from_minimap_graph(
            nav_info,
            force_rebuild=nav.take_force_rebuild(),
            room_has_monster_tag=room_has_monster_tag,
        )
        if nav.take_pingpong_verify():
            print("[Minimap] 已按乒乓封边请求完成小地图核对，按权威站位重新规划（不再沿封死的反方向兜底）")

        # 用对齐后的当前石台 BFS 计划渲染可视化调试图
        vis_img = render_minimap_navigation_debug(mm_img, nav_info)
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_minimap_nav.png", vis_img
        )
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_platform_graph.png", vis_img
        )
        if self.hub.session.is_live and self.hub.floor.last_floor_num > 0 and nav.relocalizations == 1:
            floor_dbg = (
                self.hub.project_root
                / "logs"
                / "smoke"
                / f"live_floor_{self.hub.floor.last_floor_num:02d}_platform_graph.png"
            )
            save_image_unicode(floor_dbg, vis_img)
        self.hub.add_wait("开图往返", time.time() - t_mm)

        if nav_info["player"] is None:
            print(
                f"[Minimap] 未定位到玩家头像 (score={nav_info['player_score']:.3f})，"
                f"保持原探索顺序；目标怪={nav_info['monster_count']}"
            )
        else:
            self.hub.floor.nav_priority = nav_info["priority"]
            dist = nav_info["distance"] or 0.0
            print(
                f"[Minimap][PlatformGraph] 石台数={len(nav.platforms)} "
                f"权威玩家=P{nav.current_platform_id}{nav_info['player']} "
                f"目标怪={nav_info['monster_count']}@{sorted(nav.monster_platforms.keys())} "
                f"最近={nav_info['nearest']}({dist:.0f}px) | "
                f"BFS目标=P{nav.planned_target_pid} 路径={nav.planned_pids} 跳转={nav.planned_dirs}"
            )
            if nav.minimap_verified_clear:
                print("[Minimap][PlatformGraph] 小地图已确认 0 目标怪残留，切换为 BFS 直奔「开启之门」！")
        self.hub.floor.steps_since_battle = 0
        self.hub.floor.relocalize_pending = False
        self.hub.floor.post_battle_check_pending = False
        nav.blocked_streak = 0
        # 清层需要连续 2 帧可信零绿边。首帧已是 0 怪且内存队列已空时就地补第 2 帧：
        # 否则下一步会退到「朝目标方位跨出一步」的兜底，在房间里来回横跳 8 步才又开图
        # （2026-12-12 实机 009 run1：P4↔P5 反向横跳 8 步 = 一次石台乒乓连环封锁）。
        if (
            confirm_zero
            and not nav.minimap_verified_clear
            and ((not nav.monster_platforms and nav.zero_parse_streak >= 1)
                 or (self.hub.regular_policy and nav.zero_frames == 1 and not room_has_monster_tag))
            and nav_info["player"] is not None
        ):
            print("[Minimap] 首帧解析已是 0 目标怪，就地再开一次小地图拿第 2 帧确认清层（避免退化成横跳）...")
            return self._relocalize_minimap(ctrl, context, confirm_zero=False)
        return after_img

    def _need_relocalize(self) -> bool:
        """仅在开局/打怪后多步未遇怪/连续撞墙卡住时重新开小地图，绝不每步都开关。"""
        if self.hub.floor.relocalize_pending:
            return True
        if (self.hub.regular_policy == "minimap_green_monsters" and self.hub.floor.navigator.hop_count_since_sync
                and not self.hub.floor.navigator.minimap_verified_clear):
            return True
        # 乒乓封边会把可能唯一的通路一起锁掉：先开一次小地图核对权威站位，
        # 别让格级兜底沿着刚封死的反方向继续往回跳（实机封边后又连跳 5 次）。
        if self.hub.floor.navigator.pingpong_verify_pending:
            return True
        if self.hub.floor.navigator.blocked_streak >= self.hub.max_blocked_streak:
            return True
        if self.hub.floor.navigator.steps_since_new_cell >= self.hub.max_stagnant_steps:
            return True
        return self.hub.floor.steps_since_battle >= self.hub.max_no_progress_steps

    def _should_verify_after_battle(self, nav: Any, tag_res: Any) -> bool:
        """刚打完怪且视野内没有合法怪标签时，是否该立刻开小地图核对残怪（而不是先横跳）。"""
        if not self.hub.floor.post_battle_check_pending:
            return False
        if nav.minimap_verified_clear or not nav.has_platform_graph():
            return False
        if tag_res is not None:
            return False
        return monster_targets_within_one_hop(nav)

    def _post_battle_verify(self, ctrl: Controller, context: Optional[Context] = None) -> np.ndarray:
        """战后及时核图：开小地图核对权威残怪数（首帧已是 0 怪时由开图流程自动补第 2 帧）。"""
        self.hub.floor.post_battle_check_pending = False
        print(
            "[Explore][PlatformGraph] 战后视野内无怪标签，直接开小地图核对残怪数"
            f"（内存队列={sorted(self.hub.floor.navigator.monster_platforms.keys())}，不再先横跳）..."
        )
        return self._relocalize_minimap(ctrl, context)

    def _handle_stagnation(self, ctrl: Controller, img: np.ndarray, context: Context) -> Optional[bool]:
        """长时间没有任何新格子被探索到：先重定位，连续两次仍无进展则按步数熔断安全处置。"""
        if self.hub.floor.navigator.steps_since_new_cell < self.hub.max_stagnant_steps:
            return None
        if self.hub.floor.stagnant_relocalize_count >= 1:
            print(
                f"[Explore][Guard] 连续 {self.hub.floor.stagnant_relocalize_count + 1} 轮卡顿重定位后仍无新格子"
                f"（已原地徘徊 {self.hub.floor.navigator.steps_since_new_cell} 步），转入步数熔断安全处置。"
            )
            self.hub.floor.floor_step_overflow_handled = True
            return self._handle_step_overflow(ctrl, img, context)
        self.hub.floor.stagnant_relocalize_count += 1
        self.hub.floor.relocalize_pending = True
        print(
            f"[Explore][Guard] 已 {self.hub.floor.navigator.steps_since_new_cell} 步没有探索到新格子，"
            f"触发第 {self.hub.floor.stagnant_relocalize_count} 次卡顿重定位。"
        )
        return None

    def _handle_step_overflow(self, ctrl: Controller, img: np.ndarray, context=None) -> bool:
        """单层总步数超上限：打印诊断 + 落盘截图，小地图终检后要么直走开启之门，要么安全放弃本层。"""
        nav = self.hub.floor.navigator
        diag = (
            f"玩家虚拟坐标={nav.pos} 已访问格={len(nav.visited)} "
            f"已知通道={sum(len(v) for v in nav.graph.values())} 受阻边={len(nav.blocked_edges)} "
            f"扫荡轮次={nav.sweep_round} 方向优先级={self.hub.floor.nav_priority}"
        )
        print(
            f"[Explore][Guard] 单层步数已达上限 {nav.steps_taken} 步 (阈值 {self.hub.max_floor_steps})：{diag}"
        )
        shot = self.hub.project_root / "logs" / "smoke" / "live_floor_step_overflow.png"
        save_image_unicode(shot, img)
        print(f"[Explore][Guard] 现场截图已落盘: {shot}")

        check = self._verify_minimap_clear(ctrl)
        if check["opened"] and not check["has_remaining"]:
            print("[Explore][Guard] 小地图确认 0 目标怪残留，跳过探索直接前往「开启之门」过层。")
            nav.minimap_verified_clear = True
            return True

        print(
            "[Explore][Guard] 步数已耗尽且清怪未完成"
            f"(开图={check['opened']}, 残怪={check['has_remaining']}, clusters={check['clusters']})："
            "点左上「离开」退回大地图，交由主循环接管（杜绝 5 分钟原地空转）。"
        )
        return self._abandon_room(context, ctrl)

    def _verify_minimap_clear(self, ctrl: Controller) -> dict[str, Any]:
        """打开整层小地图做目标怪 0 残留校验。

        返回 {"opened", "has_remaining", "green_pixels", "clusters"}；
        未能确认小地图真的打开时 has_remaining 保守判为 True，绝不把「没开到图」当成「已清空」。
        """
        print("[Minimap] 打开整层小地图执行目标全清校验...")
        opened, mm_img = self._open_minimap(ctrl)
        if not opened:
            print("[Minimap] 校验失败：关闭 X 按钮未命中，无法确认小地图已打开，按「仍有残怪」保守处理。")
            return {"opened": False, "has_remaining": True, "green_pixels": 0, "clusters": 0}
        info = target_info(self.hub, mm_img)
        if self.hub.regular_policy and not info["has_remaining"]:
            # 图搜索兜底也须两次独立确认；地图缺失或玩家未定位均按有残怪处理。
            if not self.hub.sleep(.18):
                return {"opened": False, "has_remaining": True, "green_pixels": 0, "clusters": 0}
            again = ensure_720p(ctrl.post_screencap().wait().get())
            info = target_info(self.hub, again)
        print(
            f"[Minimap] 校验结果(已确认开图): has_remaining={info['has_remaining']}, "
            f"green_pixels={info['green_pixels']}, clusters={info['monster_count_est']}"
        )
        self._close_minimap(ctrl)
        return {
            "opened": True,
            "has_remaining": bool(info["has_remaining"]),
            "green_pixels": int(info["green_pixels"]),
            "clusters": int(info["monster_count_est"]),
        }

    def _dismiss_leave_confirm(self, ctrl: Controller, img: np.ndarray) -> bool:
        """若弹出「离开纪念碑」二次确认框则点「确认」并返回 True。"""
        hit = has_leave_confirm(img, self.hub.templates_dir)
        if not hit["found"]:
            return False
        print(f"[Explore] 检测到「离开纪念碑」二次确认框 (score={hit['score']:.2f})，点击「确认」{hit['pos']}...")
        ctrl.post_click(*hit["pos"]).wait()
        time.sleep(1.4)
        return True

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())
        nav = self.hub.floor.navigator

        # 0. 已弹出的「离开纪念碑」二次确认框必须先确认掉，否则会卡在弹窗里空点
        if has_leave_confirm(img, self.hub.templates_dir)["found"] or self.hub.floor.minimap_failures >= 3:
            return self._abandon_room(context, ctrl)

        # 1. 步数熔断（NAV-3）：单层步数超上限先诊断，再小地图终检决定过层还是放弃本层
        if nav.steps_taken >= self.hub.floor_step_warn and not self.hub.floor.floor_step_warned:
            self.hub.floor.floor_step_warned = True
            print(
                f"[Explore][Guard] 第 {nav.steps_taken} 步：本层已探索 {len(nav.visited)} 格、"
                f"受阻边 {len(nav.blocked_edges)}，尚有 {self.hub.max_floor_steps - nav.steps_taken} 步额度。"
            )
        if nav.steps_taken >= self.hub.max_floor_steps and not self.hub.floor.floor_step_overflow_handled:
            self.hub.floor.floor_step_overflow_handled = True
            return self._handle_step_overflow(ctrl, img, context)

        # 1.1 长时间原地徘徊：先重定位，连续无效则安全处置
        stagnant = self._handle_stagnation(ctrl, img, context)
        if stagnant is not None:
            return stagnant

        # 2. 小地图石台连通图重定位：开局 / 打完怪 / 连续走满 3~4 步 / 撞墙回弹时读取权威 player_platform_id
        if self._need_relocalize() and (
            not nav.minimap_verified_clear
            or self.hub.floor.relocalize_pending
            or nav.pingpong_verify_pending
            or self.hub.floor.steps_since_battle >= self.hub.max_no_progress_steps
        ):
            img = self._relocalize_minimap(ctrl, context)

        # 3. 尚未确认全清时：扫描当前石台视野内的黑底白框标签（活动怪 vs 开启之门 vs 宝箱）
        if not nav.minimap_verified_clear:
            tag_reco = MonsterTagReco(self.hub)
            tag_res = tag_reco.analyze(
                context,
                CustomRecognition.AnalyzeArg(
                    task_detail=argv.task_detail,
                    node_name=argv.node_name,
                    custom_recognition_name="MonsterTagReco",
                    custom_recognition_param="{}",
                    image=img,
                    roi=argv.box,
                ),
            )

            if isinstance(tag_res, CustomRecognition.AnalyzeResult) and tag_res.box:
                bx, by, bw, bh = tag_res.box
                mx, my = int(bx + bw / 2), int(by + bh / 2)
                loc_str = f"石台 P{nav.current_platform_id}" if nav.has_platform_graph() else f"格子 {nav.pos}"
                print(f"[Explore] 在{loc_str} 点击目标怪标签「{tag_res.detail.get('tag')}」({mx}, {my})")
                self.hub.floor.steps_since_battle = 0
                self.hub.on_battle_escaped()
                ctrl.post_click(mx, my).wait()
                in_combat, after = wait_for_combat_panel(context, ctrl, self.hub, max_wait=1.25)
                if in_combat or not self._is_still_in_room(after):
                    self.hub.floor.opens_without_progress = 0
                    # ITEM-3 提速4：进层开一次图后按内存石台队列连清，打完这一只不再重开小地图；
                    # 仅「0 残怪终检 / 目标石台无怪标签 / 幻影回弹」时才重新开图校准
                    if nav.has_platform_graph() and nav.current_platform_id is not None:
                        nav.mark_monster_defeated_on_platform()
                        self.hub.floor.relocalize_pending = bool(self.hub.regular_policy)
                        self.hub.floor.post_battle_check_pending = True
                    else:
                        self.hub.floor.relocalize_pending = True
                    nav.recent_step_frames.clear()
                    self.hub.floor.prev_step_frame = None
                    self.hub.floor.prev_step_dir = None
                    return True
                misses = self.hub.note_tag_point_miss(mx, my)
                print(
                    f"[Explore] 标签「{tag_res.detail.get('tag')}」点击后未进战，"
                    f"该点位 24px 内累计 {misses} 次（≥2 次本层拉黑）"
                )

            # 3.5 战后及时核图（009 第 2 条）：刚打完怪、视野内扫不到任何合法怪标签，
            # 且剩余目标为空或就在当前/相邻台 → 直接开小地图核对，不再先盲目左右/上下横跳。
            if self._should_verify_after_battle(nav, tag_res):
                img = self._post_battle_verify(ctrl, context)

        # 4. 更新十字方向键亮白可通行状态并推进石台级 BFS
        passable = detect_dpad_passable(img, self.hub.templates_dir)
        nav.update_passable(passable)

        if not nav.minimap_verified_clear:
            if nav.has_platform_graph():
                nxt_dir = nav.next_platform_move(passable, self.hub.floor.nav_priority)
                if nxt_dir is None:
                    # 预计已到目标石台但当前画面未见怪物（可能跨长石台差一步，或怪已清空）-> 立即开小地图校偏
                    print("[Explore][PlatformGraph] 当前石台未见活动怪且待校偏，打开小地图同步权威石台位置...")
                    img = self._relocalize_minimap(ctrl, context)
                    if nav.minimap_verified_clear:
                        passable = detect_dpad_passable(img, self.hub.templates_dir)
                        nav.update_passable(passable)
                    else:
                        passable = detect_dpad_passable(img, self.hub.templates_dir)
                        nav.update_passable(passable)
                        nxt_dir = nav.next_platform_move(passable, self.hub.floor.nav_priority)
                if not nav.minimap_verified_clear:
                    if nxt_dir is not None:
                        return self._step_direction(ctrl, img, nxt_dir)
                    # 重定位后 BFS 仍然给不出方向（石台图与当前站位对不上）：连续计数，
                    # 第 1 次只重置局部搜索；第 2 次就要求整层重建石台图（实测漂移会让 BFS 永远无路）；
                    # 开图次数再超上限则不再空转，直接按「门口可见就过层，否则退塔」收尾。
                    self.hub.floor.platform_no_path_count += 1
                    opens = self.hub.floor.minimap_opens_this_floor
                    if (
                        self.hub.floor.opens_without_progress >= self.hub.max_opens_without_progress
                        or opens >= self.hub.hard_minimap_opens_per_floor
                    ):
                        return self._escape_floor_when_navigation_stuck(context, ctrl, img)
                    if self.hub.floor.platform_no_path_count >= 2:
                        legacy_dir = nav.next_exploration_move(self.hub.floor.nav_priority)
                        print(
                            f"[Explore][PlatformGraph] 连续 {self.hub.floor.platform_no_path_count} 次石台 BFS 无路可走"
                            f"（本层已开图 {opens} 次），格子级兜底下一步={legacy_dir}；"
                            f"同时要求下一次小地图同步整层重建石台图"
                        )
                        if legacy_dir is not None:
                            self.hub.floor.platform_no_path_count = 0
                            nav.force_full_rebuild = True
                            return self._step_direction(ctrl, img, legacy_dir)
                        nav.force_full_rebuild = True
                        nav.reset_for_residual_sweep()
                        self.hub.floor.platform_no_path_count = 0
                        self.hub.floor.relocalize_pending = True
                        return True
                    nav.reset_for_residual_sweep()
                    self.hub.floor.relocalize_pending = True
                    return True
            else:
                nxt_dir = nav.next_exploration_move(self.hub.floor.nav_priority)
                if nxt_dir is not None:
                    return self._step_direction(ctrl, img, nxt_dir)

                check = self._verify_minimap_clear(ctrl)
                if check["opened"] and not check["has_remaining"]:
                    nav.minimap_verified_clear = True
                    print("[Explore] 小地图确认 0 目标怪残留，准备前往「开启之门」过层！")
                else:
                    print(
                        f"[Explore] 小地图仍有目标怪残留 (开图={check['opened']}, clusters={check['clusters']})！"
                        "重置本层访问标记继续清剿！"
                    )
                    nav.reset_for_residual_sweep()
                    return True

        # 5. 已通过小地图 0 残留校验：查找当前石台「开启之门」，若不在当前石台则沿石台连通图 BFS 直奔开启之门
        img_now = img if nav.has_platform_graph() else ensure_720p(ctrl.post_screencap().wait().get())
        items = run_ocr_items(context, img_now, roi=(80, 110, 570, 810))
        for t, b, _ in items:
            if "开启之门" in t:
                gx, gy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                print(f"[Explore] 点击「开启之门」({gx}, {gy})，并执行防跳过等待 {self.hub.chest_ui_settle_ms}ms...")
                ctrl.post_click(gx, gy).wait()
                time.sleep(max(0.85, self.hub.chest_ui_settle_ms / 1000.0))
                return True

        if nav.has_platform_graph():
            # 修复记录（Antigravity / Gemini Helium, 2026-12-19）：
            # 若当前石台被小地图判为「空门候选」且本层存在堵门守卫，首帧没读到「开启之门」时
            # 先短暂等待复核一帧 OCR（防转场偶发漏读误拉黑真门）；二次仍无门则记入失配次数，
            # 当全部候选空门均已证伪时剔除假空门并立刻重开小地图切换清剿堵门守卫。
            cur_pid = nav.current_platform_id
            if (
                self.hub.regular_policy == "minimap_green_monsters"
                and cur_pid in nav.open_gate_platform_points
                and nav.last_blocked_gates
            ):
                if nav.gate_miss_counts.get(cur_pid, 0) == 0 and self.hub.sleep(0.35):
                    recheck_img = ensure_720p(ctrl.post_screencap().wait().get())
                    for t, b, _ in run_ocr_items(context, recheck_img, roi=(80, 110, 570, 810)):
                        if "开启之门" in t:
                            gx, gy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                            print(
                                f"[Explore] 复核点击「开启之门」({gx}, {gy})，并执行防跳过等待 {self.hub.chest_ui_settle_ms}ms..."
                            )
                            ctrl.post_click(gx, gy).wait()
                            time.sleep(max(0.85, self.hub.chest_ui_settle_ms / 1000.0))
                            return True
                    # 当帧与复核帧均未扫到「开启之门」，累计 2 次确认无门。
                    nav.record_open_gate_miss(cur_pid, count=2)
                else:
                    nav.record_open_gate_miss(cur_pid, count=1)
            nav.mark_current_platform_no_gate()
            if (
                self.hub.regular_policy == "minimap_green_monsters"
                and nav.try_reject_false_open_gates(min_misses=2)
            ):
                print(
                    "[Explore][Regular] 候选空门已全部实机核验无「开启之门」，"
                    "剔除假空门并重开小地图切换清剿堵门守卫！"
                )
                self.hub.floor.relocalize_pending = True
                return True
            passable_now = detect_dpad_passable(img_now, self.hub.templates_dir)
            gate_dir = nav.next_platform_move(passable_now, self.hub.floor.nav_priority)
            if gate_dir is not None:
                return self._step_direction(ctrl, img_now, gate_dir)
            # 若候选门石台均未命中，开一次小地图校偏真实 player_platform_id 后继续搜门
            self.hub.floor.relocalize_pending = True
            return True

        back_dir = nav.next_move_to_gate()
        if back_dir is not None:
            return self._step_direction(ctrl, img_now, back_dir)

        nav.reset_for_residual_sweep()
        nav.minimap_verified_clear = True
        return True

    def _escape_floor_when_navigation_stuck(
        self, context: Context, ctrl: Controller, img: np.ndarray
    ) -> bool:
        """小地图连续开图仍无可行路径时的脱困收尾：门口可见就过层，否则点「离开」退塔，绝不原地空转。"""
        print(
            f"[Explore][Escape] 已连续 {self.hub.floor.opens_without_progress} 次开图既无击杀也无有效位移"
            f"（阈值 {self.hub.max_opens_without_progress}，本层累计开图 {self.hub.floor.minimap_opens_this_floor} 次），"
            f"执行脱困收尾..."
        )
        items = run_ocr_items(context, img, roi=(80, 60, 580, 900)) if self.hub.floor.navigator.minimap_verified_clear else []
        for t, b, _ in items:
            if "开启之门" in t:
                gx, gy = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                print(f"[Explore][Escape] 画面可见「开启之门」({gx},{gy})，优先过层而不是退塔。")
                ctrl.post_click(gx, gy).wait()
                if not self.hub.sleep(0.95):
                    return False
                self.hub.floor.platform_no_path_count = 0
                self.hub.floor.opens_without_progress = 0
                self.hub.floor.minimap_opens_this_floor = 0
                self.hub.floor.relocalize_pending = True
                return True
        print("[Explore][Escape] 未见「开启之门」，点左上「离开」退塔，交回主循环换下一座。")
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_escape_stuck_floor.png", img
        )
        return self._abandon_room(context, ctrl)

    def _abandon_room(self, context, ctrl):
        if exit_monument_room_or_abort(
            ctrl, self.hub, ocr_items=(lambda im: run_ocr_items(context, im, roi=(0, 300, 720, 620))) if context else None
        ):
            self.hub.state.mark_monument_failed()
            self.hub.floor.navigator.reset(0)
        # 本节点的 next 会重进探索，退塔后须结束本次任务，交回日常槽位循环。
        return False

    def _is_still_in_room(self, image: np.ndarray) -> bool:
        """检查左上角是否仍存在纪念碑房间「离开」按钮。"""
        img = ensure_720p(image)
        tpl_leave = imread_utf8(self.hub.templates_dir / "btn_leave_room.png")
        if tpl_leave is None:
            return True
        _, lv_v, _, _ = cv2.minMaxLoc(
            cv2.matchTemplate(img[95:210, 5:110], tpl_leave, cv2.TM_CCOEFF_NORMED)
        )
        return lv_v >= 0.72

    def _step_direction(self, ctrl: Controller, before_img: np.ndarray, direction: str) -> bool:
        """点一次方向键，结合遮罩背景真实位移校验与最近 6 帧回弹比对判定是否真正跨台/跨格。

        若发生撞墙或非零净位移回弹，动态封锁该边（含石台图边）并触发权威小地图校偏，绝不累加幻影坐标。
        """
        dx_pt, dy_pt = DPAD_CLICK_POINTS[direction]
        self.hub.jitter_step_delay()
        ctrl.post_click(dx_pt, dy_pt).wait()
        t_step = time.time()
        after_img = wait_scene_steady(before_img, ctrl, self.hub)
        settle_s = time.time() - t_step
        self.hub.add_wait("步进等待", settle_s)
        shift = detect_background_shift(before_img, after_img, direction)
        nav = self.hub.floor.navigator
        self.hub.floor.steps_since_battle += 1

        bounced = False
        # 1. 两步前非逆向快速回弹校验
        if shift["moved"] and self.hub.floor.prev_step_frame is not None and self.hub.floor.prev_step_dir:
            if self.hub.floor.prev_step_dir != OPPOSITE_DIR.get(direction):
                rewind = detect_background_shift(self.hub.floor.prev_step_frame, after_img)
                if rewind["mask_ratio"] < 0.05:
                    bounced = True
                    shift = {
                        **shift,
                        "reason": (
                            f"幻影回弹：点击后画面与两步前一致 (回弹差={rewind['mask_ratio']:.3f})，"
                            f"方向 {self.hub.floor.prev_step_dir}→{direction} 非逆向"
                        ),
                    }

        # 2. 小地图石台连通图重定位：搜门阶段允许正常折返，仅在非搜门阶段比对最近 6 帧历史非零净位移回弹
        # （Antigravity / Gemini Helium, 2026-12-19：避免搜门巡检经过相同起点/中台时被误判 6 帧回弹而反复强制开图）。
        if shift["moved"] and not bounced and not nav.minimap_verified_clear and len(nav.recent_step_frames) >= 2:
            net_dx, net_dy = DIR_DELTAS[direction]
            hist_list = list(nav.recent_step_frames)
            for back_steps in range(1, len(hist_list) + 1):
                hist_frame, hist_dir = hist_list[-back_steps]
                ddx, ddy = DIR_DELTAS[hist_dir]
                net_dx += ddx
                net_dy += ddy
                if back_steps == 1 or (net_dx, net_dy) == (0, 0):
                    continue
                rewind_k = detect_background_shift(hist_frame, after_img)
                if rewind_k["mask_ratio"] < 0.042:
                    bounced = True
                    shift = {
                        **shift,
                        "reason": (
                            f"6帧回弹：点击后画面与 {back_steps + 1} 步前一致 "
                            f"(回弹差={rewind_k['mask_ratio']:.3f}, 累计净位移=({net_dx},{net_dy}))"
                        ),
                    }
                    break

        prev_success_dir = self.hub.floor.last_success_dir
        if bounced and prev_success_dir:
            back_dir = prev_success_dir
            bdx, bdy = DIR_DELTAS[back_dir]
            start = (nav.pos[0] - bdx, nav.pos[1] - bdy)
            nav.pos = start
            nav.blocked_edges.add((start, back_dir))
            nav.graph.get(start, {}).pop(back_dir, None)
            nav.steps_taken = max(0, nav.steps_taken - 1)
            nav.rollback_last_platform_step(blocked_dir_from_prev=back_dir)
            self.hub.floor.last_success_dir = None
            self.hub.floor.prev_step_dir = None
            if nav.recent_step_frames:
                nav.recent_step_frames.pop()

        self.hub.floor.prev_step_frame = before_img
        self.hub.floor.prev_step_dir = direction if shift["moved"] and not bounced else None

        if shift["moved"] and not bounced:
            nav.recent_step_frames.append((before_img, direction))
            from_pid = nav.current_platform_id
            nav.mark_step_succeeded(direction)
            nav.mark_platform_step_succeeded(direction)
            self.hub.floor.last_success_dir = direction
            self.hub.reset_battle_state()
            # 发生真实位移即视为有效进展，清零「连续无进展开图」计数
            self.hub.floor.opens_without_progress = 0
            if nav.has_platform_graph():
                print(
                    f"[Explore][PlatformGraph] 真实跳转 {direction}: P{from_pid} -> P{nav.current_platform_id} "
                    f"({shift['reason']}, 稳定耗时={settle_s:.2f}s, 本层步数={nav.steps_taken}, 剩余路径={nav.planned_dirs})"
                )
                self.hub.floor.platform_no_path_count = 0
            else:
                print(
                    f"[Explore] 真实位移 {direction} ({shift['reason']}, 稳定耗时={settle_s:.2f}s) -> 当前格 {nav.pos} "
                    f"(已探索 {len(nav.visited)} 格, 本层步数 {nav.steps_taken})"
                )
        else:
            nav.mark_step_blocked(direction)
            if nav.has_platform_graph():
                nav.mark_platform_edge_blocked(nav.current_platform_id, direction)
                # 以斯拉普通碑相邻石台外形相同，背景变化 18.1% 却测出零平移。
                # 保留封边与步数保护，先核图，不能拿上个石台的位置投影怪物标签。
                uncertain = self.hub.regular_policy and shift["mask_ratio"] >= SHIFT_MIN_RATIO
                if bounced or uncertain:
                    self.hub.floor.relocalize_pending = True
                    if self.hub.regular_policy:
                        nav.last_player_mm_xy = None
                        print("[Explore] 落点未确认，下一步先开小地图核对位置")
            loc_desc = f"石台 P{nav.current_platform_id}" if nav.has_platform_graph() else f"坐标 {nav.pos}"
            print(
                f"[Explore] 方向 {direction} 未确认位移：{shift['reason']}；"
                f"暂时封锁 {loc_desc} 该方向（连续受阻 {nav.blocked_streak} 次）"
            )
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "live_shift_blocked.png",
                render_shift_debug_image(before_img, after_img, direction, shift),
            )
        return True


class SelectAndOpenChestAct(CustomAction):
    """阶段 4：「砥砺前行」按 4 级优先级点选宝箱，校验高亮切换后点击右下角绿色按钮。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _wait_chest_ui_stable(self, ctrl: Controller) -> np.ndarray:
        """防跳过保护：短轮询到「砥砺前行」界面连续两帧完全静止才返回，超时也返回静止帧。"""
        max_wait = max(0.80, self.hub.chest_ui_settle_ms / 1000.0) + 0.6
        t0 = time.time()
        prev = ensure_720p(ctrl.post_screencap().wait().get())
        if not self.hub.session.is_live:
            return prev
        while True:
            if not self.hub.sleep(0.15):
                return prev
            cur = ensure_720p(ctrl.post_screencap().wait().get())
            stable = detect_background_shift(prev, cur)["mask_ratio"] < 0.004
            if stable and (time.time() - t0) >= 0.30:
                return cur
            prev = cur
            if time.time() - t0 >= max_wait:
                print("[Chest] 警告：砥砺前行界面在超时内未完全静止，仍按当前帧继续（防止跳过宝箱）。")
                return cur

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        # 防跳过保护：短轮询直到「砥砺前行」标题区连续两帧完全静止才选箱（绝不因提速误跳宝箱）
        img = self._wait_chest_ui_stable(ctrl)

        # 识别节点通过后画面还会切换，必须在等待结束的同一帧重新判定。
        layout = chest_layout(run_ocr_items(context, img, roi=ROOM_TITLE_ROI))
        if not layout or self.hub.should_stop():
            return True
        title_items = run_ocr_items(context, img, roi=layout[0])
        if texts_hint_room_settled([t for t, _, _ in title_items]):
            return True
        choice = select_best_chest(title_items, self.hub.chest_priority, offset_y=layout[1])
        target_slot = choice["slot"]
        tx, ty = CHEST_CLICK_POINTS[target_slot]
        ty += layout[1]

        print(
            f"[Chest] 识别宝箱={choice['slot_titles']} -> "
            f"命中优先级[{choice['matched_keyword']}]，点选 {target_slot} ({tx}, {ty})"
        )
        if self.hub.session.is_live:
            save_image_unicode(
                self.hub.project_root
                / "logs"
                / "smoke"
                / f"live_chest_floor_{self.hub.floor.last_floor_num:02d}.png",
                img,
            )

        # 点选目标宝箱并确认高亮选中框已切换到 target_slot
        for _ in range(2):
            ctrl.post_click(tx, ty).wait()
            selected, chk = wait_until(
                ctrl, self.hub, lambda im: detect_selected_chest_slot(im, layout[1]) == target_slot,
                max_wait=0.48, interval=0.09,
            )
            if selected:
                break
            if not self._chest_visible(context, chk):
                return True

        # 只在同一帧仍能确认处于选箱页时，允许定位绿色按钮。
        if self.hub.should_stop() or not self._chest_visible(context, chk):
            return True
        btn_items = run_ocr_items(context, chk, roi=BUTTONS["chest"][1])
        pt = button_point("chest", btn_items, chk, self.hub.templates_dir)
        if not pt:
            return unknown_modal(self.hub, chk, lambda im: run_ocr_items(context, im), "选箱确认按钮缺失")
        ctrl.post_click(*pt).wait()
        wait_until(ctrl, self.hub, lambda im: texts_hint_room_settled(
            [t for t, _, _ in self.hub.result_text(context, im)]
        ), max_wait=0.9)
        return True


    def _chest_visible(self, context: Context, img: np.ndarray) -> bool:
        if self.hub.should_stop():
            return False
        if not chest_layout(run_ocr_items(context, img, roi=ROOM_TITLE_ROI)):
            print("[Chest] 选箱页已切换，取消剩余点击，由主流程重新识别。")
            return False
        return True


class RoomCompleteContinueAct(CustomAction):
    """「房间攻略完成」结算弹窗：OCR 定位底部绿色「继续」按钮后点击。

    旧实现在 floor.json 里写死点 [260,1125,200,60]，弹窗整体下移后会点空，
    脚本于是反复在结算页上选箱、卡 41 秒（实机 20:33:34）。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())
        items = run_ocr_items(context, img, roi=ROOM_COMPLETE_CONTINUE_ROI)
        pt = button_point("continue", items, img, self.hub.templates_dir)
        if not pt:
            return unknown_modal(self.hub, img, lambda im: run_ocr_items(context, im), "房间结算页未找到继续")
        print(f"[RoomComplete] 确认底部「继续」{pt}，点击离开结算页。")
        ctrl.post_click(pt[0], pt[1]).wait()
        if not self.hub.sleep(0.9):
            return False
        self.hub.floor.continued_room = True
        return True


class BossFloorStepAct(CustomAction):
    """阶段 5：第 12 层（房间 12 OF 12）专属动作：不开小地图，直走向上点击「最终头目」并长按「长按进入战斗」。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())

        # 1. 若已在头目确认页（存在「长按进入战斗」），直接执行长按
        box = find_press_to_fight_button(context, img)
        if box:
            x, y, w, h = box
            self.hub.on_battle_escaped()
            ctrl_long_press(ctrl, x + w // 2, y + h // 2, self.hub.boss_long_press_ms)
            wait_for_combat_panel(context, ctrl, self.hub, max_wait=1.4)
            return True

        # 2. 检查当前视野是否已出现头顶黑框「最终头目」
        boss_items = run_ocr_items(context, img, roi=(140, 100, 450, 420))
        for t, b, _ in boss_items:
            if "最终头目" in t:
                bx, by = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                self.hub.on_battle_escaped()
                print(f"[BossFloor] 发现「最终头目」黑框 ({bx}, {by})，点击打开确认页...")
                ctrl.post_click(bx, by).wait()
                def ready(frame):
                    nonlocal box
                    box = find_press_to_fight_button(context, frame)
                    return box is not None

                found, chk = wait_until(ctrl, self.hub, ready, max_wait=1.4)
                if not found or self.hub.should_stop():
                    return True
                x, y, w, h = box
                lx, ly = x + w // 2, y + h // 2
                if self.hub.session.is_live:
                    save_image_unicode(
                        self.hub.project_root / "logs" / "smoke" / "live_floor12_boss_confirm.png",
                        chk,
                    )
                print(f"[BossFloor] 长按「长按进入战斗」({lx}, {ly})...")
                ctrl_long_press(ctrl, lx, ly, self.hub.boss_long_press_ms)
                wait_for_combat_panel(context, ctrl, self.hub, max_wait=1.4)
                return True

        # 3. 尚未看到「最终头目」，直接按方向键「上（↑）」前进
        ux, uy = DPAD_CLICK_POINTS["up"]
        print(f"[BossFloor] 第 {self.hub.expected_floors} 层直走向上 (↑)...")
        ctrl.post_click(ux, uy).wait()
        wait_scene_steady(img, ctrl, self.hub)
        return True


class LeaveCompletedMonumentAct(CustomAction):
    """阶段 5：在「纪念碑攻略完成」界面点击「离开纪念碑」并标记当前纪念碑本轮已完成。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        img = ensure_720p(ctrl.post_screencap().wait().get())

        items = run_ocr_items(context, img, roi=(40, 100, 640, 1030))
        if not any(COMPLETE_WORD in compact(t) for t, _, _ in items):
            return False
        point = button_point("complete", items, img, self.hub.templates_dir)
        if not point:
            return unknown_modal(self.hub, img, lambda im: run_ocr_items(context, im), "通关页未找到离开按钮")
        bx, by = point

        # 通关证据：通关页顶部仍显示「房间 12 OF 12」，用它和 hub 里的楼层上下文互相印证。
        parsed = parse_room_floor(
            [t for t, _, _ in run_ocr_items(context, img, roi=FLOOR_HEADER_ROI)]
        )
        floor_num = self.hub.floor.last_floor_num
        total_floors = self.hub.floor.total_floors
        if parsed is not None:
            floor_num, total_floors = parsed
        if self.hub.floor.last_floor_num > 0:
            elapsed = max(0.0, time.time() - self.hub.floor.floor_enter_ts)
            print(
                f"[FloorSummary] 房间 {self.hub.floor.last_floor_num} OF {self.hub.floor.total_floors} 结束 -> "
                f"本层实际移动步数={self.hub.floor.navigator.steps_taken} 步 | 用时={elapsed:.1f}s"
            )
        if self.hub.session.is_live:
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / f"live_monument_complete_{self.hub.expected_floors}f.png",
                img,
            )
        print(f"[Complete] 纪念碑攻略完成！点击「离开纪念碑」({bx}, {by}) 返回大地图。")
        ctrl.post_click(bx, by).wait()
        name = self.hub.state.round_state.get("current_monument")
        if self.hub.state.mark_monument_completed(floor_num=floor_num, total_floors=total_floors):
            self.hub.session.completed = name
        self.hub.forget_floor_context()
        self.hub.reset_battle_state()
        if self.hub.session.is_live:
            wait_until(ctrl, self.hub, lambda im: is_clean_overworld_image(im, self.hub.templates_dir),
                       max_wait=2.5, interval=0.12)
        return True

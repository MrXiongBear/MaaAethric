"""战斗识别、操作与胜负结算。"""
from __future__ import annotations

import cv2
import numpy as np
import time
from functools import lru_cache
from pathlib import Path
from maa.context import Context
from maa.controller import Controller
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from typing import Optional
from custom.modals import button_point, compact, defeat_text, unknown_modal
from custom.supervisor import pulse
from custom.raid_vision import Frame, same_potion_state
from custom.modes import load_mode, LOCAL_RAID
from custom.rules import (BUTTONS, RESULT_ROI, DEFEAT_WORDS, VICTORY_WORDS,
                          DAILY_REWARD_TITLE, ROOM_WORD, COMPLETE_WORD, PRESS_TO_FIGHT_MAX_NOT_READY)
from custom.runtime import RuntimeHub, ctrl_long_press, parse_json_param, run_ocr_items, wait_until
from custom.screen_state import (
    exit_monument_room, has_leave_room_button,
    find_press_to_fight_button,
    is_active_combat_command_panel,
    is_clean_overworld_image,
)
from custom.vision_utils import (
    count_left_summon_bars,
    detect_dpad_passable,
    imwrite_utf8,
    ensure_720p,
    imread_utf8,
    parse_room_floor,
    render_summon_debug_image,
    save_image_unicode,
)


def wait_for_combat_panel(
    context: Context,
    ctrl: Controller,
    hub: RuntimeHub,
    max_wait: float = 2.2,
    interval: float = 0.10,
) -> tuple[bool, np.ndarray]:
    """短轮询等待玩家回合「攻击/法术/逃跑/堡垒」指令面板出现，替代固定长睡。"""
    def ready(img):
        btns = run_ocr_items(context, img, roi=(20, 885, 680, 390))
        return is_active_combat_command_panel(img, btns, hub.templates_dir)

    return wait_until(ctrl, hub, ready, max_wait=max_wait, interval=interval)


class SummonCountReco(CustomRecognition):
    """战斗画面左半区召唤物独立红血条计数识别器。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _wait_stable_bars(
        self,
        context: Context,
        ctrl: Controller,
        cur_img: np.ndarray,
        cur_btns: list[tuple[str, list[int], float]],
        max_wait: float = 0.9,
        interval: float = 0.15,
    ) -> tuple[Optional[np.ndarray], list[tuple[str, list[int], float]]]:
        """短轮询直到连续两次召唤物计数一致，返回稳定帧；期间若竞技面板消失则返回 (None, cur_btns)。"""
        t0 = time.time()
        prev_cnt = int(count_left_summon_bars(cur_img)["summon_count"])
        while time.time() - t0 < max_wait:
            if not self.hub.sleep(interval):
                break
            fresh = ensure_720p(ctrl.post_screencap().wait().get())
            fresh_btns = run_ocr_items(context, fresh, roi=(20, 885, 680, 390))
            if not is_active_combat_command_panel(fresh, fresh_btns, self.hub.templates_dir):
                return None, cur_btns
            cnt = int(count_left_summon_bars(fresh)["summon_count"])
            if cnt == prev_cnt:
                return fresh, fresh_btns
            prev_cnt = cnt
            cur_img, cur_btns = fresh, fresh_btns
        return cur_img, cur_btns

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        param = parse_json_param(argv.custom_recognition_param)
        mode = param.get("mode", "inspect")

        # ITEM-2 默认关闭召唤物检测：不数红血条、不逃跑重随，指令面板一出现就直接循环打「堡垒 III」
        if mode != "inspect" and not self.hub.enable_summon_check:
            if mode == "need_reroll":
                return None
            quick_btns = run_ocr_items(context, argv.image, roi=(20, 885, 680, 390))
            if not is_active_combat_command_panel(argv.image, quick_btns, self.hub.templates_dir):
                return None
            skill_box = self.hub.battle.skill_cached_box or self.hub.skill_fallback_roi
            for t, b, _ in quick_btns:
                if self.hub.skill_keyword in t:
                    skill_box = (b[0], b[1], b[2], b[3])
                    break
            self.hub.battle.in_battle_verified = True
            self.hub.battle.battle_turn1_checked = True
            self.hub.battle.skill_cached_box = tuple(int(v) for v in skill_box)
            return CustomRecognition.AnalyzeResult(
                box=self.hub.battle.skill_cached_box,
                detail={"decision": "cast_fortress_no_summon_check", "summon_check": False},
            )

        # SPEED-1 快路径：本场已确认 >=3 且缓存了「堡垒」坐标后，后续回合不再重数红血条、不再全屏 OCR。
        # 仍保留一次底部指令条轻量校验，避免胜利结算/回到房间时对缓存坐标盲点造成空转。
        if mode == "ready_fight" and self.hub.battle.in_battle_verified and self.hub.battle.skill_cached_box is not None:
            quick_btns = run_ocr_items(context, argv.image, roi=(20, 885, 680, 390))
            if not is_active_combat_command_panel(argv.image, quick_btns, self.hub.templates_dir):
                return None
            return CustomRecognition.AnalyzeResult(
                box=self.hub.battle.skill_cached_box,
                detail={
                    "decision": "cast_fortress_cached",
                    "summon_count": self.hub.battle.verified_summon_count,
                    "cached": True,
                },
            )

        # 1. 严格校验玩家回合 6 格战斗指令面板已稳定弹出（彻底杜绝房间「物品」图标误触发与开场动画抢跑）
        ocr_btns = run_ocr_items(context, argv.image, roi=(20, 885, 680, 390))
        in_combat_menu = is_active_combat_command_panel(argv.image, ocr_btns, self.hub.templates_dir)
        if mode != "inspect" and not in_combat_menu:
            return None

        target_img = ensure_720p(argv.image)
        ctrl = context.tasker.controller
        is_live_adb = self.hub.session.is_live

        # 2. 实机新进战斗首回合：短轮询等红血条渲染稳定（连续两帧计数一致立刻采用），替代固定 0.6s 死等
        first_check_this_battle = (
            mode in ("need_reroll", "ready_fight")
            and not self.hub.battle.in_battle_verified
            and not self.hub.battle.battle_turn1_checked
        )
        if first_check_this_battle and is_live_adb:
            target_img, ocr_btns = self._wait_stable_bars(context, ctrl, target_img, ocr_btns)
            if target_img is None:
                return None

        stats = count_left_summon_bars(target_img)
        s_cnt = int(stats["summon_count"])

        if first_check_this_battle and is_live_adb:
            # 仅在确定要做出开打或逃跑决策前落盘首回合召唤物检测调试图
            vis = render_summon_debug_image(target_img, stats)
            dbg_path = self.hub.project_root / "logs" / "smoke" / "live_combat_summon_debug.png"
            save_image_unicode(dbg_path, vis)
            print(
                f"[Combat] 首回合召唤物实机检测: summon_count={s_cnt}, "
                f"player_detected={stats['player_detected']} "
                f"(要求>={self.hub.min_summons}, 已重随={self.hub.battle.reroll_count}/{self.hub.max_rerolls}, "
                f"调试图={dbg_path})"
            )
            self.hub.battle.verified_summon_count = s_cnt

        detail = {
            "summon_count": s_cnt,
            "player_detected": bool(stats["player_detected"]),
            "min_summons": self.hub.min_summons,
            "reroll_count": self.hub.battle.reroll_count,
            "max_rerolls": self.hub.max_rerolls,
            "in_battle_verified": self.hub.battle.in_battle_verified,
        }

        if mode == "inspect":
            return CustomRecognition.AnalyzeResult(box=(20, 330, 355, 575), detail=detail)

        if mode == "need_reroll":
            if (
                not self.hub.battle.in_battle_verified
                and s_cnt < self.hub.min_summons
                and self.hub.battle.reroll_count < self.hub.max_rerolls
            ):
                # 必须优先匹配真实「逃跑」按钮框
                escape_box: Optional[tuple[int, int, int, int]] = None
                for t, b, _ in ocr_btns:
                    if "逃跑" in t:
                        escape_box = (b[0], b[1], b[2], b[3])
                        break
                if escape_box is None:
                    escape_box = (35, 1155, 310, 100)
                self.hub.battle.battle_turn1_checked = True
                detail["decision"] = "escape_reroll"
                return CustomRecognition.AnalyzeResult(box=escape_box, detail=detail)
            # ITEM-3：本帧已完成权威计数，标记首回合检测完成，
            # 避免紧随其后的 HandleCombatFight 再等一轮「血条稳定」并重复打印首回合检测
            self.hub.battle.battle_turn1_checked = True
            self.hub.battle.verified_summon_count = s_cnt
            return None

        if mode == "ready_fight":
            if (
                self.hub.battle.in_battle_verified
                or s_cnt >= self.hub.min_summons
                or self.hub.battle.reroll_count >= self.hub.max_rerolls
            ):
                if self.hub.battle.reroll_count >= self.hub.max_rerolls and not self.hub.battle.in_battle_verified:
                    print(
                        f"[Combat] 已达最大重随上限 ({self.hub.max_rerolls})，"
                        f"当前召唤物={s_cnt}，强制开打防死循环。"
                    )
                self.hub.battle.in_battle_verified = True
                self.hub.battle.battle_turn1_checked = True
                # 优先 OCR 匹配「堡垒」，否则使用第二排左侧固定 ROI 兜底
                skill_box = self.hub.skill_fallback_roi
                for t, b, _ in ocr_btns:
                    if self.hub.skill_keyword in t:
                        skill_box = (b[0], b[1], b[2], b[3])
                        break
                detail["decision"] = "cast_fortress"
                detail["skill_box"] = list(skill_box)
                self.hub.battle.skill_cached_box = tuple(int(v) for v in skill_box)
                return CustomRecognition.AnalyzeResult(box=skill_box, detail=detail)
            return None

        return None


def frozen_press_frame(before, after, x, y):
    """三次长按失败后，只记住前后完全静止且绿色进战按钮仍带黄色进度条的画面。"""
    if x < 145 or y < 35 or not np.array_equal(before,after):
        return None
    band = after[y-35:y+35,x-145:x-70]
    yellow = cv2.inRange(band,(35,145,211),(85,201,255))
    green = cv2.inRange(band,(87,132,86),(144,193,143))
    if (np.count_nonzero(yellow,axis=0)>=62).sum()>=5 and (np.count_nonzero(green,axis=0)>=62).sum()>=12:
        return after.copy()


class PressToFightReco(CustomRecognition):
    """通用「长按进入战斗」确认页识别器：全屏 OCR，不依赖按钮 ROI 与按钮颜色。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        battle = self.hub.battle
        now = time.time()
        if now < battle.press_to_fight_suppressed_until:
            return None
        if battle.frozen_press_frame is not None:
            # 不阻塞其余识别器，也不刷新托管进度。画面一变就按原逻辑重新识别。
            if (now < battle.press_to_fight_suppressed_until+150
                    and np.array_equal(argv.image,battle.frozen_press_frame)):
                return None
            battle.frozen_press_frame = None
        box = find_press_to_fight_button(context, argv.image)
        if box is None:
            return None
        return CustomRecognition.AnalyzeResult(
            box=box,
            detail={
                "center": [box[0] + box[2] // 2, box[1] + box[3] // 2],
                "long_press_ms": self.hub.boss_long_press_ms,
            },
        )


class ResultReco(CustomRecognition):
    def __init__(self, hub=None):
        super().__init__()
        self.hub = hub

    def result_items(self, context, image):
        if self.hub is not None:
            return self.hub.result_text(context, image)
        return run_ocr_items(context, image, roi=RESULT_ROI)


class DefeatScreenReco(ResultReco):
    """战斗意外阵亡/翻车界面识别器。"""

    DEFEAT_KEYWORDS = DEFEAT_WORDS

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        items = self.result_items(context, argv.image)
        for t, box, _ in items:
            if defeat_text(t):
                return CustomRecognition.AnalyzeResult(
                    box=tuple(box),
                    detail={"defeat_text": t},
                )
        return None


class VictoryScreenReco(ResultReco):
    """战斗结算页识别器。

    普通怪显示「胜利!」、门之守护者与头目显示「击倒头目！」、爆稀有装备/升级时标题变为「已获苦难装备！」等，
    但所有战斗胜利结算页均带有专属「获得战利品」区域与底部绿色「继续」按钮。
    """

    VICTORY_KEYWORDS = VICTORY_WORDS
    LOOT_KEYWORDS = ("获得战利品", "战利品", "继续")

    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg):
        items = self.result_items(context, argv.image)
        joined = compact("".join(t for t, _, _ in items))
        if defeat_text(joined) or any(k in joined for k in (ROOM_WORD, COMPLETE_WORD, DAILY_REWARD_TITLE)):
            return None
        has_loot_header = "获得战利品" in joined
        has_vic_title = any(k in joined for k in self.VICTORY_KEYWORDS)
        if not has_loot_header and not has_vic_title:
            return None

        btm_items = run_ocr_items(context, argv.image, roi=BUTTONS["continue"][1])
        btm_joined = " ".join(t for t, _, _ in btm_items)
        has_continue = "继续" in btm_joined or "继续" in joined

        if has_loot_header and (has_vic_title or has_continue):
            return CustomRecognition.AnalyzeResult(
                box=(160, 60, 400, 380),
                detail={"victory_text": joined[:60]},
            )
        if has_vic_title and (any(k in joined for k in self.LOOT_KEYWORDS) or has_continue):
            return CustomRecognition.AnalyzeResult(
                box=(160, 60, 400, 380),
                detail={"victory_text": joined[:60]},
            )
        return None


class PressToFightConfirmAct(CustomAction):
    """通用「长按进入战斗」确认页动作：红色最终头目与绿色门之守护者共用同一套 1650ms 长按流程。

    逃跑重进后再次弹出该确认页时同样由本动作自动长按进战，进入后立即做一次开局召唤物红血条初检。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        box: Optional[tuple[int, int, int, int]] = None
        if argv.box and argv.box.w > 0:
            box = (int(argv.box.x), int(argv.box.y), int(argv.box.w), int(argv.box.h))
        img_pre = ensure_720p(ctrl.post_screencap().wait().get())

        # 长按其实已经生效、只是技能栏还没渲染时，绝不再补按：009 run2 第 5 层就在这里连按 42 次
        if is_active_combat_command_panel(
            img_pre, run_ocr_items(context, img_pre, roi=(20, 885, 680, 390)), self.hub.templates_dir
        ):
            print("[PressToFight] 画面已是战斗指令面板（长按已生效），跳过重复长按，连击计数清零。")
            self.hub.battle.press_to_fight_not_ready_streak = 0
            return True

        if self.hub.floor.required_guard:
            from custom.regular import confirmed_guard
            read = lambda im: run_ocr_items(context, im, roi=(0, 0, 720, 1280))
            if not confirmed_guard(read(img_pre)):
                return unknown_modal(self.hub, img_pre, read, "未确认守卫挡住出口，取消进战")
            print("[PressToFight] 已核对必须击败的出口守卫")
        if box is None:
            box = find_press_to_fight_button(context, img_pre)
        if box is None:
            print("[PressToFight] 当前画面未检出「长按进入战斗」按钮，放弃本次确认。")
            return False

        px = box[0] + box[2] // 2
        py = box[1] + box[3] // 2
        lp_ms = max(1600, self.hub.boss_long_press_ms)
        self.hub.on_battle_escaped()
        if self.hub.session.is_live:
            if self.hub.floor.last_floor_num == self.hub.floor.total_floors:
                save_image_unicode(
                    self.hub.project_root / "logs" / "smoke" / "live_floor12_boss_confirm.png",
                    img_pre,
                )
        print(f"[PressToFight] 通用确认页：长按「长按进入战斗」({px}, {py}) {lp_ms}ms...")
        ctrl_long_press(ctrl, px, py, lp_ms)
        # 事件短轮询等技能栏就绪；召唤物只由 SummonCountReco 做唯一一次权威检测，此处不重复数血条
        t_wait = time.time()
        ready, entry_img = wait_for_combat_panel(
            context, ctrl, self.hub, max_wait=self.hub.press_to_fight_wait_s
        )
        waited = time.time() - t_wait
        self.hub.add_wait("进战等待", waited)
        if self.hub.session.is_live:
            dbg = self.hub.project_root / "logs" / "smoke" / "live_press_to_fight_entry.png"
            save_image_unicode(dbg, entry_img)
            print(
                f"[PressToFight] 已长按进战，技能栏就绪={ready} "
                f"(等待 {waited:.2f}s, 上限 {self.hub.press_to_fight_wait_s:.1f}s)，"
                f"召唤物检测交由战斗首回合唯一权威检测；入场截图={dbg}"
            )

        if ready:
            if self.hub.battle.press_to_fight_not_ready_streak:
                print(
                    f"[PressToFight] 第 {self.hub.battle.press_to_fight_not_ready_streak} 次重试后"
                    f"技能栏就绪，连击计数清零。"
                )
            self.hub.battle.press_to_fight_not_ready_streak = 0
            return True

        self.hub.battle.press_to_fight_not_ready_streak += 1
        tries = self.hub.battle.press_to_fight_not_ready_streak
        if tries < PRESS_TO_FIGHT_MAX_NOT_READY:
            print(
                f"[PressToFight] 第 {tries}/{PRESS_TO_FIGHT_MAX_NOT_READY} 次长按后技能栏仍未就绪，继续重试..."
            )
            return True

        # 达到上限：立刻中止长按，交回房间重新扫描标签/重定位，绝不再连按
        if self.hub.session.is_live:
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "live_press_to_fight_abort.png",
                entry_img,
            )
        suppress_sec = self.hub.battle.press_to_fight_suppress_sec
        self.hub.battle.press_to_fight_suppressed_until = time.time() + suppress_sec
        self.hub.battle.frozen_press_frame = frozen_press_frame(img_pre,entry_img,px,py)
        if self.hub.battle.frozen_press_frame is not None:
            print("[PressToFight] 进战条停在同一位置，画面不变时额外暂停长按，最长 150 秒")
        self.hub.battle.press_to_fight_suppress_sec = min(60.0, suppress_sec * 2)
        self.hub.battle.press_to_fight_not_ready_streak = 0
        self.hub.floor.relocalize_pending = True
        self.hub.floor.post_battle_check_pending = False
        print(
            f"[PressToFight][熔断] 连续 {PRESS_TO_FIGHT_MAX_NOT_READY} 次长按后技能栏仍未就绪，"
            f"中止长按并在 {suppress_sec:.0f}s 内不再识别确认页，"
            "退回房间重新扫描标签/重定位（009 run2 第 5 层曾在此连按 42 次白等 103s）。"
        )
        return True


class CombatRerollEscapeAct(CustomAction):
    """阶段 6：开局召唤物 < 3 时点击「逃跑」重随，并确认真正退回纪念碑房间（防止逃跑检定未过留在原战斗连耗重随次数）。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def on_escaped_back_to_room(self) -> None:
        """SPEED-3：逃跑退回同一地块准备重进同一只怪时，跳过小地图重定位计数器清零。"""
        self.hub.floor.relocalize_pending = False
        self.hub.floor.steps_since_battle = 0
        self.hub.floor.navigator.blocked_streak = 0
        print("[Combat] 逃跑重进同一目标：跳过小地图重定位，直接重新点击怪物标签进战。")

    def _click_escape(self, context: Context, ctrl: Controller, x: int, y: int) -> None:
        """点击「逃跑」；若弹出「逃离战斗 / 你确定要从战斗中逃跑吗？」确认框，则点右下「确认」真正退出战斗。"""
        ctrl.post_click(x, y).wait()
        if not self.hub.session.is_live:
            return
        def confirm(img):
            nonlocal point
            items = run_ocr_items(context, img, roi=(65, 240, 590, 690))
            if not any("逃离战斗" in t or "逃跑" in t for t, _, _ in items):
                return False
            for t, b, _ in items:
                if b[1] > 520 and t.strip() in ("确认", "确定", "是"):
                    point = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                    return True
            return False

        point = None
        found, img = wait_until(ctrl, self.hub, confirm, max_wait=1.2, interval=0.1)
        if not found or self.hub.should_stop():
            return
        cx, cy = point
        print(f"[Combat] 弹出「逃离战斗」二次确认框，点击「确认」({cx}, {cy})...")
        save_image_unicode(
            self.hub.project_root / "logs" / "smoke" / "live_escape_confirm_modal.png",
            img,
        )
        ctrl.post_click(cx, cy).wait()

    def _is_back_in_monument_room(self, context: Context, image: np.ndarray) -> bool:
        img = ensure_720p(image)
        tpl_leave = imread_utf8(self.hub.templates_dir / "btn_leave_room.png")
        if tpl_leave is not None:
            _, lv_v, _, _ = cv2.minMaxLoc(
                cv2.matchTemplate(img[95:210, 5:110], tpl_leave, cv2.TM_CCOEFF_NORMED)
            )
            if lv_v >= 0.72:
                return True
        top_items = run_ocr_items(context, img, roi=(15, 25, 520, 180))
        return parse_room_floor([t for t, _, _ in top_items]) is not None

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        self.hub.battle.reroll_count += 1
        self.hub.on_battle_escaped()

        ex, ey = 190, 1205
        if argv.box and argv.box.w > 0:
            ex = int(argv.box.x + argv.box.w / 2)
            ey = int(argv.box.y + argv.box.h / 2)

        print(
            f"[Combat] 开局召唤物不足 (<{self.hub.min_summons})，"
            f"执行第 {self.hub.battle.reroll_count}/{self.hub.max_rerolls} 次「逃跑」重随 ({ex}, {ey})！"
        )
        self._click_escape(context, ctrl, ex, ey)

        # 离线 MockController 单测仅注入单帧图像，点击一次即完成断言
        if not self.hub.session.is_live:
            time.sleep(0.2)
            return True

        # 实机必须等待并确认真正退出战斗回到纪念碑房间；若本回合逃跑检定失败仍在战斗中，自动补点「逃跑」
        flee_retries = 0
        for tick in range(12):
            if not self.hub.sleep(0.65):
                return False
            chk = ensure_720p(ctrl.post_screencap().wait().get())
            if self._is_back_in_monument_room(context, chk):
                print(
                    f"[Combat] 已确认成功脱离战斗退回纪念碑房间 "
                    f"(累计重随 {self.hub.battle.reroll_count}/{self.hub.max_rerolls})，即将重新点怪进战！"
                )
                self.on_escaped_back_to_room()
                return True

            # 检查是否因本回合逃跑失败（怪物行动结束）再次回到战斗 6 格指令面板
            if tick >= 2 and flee_retries < 4:
                btns = run_ocr_items(context, chk, roi=(20, 885, 680, 390))
                if is_active_combat_command_panel(chk, btns, self.hub.templates_dir):
                    flee_retries += 1
                    rx, ry = ex, ey
                    for t, b, _ in btns:
                        if "逃跑" in t:
                            rx, ry = int(b[0] + b[2] / 2), int(b[1] + b[3] / 2)
                            break
                    print(
                        f"[Combat] 本回合游戏内逃跑检定未过（仍在原战斗中），补点「逃跑」({rx},{ry}) [补试 {flee_retries}/4]..."
                    )
                    self._click_escape(context, ctrl, rx, ry)

        last_chk = ensure_720p(ctrl.post_screencap().wait().get())
        return self._is_back_in_monument_room(context, last_chk)


@lru_cache(maxsize=1)
def damaging_statuses():
    return tuple(load_mode(Path(__file__).resolve().parents[1], LOCAL_RAID)["damage_statuses"])


def monument_damage(frame, read):
    # 召唤物状态和敌人战报不属于玩家。沿用本地副本的玩家状态列及图标核对。
    statuses = damaging_statuses()
    reason = frame.damage(statuses)
    if reason in ("", "状态栏不明"):
        frame.refine_status(read)
        reason = frame.damage(statuses)
    return reason if reason != "状态栏不明" else ""


class CombatCastFortressAct(CustomAction):
    """阶段 6：召唤物 >= 3 后稳定点击技能「堡垒 III」。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def _protect(self, context, ctrl):
        """返回 None 才允许施放堡垒。灰色指令、未确认背包均不盲点。"""
        hub = self.hub
        image = ensure_720p(ctrl.post_screencap().wait().get())
        if np.count_nonzero(image[1070:1130,466:598].min(2)>220) <= 60:
            return hub.sleep(.12)
        read = lambda im: run_ocr_items(context,im)
        frame = Frame(image,read(image))
        if not is_active_combat_command_panel(image,frame.items,hub.templates_dir):
            return True
        reason = monument_damage(frame,read)
        battle = hub.battle
        if not reason:
            battle.last_potion = None
            battle.unchanged_potions = 0
            return None
        signature = (reason,frame.number(699),frame.number(726),frame.boss_health(),*frame.potion_turns(reason))
        unchanged = same_potion_state(battle.last_potion,signature)
        if unchanged and battle.unchanged_potions >= 4:
            hub.mark_fatal("连续四次小蓝瓶后状态、生命、魔力和敌方血量未变，停止消耗")
            return False
        pt = frame.potion(quick=True)
        if not pt:
            items = frame.at("物品",(380,1130,690,1260),True)
            if hub.should_stop():
                return False
            if not items:
                return hub.sleep(.15)
            ctrl.post_click(*items).wait()
            if not hub.sleep(.36):
                return False
            def bag(im):
                f = Frame(im,read(im))
                if (is_active_combat_command_panel(im,f.items,hub.templates_dir)
                        or any(k in f.text for k in ("购买","支付","商店","花费","复活"))):
                    return None
                return f if any(k in f.text for k in ("药水","药剂","秘药","蘑菇")) else None
            def visible(im):
                f = bag(im)
                pos = f.potion() if f else None
                return pos if pos and pos[1] < 1235 else None
            opened,im = wait_until(ctrl,hub,bag,max_wait=3)
            pt = visible(im) if opened else None
            if opened and not pt and hub.sleep(.35):
                im = ctrl.post_screencap().wait().get()
                pt = visible(im)
                if not pt and bag(im) and not hub.should_stop():
                    ctrl.post_swipe(320,1020,320,330,380).wait()
                    if hub.sleep(.7):
                        found,im = wait_until(ctrl,hub,visible,max_wait=3)
                        pt = visible(im) if found else None
            if not pt:
                if not hub.should_stop():
                    save_image_unicode(hub.project_root/"logs/smoke/monument_items.png",im)
                    hub.mark_fatal("普通碑掉血状态下未能同时确认小魔力药水名称和蓝瓶，停止操作")
                return False
        if hub.should_stop():
            return False
        battle.unchanged_potions = battle.unchanged_potions+1 if unchanged else 1
        battle.last_potion = signature
        print(f"[Combat] 普通碑玩家{reason}，优先小魔力药水 {pt}，本回合不放堡垒")
        ctrl.post_click(*pt).wait()
        return hub.sleep(.7)

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        self.hub.battle.in_battle_verified = True
        if self.hub.regular_policy:
            protected = self._protect(context,ctrl)
            if protected is not None:
                return protected
            if self.hub.should_stop():
                return False
        fx = int(self.hub.skill_fallback_roi[0] + self.hub.skill_fallback_roi[2] / 2)
        fy = int(self.hub.skill_fallback_roi[1] + self.hub.skill_fallback_roi[3] / 2)
        if argv.box and argv.box.w > 0:
            fx = int(argv.box.x + argv.box.w / 2)
            fy = int(argv.box.y + argv.box.h / 2)

        ctrl.post_click(fx, fy).wait()
        # 短轮询等本次施法结算（指令面板消失或画面静止）再交回主循环，替代固定 0.95s 死等
        wait_until(
            ctrl,
            self.hub,
            lambda im: not is_active_combat_command_panel(
                im, run_ocr_items(context, im, roi=(20, 885, 680, 390)), self.hub.templates_dir
            ),
            max_wait=1.2,
            interval=0.15,
        )
        return True


def gear_continue(frame, title):
    """苦难装备页触点会盖住继续文字，只在明确的装备结算页寻找唯一绿色宽按钮。"""
    if ("已获苦难装备" not in title or defeat_text(title)
            or any(w in title for w in (ROOM_WORD, COMPLETE_WORD, DAILY_REWARD_TITLE, "复活"))):
        return None
    x, y, w, h = BUTTONS["continue"][1]
    crop = frame[y:y+h, x:x+w]
    b, g, r = cv2.split(crop.astype(np.int16))
    mask = ((g > 83) & (g-r > 15) & (g-b > 14) & (abs(r-b) < 28)).astype(np.uint8)
    _, _, boxes, _ = cv2.connectedComponentsWithStats(mask)
    centers = [(x+u+width//2, y+v+height//2) for u,v,width,height,area in boxes[1:]
               if 318 <= width <= 475 and 66 <= height <= 124 and area > width*height*.78
               and abs(u+width//2-w//2) < 40]
    return tuple(map(int, centers[0])) if len(centers) == 1 else None


class CombatVictoryContinueAct(CustomAction):
    """阶段 6：战斗「胜利!」后重置重随计数并点击底部绿色「继续」。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        self.hub.reset_battle_state()
        img = ensure_720p(ctrl.post_screencap().wait().get())

        # 胜利页可能在识别和动作之间自行消失。只对同一帧确认过的按钮执行点击。
        pt = None

        def resolved(frame):
            nonlocal pt
            title = compact("".join(t for t, _, _ in self.hub.result_text(context, frame)))
            if defeat_text(title) or ROOM_WORD in title or COMPLETE_WORD in title:
                return True
            # 只撤销过期点击，不据此判层或记通关。11 常被识成 H，判层留给楼层护栏。
            if has_leave_room_button(frame, self.hub.templates_dir) and any(
                detect_dpad_passable(frame, self.hub.templates_dir).values()
            ):
                return True
            if DAILY_REWARD_TITLE in title or not any(
                word in title for word in (*VICTORY_WORDS, "获得战利品")
            ):
                return False
            items = run_ocr_items(context, frame, roi=BUTTONS["continue"][1])
            pt = button_point("continue", items, frame, self.hub.templates_dir) or gear_continue(frame, title)
            return pt is not None

        found, img = wait_until(ctrl, self.hub, resolved, max_wait=5, interval=0.18, first_frame=img)
        if self.hub.should_stop():
            return False
        if not found:
            return unknown_modal(self.hub, img, lambda frame: run_ocr_items(context, frame), "胜利页未找到继续")
        if self.hub.floor.required_guard:
            self.hub.floor.exit_unlocked = True
            self.hub.floor.required_guard = False
        self.hub.floor.relocalize_pending = True
        self.hub.floor.navigator.recent_step_frames.clear()
        self.hub.floor.prev_step_frame = None
        self.hub.floor.prev_step_dir = None
        if pt is None:
            print("[Combat] 胜利页已切换，取消点击，重新识别当前房间或结算页。")
            return True
        cx, cy = pt
        print(f"[Combat] 战斗胜利！点击绿色「继续」({cx}, {cy})。")
        ctrl.post_click(cx, cy).wait()
        # 短轮询等战利品页关闭回到房间，替代固定 0.95s 死等
        def dismissed(frame):
            text = " ".join(t for t, _, _ in self.hub.result_text(context, frame))
            return not any(k in text for k in VictoryScreenReco.VICTORY_KEYWORDS)

        gone, _ = wait_until(
            ctrl,
            self.hub,
            dismissed,
            max_wait=6,
            interval=0.15,
        )
        if gone and self.hub.session.is_live:
            pulse("战斗胜利结算已关闭")
        return True


class CombatDefeatSkipAct(CustomAction):
    """阶段 6：翻车阵亡处理——标记当前纪念碑本轮跳过，安全退回大地图切换下一座。"""

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        hub = self.hub
        name = hub.state.round_state.get("current_monument")
        read = lambda frame: run_ocr_items(context, frame, roi=(0, 0, 720, 1280))
        # 两个相继出现的结算页都可能有“继续”。只在本帧有战败证据时操作。
        img = ensure_720p(ctrl.post_screencap().wait().get())
        # 动画等待与实际点击分别计数。刚回到碑门前时地图可见，底部按钮可能仍没出现。
        deadline = time.monotonic() + 14
        clicks = 0
        last_button = None
        last_click = 0.0
        while time.monotonic() < deadline:
            if hub.should_stop():
                return False
            items = read(img)
            text = compact("".join(t for t, _, _ in items))
            if not defeat_text(text):
                if is_clean_overworld_image(img, hub.templates_dir):
                    break
                if clicks and has_leave_room_button(img, hub.templates_dir) and "房间" in text and "继续" not in text:
                    if exit_monument_room(ctrl, hub, ocr_items=read):
                        img = ensure_720p(ctrl.post_screencap().wait().get())
                        break
                    return unknown_modal(hub, img, read, "战败退塔失败")
                if hub.sleep(0.32):
                    img = ensure_720p(ctrl.post_screencap().wait().get())
                    continue
                return False
            point = button_point("defeat", items, img, hub.templates_dir)
            if not point or "复活" in text:
                return unknown_modal(hub, img, read, "战败页没有安全的继续按钮")
            if clicks >= 4:
                break
            if last_button and abs(last_button[1]-point[1]) < 35 and time.monotonic()-last_click < 2:
                if not hub.sleep(.32):
                    return False
                img = ensure_720p(ctrl.post_screencap().wait().get())
                continue
            if hub.session.is_live:
                imwrite_utf8(hub.project_root / "logs" / "smoke" / f"defeat_step_{clicks}.png", img)
            clicks += 1
            last_button, last_click = point, time.monotonic()
            print(f"[Defeat] {name or '未知纪念碑'} 战败，点击继续 {point}，第 {clicks} 次")
            ctrl.post_click(*point).wait()
            if not hub.sleep(0.75):
                return False
            img = ensure_720p(ctrl.post_screencap().wait().get())
        if not is_clean_overworld_image(img, hub.templates_dir) or defeat_text("".join(t for t, _, _ in read(img))):
            return unknown_modal(hub, img, read, "战败后未能确认大地图")
        if name:
            hub.state.mark_monument_failed(name)
        hub.session.defeated = name or "未知纪念碑"
        if hub.session.is_live:
            pulse("战败已回图")
        hub.forget_floor_context()
        print(f"[Defeat] 已确认大地图，{name or '未记录碑名，不猜测'}，继续检查剩余槽位。")
        return True

"""活动卡定位、进碑和计时。"""
from __future__ import annotations
from custom.modals import button_point
from custom.monument_guard import GuardError, MonumentGuard
from custom.rules import CARD_ENTER_ROI, CARD_TITLE_ROI, CARD_ABOVE_ENTER, DOUBLE_CARD_COLOR_ROI

import cv2
import numpy as np
import time
from maa.context import Context
from maa.controller import Controller
from maa.custom_action import CustomAction
from typing import Optional
from custom.runtime import RuntimeHub, ctrl_long_press, run_ocr_items
from custom.screen_state import exit_monument_room_or_abort, find_close_x_button, is_wrong_monument_mode
from custom.vision_utils import ensure_720p, imwrite_utf8, parse_room_floor, save_image_unicode


# 双选项面板开启失败（如误进 13 层普通模式）后重试时，卡片落点下移的像素数
CARD_SELECT_RETRY_OFFSET_PX: int = 90


def apply_card_select_offset(card_y: int, attempt: int = 0, offset_px: int = 0) -> int:
    """双选项面板卡片落点：基准 y + 轮次微移 + 失败重试下移，并钳制在 [740, 990]。

    上限从 950 放到 990：开启失败最常见的原因是落点压在「默认模式」那张上面，
    090 重试下移需要真正落到更矮面板的活动卡上。
    """
    return min(990, max(740, int(card_y) + int(attempt) * 30 + int(offset_px)))


# v1.1.3 进门双选项「下卡」定位：固定回退点 (408, 880) 在面板整体下移 84px 的以斯拉排版里
# 会压进上卡（大纪念碑·默认模式），直接把人送进 13 层普通模式。改成两种实景证据优先、写死坐标退场。
LOWER_CARD_TEXT_KEYWORDS: tuple[str, ...] = ("SCRUUG", "FROSTFALLEN", "CHAPTER")


LOWER_CARD_TEXT_ROI = CARD_TITLE_ROI
ENTER_BTN_ROI = CARD_ENTER_ROI
LOWER_CARD_ABOVE_ENTER_BTN_PX = CARD_ABOVE_ENTER


LOWER_CARD_CLICK_X: int = 408


LOWER_CARD_Y_MIN: int = 430


LOWER_CARD_Y_MAX: int = 1160


# v1.1.4：ClickMonumentFloatingTag 的 post_delay 只有 300ms，弹窗顶部「大纪念碑」刚画出来
# 就会触发进门动作，此时下半截活动卡与「长按进入」还没渲染。这里等弹窗内容就绪再定位。
MODAL_READY_TIMEOUT_S: float = 2.5


MODAL_READY_POLL_S: float = 0.35


MODAL_READY_SETTLE_S: float = 0.25


def is_resume_button_text(text: str) -> bool:
    """是否为单卡「大纪念碑」面板的「继续」按钮文案（排除「继续旅程」）。"""
    txt = str(text or "").strip().replace(" ", "")
    return txt in ("继续", "继续进入") or (len(txt) <= 4 and txt.endswith("继续") and "旅程" not in txt)


def texts_hint_modal_ready(texts: list[str]) -> bool:
    """纯文本判定：进门弹窗是否已渲染出可用元素（只有标题「大纪念碑」不算就绪）。"""
    if any("默认模式" in t for t in texts):
        return True
    if any("长按进入" in t.replace(" ", "") for t in texts):
        return True
    return any(is_resume_button_text(t) for t in texts)


def find_lower_card_text_point(
    items: list[tuple[str, list[int], float]]
) -> Optional[tuple[int, int]]:
    """OCR 命中下方活动卡文案（SCRUUG / FROSTFALLEN / CHAPTER）时返回该行中心点。

    只认全大写标题行——实机卡名是「MONUMENT OF SCRUUG」「FROSTFALLEN: CHAPTER 7」这种排版，
    而卡内正文「Scruug has filled this monument…」含小写且只是叙述，点它等于盲点；
    多行命中时取最下面那行（下卡排在上卡之下），避免又落回上卡。
    """
    best: Optional[list[int]] = None
    best_cy = -1
    for t, b, _ in items:
        if not any(k in t.replace(" ", "").upper() for k in LOWER_CARD_TEXT_KEYWORDS):
            continue
        if any(ch.islower() for ch in t):
            continue
        cy = int(b[1] + b[3] / 2)
        if not (LOWER_CARD_Y_MIN <= cy <= LOWER_CARD_Y_MAX):
            continue
        if cy > best_cy:
            best, best_cy = b, cy
    if best is None:
        return None
    return (int(best[0] + best[2] / 2), int(best[1] + best[3] / 2))


def find_enter_button_point(items: list[tuple[str, list[int], float]]) -> Optional[tuple[int, int]]:
    """OCR 命中粉色「长按进入」按钮时返回按钮中心（不含战斗确认页的「长按进入战斗」）。"""
    for t, b, _ in items:
        txt = t.replace(" ", "")
        if "长按" in txt and "战斗" not in txt:
            return (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
    return None


def regular_controls(items):
    """实机单卡的钥匙与长按同一行。双卡只认默认模式文字，不从下卡猜偏移。"""
    words = [(t.replace(" ", ""), int(x+w/2), int(y+h/2))
             for t,(x,y,w,h),_ in items]
    if not any("大纪念碑" in t for t,_,_ in words):
        return None, None
    card = next(((x,y) for t,x,y in words if "默认模式" in t and 250 < y < 960), None)
    btn = next(((x,y) for t,x,y in words if t=="长按进入" and 320<x<700 and 470<y<1165), None)
    if not btn:
        return card, None
    if card and card[1] < btn[1]:
        return card, btn
    # 只凭正文里的「活动」无法区分单双卡。
    if (not card and not find_lower_card_text_point(items)
            and any("攻略奖励" in t for t,_,_ in words)
            and any("钥匙" in t and x<btn[0] and abs(y-btn[1])<45 for t,x,y in words)
            and btn[1] < 920):
        return None, btn
    return None, None


class SelectEventCardAndOpenAct(CustomAction):
    """阶段 1：在双选项界面按相对锚点定位选中下方活动卡片（不依赖黄框颜色、不写死活动名），
    并在全宽底部区域 (y=830..1160) 动态定位粉色「长按进入」按钮（兼容多行祝福偏移与免费/耗钥匙排版）。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def find_resume_button(self, context: Context, image: np.ndarray) -> Optional[tuple[int, int]]:
        """单卡「大纪念碑」面板的粉色「继续」按钮中心；找不到返回 None。

        该面板在碑的刷新窗口没走完时出现（无「长按进入」），按钮在屏幕中下部。
        """
        for t, b, _ in run_ocr_items(context, ensure_720p(image), roi=(100, 560, 605, 480)):
            if is_resume_button_text(t):
                return (int(b[0] + b[2] / 2), int(b[1] + b[3] / 2))
        return None

    def _modal_ready(self, img: np.ndarray, items: list[tuple[str, list[int], float]]) -> bool:
        """弹窗当前帧是否已渲染就绪：下卡文案 /「默认模式」/「长按进入」/ 粉色按钮 /「继续」任一出现即可。"""
        if find_lower_card_text_point(items) is not None:
            return True
        if texts_hint_modal_ready([t for t, _, _ in items]):
            return True
        return self.find_pink_enter_button(img) is not None

    def _await_modal_ready(self, context: Context, ctrl: Controller) -> Optional[np.ndarray]:
        """等进门弹窗渲染完成，返回就绪后的稳定帧；超时/停机返回 None。

        实机 20:30:30 索尔、20:30:31 狄蜜特连续栽的就是这个竞态：弹窗顶部「大纪念碑」
        刚出现就触发本动作，下半截活动卡与「长按进入」还没画出来，v1.1.3 去掉盲点后
        首帧扫不到就直接判失败。现在最多等 MODAL_READY_TIMEOUT_S，每 MODAL_READY_POLL_S
        重截一帧，就绪后再稳 MODAL_READY_SETTLE_S 才正式定位。
        """
        deadline = time.time() + MODAL_READY_TIMEOUT_S
        while True:
            if self.hub.should_stop():
                return None
            img = ensure_720p(ctrl.post_screencap().wait().get())
            items = run_ocr_items(context, img, roi=(0, 0, 720, 1280))
            if self._modal_ready(img, items):
                if not self.hub.sleep(MODAL_READY_SETTLE_S):
                    return None
                return ensure_720p(ctrl.post_screencap().wait().get())
            if time.time() >= deadline:
                self._report_modal_not_ready(img, items)
                return None
            if not self.hub.sleep(MODAL_READY_POLL_S):
                return None

    def _report_modal_not_ready(
        self, img: np.ndarray, items: list[tuple[str, list[int], float]]
    ) -> None:
        """等满超时仍无可用元素：落盘最后一帧并打印该帧全部 OCR 文本（方便以后出现新文案时定位）。"""
        texts = [t for t, _, _ in items]
        shot = self.hub.project_root / "logs" / "smoke" / "live_modal_locate_failed.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        imwrite_utf8(shot, img)
        print(
            f"[OpenMonument] 等 {MODAL_READY_TIMEOUT_S:.1f}s 后进门弹窗仍未渲染出可用元素"
            f"（无下卡文案 /「默认模式」/「长按进入」/「继续」），放弃本次开启；现场截图: {shot}"
        )
        print(f"[OpenMonument] 该帧 OCR 全文 {len(texts)} 条: {texts}")

    def _enter_via_resume_button(
        self, context: Context, ctrl: Controller, img: np.ndarray
    ) -> Optional[bool]:
        """单卡「大纪念碑」面板走粉色「继续」进入。

        返回 True=已进入关卡、False=点完仍停在该面板、None=画面上没有「继续」按钮。
        """
        cont = self.find_resume_button(context, img)
        if cont is None:
            return None
        print(f"[OpenMonument] 单卡「大纪念碑」面板：点击「继续」({cont[0]}, {cont[1]}) 进入...")
        ctrl.post_click(cont[0], cont[1]).wait()
        if not self.hub.sleep(2.6):
            return False
        after = ensure_720p(ctrl.post_screencap().wait().get())
        top_items = run_ocr_items(context, after, roi=(15, 25, 520, 180))
        if parse_room_floor([t for t, _, _ in top_items]) is not None:
            return True
        modal_items = run_ocr_items(context, after, roi=(110, 440, 575, 360))
        still_modal = any(
            ("大纪念碑" in t or "刷新剩余" in t or "默认模式" in t) for t, _, _ in modal_items
        )
        if not still_modal and find_close_x_button(after, self.hub.templates_dir) is None:
            return True
        print("[OpenMonument] 点「继续」后仍停在单卡面板，转下一次尝试。")
        return False

    @staticmethod
    def find_pink_enter_button(image: np.ndarray) -> Optional[tuple[int, int]]:
        """色彩兜底：在底部区域 [830:1165, 130:695] 定位粉红渐变「长按进入」按钮中心。"""
        img = ensure_720p(image)
        x0, y0, width, height = DOUBLE_CARD_COLOR_ROI
        roi = img[y0:y0 + height, x0:x0 + width]
        b = roi[:, :, 0].astype(np.int32)
        g = roi[:, :, 1].astype(np.int32)
        r = roi[:, :, 2].astype(np.int32)
        pink_mask = ((r > 180) & (g >= 55) & (g <= 155) & (b >= 75) & (b <= 190) & ((r - g) >= 45)).astype(
            np.uint8
        ) * 255
        n_cc, _, stats, centroids = cv2.connectedComponentsWithStats(pink_mask)
        best_area = 0
        best_pt: Optional[tuple[int, int]] = None
        for i in range(1, n_cc):
            area = int(stats[i, cv2.CC_STAT_AREA])
            w = int(stats[i, cv2.CC_STAT_WIDTH])
            h = int(stats[i, cv2.CC_STAT_HEIGHT])
            if area >= 1500 and w >= 80 and h >= 35 and area > best_area:
                best_area = area
                best_pt = (int(centroids[i][0]) + x0, int(centroids[i][1]) + y0)
        return best_pt

    def _card_y_from_default_mode_anchor(self, context: Context, img: np.ndarray) -> Optional[int]:
        """「默认模式」锚点下方最近一行文字 +40px 作为卡片中心；锚点下方没有文字就返回 None。"""
        default_desc_y: Optional[int] = None
        below_candidates: list[int] = []
        for t, b, _ in run_ocr_items(context, img, roi=(110, 430, 580, 530)):
            cy = int(b[1] + b[3] / 2)
            if not t.strip():
                continue
            if "默认模式" in t and default_desc_y is None:
                default_desc_y = cy
            else:
                below_candidates.append(cy)
        if default_desc_y is None:
            return None
        below = [cy for cy in below_candidates if cy > default_desc_y + 25]
        return (min(below) + 40) if below else None

    def _compute_lower_card_center(
        self, context: Context, img: np.ndarray, attempt: int = 0
    ) -> Optional[tuple[int, int]]:
        """定位下方第 2 张「活动模式」卡片的点击点；四种手段全部失手时返回 None。

        v1.1.3：实机对比瓦肯与以斯拉的同款双选项面板，「长按进入」分别落在 y=978 与 y=1062
        （以斯拉的面板整体低 84px），旧的固定回退点 880 在以斯拉上刚好压进上卡
        「大纪念碑·以默认模式进入」，把人送进 13 层普通模式。改为只认实景证据：
          1) OCR 直接命中下卡文案（SCRUUG / FROSTFALLEN / CHAPTER）——最可靠；
          2) 用当前画面「长按进入」按钮的实时 y 向上反推 130px，面板整体下移也跟得上；
          3) 「默认模式」锚点下方确有文字时取最近一行再下移 40px；
          4) 都不成立就放弃本次点击（由 run() 关掉弹窗判失败），绝不再退到写死的 880。
        """
        card_y: Optional[int] = None

        by_text = find_lower_card_text_point(
            run_ocr_items(context, img, roi=LOWER_CARD_TEXT_ROI)
        )
        if by_text is not None:
            card_y = by_text[1]
        else:
            if self.find_resume_button(context, img):
                return None
            buttons = run_ocr_items(context, img, roi=ENTER_BTN_ROI)
            btn = button_point("entry", buttons, img, self.hub.templates_dir) or find_enter_button_point(buttons)
            if btn is None:
                btn = self.find_pink_enter_button(img)
            if btn is not None:
                card_y = btn[1] - LOWER_CARD_ABOVE_ENTER_BTN_PX
            else:
                card_y = self._card_y_from_default_mode_anchor(context, img)
        if card_y is None:
            return None

        card_y = apply_card_select_offset(card_y, attempt, self.hub.session.card_select_offset_px)
        card_y = max(LOWER_CARD_Y_MIN, min(LOWER_CARD_Y_MAX, card_y))
        return (LOWER_CARD_CLICK_X, card_y)

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        lp_ms = max(1600, self.hub.open_long_press_ms)
        # v1.1.1：开启新碑前必须清掉上一座碑的楼层记忆（跨碑残留会把新碑第 3 层锁死成 11 层）
        self.hub.begin_monument()

        for attempt in range(2):
            if self.hub.should_stop():
                return False
            # 弹窗动画可能还没播完（顶部「大纪念碑」刚出现、下半截没渲染），先等就绪再定位
            img0 = self._await_modal_ready(context, ctrl)
            if img0 is None:
                if self.hub.should_stop():
                    return False
                break
            controls = run_ocr_items(context, img0, roi=(0, 0, 720, 1280))
            upper, regular = regular_controls(controls)
            if self.hub.entry_card == "default_upper":
                if upper:
                    ctrl.post_click(*upper).wait()
                    if not self.hub.sleep(.65):
                        return False
                    img = ensure_720p(ctrl.post_screencap().wait().get())
                    chosen, regular = regular_controls(run_ocr_items(context,img,roi=(0,0,720,1280)))
                    if not chosen:
                        break
                if regular:
                    print(f"[OpenMonument] 普通纪念碑，核对入口后长按 {regular}")
                    ctrl_long_press(ctrl, *regular, lp_ms)
                    return self.hub.sleep(2.6)
                if self._enter_via_resume_button(context, ctrl, img0):
                    return True
                print("[OpenMonument] 未确认普通碑入口，取消长按")
                break
            if regular and not upper:
                print("[OpenMonument] 当前仅有普通碑入口，请选择 13 层普通纪念碑")
                break
            card_pt = self._compute_lower_card_center(context, img0, attempt)
            if card_pt is None:
                # 定位不到下卡有两种可能：单卡「大纪念碑」面板（本来就没有两张卡），
                # 或画面根本不在进门弹窗。前者走「继续」进入，后者绝不盲点固定坐标。
                entered = self._enter_via_resume_button(context, ctrl, img0)
                if entered is True:
                    return True
                if entered is False:
                    continue
                print(
                    "[OpenMonument] 定位不到下方活动卡（无活动卡文案、无「长按进入」、也无「继续」），"
                    "不再盲点固定坐标，放弃本次开启。"
                )
                break
            card_x, card_y = card_pt
            print(f"[OpenMonument] 点击选中下方活动卡片 ({card_x}, {card_y}) [attempt={attempt + 1}]...")
            ctrl.post_click(card_x, card_y).wait()
            if not self.hub.sleep(0.65):
                return False

            # 先识别文字，再以按钮模板及粉色轮廓降级。
            img = ensure_720p(ctrl.post_screencap().wait().get())
            # 调试截图只在实机跑时落盘：离线单测喂的是固定样本，写回 logs/smoke 会把样本本身覆盖掉
            if self.hub.session.is_live:
                smoke_dir = self.hub.project_root / "logs" / "smoke"
                smoke_dir.mkdir(parents=True, exist_ok=True)
                imwrite_utf8(smoke_dir / "live_modal_card_selected.png", img)
            items = run_ocr_items(context, img, roi=ENTER_BTN_ROI)
            point = button_point("entry", items, img, self.hub.templates_dir) or find_enter_button_point(items)
            if not point and not self.find_resume_button(context, img):
                point = self.find_pink_enter_button(img)
            btn_x, btn_y = point or (None, None)
            if btn_x is None or btn_y is None:
                # 变体 B：单卡「大纪念碑 <碑名> … 刷新剩余时间」面板用粉色「继续」进入。
                # 该变体在碑的刷新窗口没走完时出现（实测 18:02 狄蜜特：无长按进入按钮，
                # 只有「继续」，旧逻辑会对着空白处连按两次长按然后判失败）。
                entered = self._enter_via_resume_button(context, ctrl, img)
                if entered is True:
                    return True
                if entered is False:
                    continue
                print("[OpenMonument] 找不到长按进入按钮，取消本次长按。")
                break

            print(f"[OpenMonument] 对「长按进入」({btn_x}, {btn_y}) 执行长按 {lp_ms}ms...")
            ctrl_long_press(ctrl, btn_x, btn_y, lp_ms)
            # 实测进塔后房间标题要 ~2s 才渲染出来，1.6s 会误判「没进去」而多按一轮
            if not self.hub.sleep(2.6):
                return False

            # 检查是否已经成功离开双选项弹窗（进入房间加载或已出现房间 1 OF 12）
            after = ensure_720p(ctrl.post_screencap().wait().get())
            top_items = run_ocr_items(context, after, roi=(15, 25, 520, 180))
            if parse_room_floor([t for t, _, _ in top_items]) is not None:
                return True
            modal_items = run_ocr_items(context, after, roi=(110, 440, 575, 360))
            still_in_modal = any(("默认模式" in t or "大纪念碑" in t) for t, _, _ in modal_items)
            if not still_in_modal and find_close_x_button(after, self.hub.templates_dir) is None:
                return True

        # 两次尝试仍停留在进门弹窗（如无钥匙或服务器冷却未完），主动点底部 X 退回干净大地图！
        after = ensure_720p(ctrl.post_screencap().wait().get())
        close_pt = find_close_x_button(after, self.hub.templates_dir)
        if close_pt is None:
            return False
        print(
            f"[OpenMonument] 警告：两次尝试后仍停留在进门弹窗（可能无钥匙或服务器冷却未到），"
            f"主动点击关闭按钮 {close_pt} 退回大地图！"
        )
        ctrl.post_click(close_pt[0], close_pt[1]).wait()
        self.hub.sleep(0.85)
        return False


class RecordTimerAndLeaveAct(CustomAction):
    """阶段 1：进碑后立即保存开启时间，退出后从详情核对实际冷却，
    不选四路直接点左上「离开」。
    """

    def __init__(self, hub: RuntimeHub) -> None:
        super().__init__()
        self.hub = hub

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if self.hub.should_stop():
            return False
        ctrl = context.tasker.controller
        m_name = self.hub.session.target_monument_to_open or self.hub.state.round_state.get("current_monument")

        # ITEM-008 进图后的模式校验：活动纪念碑固定 12 层，普通纪念碑 13 层。
        # 若这一步进了 >12 层的房间，说明双选项选到了「大纪念碑·以默认模式进入」，立即退塔并判本次开启失败，
        # 绝不在普通模式里耗一整轮（007 轮次 3 就因此在瓦肯 13 层里空转了两小时）。
        if is_wrong_monument_mode(self.hub.floor.total_floors, self.hub.expected_floors):
            print(
                f"[ModeCheck] 进入的纪念碑层数不符（房间 {self.hub.floor.last_floor_num} OF {self.hub.floor.total_floors}，"
                f"本模式应为 {self.hub.expected_floors} 层）→ 立即退塔，本次开启判失败并换下一座。"
            )
            save_image_unicode(
                self.hub.project_root / "logs" / "smoke" / "wrong_mode_entered.png",
                ensure_720p(ctrl.post_screencap().wait().get()),
            )
            exit_monument_room_or_abort(
                ctrl,
                self.hub,
                ocr_items=lambda im: run_ocr_items(context, im, roi=(0, 0, 720, 1280)),
            )
            if m_name:
                self.hub.state.mark_monument_failed(m_name)
            self.hub.forget_floor_context()
            return False

        if m_name:
            ts = self.hub.state.record_monument_opened(m_name)
            print(
                f"[Timer] {m_name} 已确认开启（房间 {self.hub.floor.last_floor_num or 1} OF {self.hub.floor.total_floors}），"
                f"已记录开启时间，退回地图后检查刷新时间 (ts={int(ts)})"
            )
        smoke_dir = self.hub.project_root / "logs" / "smoke"
        smoke_dir.mkdir(parents=True, exist_ok=True)
        imwrite_utf8(
            smoke_dir / "live_room1_entered.png",
            ensure_720p(ctrl.post_screencap().wait().get()),
        )

        left = exit_monument_room_or_abort(
            ctrl, self.hub, ocr_items=lambda im: run_ocr_items(context, im, roi=(0, 300, 720, 620))
        )
        if left and m_name and self.hub.session.is_live:
            try:
                MonumentGuard(ctrl, self.hub, lambda im: run_ocr_items(
                    context, im, roi=(0, 0, 720, 1280))).sync_door_timer(m_name)
            except GuardError as exc:
                self.hub.mark_fatal(str(exc))
                return False
        return left

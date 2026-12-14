"""跨模块的玩法默认值和保护阈值。"""
from __future__ import annotations



# 活动纪念碑模式固定 12 层；普通纪念碑是 13 层（ITEM-008 实机确认）
EVENT_MONUMENT_FLOORS: int = 12


# 长按进战的连续「技能栏未就绪」上限：超过即中止长按、退回房间重扫（010 稳定收口）。
# 009 run2 第 5 层实测连按 42 次、每次白等 2.45s，合计 103s 全部浪费。
PRESS_TO_FIGHT_MAX_NOT_READY: int = 3


# 熔断后抑制「长按进入战斗」识别器的时长（秒）：让战斗/胜利/房间节点接管画面
PRESS_TO_FIGHT_SUPPRESS_SEC: float = 8.0

# 均为 720×1280 基准图中的搜索区域 (x, y, w, h)，不直接作为点击点。
RESULT_ROI = (55, 60, 610, 705)
ROOM_TITLE_ROI = (85, 130, 550, 635)
FLOOR_HEADER_ROI = (10, 15, 700, 215)
DEFEAT_WORDS = ("战败", "被击败", "你倒下了", "阵亡", "败北", "落败", "你输掉了本次战斗")
VICTORY_WORDS = ("胜利", "击倒", "已获", "苦难", "等级提升")
ROOM_WORD = "房间攻略完成"
DAILY_REWARD_TITLE = "每日奖励"
COMPLETE_WORD = "纪念碑攻略完成"
CARD_TITLE_ROI = (85, 395, 615, 725)
CARD_ENTER_ROI = (85, 690, 620, 545)
# 单卡“继续”同为粉色且位于中部。没有文字时只在下方找双卡长按按钮。
DOUBLE_CARD_COLOR_ROI = (85, 830, 620, 405)
CARD_ABOVE_ENTER = 130
LEAVE_YES_ROI = (360, 460, 340, 565)
CHEST_HEADER_Y = 314
CHEST_LABELS = (25, 460, 670, 135)
# 宽范围先精确匹配文字，模板须在对应弹窗已确认后才可使用。
BUTTONS = {
    "defeat": (("继续",), (100, 465, 520, 805), "modal_continue.png"),
    "continue": (("继续",), (90, 895, 540, 375), "modal_continue.png"),
    "chest": (("查看", "继续"), (370, 620, 330, 510), "modal_view.png"),
    "complete": (("离开纪念碑",), (65, 470, 590, 625), "modal_exit.png"),
    "entry": (("长按进入",), CARD_ENTER_ROI, "modal_enter.png"),
}

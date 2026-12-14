"""跨模块的玩法默认值和保护阈值。"""
from __future__ import annotations



# 活动纪念碑模式固定 12 层；普通纪念碑是 13 层（ITEM-008 实机确认）
EVENT_MONUMENT_FLOORS: int = 12


# 长按进战的连续「技能栏未就绪」上限：超过即中止长按、退回房间重扫（010 稳定收口）。
# 009 run2 第 5 层实测连按 42 次、每次白等 2.45s，合计 103s 全部浪费。
PRESS_TO_FIGHT_MAX_NOT_READY: int = 3


# 熔断后抑制「长按进入战斗」识别器的时长（秒）：让战斗/胜利/房间节点接管画面
PRESS_TO_FIGHT_SUPPRESS_SEC: float = 8.0

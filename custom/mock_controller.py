"""基于 MaaFramework CustomController 的离线截图测试控制器。

用于在 --test-combat / --test-floor / --test-chest / --test-boss 单模块测试时，
向真实的 MaaFramework Tasker 喂入实机 720p 截图并捕获所有点击与长按动作以进行自动化断言。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import numpy as np
from maa.controller import CustomController
from maa.define import MaaControllerFeatureEnum

from .vision_utils import ensure_720p


@dataclass
class RecordedEvent:
    kind: str  # "click" | "swipe" | "long_press" | "touch"
    x: int = 0
    y: int = 0
    x2: int = 0
    y2: int = 0
    duration: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


class MockScreenshotController(CustomController):
    """支持单张/队列截图喂入与操作捕获的 MaaFramework 自定义测试控制器。"""

    def __init__(self, initial_image: Optional[np.ndarray] = None) -> None:
        super().__init__()
        if initial_image is not None:
            self._images: list[np.ndarray] = [ensure_720p(initial_image)]
        else:
            self._images = [np.zeros((1280, 720, 3), dtype=np.uint8)]
        self._cursor: int = 0
        self.events: list[RecordedEvent] = []
        self.on_click_hook: Optional[Callable[[int, int], Optional[np.ndarray]]] = None
        self.after_long_press: Optional[np.ndarray] = None

    def get_features(self) -> int:
        # 使用直接 click / swipe 回调而非拆分为 touch_down/up，方便精确捕获点击与长按时长
        return int(MaaControllerFeatureEnum.Null)

    def set_image(self, image: np.ndarray) -> None:
        self._images = [ensure_720p(image)]
        self._cursor = 0

    def set_image_sequence(self, images: list[np.ndarray]) -> None:
        self._images = [ensure_720p(im) for im in images]
        self._cursor = 0

    def clear_events(self) -> None:
        self.events.clear()

    def connect(self) -> bool:
        return True

    def connected(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return "mock-hoa-monument-720p"

    def start_app(self, intent: str) -> bool:
        return True

    def stop_app(self, intent: str) -> bool:
        return True

    def screencap(self) -> np.ndarray:
        idx = min(self._cursor, len(self._images) - 1)
        img = self._images[idx]
        if self._cursor < len(self._images) - 1:
            self._cursor += 1
        return img.copy()

    def click(self, x: int, y: int) -> bool:
        self.events.append(RecordedEvent(kind="click", x=int(x), y=int(y)))
        if self.on_click_hook is not None:
            nxt = self.on_click_hook(int(x), int(y))
            if nxt is not None:
                self.set_image(nxt)
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        is_lp = abs(x1 - x2) <= 5 and abs(y1 - y2) <= 5 and duration >= 800
        self.events.append(
            RecordedEvent(
                kind="long_press" if is_lp else "swipe",
                x=int(x1),
                y=int(y1),
                x2=int(x2),
                y2=int(y2),
                duration=int(duration),
            )
        )
        if is_lp and self.after_long_press is not None:
            self.set_image(self.after_long_press)
            self.after_long_press = None
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        self._td_pt = (int(x), int(y))
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return True

    def touch_up(self, contact: int) -> bool:
        pt = getattr(self, "_td_pt", (0, 0))
        self.events.append(RecordedEvent(kind="touch", x=pt[0], y=pt[1]))
        return True

    def click_key(self, keycode: int) -> bool:
        return True

    def input_text(self, text: str) -> bool:
        return True

    def key_down(self, keycode: int) -> bool:
        return True

    def key_up(self, keycode: int) -> bool:
        return True

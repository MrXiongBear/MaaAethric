"""弹窗语义锚点、按钮定位与未识别现场取证。"""
from __future__ import annotations

from custom.rules import BUTTONS, CHEST_HEADER_Y, CHEST_LABELS, DEFEAT_WORDS
from custom.vision_utils import find_template_in_roi, imwrite_utf8


def compact(text):
    return "".join(str(text).split())


def defeat_text(text):
    text = compact(text)
    return any(word in text for word in DEFEAT_WORDS)


def center(box):
    x, y, w, h = box
    return x + w // 2, y + h // 2


def button_point(kind, items, image, templates):
    words, roi, template = BUTTONS[kind]
    x, y, w, h = roi
    found = []
    for text, box, _ in items:
        cx, cy = center(box)
        if compact(text).strip("!！。") in words and x <= cx < x + w and y <= cy < y + h:
            found.append((cx, cy))
    if found:
        return max(found, key=lambda pt: pt[1])
    if templates is None:
        return None
    hit = find_template_in_roi(image, templates, template, roi, 0.86)
    return hit["pos"] if hit["found"] else None


def chest_layout(items):
    """相对砥砺前行标题平移三列奖励。半透明结算层出现时禁止选箱。"""
    for text, _, _ in items:
        if any(word in compact(text) for word in ("攻略完成", "获得战利品")) or defeat_text(text):
            return None
    for text, box, _ in items:
        if "砥砺前行" in compact(text):
            dy = center(box)[1] - CHEST_HEADER_Y
            x, y, w, h = CHEST_LABELS
            if 0 <= y + dy and y + h + dy < 1100:
                return (x, y + dy, w, h), dy
    return None


def unknown_modal(hub, image, read, reason):
    """保留最近一次失败画面和同一帧的识别结果，不对未知按钮试点。"""
    path = hub.project_root / "logs" / "smoke" / "unknown_modal.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = imwrite_utf8(path, image)
    try:
        summary = " | ".join(str(s)[:55] for s, _, _ in read(image)[:24])
    except Exception as exc:
        summary = f"识别失败 {exc}"
    msg = f"{reason}，停止操作。现场={path if saved else '保存失败'}，OCR={summary or '无文字'}"
    hub.mark_fatal(msg)
    print(f"[UnknownModal] {msg}")
    return False

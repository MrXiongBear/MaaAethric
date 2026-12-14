"""离线回放样本。"""
from __future__ import annotations

import numpy as np
from pathlib import Path
from typing import Optional
from custom.engine import BASE_DIR
from custom.vision_utils import ensure_720p, imread_utf8


# 单元测试样本图搜索顺序：发布包自带 → 开发机 logs/smoke 缓存 → 原始截图目录（仅开发机存在）
SAMPLE_DIRS = (
    BASE_DIR / "resource" / "samples",
    BASE_DIR / "logs" / "smoke",
)


def sample_path(name: str) -> Path:
    """按 SAMPLE_DIRS 顺序找单元测试用的截图样本；找不到时抛出带搜索路径的报错。"""
    for d in SAMPLE_DIRS:
        p = d / name
        if p.is_file():
            return p
    raise FileNotFoundError(
        f"未找到测试样本 {name}（已搜索：{[str(d) for d in SAMPLE_DIRS]}）；"
        "发布包应自带 resource/samples/ 下的样本"
    )


def sample_path_opt(name: str) -> Optional[Path]:
    """可选样本：找不到返回 None（用于「有就测、没有就跳过」的断言）。"""
    for d in SAMPLE_DIRS:
        p = d / name
        if p.is_file():
            return p
    return None


def read_image_unicode(path: Path | str) -> np.ndarray:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"未找到图像文件: {p}")
    img = imread_utf8(p)
    if img is None:
        raise RuntimeError(f"解码图像失败: {p}")
    return ensure_720p(img)

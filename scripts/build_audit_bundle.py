"""把项目纯文本源码/配置/文档拼成一份「全量体检汇总」单文件，供外部架构审查。

产出默认 `G:\\我的云端硬盘\\DSH_Bridge\\outbox\\MaaAethric_v1.0_code_audit.md`：
  1. 项目目录树（排除 .git/.venv/runtime/dist/logs/state/__pycache__ 等）
  2. 源码与配置文件清单表（路径 / 行数 / 职责）
  3. 按 `## FILE: <相对路径>` 逐文件完整拼接（不省略、不截断）

严格排除二进制（.png/.onnx/.dll/.exe/.zip 等）与运行期目录；生成后自校验：
每个白名单文件都出现且仅出现一次、正文无 NUL 字节、无二进制魔数。

用法：
  python scripts/build_audit_bundle.py                       # 默认输出到 outbox
  python scripts/build_audit_bundle.py --out <路径>          # 指定输出文件
  python scripts/build_audit_bundle.py --stdout              # 打到标准输出（不写文件）
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUT = Path(r"G:\我的云端硬盘\DSH_Bridge\outbox\MaaAethric_v1.0_code_audit.md")

# 目录树里要跳过的目录名（任何层级）
TREE_SKIP = {
    ".git",
    ".venv",
    "__pycache__",
    "runtime",
    "dist",
    "build",
    "logs",
    "state",
    "screenshots",
    ".pytest_cache",
    ".scratch",
}
# 正文要收录的文件（相对 BASE_DIR 的 glob）
INCLUDE_GLOBS = (
    "start.cmd",
    "main.py",
    "config.json",
    "README.md",
    "CHANGELOG.md",
    "config/modes/*.json",
    "config/user.example.json",
    "docs/*.md",
    "custom/*.py",
    "scripts/*.py",
    "resource/pipeline/*.json",
)
# 二进制/非纯文本后缀：万一 glob 匹到也不收
BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".onnx",
    ".dll",
    ".exe",
    ".zip",
    ".pyd",
    ".so",
    ".pyc",
    ".gz",
    ".bin",
    ".json.gz",
}
# 清单表里的「简要职责」：没列到的文件用后缀兜底
RESPONSIBILITY = {
    "start.cmd": "Windows 启动器：定位解释器（包内 runtime → .venv → python）并转发参数",
    "main.py": "唯一入口：CLI、MaaFramework 引擎装配、7 阶段无人值守主循环、12 组离线单测、受控验收",
    "config.json": "公共底座参数（ADB/战斗/探索/交互/纪念碑兜底值 + mode_id）",
    "README.md": "面向使用者：启动方式、便携包、配置项、常见问题",
    "CHANGELOG.md": "版本变更记录（v1.0 新增/修复/限制）",
    "config/modes/event_monument_12f.json": "默认模式：12 层活动纪念碑玩法参数",
    "config/user.example.json": "用户覆盖层示例（复制成 config/user.json 生效）",
    "docs/ARCHITECTURE.md": "架构与速查：目录职责、功能清单、新增模式改动点、阈值由来",
    "custom/modes.py": "模式注册表：列/载/校验/三层深合并，解耦玩法与底座",
    "custom/maa_custom.py": "底座核心：RuntimeHub + 全部 CustomRecognition/CustomAction 实现与注册",
    "custom/vision_utils.py": "纯视觉算法：720p 归一、方向键、绿边怪、石台图、位移校验、宝箱、玩家模板",
    "custom/floor_navigator.py": "单层石台连通图：权威定位、BFS、受阻边封锁、乒乓检测、残怪队列",
    "custom/state_manager.py": "落盘持久化：纪念碑计时器与轮次状态（UTF-8 无 BOM）",
    "custom/mock_controller.py": "离线测试控制器：喂截图、捕获点击/长按事件",
    "scripts/build_release.py": "绿色便携打包：组装 runtime、完整性闸门、打 zip",
    "scripts/build_audit_bundle.py": "本脚本：把纯文本源码拼成单文件体检包",
    "resource/pipeline/overworld.json": "大地图流程：开碑 / 门牌 / 双选项 / 日常活动槽位",
    "resource/pipeline/floor.json": "层内流程：ClearActiveMonument 扇出到 12 个 Handle* 节点",
    "resource/pipeline/unit_tests.json": "单测专用节点：战斗/进战确认/选卡/进塔/宝箱等",
}


def rel(p: Path) -> str:
    return p.relative_to(BASE_DIR).as_posix()


def collect_files() -> list[Path]:
    """按 INCLUDE_GLOBS 收集要收录的文件（去重、排序、排除二进制）。"""
    found: dict[str, Path] = {}
    for pattern in INCLUDE_GLOBS:
        for p in sorted(BASE_DIR.glob(pattern)):
            if not p.is_file():
                continue
            if any(part in TREE_SKIP for part in p.relative_to(BASE_DIR).parts):
                continue
            if p.suffix.lower() in BINARY_SUFFIXES:
                continue
            found[rel(p)] = p
    return [found[k] for k in sorted(found)]


def build_tree() -> list[str]:
    """生成目录树文本（跳过 TREE_SKIP 中的目录）。"""
    lines: list[str] = []

    def walk(d: Path, prefix: str) -> None:
        entries = sorted(
            [e for e in d.iterdir() if e.name not in TREE_SKIP],
            key=lambda e: (e.is_file(), e.name.lower()),
        )
        for i, entry in enumerate(entries):
            last = i == len(entries) - 1
            lines.append(f"{prefix}{'└── ' if last else '├── '}{entry.name}{'/' if entry.is_dir() else ''}")
            if entry.is_dir():
                walk(entry, prefix + ("    " if last else "│   "))

    lines.append(f"{BASE_DIR.name}/")
    walk(BASE_DIR, "")
    return lines


def git_describe() -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(BASE_DIR), "log", "--oneline", "-1"],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout.strip()
        tag = subprocess.run(
            ["git", "-C", str(BASE_DIR), "describe", "--tags", "--always"],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout.strip()
        return f"{tag}（{out}）"
    except Exception:  # noqa: BLE001
        return "（非 git 工作区）"


def responsibility(path: str) -> str:
    if path in RESPONSIBILITY:
        return RESPONSIBILITY[path]
    if path.endswith(".json"):
        return "JSON 配置"
    if path.endswith(".md"):
        return "文档"
    if path.endswith(".py"):
        return "Python 源码"
    return "—"


def main() -> int:
    ap = argparse.ArgumentParser(description="生成全量源码体检汇总单文件")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出文件路径")
    ap.add_argument("--stdout", action="store_true", help="只打到标准输出，不写文件")
    args = ap.parse_args()

    files = collect_files()
    if not files:
        raise SystemExit("没有收集到任何文件，检查 INCLUDE_GLOBS")

    contents: dict[str, str] = {}
    total_lines = 0
    for p in files:
        text = p.read_text(encoding="utf-8-sig")
        contents[rel(p)] = text
        total_lines += text.count("\n") + (0 if text.endswith("\n") else 1)

    parts: list[str] = []
    parts.append("# MaaAethric v1.0-release 全量源码体检汇总")
    parts.append("")
    parts.append(f"- 生成时间：{__import__('time').strftime('%Y-%m-%d %H:%M:%S')}")
    parts.append(f"- 项目根目录：`{BASE_DIR}`")
    parts.append(f"- git：{git_describe()}")
    parts.append(f"- 收录文件：{len(files)} 个 / 正文 {total_lines} 行")
    parts.append(
        "- 已排除：`.git/`、`.venv/`、`runtime/`、`dist/`、`build/`、`logs/`、`state/`、`__pycache__/`，"
        "以及全部二进制（`.png/.onnx/.dll/.exe/.zip/.pyd` 等）"
    )
    parts.append("- 正文按 `## FILE: <相对路径>` 分段，逐文件完整拼接，未省略未截断。")
    parts.append("")

    parts.append("## 一、项目目录树")
    parts.append("")
    parts.append("```text")
    parts.extend(build_tree())
    parts.append("```")
    parts.append("")

    parts.append("## 二、源码与配置文件清单")
    parts.append("")
    parts.append("| # | 路径 | 行数 | 职责 |")
    parts.append("|---|---|---|---|")
    for i, p in enumerate(files, 1):
        r = rel(p)
        n = contents[r].count("\n") + (0 if contents[r].endswith("\n") else 1)
        parts.append(f"| {i} | `{r}` | {n} | {responsibility(r)} |")
    parts.append("")

    parts.append("## 三、源码正文")
    parts.append("")
    for p in files:
        r = rel(p)
        parts.append(f"## FILE: {r}")
        parts.append("")
        body = contents[r]
        parts.append(body if body.endswith("\n") else body + "\n")

    out_text = "\n".join(parts)
    if not out_text.endswith("\n"):
        out_text += "\n"

    # ---- 自校验 ----
    problems: list[str] = []
    for p in files:
        marker = f"## FILE: {rel(p)}"
        n = out_text.count(marker)
        if n != 1:
            problems.append(f"{rel(p)} 出现 {n} 次（应为 1）")
    if "\x00" in out_text:
        problems.append("正文含 NUL 字节")
    # 只查真正的二进制头；"ONNX" 这类 ASCII 字样在文档里合法出现，不能当魔数
    for magic in ("\x89PNG", "MZ\x90\x00", "\x7fELF"):
        if magic in out_text:
            problems.append(f"正文疑似混入二进制魔数 {magic!r}")
    if problems:
        raise SystemExit("自校验失败：" + "；".join(problems))

    if args.stdout:
        sys.stdout.write(out_text)
        print(f"\n[audit] 文件 {len(files)} 个 / 正文 {total_lines} 行 / {len(out_text.encode('utf-8'))} B", file=sys.stderr)
        return 0

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(out_text, encoding="utf-8", newline="\n")
    size = out.stat().st_size
    lines = out_text.count("\n")
    print(f"[audit] 已生成：{out}")
    print(f"[audit] 文件 {len(files)} 个；正文 {total_lines} 行；汇总文件 {lines} 行 / {size} 字节（{size / 1024:.1f} KB）")
    print(f"[audit] 自校验通过：每个文件恰好出现一次、无 NUL、无二进制魔数")
    return 0


if __name__ == "__main__":
    sys.exit(main())

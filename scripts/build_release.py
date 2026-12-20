"""MaaAethric 绿色便携发布包构建脚本。

产出：`dist/MaaAethric_v<版本>_win64.zip`
  - 内含 `runtime/`（精简 Python 3.12 + 只装 cv2 / numpy / maa / strenum，免装 Python 双击即跑）
  - `resource/`（pipeline / image / model / samples，只读）
  - `config/`（config.json + modes/，只读；另附 user.example.json 供用户复制成 user.json）
  - `docs/ARCHITECTURE.md`、README.md、CHANGELOG.md、start.cmd、MaaAethric.vbs、main.py、custom/
  - `gui/`（桌面客户端：本地 HTTP 服务 + 暗色前端，纯标准库）
  - 严格排除：logs/、state/、screenshots/、__pycache__/、.git/、.venv/、dist/、build/

用法：
  python scripts/build_release.py                     # 完整构建 + 自检
  python scripts/build_release.py --no-runtime        # 不带运行时（体积小，需本机 Python）
  python scripts/build_release.py --version 1.1       # 指定版本号
  python scripts/build_release.py --keep-staging      # 保留解包暂存目录便于排查
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DIST_DIR = BASE_DIR / "dist"
BUILD_DIR = BASE_DIR / "build"

# 打进包里的项目文件/目录（白名单，宁少勿多）
PROJECT_ITEMS = (
    "main.py",
    "start.cmd",
    "MaaAethric.vbs",
    "requirements.txt",
    "README.md",
    "CHANGELOG.md",
    "config.json",
    "docs",
    "custom",
    "tests",
    "gui",
    "resource",
    "config",
    "scripts",
)
# 任何层级出现这些名字都跳过
EXCLUDE_ANY = {
    "__pycache__",
    ".git",
    ".venv",
    "logs",
    "state",
    "screenshots",
    "dist",
    "build",
    ".pytest_cache",
    ".scratch",
    "STOP.txt",
}
# 用户覆盖层不进包（每个人的配置不同），只放示例文件
EXCLUDE_FILES = {"config/user.json", "scripts/move-codex-home.ps1", "scripts/rollback115.ps1"}

# 第三方包必须带上的：视觉（cv2/numpy）+ MaaFramework 运行时（maa/MaaAgentBinary）+ 依赖
RUNTIME_PACKAGES = ("cv2", "numpy", "numpy.libs", "maa", "MaaAgentBinary", "strenum")
# cv2 里只给视频解码用的 ffmpeg 大 DLL，本脚本只用 imdecode 读 PNG，删掉省 ~54MB
CV2_DROP_FILES = (
    "opencv_videoio_ffmpeg500_64.dll",
    "opencv_videoio_ffmpeg4100_64.dll",
)
CV2_DROP_DIRS = ("data", "__pycache__")
# 标准库瘦身：这些目录运行期用不到
STDLIB_DROP_DIRS = {
    "site-packages",
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "lib2to3",
    "pydoc_data",
    "distutils",
    "venv",
}
STDLIB_DROP_DIR_EXTRA = ("__pycache__",)
# 运行时根目录要复制的顶层文件：exe + 全部 DLL（**必须含 python3XX.dll**，
# 否则 Windows 会去 PATH 里找别的 Python 安装的同名 DLL，prefix 直接被带偏到那台机器）
PY_ROOT_GLOBS = ("*.exe", "*.dll")
PY_ROOT_EXTRA = ("LICENSE.txt",)


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def detect_python_home() -> Path:
    """定位用于打包的基础 Python：优先 pyvenv.cfg 的 home，其次当前解释器的 base。"""
    for cfg in (BASE_DIR / ".venv" / "pyvenv.cfg", BASE_DIR / "custom" / ".venv" / "pyvenv.cfg"):
        if cfg.is_file():
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.lower().startswith("home"):
                    home = Path(line.split("=", 1)[1].strip())
                    if (home / "python.exe").is_file():
                        return home
    return Path(sys.base_prefix)


def site_packages_dirs() -> list[Path]:
    """返回可能含第三方包的 site-packages 目录（venv 优先，其次基础解释器）。"""
    out: list[Path] = []
    for p in (BASE_DIR / ".venv" / "Lib" / "site-packages", Path(sys.base_prefix) / "Lib" / "site-packages"):
        if p.is_dir() and p not in out:
            out.append(p)
    return out


def copy_tree(src: Path, dst: Path, drop_dirs: set[str] | None = None) -> int:
    """递归复制并跳过 drop_dirs 中的目录名；返回复制的文件数。"""
    drop = drop_dirs or set()
    count = 0
    for item in src.rglob("*"):
        rel_parts = item.relative_to(src).parts
        if any(part in drop for part in rel_parts):
            continue
        target = dst / item.relative_to(src)
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
        count += 1
    return count


def stage_project(stage: Path) -> int:
    """按白名单把项目文件复制进暂存目录。"""
    count = 0
    for name in PROJECT_ITEMS:
        src = BASE_DIR / name
        if not src.exists():
            log(f"警告：缺少 {name}，跳过")
            continue
        if src.is_file():
            shutil.copy2(src, stage / name)
            count += 1
            continue
        for item in src.rglob("*"):
            rel = item.relative_to(BASE_DIR).as_posix()
            if any(part in EXCLUDE_ANY for part in item.relative_to(src).parts):
                continue
            if rel in EXCLUDE_FILES:
                continue
            target = stage / item.relative_to(BASE_DIR)
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            count += 1
    return count


def stage_runtime(stage: Path, python_home: Path) -> int:
    """组装便携运行时：Python 核心 + 精简标准库 + 指定第三方包。"""
    runtime = stage / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)

    root_files: list[str] = []
    for pattern in PY_ROOT_GLOBS:
        for src in python_home.glob(pattern):
            if src.is_file():
                shutil.copy2(src, runtime / src.name)
                root_files.append(src.name)
    for name in PY_ROOT_EXTRA:
        src = python_home / name
        if src.is_file():
            shutil.copy2(src, runtime / name)
    must_have = [n for n in root_files if n.lower().startswith("python3") and n.lower().endswith(".dll")]
    if not must_have:
        raise SystemExit(f"打包失败：{python_home} 根目录找不到 python3XX.dll")
    log(f"运行时根文件 {len(root_files)} 个（含 {must_have}）")
    dll_src = python_home / "DLLs"
    if dll_src.is_dir():
        copy_tree(dll_src, runtime / "DLLs", {"__pycache__"})

    lib_src = python_home / "Lib"
    drop = STDLIB_DROP_DIRS | set(STDLIB_DROP_DIR_EXTRA)
    count = copy_tree(lib_src, runtime / "Lib", drop)
    log(f"标准库已复制 {count} 个文件（已剔除 {sorted(STDLIB_DROP_DIRS)}）")

    sp_target = runtime / "Lib" / "site-packages"
    sp_target.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for pkg in RUNTIME_PACKAGES:
        src = next((d / pkg for d in site_packages_dirs() if (d / pkg).exists()), None)
        if src is None:
            raise SystemExit(f"打包失败：找不到第三方包 {pkg}（检查 .venv 是否装好）")
        if src.is_dir():
            copy_tree(src, sp_target / pkg, {"__pycache__"} | (set(CV2_DROP_DIRS) if pkg == "cv2" else set()))
        else:
            shutil.copy2(src, sp_target / pkg)
        copied.append(pkg)
    # dist-info 元数据（版本查询用；缺失不影响运行，但有助排障）
    for sp in site_packages_dirs():
        for info in sp.glob("*.dist-info"):
            stem = info.name.split("-")[0].lower().replace("_", "-")
            if any(pkg.lower().replace("_", "-").startswith(stem) or stem.startswith(pkg.lower().replace("_", "-")) for pkg in RUNTIME_PACKAGES):
                copy_tree(info, sp_target / info.name, {"__pycache__"})

    # cv2 瘦身：删掉只有视频解码才用的大 DLL
    for name in CV2_DROP_FILES:
        p = sp_target / "cv2" / name
        if p.is_file():
            p.unlink()
            log(f"cv2 瘦身：删除 {name}")
    log(f"第三方包已复制：{copied}")
    return count


def write_meta(stage: Path, version: str, with_runtime: bool) -> None:
    (stage / "VERSION.txt").write_text(
        f"MaaAethric v{version}\nbuild_at={time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"mode=event_monument_12f\nportable_runtime={'yes' if with_runtime else 'no'}\n",
        encoding="utf-8",
    )
    # user.example.json 以仓库里的版本为准（单一事实来源），缺失时才现场兜底生成
    example_path = stage / "config" / "user.example.json"
    if not example_path.exists():
        example = {
            "_说明": "把这个文件复制成 config/user.json 后按需覆盖配置；升级发布包不会覆盖 user.json。",
            "adb": {"address": "127.0.0.1:16384", "auto_detect": True},
            "combat": {"skill_keyword": "堡垒"},
        }
        example_path.write_text(
            json.dumps(example, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def verify_runtime(stage: Path, with_runtime: bool) -> bool:
    """用包内运行时自检：能否 import 三个硬依赖（不启动模拟器）。"""
    if not with_runtime:
        log("跳过运行时自检（--no-runtime）")
        return True
    exe = stage / "runtime" / "python.exe"
    if not exe.is_file():
        raise SystemExit("自检失败：runtime/python.exe 不存在")
    code = "import cv2, numpy, maa; print('runtime-ok', cv2.__version__, numpy.__version__)"
    proc = subprocess.run([str(exe), "-c", code], capture_output=True, text=True, timeout=180)
    print(proc.stdout.strip() or proc.stderr.strip())
    if proc.returncode != 0:
        raise SystemExit(f"自检失败：包内运行时无法 import cv2/numpy/maa（退出码 {proc.returncode}）")
    return True


def check_required_files(stage: Path, with_runtime: bool) -> None:
    """发布包完整性：漏掉任何一个必需文件都直接构建失败，不等到解压后才炸。"""
    required = [
        "main.py",
        "start.cmd",
        "MaaAethric.vbs",
        "requirements.txt",
        "gui/server.py",
        "gui/test_gui.py",
        "gui/static/index.html",
        "gui/static/app.js",
        "gui/static/style.css",
        "gui/static/icons.svg",
        "gui/static/stones.svg",
        "gui/static/mark.svg",
        "config.json",
        "README.md",
        "CHANGELOG.md",
        "VERSION.txt",
        "docs/ARCHITECTURE.md",
        "config/modes/event_monument_12f.json",
        "resource/pipeline/floor.json",
        "resource/pipeline/overworld.json",
        "resource/pipeline/unit_tests.json",
        "resource/samples/guard_20261213.png",
        "resource/samples/settled_20261213.png",
        "resource/samples/leave_20261214.png",
        "resource/samples/resume_20261214.png",
        "resource/model/ocr/det.onnx",
        "resource/model/ocr/rec.onnx",
        "resource/model/ocr/keys.txt",
        "custom/maa_custom.py",
        "custom/runtime.py",
        "custom/rules.py",
        "custom/modals.py",
        "tests/settlement.py",
        "resource/samples/defeat_1215.png",
        "resource/samples/defeat_room_1215.png",
        "resource/image/modal_continue.png",
        "resource/image/modal_exit.png",
        "resource/image/modal_view.png",
        "resource/image/modal_enter.png",
        "custom/engine.py",
        "custom/combat.py",
        "custom/screen_state.py",
        "custom/overworld.py",
        "custom/monument_entry.py",
        "custom/floor_explore.py",
        "tests/runner.py",
        "tests/local_raid.py",
        "custom/local_raid.py",
        "custom/raid_vision.py",
        "custom/raid_map.py",
        "custom/monument_guard.py",
        "custom/emulator.py",
        "custom/supervisor.py",
        "tests/monument_guard.py",
        "tests/supervision.py",
        "tests/run_plan.py",
        "config/modes/local_raid.json",
        "config/modes/regular_monument_mixed.json",
        "custom/regular.py",
        "resource/image/regular_chest.png",
        "resource/image/regular_open.png",
        "resource/image/regular_arch.png",
        "resource/image/regular_arch_small.png",
        "resource/image/regular_arch_compact.png",
        "resource/image/regular_arch_large.png",
        "tests/regular.py",
        "resource/samples/regular/door.png",
        "resource/samples/regular/f3map150.png",
        "resource/samples/regular/vulcan3_brazier_arch.png",
        "resource/samples/raid_route/resume_dash.png",
        "resource/samples/raid_route/banner_gate.png",
        "resource/samples/local_raid/burn.png",
        "resource/samples/local_raid/no_ward.png",
        "resource/samples/local_raid/wilt552.png",
        "resource/samples/local_raid/notice.png",
        "resource/samples/local_raid/daily_1216.png",
        "resource/samples/local_raid/travel_edge.png",
        "resource/samples/local_raid/travel_drawer.png",
        "resource/samples/local_raid/travel_jump.png",
        "resource/samples/local_raid/travel_focus.png",
        "resource/samples/local_raid/travel_guild.png",
        "resource/samples/local_raid/guild_overlap.png",
        "resource/samples/local_raid/guild_depart.png",
        "resource/samples/local_raid/guild_respawn.png",
        "resource/samples/vulcan_zoom_1215.png",
        "tests/raid_guard.py",
        "resource/image/local_raid/layers.png",
        "resource/image/local_raid/doom.png",
        "resource/samples/raid_route/doom_rot.png",
        "resource/samples/raid_route/west143target.png",
        "resource/samples/raid_route/east143pin4.png",
        "custom/vision_utils.py",
        "custom/floor_navigator.py",
        "custom/state_manager.py",
        "custom/modes.py",
        "custom/mock_controller.py",
    ]
    if with_runtime:
        required.append("runtime/python.exe")
        # Windows 便携运行时的命门：缺 python3XX.dll 会去 PATH 里捡别的 Python，prefix 直接跑偏
        if not list((stage / "runtime").glob("python3*.dll")):
            raise SystemExit("发布包缺 runtime/python3XX.dll（便携运行时无法独立启动）")
    missing = [r for r in required if not (stage / r).is_file()]
    if missing:
        raise SystemExit(f"发布包缺文件：{missing}")
    samples = list((stage / "resource" / "samples").glob("*.png"))
    if len(samples) < 20:
        raise SystemExit(f"resource/samples/ 样本过少（{len(samples)}），单测会在发布包里失败")
    log(f"完整性检查通过：必需文件齐全，单测样本 {len(samples)} 张")


def make_zip(stage: Path, zip_path: Path, top_dir: str) -> tuple[int, int]:
    """打包：所有条目统一放在 `top_dir/` 下，解压后是一个干净的独立目录而不是散落一地。"""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()
    files = 0
    raw = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for item in sorted(stage.rglob("*")):
            if item.is_dir():
                continue
            rel = item.relative_to(stage).as_posix()
            zf.write(item, f"{top_dir}/{rel}")
            files += 1
            raw += item.stat().st_size
    return files, raw


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 MaaAethric 绿色便携发布包")
    ap.add_argument("--version", default="1.5.10-fix1", help="发布版本号（默认 1.5.10-fix1）")
    ap.add_argument("--no-runtime", action="store_true", help="不打运行时（需目标机自带 Python）")
    ap.add_argument("--python-home", default="", help="指定基础 Python 目录（默认自动探测）")
    ap.add_argument("--keep-staging", action="store_true", help="保留 build/ 暂存目录")
    args = ap.parse_args()

    with_runtime = not args.no_runtime
    name = f"MaaAethric_v{args.version}_win64"
    stage = BUILD_DIR / name
    zip_path = DIST_DIR / f"{name}.zip"

    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    log(f"暂存目录：{stage}")
    n_project = stage_project(stage)
    log(f"项目文件已复制 {n_project} 个")
    if with_runtime:
        home = Path(args.python_home) if args.python_home else detect_python_home()
        log(f"基础 Python：{home}")
        stage_runtime(stage, home)
    write_meta(stage, args.version, with_runtime)
    check_required_files(stage, with_runtime)
    verify_runtime(stage, with_runtime)

    files, raw = make_zip(stage, zip_path, name)
    size_mb = zip_path.stat().st_size / 1e6
    log(f"打包完成：{zip_path}")
    log(f"文件数={files} 原始体积={raw / 1e6:.1f}MB 压缩后={size_mb:.1f}MB")
    if not args.keep_staging:
        shutil.rmtree(stage)
        log("已清理暂存目录（--keep-staging 可保留）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

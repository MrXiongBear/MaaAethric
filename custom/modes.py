"""模式注册表：把「某一类纪念碑玩法」的专属参数与公共底座解耦。

设计约束（011 任务单）：
1. 公共底座（MuMu 截图、世界地图/抽屉导航、小地图石台图、战斗、三道熔断、优雅退出）
   一律放在 custom/ 与 main.py 的主循环里，**不认识任何具体模式**；
2. 模式专属参数（层数、进门卡片选哪张、清怪判据、碑列表、四路、冷却秒数）
   只允许写在 `config/modes/<mode_id>.json`；
3. 新增模式 = 新增一个 json（必要时再补模式专属动作模块），**不改动已有模式的代码路径**。

`config/user.json` 是用户覆盖层：允许用户在不动 shipped 配置的前提下覆盖
adb / combat / exploration / interaction / monument 等公共配置，
升级发布包时整目录覆盖 config.json 与 config/modes/ 也不会动到它。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

# 默认模式：直接双击 start.cmd 等价于 --mode event_monument_12f
DEFAULT_MODE: str = "event_monument_12f"
LOCAL_RAID = "local_raid"
REGULAR = "regular_monument_mixed"

MODES_DIRNAME: str = "modes"
USER_OVERRIDE_FILENAME: str = "user.json"

# 模式文件必填键：缺一个就拒绝启动，避免半个模式带着错误参数跑整夜
REQUIRED_KEYS: tuple[str, ...] = (
    "mode_id",
    "expected_floors",
    "entry_card",
    "clear_policy",
    "monument_order",
    "four_paths",
)

# 已知的进门卡片策略：event_lower=双选项里下方活动卡，default_upper=上方「默认模式」卡
KNOWN_ENTRY_CARDS: tuple[str, ...] = ("event_lower", "default_upper")

# 预留的扩展位说明（未来实现时在 custom/ 里加模块并在 register_all_custom_components 注册）
RESERVED_MODES: tuple[str, ...] = ("tower", "wrb")


def modes_dir(base_dir: Path | str) -> Path:
    return Path(base_dir) / "config" / MODES_DIRNAME


def list_modes(base_dir: Path | str) -> list[str]:
    """列出 `config/modes/` 下所有可用模式 id（按文件名排序）。"""
    d = modes_dir(base_dir)
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.json"))


def load_mode(base_dir: Path | str, mode_id: Optional[str] = None) -> dict[str, Any]:
    """按 id 加载模式配置并校验；id 为空时用 DEFAULT_MODE。"""
    want = (mode_id or DEFAULT_MODE).strip()
    path = modes_dir(base_dir) / f"{want}.json"
    if not path.is_file():
        available = list_modes(base_dir)
        raise FileNotFoundError(
            f"未找到模式 {want!r}：{path} 不存在。可用模式={available or '（空）'}"
            f"；预留扩展={list(RESERVED_MODES)}"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"模式文件解析失败 {path}: {exc}") from exc

    if want == LOCAL_RAID:
        if data.get("mode_id") != want or not data.get("display_name"):
            raise ValueError("本地副本模式标识不匹配")
        for key, limit in (("max_fights", 60), ("max_minutes", 180), ("max_turns", 500),
                           ("max_defeats", 5), ("max_potions", 500)):
            if key == "max_potions" and key in data and data[key] is None:
                continue
            if type(data.get(key)) is not int or not (0 if key=="max_fights" else 1) <= data[key] <= limit:
                raise ValueError(f"本地副本 {key} 超出范围")
        if type(data.get("side_patrol",False)) is not bool:
            raise ValueError("公会两侧巡查开关配置有误")
        route = data.get("patrol")
        if not isinstance(route, list) or not 1 <= len(route) <= 36 or not all(
            isinstance(pt, list) and len(pt) == 2 and all(type(v) is int for v in pt)
            and 65 <= pt[0] <= 640 and 230 <= pt[1] <= 1040 for pt in route
        ):
            raise ValueError("本地副本巡查路线超出地图范围")
        statuses = data.get("damage_statuses")
        if (not isinstance(statuses, list) or not all(isinstance(s, str) and s for s in statuses)
                or not {"流血", "中毒"}.issubset(statuses)):
            raise ValueError("本地副本缺少流血或中毒保护")
        return data
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise ValueError(f"模式文件 {path.name} 缺少必填键: {missing}（需要 {list(REQUIRED_KEYS)}）")
    if str(data["mode_id"]) != want:
        raise ValueError(
            f"模式文件 {path.name} 的 mode_id={data['mode_id']!r} 与文件名不符，必须一致"
        )
    floors = int(data["expected_floors"])
    if not (1 <= floors <= 50):
        raise ValueError(f"expected_floors={floors} 不合理（支持 1~50）")
    if str(data["entry_card"]) not in KNOWN_ENTRY_CARDS:
        raise ValueError(
            f"entry_card={data['entry_card']!r} 未实现（已知 {list(KNOWN_ENTRY_CARDS)}）"
        )
    if not data["monument_order"] or not data["four_paths"]:
        raise ValueError("monument_order / four_paths 不能为空")
    return data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """override 深合并进 base（override 优先），返回新 dict，不修改入参。"""
    out = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def load_user_override(base_dir: Path | str) -> dict[str, Any]:
    """读取 `config/user.json`（可选）。缺失或损坏都当作空覆盖，绝不因此拒绝启动。"""
    path = Path(base_dir) / "config" / USER_OVERRIDE_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        print(f"[Mode] 警告：{path} 解析失败（{exc}），本次忽略用户覆盖层。")
        return {}
    if not isinstance(data, dict):
        print(f"[Mode] 警告：{path} 顶层不是对象，本次忽略用户覆盖层。")
        return {}
    return data


def apply_mode(
    config: dict[str, Any],
    base_dir: Path | str,
    mode_id: Optional[str] = None,
) -> dict[str, Any]:
    """把模式参数与用户覆盖层合进 config，并在 config 里挂上 `mode` 元信息。

    合并优先级（后者覆盖前者）：config.json → config/modes/<id>.json → config/user.json。
    模式里的 monument_order / four_paths / cooldown_seconds **真正覆盖** config.json 的同名值
    （config.json 只是没装模式时的兜底），最后由 user.json 深合并压过前面两层；
    `mode_id` 也允许由 user.json 指定，便于同一份配置文件切模式。
    """
    # 先读用户覆盖层：允许 user.json 里的 mode_id 决定加载哪个模式
    user = load_user_override(base_dir)
    chosen = mode_id or user.get("mode_id") or config.get("mode_id") or DEFAULT_MODE
    mode = load_mode(base_dir, chosen)
    if chosen == LOCAL_RAID:
        return {"adb": _deep_merge(config.get("adb", {}), user.get("adb", {})),
                "mode_id": chosen, "mode": mode}

    merged = _deep_merge(config, {})
    mon = dict(merged.get("monument") or {})
    # 模式值覆盖 config.json（不是 setdefault），否则新模式 JSON 永远被老配置压住
    mon["monument_order"] = list(mode["monument_order"])
    mon["four_paths"] = list(mode["four_paths"])
    mon["cooldown_seconds"] = int(mode.get("cooldown_seconds", 3600))
    merged["monument"] = mon

    if user:
        merged = _deep_merge(merged, user)

    merged["mode_id"] = str(mode["mode_id"])
    merged["mode"] = mode
    return merged


def validate_plan(mode, plan):
    """桌面和命令行共用一套校验。未选中的碑不出现在 routes 里，空路线表示自动。"""
    if not isinstance(plan, dict) or type(plan.get("limit")) is not int:
        raise ValueError("请填写整数次数")
    limit = plan["limit"]
    options = {}
    if "watch_minutes" in plan:
        minutes = plan["watch_minutes"]
        if type(minutes) is not int or not 0 <= minutes <= 120:
            raise ValueError("无进展时限请填写 0 到 120 分钟")
        options["watch_minutes"] = minutes
    if "shutdown" in plan:
        if type(plan["shutdown"]) is not bool:
            raise ValueError("自动关闭设置无效")
        options["shutdown"] = bool(plan["shutdown"] and limit)
    if mode["mode_id"] == LOCAL_RAID:
        if "potion_limit" in plan:
            bottles = plan["potion_limit"]
            if type(bottles) is not int or not 0 <= bottles <= (mode["max_potions"] or 500):
                raise ValueError("本次药水上限需在 0 到 500 之间且不能超过模式设置")
            options["potion_limit"] = bottles
        if "duration_minutes" in plan:
            minutes = plan["duration_minutes"]
            if type(minutes) is not int or not 0 <= minutes <= 1440:
                raise ValueError("本次时限请填写 0 至 1440 分钟")
            options["duration_minutes"] = minutes
        if not 0 <= limit <= 60 or set(plan) != {"limit", *options}:
            raise ValueError("本地副本请填写 0 至 60 场，0 表示持续巡查")
        return {"limit":limit, **options}
    if mode["mode_id"] == REGULAR:
        monsters = plan.get("monsters", "all")
        if monsters not in ("all", "event"):
            raise ValueError("请选择全部打或只打活动怪")
        options["monsters"] = monsters
    elif "monsters" in plan:
        raise ValueError("怪物筛选仅限普通纪念碑")
    if "unit" in plan:
        if plan["unit"] not in ("entries", "rounds"):
            raise ValueError("纪念碑单位无效")
        options["unit"] = plan["unit"]
    if not 0 <= limit <= 999:
        raise ValueError("纪念碑请填写 0 至 999 座，0 表示不限")
    routes = plan.get("routes")
    if not isinstance(routes, dict) or not routes or set(routes)-set(mode["monument_order"]):
        raise ValueError("请至少选择一座有效纪念碑")
    if any(p not in ["", *mode["four_paths"]] for p in routes.values()):
        raise ValueError("请选择有效路线")
    return {"limit":limit, **options, "routes":{n:routes[n] for n in mode["monument_order"] if n in routes}}


def apply_plan(config, plan):
    plan = validate_plan(config["mode"], plan)
    config["run_plan"] = plan
    if config["mode_id"] == LOCAL_RAID:
        config["mode"]["max_fights"] = plan["limit"]
        if "potion_limit" in plan:
            config["mode"]["max_potions"] = plan["potion_limit"]
    else:
        if config["mode_id"] == REGULAR:
            config["mode"]["clear_policy"] = "all_monsters" if plan["monsters"] == "all" else "minimap_green_monsters"
        routes = plan["routes"]
        rounds = plan.get("unit") == "rounds"
        config["monument"].update(monument_order=list(routes), entry_limit=0 if rounds else plan["limit"],
                                  round_limit=plan["limit"] if rounds else 0,
                                  preferred_paths={n:p for n,p in routes.items() if p})


def describe_mode(config: dict[str, Any]) -> str:
    """一行模式摘要，启动横幅与报告都用它。"""
    mode = config.get("mode") or {}
    if mode.get("mode_id") == LOCAL_RAID:
        return mode["display_name"]
    return (
        f"{mode.get('mode_id', DEFAULT_MODE)}（{mode.get('display_name', '')}）"
        f" 层数={mode.get('expected_floors')} 进门卡={mode.get('entry_card')} "
        f"清怪判据={mode.get('clear_policy')}"
    )

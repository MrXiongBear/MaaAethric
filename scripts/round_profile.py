"""按楼层汇总业务日志，另用同一进程的 Maa 日志补全动作耗时。"""
import argparse
from collections import defaultdict
from datetime import datetime
import gzip
import json
from pathlib import Path
import re


def floors(path):
    rows = []
    for raw in path.read_text(encoding="utf8", errors="replace").splitlines():
        if "[FloorSummary]" not in raw:
            continue
        def val(pattern):
            m = re.search(pattern, raw)
            return float(m[1]) if m else 0
        rows.append(dict(floor=int(val(r"房间 (\d+) OF")), seconds=val(r"用时=([\d.]+)s"),
                         steps=int(val(r"移动步数=(\d+)")), maps=int(val(r"小地图定位=(\d+)")),
                         map_wait=val(r"开图往返=([\d.]+)"), move_wait=val(r"步进等待=([\d.]+)"),
                         enter_wait=val(r"进战等待=([\d.]+)")))
    return rows


def actions(paths, pid):
    starts = {}
    idle = {}
    totals = defaultdict(list)
    for path in paths:
        with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as f:
            for line in f:
                finished = b"[msg=Node.PipelineNode.Succeeded]" in line and b"ClearActiveMonument" in line
                if (not finished and b"[msg=Node.Action." not in line) or pid not in line or b"[details=" not in line:
                    continue
                data = json.loads(line.split(b"[details=", 1)[1].rstrip()[:-1])
                ts = datetime.fromisoformat(line[1:24].decode())
                if finished:
                    key = data["action_details"]["action_id"]
                    if key in idle:
                        totals["ClearActiveMonument.post_delay"].append((ts - idle.pop(key)).total_seconds())
                    continue
                key = data["action_id"]
                if data["name"] == "ClearActiveMonument" and b"Node.Action.Succeeded" in line:
                    idle[key] = ts
                if b"Node.Action.Starting" in line:
                    starts[key] = ts
                elif key in starts:
                    dt = (ts - starts.pop(key)).total_seconds()
                    totals[data["name"]].append(dt)
    return {k: [len(v), round(sum(v), 3)] for k, v in totals.items()}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("log", type=Path)
    p.add_argument("--pid", help="Maa 日志中的 Px 后缀")
    p.add_argument("--maa", nargs="*", type=Path)
    args = p.parse_args()
    rows = floors(args.log)
    print("楼层数", len(rows), "楼层顺序", [r["floor"] for r in rows])
    for key in ("seconds", "steps", "maps", "map_wait", "move_wait", "enter_wait"):
        print(key, round(sum(r[key] for r in rows), 1))
    if args.maa and args.pid:
        result = actions(args.maa, f"[Px{args.pid}]".encode())
        for k, v in sorted(result.items(), key=lambda kv: -kv[1][1]):
            print(k, *v)

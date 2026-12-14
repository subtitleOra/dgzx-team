"""Check the pilot's JSON changes without opening the private Blender file."""
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = json.loads((ROOT / "baseline.json").read_text(encoding="utf-8-sig"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def collect(folder):
    tasks = []
    owners = {}
    for path in sorted(folder.glob("*/patch.json")):
        code = path.parent.name
        require(re.fullmatch("[A-Z]+-[0-9]+", code), f"任务编号应类似 GYM-01: {code}")
        evidence = (path.parent / "evidence.md").read_text(encoding="utf-8-sig")
        require(evidence.strip(), f"{code} 需要来源说明")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        require(set(data) == {"base", "object", "vertices", "moves"}, f"{code} 字段错误")
        require(data["base"] == BASE["id"], f"{code} 基线不一致")
        obj = data["object"]
        require(isinstance(obj, str) and obj.strip(), f"{code} 缺少对象名")
        require(obj not in owners, f"{code} 与 {owners.get(obj)} 重复修改 {obj}")
        owners[obj] = code
        size = data["vertices"]
        require(type(size) is int and size > 0, f"{code} 顶点数无效")
        moves = data["moves"]
        require(isinstance(moves, list) and moves, f"{code} 缺少位移")
        seen = set()
        for move in moves:
            require(set(move) == {"indices", "delta_local"}, f"{code} 位移字段错误")
            indices, delta = move["indices"], move["delta_local"]
            require(isinstance(indices, list) and indices, f"{code} 顶点列表为空")
            for i in indices:
                require(type(i) is int and 0 <= i < size and i not in seen,
                        f"{code} 重复或越界的顶点 {i}")
                seen.add(i)
            require(isinstance(delta, list) and len(delta) == 3 and any(delta)
                    and all(type(x) in (float, int) and math.isfinite(x) for x in delta),
                    f"{code} 无效局部位移")
        tasks.append((code, data))
    return tasks


if __name__ == "__main__":
    print(BASE["id"], "patches:", len(collect(ROOT / "changes")))

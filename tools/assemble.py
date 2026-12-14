"""Run with Blender in background. Only read approved data patches."""
import hashlib
import sys
from pathlib import Path
import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check import BASE, ROOT, collect, require

args = sys.argv[sys.argv.index("--") + 1:]
require(len(args) in (1, 2), "需要基线文件路径，可另加一个新输出路径")
src = Path(args[0]).resolve(strict=True)
with src.open("rb") as stream:
    require(hashlib.file_digest(stream, "sha256").hexdigest() == BASE["sha256"], "基线 SHA-256 不符")
if len(args) == 2:
    dest = Path(args[1]).resolve()
    require(dest.suffix.lower() == ".blend" and dest != src and not dest.exists(), "请指定全新的 .blend 路径")
    require(not dest.is_relative_to(ROOT), "请将模型放在仓库外")
tasks = collect(ROOT / "changes")
bpy.ops.wm.open_mainfile(filepath=str(src), load_ui=False, use_scripts=False)
D = bpy.data
require(len(D.objects) == BASE["objects"] and len(D.scenes) == BASE["scenes"], "场景或对象数不同")
require(all(s.unit_settings.system == BASE["unit"] and
            s.unit_settings.scale_length == BASE["scale_length"] for s in D.scenes), "长度单位不一致")
for code, patch in tasks:
    obj = D.objects.get(patch["object"])
    require(obj and obj.type == "MESH" and not obj.library and not obj.data.shape_keys,
            f"{code} 只支持无形态键的本地网格对象")
    require(len(obj.data.vertices) == patch["vertices"], f"{code} 顶点数不匹配")
    print(code, obj.name, "mesh users before:", obj.data.users)
    if obj.data.users > 1:
        obj.data = obj.data.copy()
    for move in patch["moves"]:
        offset = Vector(move["delta_local"])
        for index in move["indices"]:
            obj.data.vertices[index].co += offset
    obj.data.update()
    require(not obj.data.validate(verbose=True, clean_customdata=False), f"{code} 网格需修复")
print("BASE OK", BASE["id"], "patches:", len(tasks))
if len(args) == 2:
    require(tasks, "没有补丁，无需另存")
    require("FINISHED" in bpy.ops.wm.save_as_mainfile(filepath=str(dest), copy=True,
            compress=True, relative_remap=True), "保存失败")

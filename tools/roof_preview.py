"""Create an isolated, annotated diagnostic Blender scene, without loading the school file."""
import sys
import json
from pathlib import Path
import bpy

source, dest = map(Path, sys.argv[sys.argv.index("--") + 1:])
if dest.exists() or dest.suffix != ".blend":
    raise ValueError("请指定未使用的 .blend 路径")
report = json.loads(source.read_text(encoding="utf8"))
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.name = "主楼屋面 · 局部对比，非实测"
scene.unit_settings.system = "METRIC"
for label, details in report["jobs"].items():
    a,b,c,d = report["areas"][label]
    for name,z,rgb in [("原结构面", report["base_z"], (.10,.33,.65)), ("点云候选面", details["fit"]["z"], (.92,.43,.07))]:
        if z is None:
            continue
        bpy.ops.mesh.primitive_plane_add(location=((a+b)/2,(c+d)/2,z))
        ob = bpy.context.object
        ob.name = f"{label} · {name} Z={z:.3f}"
        ob.scale = ((b-a)/2,(d-c)/2,1)
        mat = bpy.data.materials.new(ob.name)
        mat.diffuse_color = (*rgb,1)
        ob.data.materials.append(mat)
        ob["decision"] = details["check"]["status"]
        if name == "原结构面":
            ob.display_type = "WIRE"
bpy.data.texts.new("核对报告.json").write(source.read_text(encoding="utf8"))
for area in bpy.context.screen.areas:
    if area.type == "VIEW_3D":
        view = area.spaces.active
        view.shading.color_type = "MATERIAL"
        view.region_3d.view_location = (53,41,32.7)
        view.region_3d.view_distance = 83
bpy.ops.wm.save_as_mainfile(filepath=str(dest.resolve()), compress=True)

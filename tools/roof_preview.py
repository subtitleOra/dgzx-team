"""Create an isolated, annotated diagnostic Blender scene, without loading the school file.

Can be executed either directly inside Blender (`blender -b ... -P tools/roof_preview.py -- report.json roof.blend`)
or from regular Python (`python tools/roof_preview.py report.json roof.blend`), in which case it auto-resolves
`blender.exe` and re-invokes itself headless.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _resolve_blender_exe():
    for env_key in ("DGZX_BLENDER_EXE", "BLENDER_EXE"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return val
    found = shutil.which("blender") or shutil.which("blender.exe")
    if found:
        return found
    for cand in (
        r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe",
        r"D:\SteamLibrary\steamapps\common\Blender\blender.exe",
    ):
        if Path(cand).is_file():
            return cand
    hits = sorted(glob.glob(r"C:\Program Files\Blender Foundation\Blender*\blender.exe"), reverse=True)
    if hits:
        return hits[0]
    raise FileNotFoundError("blender.exe not found; set DGZX_BLENDER_EXE or add Blender to PATH")


try:
    import bpy
except ImportError:
    cli_args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    if len(cli_args) != 2:
        raise SystemExit("Usage: python tools/roof_preview.py <report.json> <output.blend>")
    blender = _resolve_blender_exe()
    cmd = [
        blender, "-b", "--factory-startup", "--disable-autoexec", "-t", "1",
        "--python-exit-code", "1", "-P", str(Path(__file__).resolve()), "--", *cli_args,
    ]
    raise SystemExit(subprocess.run(cmd, check=False).returncode)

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

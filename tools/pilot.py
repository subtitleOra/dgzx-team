"""Run one finite local survey, then create and reopen the diagnostic blend."""
from pathlib import Path
import argparse
import subprocess
import sys
import time

root = Path(__file__).resolve().parents[1]
p = argparse.ArgumentParser()
p.add_argument("--work",type=Path,default=root.parents[2]/"2026-12-13/e-dongguan-high-school-memo/work")
p.add_argument("--out",type=Path,default=root.parent/"private"/time.strftime("pilot-%Y%m%d-%H%M%S"))
p.add_argument("--blender",default=r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe")
p.add_argument("--codex",action="store_true",help="Use individual Codex account to select followup actions")
args = p.parse_args()
out = args.out.resolve()
if out.is_relative_to(root) or out.exists():
    p.error("请指定仓库外的新目录")
subprocess.run([sys.executable,root/"tools/dispatch.py","local",args.work,"--out",out,
                *(["--codex"] if args.codex else [])], check=True)
bl = [args.blender,"-b","--factory-startup","--disable-autoexec","-t","1","--python-exit-code","1"]
subprocess.run([*bl,"-P",root/"tools/roof_preview.py","--",out/"report.json",out/"roof.blend"],check=True)
subprocess.run([*bl,out/"roof.blend","--python-expr",
                "import bpy;assert len(bpy.data.objects)>=3 and '核对报告.json' in bpy.data.texts"],check=True)
print(out)

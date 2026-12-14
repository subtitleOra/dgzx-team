"""Optional advisory stage. Prompts include numeric diagnostics only, no attached media."""
import glob
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

OPTIONS = ["more_views", "check_datum", "need_control"]
SCHEMA = {"type":"object", "properties":{"next":{"type":"string","enum":OPTIONS}},
          "required":["next"],"additionalProperties":False}


def resolve_codex_exe():
    """Auto-resolve codex.exe even when not on PATH (env -> PATH -> WindowsApps winreg -> ~/.codex)."""
    for env_key in ("DGZX_CODEX_EXE", "CODEX_EXE"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return val
    found = shutil.which("codex") or shutil.which("codex.exe")
    if found:
        return found
    try:
        import winreg

        key_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as root:
            idx, pkgs = 0, []
            while True:
                try:
                    name = winreg.EnumKey(root, idx)
                    idx += 1
                    if name.startswith("OpenAI.Codex_"):
                        pkgs.append(name)
                except OSError:
                    break
            for name in sorted(pkgs, reverse=True):
                try:
                    with winreg.OpenKey(root, name) as sub:
                        pkg_root, _ = winreg.QueryValueEx(sub, "PackageRootFolder")
                        exe = Path(pkg_root) / "app" / "resources" / "codex.exe"
                        if exe.is_file():
                            return str(exe)
                except OSError:
                    continue
    except Exception:
        pass
    for pattern in (
        r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe",
    ):
        hits = sorted(glob.glob(pattern), reverse=True)
        if hits:
            return hits[0]
    home = Path.home()
    for cand in (
        home / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe",
        home / ".codex" / ".sandbox-bin" / "codex.exe",
    ):
        if cand.is_file():
            return str(cand)
    return "codex"


def recommend(prior):
    facts = {}
    for stage in ("fit","check","followup"):
        facts[stage] = {k:prior[stage][k] for k in
                        ("train","z","holdout","before","after","p90","angle","peak_z","base_score","peak_score")
                        if type(prior[stage].get(k)) in (int,float)}
    prompt = ("只根据以下数字选择一项后续复核动作。禁止调用工具、浏览或读写文件。"
              "屋面结构面模型高度 32.14，z 是稀疏点云拟合值。before/after 是留出点的中位绝对残差。"
              "peak_score 是双视角同一平面纹理匹配峰值，低于 0.35 可信度弱。所有结果共用同一坐标解。"
              "more_views 表示再找机位，check_datum 表示对比邻区高程基准，need_control 表示需要外部已知尺寸。"
              "不得作出发布或改动模型的决定。"+json.dumps(facts,allow_nan=False))
    with tempfile.TemporaryDirectory() as directory:
        schema = Path(directory)/"schema.json"
        schema.write_text(json.dumps(SCHEMA),encoding="utf8")
        out = Path(directory)/"decision.json"
        cmd = [resolve_codex_exe(),"exec","--ignore-user-config","--ephemeral","--skip-git-repo-check",
               "-s","read-only","-m","gpt-6.3-astra","--output-schema",str(schema),"-o",str(out),"-"]
        env = os.environ.copy()
        env.pop("DGZX_TOKEN",None)
        subprocess.run(cmd, cwd=directory, env=env, input=prompt.encode("utf8"),
                       stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=100,check=True)
        answer = json.loads(out.read_text(encoding="utf8"))
        if answer.get("next") not in OPTIONS:
            raise ValueError("非允许的复核动作")
        return answer["next"]

"""Bounded jobs for the DGZX main roof. Read-only inputs. No arbitrary remote code."""
import hashlib
import re
from pathlib import Path
import numpy as np

AREAS = {"west": [4, 29, 35, 48], "center": [32, 69, 35, 40], "east": [78, 103, 35, 48]}
BASE_Z = 32.14  # structural roof slab in pilot, excluding texture overlay and parapet
STAGES = ["find", "fit", "check", "followup"]


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Survey:
    def __init__(self, root):
        self.root = Path(root)
        self.revision = [digest(self.root / p) for p in ["level.npz", "views.npz"]]
        with np.load(self.root / "level.npz", allow_pickle=False) as cloud:
            self.points = cloud["points"]
        with np.load(self.root / "views.npz", allow_pickle=False) as poses:
            self.poses = {k: poses[k] for k in poses.files}

    def frames(self, area, level, extra=False):
        a, b, c, d = AREAS[area]
        corners = np.array([[x, y, level] for x in [a, b] for y in [c, d]])
        ranked = []
        for name, m in self.poses.items():
            if not re.fullmatch(r"[0-9]{2}_[0-9]+[.]jpg", name):
                continue
            # Source camera model: SIMPLE_RADIAL, 1600 x 900 work frames.
            q = (corners - m[:3, 3]) @ m[:3, :3].T
            if q[:, 2].min() <= 0 or m[2, 2] > (-0.32 if extra else -0.55):
                continue
            f, cx, cy, k = m[3]
            xy = q[:, :2] / q[:, 2:]
            pixels = xy * f * (1 + k * (xy**2).sum(1, keepdims=True)) + [cx, cy]
            if np.any(pixels < 12) or np.any(pixels > [1588, 888]):
                continue
            score = f / q[:, 2].mean() * abs(m[2, 2])
            ranked.append((-float(score), name))
        found = {}
        for _, name in sorted(ranked):
            src = name.split("_")[0]
            path = self.root / "frames" / name
            group = (src, int(name[3:-4])//6) if extra else src
            if group not in found and path.is_file():
                found[group] = {"frame": name, "sha256": digest(path)}
            if len(found) == (12 if extra else 4):
                break
        return list(found.values())

    def sweep(self, area, frames):
        """Cross-view photometric consistency, indicative only. Same SfM pose solution."""
        import cv2
        cv2.setNumThreads(1)
        a,b,c,d = AREAS[area]
        u,v = np.meshgrid(np.arange(a,b,.10), np.arange(c,d,.10))
        views = []
        for entry in frames[:2]:
            name = entry["frame"]
            if not re.fullmatch(r"[0-9]{2}_[0-9]+[.]jpg", name) or name not in self.poses:
                raise ValueError("非本地相机")
            path = self.root / "frames" / name
            if digest(path) != entry["sha256"]:
                raise ValueError("帧版本不同")
            im = cv2.imdecode(np.fromfile(path,dtype=np.uint8),cv2.IMREAD_GRAYSCALE)
            if im is None or im.shape != (900,1600):
                return {"status":"missing_work_frame"}
            views.append((im,self.poses[name]))
        if len(views) < 2:
            return {"status":"need_another_view"}
        center = np.array([(a+b)/2,(c+d)/2,BASE_Z])
        rays = [m[:3,3]-center for _,m in views]
        angle = float(np.degrees(np.arccos(np.clip(np.dot(*[r/np.linalg.norm(r) for r in rays]),-1,1))))
        def score(z):
            xyz = np.stack((u,v,np.full_like(u,z)),axis=-1)
            ims = []
            for im,m in views:
                q = (xyz - m[:3,3]) @ m[:3,:3].T
                xy = q[:,:,:2]/q[:,:,2:]
                f,cx,cy,k = m[3]
                px = xy*f*(1+k*(xy**2).sum(2,keepdims=True))+[cx,cy]
                if np.any(px<1) or np.any(px>[1598,898]):
                    return -1.
                patch = cv2.remap(im,px.astype(np.float32),None,cv2.INTER_LINEAR).astype(np.float32)
                patch -= cv2.GaussianBlur(patch,(0,0),3)
                ims.append(patch)
            return float(np.mean(ims[0]*ims[1]) / max(1e-6,np.std(ims[0])*np.std(ims[1])))
        heights = np.arange(30.5,35.51,.05)
        scores = [score(h) for h in heights]
        best = int(np.argmax(scores))
        reliable = angle >= 5 and scores[best] > .35 and 0 < best < len(scores)-1
        return dict(angle=round(angle,1),peak_z=round(float(heights[best]),2),
                    base_score=round(score(BASE_Z),3), peak_score=round(scores[best],3),
                    status="check_reference" if reliable else "weak_pair")

    def run(self, area, stage, prior, action=None):
        if stage == "plan":
            if action == "more_views":
                old = [f["frame"] for f in prior["find"]["candidates"]]
                more = [f for f in self.frames(area, BASE_Z, True) if f["frame"] not in old]
                tests = []
                for entry in more:
                    match = next((f for f in prior["find"]["candidates"]
                                  if f["frame"][:2]!=entry["frame"][:2]),None)
                    if match:
                        pair = [entry,match]
                        tests.append(dict(pair=[f["frame"] for f in pair],**self.sweep(area,pair)))
                return dict(action=action, additional=more, tests=tests, status="review_new_views")
            if action == "check_datum":
                return dict(action=action, offsets={k:round(f["z"]-BASE_Z,4) if f["z"] is not None else None
                            for k in AREAS for f in [self.run(k,"fit",{})]},status="review_datum")
            if action == "need_control":
                return dict(action=action, status="await_external_control")
            raise ValueError("无效的后续动作")
        if stage == "find":
            return {"candidates": self.frames(area, BASE_Z)}
        if stage == "followup":
            if prior["check"]["status"] == "candidate_only":
                return {"status":"independent_review"}
            return self.sweep(area,prior["find"]["candidates"])
        a, b, c, d = AREAS[area]
        x, y, z = self.points.T
        # Fixed search band excludes ground and upper service structures.
        mask = (x > a) & (x < b) & (y > c) & (y < d) & (z > 29) & (z < 36)
        # Split in spatial tiles. Both partitions still share the same SfM solution.
        test = (np.floor(x / 3) + 2 * np.floor(y / 3)) % 4 == 0
        if stage == "fit":
            train = z[mask & ~test]
            return {"train": len(train), "z": round(float(np.median(train)), 4) if len(train) >= 30 else None}
        if stage != "check":
            raise ValueError(stage)
        hold = z[mask & test]
        zhat = prior["fit"]["z"]
        result = {"holdout": len(hold), "status": "need_evidence"}
        if len(hold) < 15 or zhat is None:
            return result
        before, after = [round(float(np.median(abs(hold - h))), 4) for h in (BASE_Z, zhat)]
        result.update(before=before, after=after, p90=round(float(np.percentile(abs(hold - zhat), 90)), 4))
        if after >= before:
            result["status"] = "reject"
        elif abs(zhat - BASE_Z) > 0.30 or result["p90"] > 0.35:
            result["status"] = "check_datum_and_surface"
        elif len(prior["find"]["candidates"]) >= 2:
            result["status"] = "candidate_only"
        return result

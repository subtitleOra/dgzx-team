"""Code-as-CAD parametric Blender 5.3 builder for DGZX Main Building Roof (`MAIN-ROOF`).

Conforms to AGENTS.md modular geometry convention:
  - Exposes `build(scene, collection, params=None)` (no global state, no file writes).
  - Never mutates world origin, unit system (METRIC, scale 1.0), cameras, or other collections.
  - All dimensions are in METERS in the unified DGZX 2025 world coordinate system (`datum.json`).

Initial elevation `32.14m` reflects the pilot-03 baseline structural slab (`BASE_Z`).
Photogrammetry (`level.npz` / Team02) indicates ~+1.06m to +1.11m systematic elevation offset
across `west` (33.25m), `center` (33.20m), and `east` (33.20m) — edit `PARAMS` only after
datum & visual overlay review confirms whether the offset is slab/screed/parapet or datum drift.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

BUILDING_CODE = "MAIN-ROOF"
MODULE_VERSION = "0.1.0"

# Parametric architectural specification (meters, unified DGZX world frame)
PARAMS: Dict[str, Any] = {
    "deck_xy": [-1.0, 108.0, 32.5, 51.5],
    "deck_base_z": 32.14,
    "slab_thickness": 0.30,
    "parapet_height": 1.10,
    "parapet_thickness": 0.28,
    "zones": {
        "west": {
            "xy": [4.0, 29.0, 35.0, 48.0],
            "slab_z": 32.14,
            "screed_thickness": 0.12,
        },
        "center": {
            "xy": [32.0, 69.0, 35.0, 40.0],
            "slab_z": 32.14,
            "screed_thickness": 0.12,
        },
        "east": {
            "xy": [78.0, 103.0, 35.0, 48.0],
            "slab_z": 32.14,
            "screed_thickness": 0.12,
        },
    },
    # Rooftop cores (stairwells, elevator overruns, water tank / MEP enclosures)
    "rooftop_cores": [
        {"name": "MainRoof_Core_West", "xy": [1.5, 6.5, 45.0, 51.0], "height": 3.40},
        {"name": "MainRoof_Core_CenterWest", "xy": [30.0, 36.0, 43.5, 51.0], "height": 3.80},
        {"name": "MainRoof_Core_CenterEast", "xy": [68.5, 74.5, 43.5, 51.0], "height": 3.80},
        {"name": "MainRoof_Core_East", "xy": [101.5, 106.5, 45.0, 51.0], "height": 3.40},
    ],
    # Central atrium / skylight curbs along north-central strip
    "skylights": [
        {"name": "MainRoof_Skylight_Center", "xy": [38.0, 66.0, 41.2, 46.8], "height": 1.45},
    ],
    # MEP / water tank plinths
    "mep_pads": [
        {"name": "MainRoof_WaterTank_West", "xy": [11.0, 18.0, 45.8, 49.5], "height": 1.90},
        {"name": "MainRoof_WaterTank_East", "xy": [88.0, 95.0, 45.8, 49.5], "height": 1.90},
    ],
}


def _merged_params(overrides: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    import copy

    cfg = copy.deepcopy(PARAMS)
    if not overrides:
        return cfg
    for key, val in overrides.items():
        if key == "zones" and isinstance(val, dict):
            for zname, zcfg in val.items():
                if zname in cfg["zones"] and isinstance(zcfg, dict):
                    cfg["zones"][zname].update(zcfg)
                else:
                    cfg["zones"][zname] = zcfg
        else:
            cfg[key] = val
    return cfg


def _box_spec(name: str, x0: float, x1: float, y0: float, y1: float, z0: float, z1: float, role: str) -> Dict[str, Any]:
    return {
        "name": name,
        "bounds": [float(x0), float(x1), float(y0), float(y1), float(z0), float(z1)],
        "role": role,
    }


def compute_primitives(params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Return deterministic list of axis-aligned architectural box primitives in world coordinates."""
    cfg = _merged_params(params)
    dx0, dx1, dy0, dy1 = [float(v) for v in cfg["deck_xy"]]
    base_z = float(cfg["deck_base_z"])
    slab_t = float(cfg["slab_thickness"])
    para_h = float(cfg["parapet_height"])
    para_t = float(cfg["parapet_thickness"])

    prims: List[Dict[str, Any]] = []

    # 1. Structural main roof deck slab
    prims.append(_box_spec("MainRoof_DeckSlab", dx0, dx1, dy0, dy1, base_z - slab_t, base_z, "deck"))

    # 2. Three calibrated roof measurement zones (west / center / east)
    for zname, zcfg in cfg["zones"].items():
        zx0, zx1, zy0, zy1 = [float(v) for v in zcfg["xy"]]
        zz = float(zcfg["slab_z"])
        zt = float(zcfg.get("screed_thickness", 0.12))
        prims.append(_box_spec(f"MainRoof_Zone_{zname}", zx0, zx1, zy0, zy1, zz - zt, zz, f"zone_{zname}"))

    # 3. Perimeter parapet walls (south, north, west, east)
    z_para_top = base_z + para_h
    prims.append(_box_spec("MainRoof_Parapet_South", dx0, dx1, dy0, dy0 + para_t, base_z, z_para_top, "parapet"))
    prims.append(_box_spec("MainRoof_Parapet_North", dx0, dx1, dy1 - para_t, dy1, base_z, z_para_top, "parapet"))
    prims.append(
        _box_spec(
            "MainRoof_Parapet_West", dx0, dx0 + para_t, dy0 + para_t, dy1 - para_t, base_z, z_para_top, "parapet"
        )
    )
    prims.append(
        _box_spec(
            "MainRoof_Parapet_East", dx1 - para_t, dx1, dy0 + para_t, dy1 - para_t, base_z, z_para_top, "parapet"
        )
    )

    # 4. Stairwell / elevator cores
    for core in cfg.get("rooftop_cores", []):
        cx0, cx1, cy0, cy1 = [float(v) for v in core["xy"]]
        ch = float(core["height"])
        prims.append(_box_spec(core["name"], cx0, cx1, cy0, cy1, base_z, base_z + ch, "core"))

    # 5. Skylight curbs
    for sky in cfg.get("skylights", []):
        sx0, sx1, sy0, sy1 = [float(v) for v in sky["xy"]]
        sh = float(sky["height"])
        prims.append(_box_spec(sky["name"], sx0, sx1, sy0, sy1, base_z, base_z + sh, "skylight"))

    # 6. Water-tank / MEP plinths
    for mep in cfg.get("mep_pads", []):
        mx0, mx1, my0, my1 = [float(v) for v in mep["xy"]]
        mh = float(mep["height"])
        prims.append(_box_spec(mep["name"], mx0, mx1, my0, my1, base_z, base_z + mh, "mep"))

    return prims


def export_wireframe_geometry(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Pure-Python geometry export (vertices, edges, bbox, zone elevations) for fast overlays/tests."""
    cfg = _merged_params(params)
    prims = compute_primitives(cfg)
    verts: List[List[float]] = []
    edges: List[Tuple[int, int]] = []
    box_edges = [
        (0, 1), (1, 2), (2, 3), (3, 0),
        (4, 5), (5, 6), (6, 7), (7, 4),
        (0, 4), (1, 5), (2, 6), (3, 7),
    ]

    xs: List[float] = []
    ys: List[float] = []
    zs: List[float] = []
    for prim in prims:
        x0, x1, y0, y1, z0, z1 = prim["bounds"]
        xs.extend([x0, x1])
        ys.extend([y0, y1])
        zs.extend([z0, z1])
        base = len(verts)
        verts.extend(
            [
                [x0, y0, z0],
                [x1, y0, z0],
                [x1, y1, z0],
                [x0, y1, z0],
                [x0, y0, z1],
                [x1, y0, z1],
                [x1, y1, z1],
                [x0, y1, z1],
            ]
        )
        for a, b in box_edges:
            edges.append((base + a, base + b))

    bbox = [min(xs), max(xs), min(ys), max(ys), min(zs), max(zs)] if xs else [0, 0, 0, 0, 0, 0]
    zone_elevations = {k: float(v["slab_z"]) for k, v in cfg["zones"].items()}
    return {
        "building_code": BUILDING_CODE,
        "module_version": MODULE_VERSION,
        "vertices": verts,
        "edges": edges,
        "bbox": bbox,
        "deck_base_z": float(cfg["deck_base_z"]),
        "zone_elevations": zone_elevations,
        "primitive_count": len(prims),
    }


def _get_or_create_material(name: str, rgba: Tuple[float, float, float, float]):
    import bpy

    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = bpy.data.materials.new(name=name)
    mat.diffuse_color = rgba
    if hasattr(mat, "roughness"):
        mat.roughness = 0.75
    return mat


def _create_box_object(name: str, bounds: Sequence[float], mat, collection):
    import bmesh
    import bpy

    x0, x1, y0, y1, z0, z1 = [float(v) for v in bounds]
    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    v0 = bm.verts.new((x0, y0, z0))
    v1 = bm.verts.new((x1, y0, z0))
    v2 = bm.verts.new((x1, y1, z0))
    v3 = bm.verts.new((x0, y1, z0))
    v4 = bm.verts.new((x0, y0, z1))
    v5 = bm.verts.new((x1, y0, z1))
    v6 = bm.verts.new((x1, y1, z1))
    v7 = bm.verts.new((x0, y1, z1))
    bm.faces.new((v0, v3, v2, v1))  # bottom
    bm.faces.new((v4, v5, v6, v7))  # top
    bm.faces.new((v0, v1, v5, v4))  # south
    bm.faces.new((v2, v3, v7, v6))  # north
    bm.faces.new((v0, v4, v7, v3))  # west
    bm.faces.new((v1, v2, v6, v5))  # east
    bm.normal_update()
    bm.to_mesh(mesh)
    bm.free()

    obj = bpy.data.objects.new(name, mesh)
    obj.data.materials.append(mat)
    collection.objects.link(obj)
    return obj


def build(scene, collection, params: Optional[Dict[str, Any]] = None) -> List[Any]:
    """Build parametric Main Building Roof geometry into `collection` inside `scene`.

    Strictly follows `AGENTS.md`:
      - Does NOT touch world origin, `scene.unit_settings`, cameras, or other collections.
      - Creates objects exclusively in the provided `collection`.
    """
    palette = {
        "deck": ("DGZX_MainRoof_DeckMat", (0.72, 0.74, 0.76, 1.0)),
        "zone_west": ("DGZX_MainRoof_ZoneWestMat", (0.20, 0.56, 0.85, 1.0)),
        "zone_center": ("DGZX_MainRoof_ZoneCenterMat", (0.24, 0.72, 0.62, 1.0)),
        "zone_east": ("DGZX_MainRoof_ZoneEastMat", (0.90, 0.52, 0.18, 1.0)),
        "parapet": ("DGZX_MainRoof_ParapetMat", (0.86, 0.83, 0.78, 1.0)),
        "core": ("DGZX_MainRoof_CoreMat", (0.80, 0.78, 0.74, 1.0)),
        "skylight": ("DGZX_MainRoof_SkylightMat", (0.42, 0.68, 0.82, 1.0)),
        "mep": ("DGZX_MainRoof_MEPMat", (0.58, 0.60, 0.64, 1.0)),
    }

    created = []
    for prim in compute_primitives(params):
        mat_name, rgba = palette.get(prim["role"], ("DGZX_MainRoof_DefaultMat", (0.7, 0.7, 0.7, 1.0)))
        mat = _get_or_create_material(mat_name, rgba)
        obj = _create_box_object(prim["name"], prim["bounds"], mat, collection)
        obj["dgzx_building_code"] = BUILDING_CODE
        obj["dgzx_role"] = prim["role"]
        created.append(obj)
    return created

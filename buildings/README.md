# DGZX Code-as-CAD Building Modules (`buildings/`)

本目录存放东莞中学（莞城本部，2025 基线）各建筑单体的 **Code-as-CAD 参数化 Blender 5.3 建模模块**，供校友与 `gpt-6.3-astra` 自动建模闭环迭代编辑。

## 模块接口规范（与 `AGENTS.md` 保持一致）

每个建筑目录（如 `buildings/main_roof/build.py`，或按任务编号镜像于 `modules/<CODE>/build.py`）须满足：

1. **统一入口**：暴露 `build(scene, collection, params=None) -> list[bpy.types.Object]`，仅向传入的 `collection` 中创建网格与材质对象。
2. **只读基线约束**：严禁修改世界原点、场景单位（`METRIC`, `scale_length=1.0`）、已标定相机、地形、公共材质或其他建筑集合；严禁在 `build()` 内保存覆盖 `.blend` 文件。
3. **无全局副作用**：可独立导入，不共享可变全局状态、随机种子或外部文件路径。
4. **坐标系锁定**：所有顶点坐标均以 `datum.json` 中的统一世界坐标系（单位：米，+X 东、+Y 北、+Z 上）编写。
5. **可选轻量线框导出**：推荐同时提供纯 Python `export_wireframe_geometry(params=None)`，便于快速几何校验与离线单元测试。

## 当前可用模块

| 目录 / 任务编号 | 对应对象 | 说明 |
| --- | --- | --- |
| `buildings/main_roof/build.py` (`MAIN-ROOF`) | 主教学楼屋面（西/中/东三区、女儿墙、天窗与核心筒） | 初始结构面标高 `32.14m`（精修 03 基线），用于验证 `+1.06m~+1.11m` 点云高程基准漂移检测与 2x2 叠加诊断渲染闭环。 |

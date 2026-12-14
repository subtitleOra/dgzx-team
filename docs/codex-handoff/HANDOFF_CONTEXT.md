# 东莞中学（莞城本部 · 2025 基线）Codex 协作交接指南（Master Handoff Context）

> **适用对象**：参与东莞中学高精度三维重建的校友维护者、新加入的协作节点，以及接续建模/校准/复核任务的 Codex (`gpt-6.3-astra`) 会话。  
> **公开仓库**：`https://github.com/subtitleOra/dgzx-team`  
> **建模基线 Release**：`https://github.com/subtitleOra/dgzx-team/releases/tag/v0.4-modeling-baseline`  
> **配套交接文件**：[SESSION_DIGEST.md](SESSION_DIGEST.md) · [PROVENANCE_AND_SOURCES.md](PROVENANCE_AND_SOURCES.md) · [CODEX_COLLAB_PACK.json](CODEX_COLLAB_PACK.json)

---

## 1. 项目使命与重建边界

- **唯一目标校区**：**广东省东莞市莞城区东正路 62 号 · 东莞中学（莞城高中本部）**，横跨东正路南北两区（北区：主教学楼、高三教学楼、绿瓦楼、进士故居、东正报功祠、图书馆、科学馆与天文台楼；南区：体育馆与泳池附馆、2025 年 1 月新完工操场、A/B/C/D 四栋学生宿舍与饭堂；中轴：东正路南北校门与过街天桥；外围：邻近老城区街坊示意体量）。
- **时间基准**：以 **2025 年 3 月本地航拍**为全校现状几何基准；室内与细部公开资料跨越 **2021–2026 年**，不同年代装修与改造必须显式标注年代，不可混拼。
- **严格排除干扰校区**：搜集公开图文或校友素材时，必须剔除「东莞中学松山湖学校」「东莞中学初中部」「东莞中学南城学校」「东华高级中学」及 2025 年 1 月前的旧南区操场照片。
- **精度与用途声明**：全校当前为基于多视角摄影测量与实拍对照的视觉三维重建，比例暂由球场与跑道尺度估算，**缺少全校实测控制点或带标尺施工图纸**。严禁在缺乏 Grade A 实测依据时宣称「厘米级真实精度」，不得用于测绘、施工或路线指引。

---

## 2. 建模演进路线（初版 → 精修 02 → 精修 03 → 精修 04）

全部历史建模均在 Windows 11 + Blender 5.3.0 (Cycles / OptiX) 下以「Python 脚本驱动生成 + 局部 `bmesh` 精修 + 离线 HTML 滑动对照」推进：

| 阶段 | 核心产物 | 规模与视口性能 | 关键演进与核对依据 |
| --- | --- | --- | --- |
| **初版 (`v0.1`)** | `东莞中学_莞城高中本部.blend` (62.7 MB) | 5 场景 / 1,318 对象 / 78 材质 / 15 张内嵌贴图 | 573 帧 COLMAP 全局 SfM 稀疏点云 (99,138 点) + 0.5m 航拍表面重建；南北区楼群、高三二层按疏散平面图 (`201`–`212`) 建分隔、八人寝推定、周边民房及 17 视角对照页。 |
| **精修 02 (`v0.2`)** | `东莞中学_莞城本部_精修02.blend` (80.3 MB) + **流畅版** (80.5 MB) | 6 场景 / 2,032 对象 / 127 材质 / 42 张贴图 / 30 相机；**流畅版将实体视口从 4,303 万面降至 308 万面，单帧耗时 5,640 ms → 9.82 ms (RTX 5070 Ti)** | 新增场景 `06 · 街区透视与机位对照` 与远景集合；重做高三楼首层架空/西端外露楼梯/瓷砖腰线、进士故居硬山翘脊与灰砖瓦面、绿瓦楼连廊、宿舍花槽与晾衣廊、看台退离跑道外沿；通过视口替身与 `F12` 完整细节分离实现 574× 视口提速（终渲像素最大差异 ≤ 1/255）。 |
| **精修 03 (`v0.3`)** | `东莞中学_精修03_流畅版.blend` (86.9 MB) + **协作锁定基线 `pilot.blend`** (82.25 MB) | 精修 03 成品 7 场景 (含 `07 · 精修机位 32–43`)，视口 358 万面，中位帧耗时 **10.94 ms**；锁定快照 `pilot.blend` 为 6 场景 / 2,816 对象 | 将主教学楼 2–5 层 40 间教室与高三楼彻底解耦（按设计访谈加深至约 85 m² / 10×8.5 m 轴线，补明装风管、方形天花机、红管线、格栅灯、绿板白屏、圆管桌椅）；按 2026 校友联赛实拍推翻旧双侧蓝看台，重建为**单侧珊瑚粉阶梯看台 + 长边深红幕布舞台 + 双侧屏**；细化体育馆卷边铝板檐口与柱间浅拱、东正路北门可旋转双扇门。 |
| **精修 04 (`v0.4`)** | `DGZX_JingXiu04_Smooth.blend` (原名 `东莞中学_精修04_流畅版.blend`, 93.57 MB) | 在精修 03 流畅版基础上定向重建天桥与体育馆外壳（最新全校视觉参考） | 响应实拍纠偏：用多视角射线三角化将东正路天桥平桥面从 ~28 m 修正为 ~13 m，重做「直梯→平台→扇形踏步 + 分段花槽」与南侧落梯空间；将体育馆单脊屋顶重做为**双翼外展曲面银顶 + 中央弯曲凹槽**，抬升下檐露出环廊；补南侧泳池附馆弧形白墙、竖向窄窗与屋顶连续拱架；从 4K 视频第 3 秒做单应校正 (`relief.npz`) 还原西门体育浅浮雕与雨棚风化面，改西门楼梯为沿平台向南北两侧下行。 |

> **基线策略说明**：  
> - **协作补丁与自动化校准锁定基线**：统一使用 `pilot-03-5a679b9a`（Release 中的 `pilot.blend`，与 `baseline.json` / `datum.json` 逐字节一致），避免因原工程脚本持续覆盖而导致顶点索引漂移。  
> - **最新全校几何参考**：查看或参照天桥、体育馆双翼屋面与泳池附馆最新形态时，下载 Release 中的 `DGZX_JingXiu04_Smooth.blend`。下一轮大基线换版须由维护者按 `README.md` 流程重新计算 SHA-256 并归档旧补丁。

---

## 3. 锁定基线、坐标系与摄影测量规格

详细机器可读定义见仓库根目录 [baseline.json](../../baseline.json) 与 [datum.json](../../datum.json)。

### 3.1 基线与坐标系不变量

| 参数 | 锁定值 |
| --- | --- |
| 基线编号 (`baseline.id`) | `pilot-03-5a679b9a` |
| `pilot.blend` SHA-256 | `5a679b9a472d50ffc276bda20bab5cb6f2913a738e34251c27257cc68427096b` |
| `DGZX_JingXiu04_Smooth.blend` SHA-256 | `bd9c16785257dbf03cf05879d9ddacfbb77ad33806e94454de8f1c63daafb67b` |
| Blender 版本 | `5.3.0`（公制 `METRIC`，`scale_length = 1.0`） |
| 锁定快照对象/场景数 | `2,816` 对象 / `6` 场景 |
| 世界坐标系 | 右手系：`+X` 东、`+Y` 北、`+Z` 上；校域包围盒 `X ∈ [-140, 160]`、`Y ∈ [-190, 160]`、`Z ∈ [-6, 60]` (m) |

### 3.2 摄影测量稀疏重建规格 (`dgzx-sfm-sparse-pack.zip`)

| 参数 | 数值 / 约定 |
| --- | --- |
| 配准规模 | 583 筛选帧 → **573 帧成功配准**，**99,138** 个三维稀疏特征点 |
| 内部一致性 | `1600 × 900` 工作图平均重投影误差约 **0.75 px**（反映相对几何一致性，非绝对实测精度） |
| 相机模型 | COLMAP `SIMPLE_RADIAL`：`f = 1146.2022368657797`，`cx = 800.0`，`cy = 450.0`，`k = 0.01078245409833612` |
| 位姿矩阵约定 (`views.npz`) | `4×4 float64`：前 3 行为 `[R_world_to_cam | C_world]`，第 4 行为 `[f, cx, cy, k]`；相机轴 `+X` 右、`+Y` 下、`+Z` 前（转换至 Blender 相机：`R_c2w_bl = R_w2c.T @ diag(1, -1, -1)`） |
| 关键输入哈希 | `level.npz`：`3cc747b20e0a906516159e76aa9d4684b6ce7ed47685c1c155bdbc0ce61901b6`<br>`views.npz`：`ca0b169cb1029d906a3eeeacc9f76fd6b9716f2c930229ced3fdda39056b6886` |

---

## 4. 关键架构与校准发现（接手必读）

### 4.1 主教学楼屋面 `+1.1 m ΔZ` 系统性高程差异与保守闸门

在 `private/team02/report.json` 及 `dgzx_hub.astra.diagnose_render` 实测中，基于 573 相机与 99,138 点云对主教学楼屋面（搜索带 `Z ∈ [29.0, 36.0]`，3 m 平面网格划定训练集与留出集）进行自动拟合，得到跨西、中、东三区高度一致的系统性抬升：

| 分区 | 平面范围 `[x1, x2, y1, y2]` | 试点结构面 `BASE_Z` | 点云拟合中位 `Z` | 高程差 `ΔZ` | 留出点拟合前/后中位残差 | 留出 P90 残差 | 双视角纹理核对 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| **西段 (`west`)** | `[4, 29, 35, 48]` | `32.140 m` | `33.2514 m` | **`+1.1114 m`** | `1.1043 → 0.0352 m` | `0.2864 m` | 7 组全 `weak_pair` (峰值 NCC ≤ 0.337) |
| **中段 (`center`)** | `[32, 69, 35, 40]` | `32.140 m` | `33.2013 m` | **`+1.0613 m`** | `1.0589 → 0.0262 m` | `0.0849 m` | 5 组全 `weak_pair` (峰值 NCC ≤ 0.142) |
| **东段 (`east`)** | `[78, 103, 35, 48]` | `32.140 m` | `33.1997 m` | **`+1.0597 m`** | `1.0373 → 0.0732 m` | `0.2977 m` | 4 组全 `weak_pair` (峰值 NCC ≤ 0.146) |

**核心工程结论（保守拦截闸门）**：
1. **残差极小不等于基准正确**：三区拟合后留出残差低至 `0.026–0.073 m`，但因留出点与拟合点共享同一套摄影测量解，且三区同向偏移 `+1.06–+1.11 m`，可能源于女儿墙/屋面贴图面与结构板面定义差异、屋面机电设施或全局高程基准偏移。
2. **纹理核对未达标**：全计 16 组双视角灰度重投影 NCC 峰值均未超过阈值 `0.35`。
3. **硬闸门规则**：`datum.json` 已锁定 `datum_shift_warning_m = 0.30`、`datum_shift_critical_m = 0.80`、`holdout_p90_max_m = 0.35`。触发 `CRITICAL_DATUM_SHIFT` 时，**禁止自动覆盖主楼或 `pilot.blend`**，必须生成独立对照文件（如 `team02-roof.blend` / 2×2 诊断四联图）并挂起等待外部控制标尺 (`SCALE-01`) 或立面交叉证据 (`MAIN-01`)。

### 4.2 共享网格与高顶点数对象陷阱

- **`新楼 · 空调、排管与悬吊格栅灯`**：在 `pilot.blend` 中被 **40 个对象共享同一份网格**。直接编辑数据块会连带修改其余 39 间教室！单间修改前必须先核对相机取景和实例后缀，并执行独立化（`tools/assemble.py` 会自动复制共享网格）。
- **`单侧阶梯看台 · 珊瑚色座椅与护栏`**：单一网格共 **17,552 顶点**；不可将座椅与护栏拆分为两个并发改网格的 PR。
- **`主楼 · 2层`**：共 **14,952 顶点**；同一对象跨场景 `01`/`06` 共享，改动会同步影响关联场景。

### 4.3 三种非破坏性协作提交模式

1. **纯资料复核**：仅提交 `changes/<TASK>/evidence.md`（无需 Blender，记录来源编号、拍摄年代、可见项、盲区与验收点）。
2. **不改拓扑的微调**：提交 `changes/<TASK>/evidence.md` + `changes/<TASK>/patch.json`（单任务单对象，0-based 顶点数与**物体局部空间**位移向量 `delta_local`，由 `tools/check.py` 与 `tools/assemble.py` 校验合成）。
3. **Code-as-CAD 模块化重建（推荐用于 `gpt-6.3-astra` 闭环）**：编写独立 `buildings/<module_key>/build.py`（或 `modules/<TASK>/build.py`），暴露 `build(scene, collection, params=None) -> list[bpy.types.Object]` 与可选 `export_wireframe_geometry(params=None)`，由 `dgzx_hub.astra.loop` 执行「Builder (`-s workspace-write`) ↔ Blender 5.3 2×2 投影诊断四联图 ↔ 全新上下文 Blind Critic (`-s read-only`)」审核闸门，严禁直接覆盖 `pilot.blend`。

---

## 5. 待推进开放任务清单

### 5.1 核心首轮任务（`TASKS.md` + Hub 预置）

| 任务编号 | 对应模块 / 对象 | 参考机位 | 核心待解问题与完成条件 |
| --- | --- | --- | --- |
| **`REF-01`** | `evidence_inventory`（全校） | 全校 | 清点 2025 同年代实拍照片，标注来源编号、年代、视角、可见部位、允许用途与缺口，按批次划分 `fit` / `holdout_qa` 留出验收集。 |
| **`SCALE-01`** | `scale_calibration`（全校） | 俯拍/实测 | 在不同校区位置选取独立已知尺度（如标准场线、建筑轴线、门窗模数或获准图纸），严格分离定标边与验证边，解决 `MAIN-ROOF` 的 `+1.1 m ΔZ` 高程基准悬疑。 |
| **`MAIN-ROOF`** | `buildings/main_roof/build.py` (`主楼实拍屋面`, `天窗 · 水箱 · 屋面`) | `00_084`, `00_098`, `02_021`, `18_026`, `18_027` | 结合 `SCALE-01` 与立面标高核实结构面 `32.14 m` 与 SfM 点云 `33.22 m` 之间的 `+1.06–+1.11 m` 差值来源（结构板 vs 女儿墙/贴图面/设备层），通过 2×2 诊断与 Blind Critic 审核。 |
| **`MAIN-01`** | `main_facade` (`主楼 · 1层`–`7层`, 2F 共 14,952 顶点) | `18`, `34`, `43` | 核对主教学楼南立面二层各开间窗格数与窗带比例，并补充斜视影像验证转角与退台关系。 |
| **`ROOM-01`** | `classroom_new` (`新楼 · 空调、排管与悬吊格栅灯`, 40 用户) | `32`, `33`, `34` | 锁定具体房间与实例后缀，按 2021 启用实拍复核灯具、明装风管、方形空调机与左右窗框对齐顺序，并验证相邻教室不被误改。 |
| **`GYM-01`** | `gymnasium` (`单侧阶梯看台 · 珊瑚色座椅与护栏` 17,552 顶点; 屋盖/柱廊) | `35`–`40` | 按 2026 校友联赛与环绕航拍核对看台级数、台阶/护栏转折、盲区及侧面轮廓；注意 `精修 04` 已大幅重做银顶双翼外壳与泳池附馆，继续精修时需核对基线版本差异。 |
| **`QA-01`** | `independent_qa`（独立盲审） | 留出视角 | 使用未参与建模/拟合的留出实拍视角做独立检查，报告像素/几何误差分布、适用年代以及 `PASS` / `需修订` / `证据不足` 结论。 |

### 5.2 已在 `datum.json` 建档的扩展分区（待认领）

`SENIOR-01`（高三教学楼）、`HISTORIC-01`（绿瓦楼与东正报功祠）、`DORM-01`（南区 A–D 宿舍与饭堂）、`SCI-01`（科学馆与天文台楼）、`LIB-01`（图书馆）、`GATE-01`（东正路北门与过街天桥，机位 `41`–`42`）、`FIELD-01`（2025 年 1 月完工南区操场）。

---

## 6. 快速上手与协作命令

> 所有示例均使用占位路径 `<LOCAL_WORKSPACE>`、`<LOCAL_BLENDER>`、`<HUB_TOKEN>`；请勿向 Git 仓库提交真实令牌、本地绝对路径或原始素材盘内容。

### 6.1 克隆仓库与获取 Release 基线资产

```powershell
git clone https://github.com/subtitleOra/dgzx-team.git
cd dgzx-team

# 从 GitHub Release (v0.4-modeling-baseline) 下载所需资产至仓库外的 ..\private\ 与 ..\work\ 目录
# Release 页: https://github.com/subtitleOra/dgzx-team/releases/tag/v0.4-modeling-baseline
# 校验 pilot.blend SHA-256 (应匹配 5a679b9a472d50ffc276bda20bab5cb6f2913a738e34251c27257cc68427096b)
Get-FileHash -Algorithm SHA256 -LiteralPath ..\private\pilot.blend
```

### 6.2 本地检查与只读基线合成验证

```powershell
# 1. 结构、基线编号与对象冲突检查（与 GitHub Actions 一致，无需 Blender）
python tools/check.py

# 2. 在只读基线中试套补丁（仅内存校验，不改写 pilot.blend）
& "<LOCAL_BLENDER>" -b --factory-startup --disable-autoexec --python-exit-code 1 -P tools/assemble.py -- ..\private\pilot.blend

# 3. 离线运行主楼屋面三区校准试点（需要解压 dgzx-sfm-sparse-pack.zip + 获准帧图）
python tools/pilot.py --work "<LOCAL_WORKSPACE>\work" --blender "<LOCAL_BLENDER>" --out "<LOCAL_WORKSPACE>\private\run-01"
```

### 6.3 启动中央协作中枢（Hub）与接入校友常驻工作端

```powershell
# 维护者主机：启动中央 Hub 与实时 CAD 看板 (默认监听 127.0.0.1:18780)
# 令牌配置详见仓库 start_hub.ps1 与 AUTOMATION.md；切勿将 Hub 端口直接暴露至公网
.\start_hub.ps1

# 异地校友通过获准 SSH 隧道转发本机端口
ssh -N -L 127.0.0.1:18780:127.0.0.1:18780 <HUB_SSH_TARGET>

# 校友工作端接入 Hub（Dry-run / 几何计算，不消耗 Codex 额度）
.\start_worker.ps1 -HubUrl "http://127.0.0.1:18780" -WorkerName "alum-node01" -Token "<HUB_TOKEN>"

# 校友工作端启用真实 gpt-6.3-astra 自动建模闭环（消耗个人 Codex 额度）
.\start_worker.ps1 -HubUrl "http://127.0.0.1:18780" -WorkerName "alum-node01" -Token "<HUB_TOKEN>" -UseCodex

# 多租户或审核他人代码时，推荐使用受限只读容器隔离
docker build -f Dockerfile.worker -t dgzx-worker .
```

### 6.4 证据搜集管线（合规防绕过 + YuNet 人脸脱敏 + Level 2 视觉定位）

```powershell
# 查看被微信验证闸门拦截、等待人工浏览器 Ctrl+S 保存的待抓取清单（严禁绕过验证码）
python -m dgzx_hub.evidence.pipeline pending

# 导入人工浏览器保存的公众号 .mhtml/.html 快照（自动去重、YuNet 人脸/车牌脱敏、剥离 EXIF）
python -m dgzx_hub.evidence.pipeline import-snapshot "<LOCAL_WORKSPACE>\inbox\article.mhtml" --building GYM-01 --era 2026-05

# 从公开转载/预设种子清单运行搜证（默认离线启发式；加 --use-vlm 调用 gpt-6.3-astra 视觉门控）
python -m dgzx_hub.evidence.pipeline seed --limit 5
```

### 6.5 直接使用 `codex exec -m gpt-6.3-astra` 接续任务

```powershell
# 先确认个人 Codex 登录状态（不要共享账号或凭据）
codex login status

# 非交互只读审查 / 证据复核模式（Blind Critic / QA-01）
codex exec -m gpt-6.3-astra -s read-only --ephemeral --json `
  --output-schema review.schema.json -o review_result.json `
  -i diagnostic_quad.png `
  "请阅读 AGENTS.md、datum.json 与 docs/codex-handoff/HANDOFF_CONTEXT.md，按 QA-01 标准审查附图并输出结构化结论。"

# 非交互受限编辑模式（仅改指定 building 模块，配合 dgzx_hub.astra.loop 自动快照与回滚）
python -m dgzx_hub.astra.loop --building MAIN-ROOF --hub http://127.0.0.1:18780 --token "<HUB_TOKEN>" --dry-run
```

---

## 7. 不可逾越的协作红线（Guardrails）

1. **严禁破坏坐标系与相机**：不得更改世界原点、米制单位 (`METRIC`, `scale_length=1.0`)、已标定相机或公共地形；严禁移动相机掩饰几何偏差。
2. **严禁覆盖基线与运行原整校覆盖脚本**：`pilot.blend` 始终只读；协作修改统一落在 `changes/<TASK>/`、`buildings/<key>/` 或 `modules/<TASK>/`。
3. **证据诚实与留出分离**：所有主张按 **A（实测/标尺图纸）→ B（多视角摄影测量）→ C（单帧/照片）→ D（多校友独立回忆）→ E（AI 推定占位）** 分级；定标点与验收点必须分离；盲区保留未知，严禁将渲染效果图当作独立证据。
4. **合规与隐私底线**：严禁绕过或破解微信/网站反爬验证与验证码；严禁提交原始高清原片、含人脸/车牌未脱敏照片、EXIF/GPS、登录令牌、个人路径或 `runtime/` 运行期数据库至公开仓库。

# 东莞中学莞城本部 · 校友协作试点

维护者负责整校坐标、版本和最终出图。校友按对象或资料问题认领任务。每轮使用同一份只读快照，每条修改附证据和独立复核。这个仓库只含规则、模板和工具。没有原始影像、学校模型或账号信息。

**第一次参与**　读 [首轮任务和提示词](TASKS.md)，先选一个熟悉的部位。没有 Blender 也能做资料整理和复核。

**自动化试点**　见 [多工作端调度与屋面校验](AUTOMATION.md)。在原资料电脑上运行 `python tools/pilot.py`，可自动选帧、拟合、复核、补查并输出独立 Blender 对照文件。默认离线。

## 维护者开工

1. 在 GitHub Desktop 使用 File → Add local repository 选择已初始化的 dgzx-team，点 Publish repository 并勾选 Keep this code private。若只有 ZIP，先解压并在该目录初始化 Git、提交文件。只发布本目录中经检查的文件，不要选上一级目录、原建模目录或素材盘。邀请成员前核对可见范围。
2. 将 [任务表](TASKS.md) 分成 Issues，明确目标年代、可改对象、负责人和复核人。建议看板列为待资料、可认领、进行中、待复核、已合入。先开 REF-01、SCALE-01、GYM-01。教室组可同时做 ROOM-01。
3. 按权限单独分发最少必要的资料。整校文件可能内嵌照片、字体、参考图和文本，先审查使用范围。只需看照片的校友用脱敏裁图。没有整校访问权限的校友可只交标注，由维护者在本地实现和验证。私有仓库的可见性不等同于素材使用许可。
4. 本轮示例编号为 `pilot-03-5a679b9a`，来自 2026-12-14 精修 03 的中途快照。对照 [baseline.json](baseline.json) 的完整 SHA-256。原工程持续更新，同名文件可能不同。正式启动时可换成稳定快照，见下文。
5. 成员从 main 新建分支，例如 `task/GYM-01`，用各自的 Codex 打开克隆目录。有 GPT-6.3 Astra 权限者在模型菜单选择它。无须共享账号、密钥或聊天记录。将 Issue 内容和可用资料范围交给 Codex。
6. 每个任务一个 Pull Request。复核人检查依据和保留视角，维护者在独立目录合成并检查共享场景，再合并到 main。套餐支持时为 main 要求一人审批和检查通过。否则由维护者人工把关。不要在存有原片的电脑上自动执行他人 PR 的脚本。

## 如何交成果

- **资料复核**　提交 `changes/GYM-01/evidence.md` 即可。记录同年代实拍可见的台阶数、照片编号、遮挡段、拟合与验收依据。预览图通过获准的渠道单独提供。
- **不改变拓扑的微调**　额外提交同目录的 `patch.json`。一个任务只改一个网格对象。下面仅为格式示例，数值虚构，禁止直接拿来校正模型。

```json
{
  "base": "pilot-03-5a679b9a",
  "object": "请替换为快照中的对象全名",
  "vertices": 100,
  "moves": [{"indices": [1, 2], "delta_local": [0, 0, 0.01]}]
}
```

`vertices` 是原网格总顶点数。索引从零开始，指修改器求值前的原网格。位移向量用**物体局部空间**，世界空间位移需乘世界变换线性部分的逆矩阵。共享网格会先复制。其他场景引用同一物体仍会同步变化。需要修改已有任务时更新原任务文件，避免对同一对象叠加两份独立补丁。

- **补建构件、改变拓扑或材质**　使用独立的 `modules/<任务编号>/build.py` 和同编号的证据记录。建议约定 `build(scene, collection)` 接口，向专属集合新增对象，用世界坐标对齐至少三个不共线的共同参考点。原构件的替换与隐藏策略交给维护者审阅。模块须独立导入，不共享全局变量、随机数状态和保存路径。维护者审阅代码后在隔离副本中运行，人工接回现有生成流程。此类脚本不由试点工具自动执行。手工雕刻可单独交一个获准的局部 .blend，记录版本、哈希和对齐点，避免交整校副本。

## 本地检查与合成

在仓库根目录运行，示例为 Windows PowerShell。按电脑情况更改 Blender 路径。使用试点布局时，模型在仓库同级的 private 文件夹。只对已审查的脚本执行以下命令。

```powershell
python tools/check.py
$bl = 'C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe'
& $bl -b --factory-startup --disable-autoexec --python-exit-code 1 -P tools/assemble.py -- ../private/pilot.blend
```

第一项与 GitHub Actions 一样，只检查 JSON 结构、基线编号、对象重复和索引范围，不核实证据真实性。第二项在 Blender 中读取基线，核哈希、场景、单位、对象和网格，在内存中试套当前所有微调。空仓库显示 `patches: 0` 属正常情况。

有获批微调后，维护者在合并候选分支另存一个**全新路径**，例如

```powershell
& $bl -b --factory-startup --disable-autoexec --python-exit-code 1 -P tools/assemble.py -- ../private/pilot.blend ../private/review-01.blend
```

重新打开输出检查同机位前后图、其他实例和接缝。工具不校验建筑真假、穿插或图像精度。自动检查不需要原片或 API Key。请在提交前查看 Git 文件清单，忽略规则不能防止正文泄露或强制添加。

## 与正在建模的电脑同步

当前工程从精修 02 加载，再由精修 03 脚本生成教室、体育馆、室外等内容。继续在原目录工作即可。**不要在仍会被生成脚本覆盖的文件里合并校友修改。**

每轮结束，先保存已验收的仓库提交并打版本标签。稳定新快照后，从副本计算 SHA-256，更新 baseline.json 的编号、哈希、Blender 版本、场景数、对象数和单位。用 `Get-FileHash -Algorithm SHA256 -LiteralPath ../private/pilot.blend` 获取哈希。替换基线前先明确哪些改动已写回生成脚本，哪些仅存在于合成文件。已纳入的补丁移至版本归档分支，避免重复应用。未纳入的重新核对几何和顶点对应后重做，禁止只改编号强行通过。

## 参考

[GitHub 分支与 PR](https://docs.github.com/en/get-started/using-github/github-flow) · [保护分支适用套餐](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches) · [Codex 仓库指令](https://learn.chatgpt.com/docs/agent-configuration/agents-md) · [模型选择](https://developers.openai.com/api/docs/guides/model-selection)

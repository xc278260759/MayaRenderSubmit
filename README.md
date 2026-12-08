# Maya 批量渲染提交器

极简的 Maya 命令行渲染队列工具：加 `.mb` / `.ma` → 每条各自设帧范围 → 串行渲 → 看进度 → 随时开始 / 暂停。

不依赖 Deadline 那套重型流程，单机、单队列、串行执行，Windows 原生 Tkinter 界面。

## 功能

- **多文件入队**：一次多选 `.mb` / `.ma`，每条单独设起止帧、输出子目录、文件名前缀。
- **串行执行**：同一时刻只跑一个任务，跑完自动接下一个；运行中也能继续往里加任务。
- **逐条开始 / 暂停**：每行末尾两个按钮。点「开始」把这条排进队列并立刻开跑；点「暂停」把它撤下——正在渲的那条会立刻掐掉当前这一段，再点「开始」按已渲帧续渲。
- **按帧差集续渲**：用输出文件名前缀统计已渲好的帧，只提交缺的帧并按连续区间合并（例：已有 1–142，就只渲 143–180）。0 字节的半截文件不算已渲。
- **Maya 多版本**：自动探测 `F/E/D/C:\Program Files\Autodesk\Maya*\bin\Render.exe`，「浏览…」可指任意位置的 `Render.exe`。版本在按「开始」那一刻钉在任务上，所以同一队列里 2022 和 2026 的镜头能混着排。
- **渲染设备可选**：`CPU` / `GPU` / `跟随场景`，对应 Arnold 的 `-ai:device 0|1` 或不传。
- **进度与日志**：行内进度条 + 总进度 + 预计剩余；完整渲染输出落盘到 `logs\run_*.log`。

## 环境

- Windows 10 / 11 x64
- Python 3.7+（带 tkinter），运行时只用标准库
- 已装 Maya（用它的 `Render.exe`）；渲染器随场景而定（Arnold / V-Ray / 软件渲染）

## 运行

```
双击 启动.bat        （用 pythonw 拉起 main.py，无黑窗）
```

或者 `python main.py`。目录里的 `Maya批量渲染.lnk` 是挂了 `icon.ico` 的快捷方式。

**不想装 Python 就用便携版**：[Releases](https://github.com/xc278260759/MayaRenderSubmit/releases) 里下 `MayaRenderSubmit-portable-*.zip`，解压后双击 `Maya批量渲染.exe`，整个文件夹一起拷即可。

## 打包成免 Python 的便携版

```
python -m PyInstaller MayaRenderSubmit.spec
```

产物在 `dist\MayaRenderSubmit\`，整个文件夹拷走即可（exe 旁边的 dll / tcl 目录都是它的运行库）。`config.json` 与 `logs\` 写在 exe 旁边。仓库里不放二进制包。

## 已知限制

- **Arnold GPU 依赖驱动自带的 OptiX**：`nvoptix.dll` 缺失时报 `OPTIX_ERROR_LIBRARY_NOT_FOUND` 并直接中止 batch，命令行和界面一个结果。这是驱动装得不完整，不是本工具的问题，所以默认走 CPU。
- 任务加进队列后不能改参数，只能移除重加；没有拖动排序。
- 暂停是杀进程 + 差集续渲，不是冻结再继续；被掐断的那一帧会重渲一次。
- 帧差集依赖文件名前缀。前缀留空时无法判断哪些帧属于本任务，会整段重渲（日志里会提示）。
- 进度按输出目录里新增的文件数统计，不读 `Render.exe` 自己的百分比。
- 失败不阻塞队列，直接跑下一个，失败行标红。

## 文件

| 文件 | 作用 |
| --- | --- |
| `main.py` | 界面、队列调度、事件循环 |
| `render_engine.py` | 版本探测、命令拼装、进程控制、进度采样 |
| `icon.ico` / `icon.png` | 应用图标（16/24/32/48 为矢量重绘版） |
| `启动.bat` | pythonw 启动脚本 |
| `MayaRenderSubmit.spec` | PyInstaller 打包配置 |
| `config.json` | 运行时生成：输出目录、渲染器、设备、队列、窗口与分栏位置 |

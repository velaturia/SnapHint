# SnapHint 详细说明

[返回项目首页](../README.md) · [English](../README.en.md)

轻量级 Windows 桌面截图、实况文字提取、原位翻译与一键解惑工具（Python 3.12 + PySide6）。平时像原生截图工具一样安静隐身，只在需要翻译、提取文字或点一下「AI 解惑」时就地出现。

## 核心功能

- **多屏混合 DPI 原生截图**：默认按 `Alt+A` 开始截图。首选键不可用时，托盘会显示本次可用的备用键（`Ctrl+Alt+A`、`Ctrl+Shift+A` 或 `Alt+Q`），下次启动会重试首选键。每台显示器以自己的缩放比例创建截图遮罩。悬停时可用滚轮或 `Tab` 切换吸附层级，按 `Enter` 选中高亮区域。框选后按 `Tab` 浏览工具栏，按 `Space` 或 `Enter` 操作当前按钮。焦点在选区时，用方向键移动选区、用 `Shift` 加方向键调整右下角，按住 `Ctrl` 可缩小调整步幅。常用快捷键为 `Ctrl+Z` 撤销、`Ctrl+S` 保存、`Ctrl+C` 复制。
- **图内原位框选提取文字（Live Text 风格）**：点击「文」后不弹侧边大卡片，基于 Windows 本地 WinRT OCR 保留单字/词级位置，在原位贴图上直接鼠标拖动框选即可自动复制局部文字；支持双击选整行、`Ctrl+A` 全选、`Ctrl+C` 复制选中、`Alt+拖动` 移动贴图。外置悬浮条提供 `全选`、`复制选中/复制全部`、`AI精提` 与 `展开`。
- **原位覆盖翻译（谷歌 / AI 统一体验）**：点击「译」后直接按原文排版与局部底色原位覆盖中文译文（自动跳过纯中文不额外消耗额度）；空格切换原图/译文，悬停单段看原文，双击复制单段；外置悬浮条提供 `AI精译`、`展开`、`置顶` 和 `关闭`。译文可拖到旁边置顶参考。贴图支持滚轮等比缩放、Ctrl+滚轮调透明度，按 Esc 或点滚轮中键关闭译文。
- **AI 解惑与联网追问**：
  - 左键点击工具栏「AI 解惑」无需打字，AI 自动结合画面（报错、设置项、代码、图表、外文界面或红框/箭头标注区域）先给 1 句核心结论 + 2–3 条短要点，并在卡片底部附 2 个可一键点击的延伸追问；右键「AI 解惑」可手动输入自定义问题。
  - **思考强度分流**：翻译与 OCR 固定关闭思考抢速度；DeepSeek 官方接口的首次解惑与后续追问可分别配置思考强度（默认首次关闭、追问低思考）。
  - **追问原生联网**：使用 DeepSeek 官方接口时，追问默认开启服务端联网搜索，可在设置中关闭。回答中会展示搜索进度和来源。网络中断后可点击「重试」。
- **区域录屏（MP4 含系统声）、高清 GIF 与内置轻剪辑**：框选区域后点击工具栏红色录制按钮展开 macOS 风格滑动分段选项条（切换 **MP4 / GIF**、帧率 **30/60fps（GIF 为 15/24fps）**、**声音**与**光标**图标开关，展开时仍可继续微调选区，再点「开始录制」）。录制框自动穿透点击，并在 Windows 支持时通过 `WDA_EXCLUDEFROMCAPTURE` 避开画面抓取，外置浅色控制条支持呼吸指示灯、实时计时、暂停/继续、完成与放弃；默认优先使用 Windows DXGI 桌面复制采集，MP4 优先使用显卡的 H.264 编码器。显卡编码失败时切换到 CPU 编码，桌面复制不可用时切换到 GDI 采集。也可在「设置 → 常规 → 录屏采集」手动选择传统采集和 CPU 编码。系统声通过 Windows WASAPI 回环采集，每段保存时根据声音和画面的起始时间补齐或裁去片头，完成后自动保存并复制文件到剪贴板，同时弹出 QQ 录屏风格的**浮动循环预览卡**（支持画面+声音循环回看、拖动进度、静音、另存为、打开目录、重新复制与删除）。预览卡支持空格播放或暂停，大 GIF 通过后台解码定位。点击顶部「剪辑」可展开剪辑面板：缩略图胶片条双滑块**掐头去尾**、画面内可拖拉**二次裁切**、**0.5x/1x/1.5x/2x 滑动倍速**（音画同步）、**静音导出**以及 **MP4 裁段一键转 GIF**；点击「应用剪辑」后，MP4 导出优先沿用录屏时可用的显卡编码方式，成功导出才会原位替换旧文件并更新预览与剪贴板。文件被其他程序占用时自动另存。单独转 GIF 会保留原片并支持「还原原片」。FFmpeg 长时间无进度时结束当前处理，保留原录制分段或原片。
- **苹果浅色玻璃视觉、微动效与系统集成**：统一 Apple 浅色分层美学与微动效（选区探测框平滑弹性滑移、工具栏/卡片/浮条轻盈浮现与淡出、滑动白胶囊分段控件、iOS 滑动开关、剪辑面板平滑伸缩、原位译文淡入切换、Win11 原生浅色圆角设置窗），以及多分辨率选区图标（`assets/app.ico`），支持托盘、任务栏、桌面与开始菜单快捷方式及开机自启。

## 文件结构

- `main.py`：程序入口、单实例唤醒（`QLocalSocket`）、Windows `AppUserModelID` 绑定、系统托盘与全局协调器
- `app_paths.py`：源码模式与 PyInstaller 打包模式的运行目录、资源目录、便携/系统配置目录与内置 FFmpeg 路径解析
- `ui_motion.py`：Apple 风格通用动效与交互控件（窗口浮现/淡出、内嵌面板平滑伸缩、`AppleSegmentedControl` 滑动分段胶囊、`AppleToggleSwitch` 滑动开关、`ApplePulseDot` 呼吸指示灯、Win11 原生圆角与统一菜单样式）
- `config.py`：本地 `config.json` 原子读写、Windows DPAPI 密钥加密（`api_key_dpapi`）、默认提示词与开机自启
- `hotkey.py`：Win32 `RegisterHotKey` 全局快捷键管理与录制解析
- `window_detect.py`：Win32 Z 序窗口与后台异步 UI Automation 应用内子区域检测
- `capture.py`：多屏高分屏独立遮罩、智能悬停选区、标注缓存图层、工具栏（含「AI 解惑」与录屏/GIF 入口）与右键自定义提问条
- `recorder.py`：混合 DPI 物理区域映射、`ffmpeg` 区域录屏/两遍调色板 GIF 导出、纯 `ctypes` Windows WASAPI 系统声回环采集、暂停/继续分段拼接、穿透录制框、浅色悬浮控制条，以及带轻剪辑（缩略图双滑块掐头去尾、画面裁切、倍速、静音、MP4 裁段转 GIF 与还原原片）的浮动循环预览卡
- `record_media.py`：FFmpeg 查找、媒体探测、分段合并、剪辑导出与无进度检测
- `http_runtime.py`：可取消的异步请求、连接复用、代理配置变化检测
- `diagnostics.py`：本地滚动日志和原生崩溃堆栈
- `local_services.py`：Windows 本地 WinRT OCR（含单字/词级与行级坐标、LRU 缓存、后台本地预识别）、段落合并与谷歌批量翻译
- `ai_client.py`：截图尺寸/体积自适应压缩、AI 原位分块翻译、SSE 流式问答（兼容思考强度与 DeepSeek 原生 `deepseek_web_search`）
- `pin_overlay.py`：原位贴图窗口、原位排版译文渲染、图内实况文字框选复制、扫光加载态与外置悬浮条
- `result_popup.py`：浅色详情/解惑卡片、增量流式渲染、代码块一键复制、延伸追问芯片、联网来源展示与多轮对话
- `settings_dialog.py`：浅色单页设置窗口（快捷键、翻译/OCR 引擎、API/模型、首次与追问思考强度分流、追问联网开关、连通测试与开机自启）
- `assets/app.ico`、`assets/app.png`：浅底选区角框多分辨率应用图标（16–256px）
- `启动极简AI截图.vbs`：无黑框启动脚本
- `config.json`：运行时自动生成/维护的本地配置文件（API Key 仅以当前 Windows 用户可解密的 DPAPI 密文保存，自动迁移旧版明文并原子落盘）

## 下载即用（Windows 便携版）

无需安装 Python 或 FFmpeg：前往本仓库 **Releases** 页面下载 `SnapHint-*-win64-portable.zip`，解压后直接双击 `轻简AI截图.exe` 即可使用（程序会安静驻留在右下角系统托盘）。

- 首次运行如遇 Windows SmartScreen 提示，点击「更多信息 → 仍要运行」即可。
- 截图、标注、本地实况取字（需 Windows 已安装对应语种 OCR 语言包）、区域录屏与轻剪辑均开箱即用；谷歌免费翻译受网络环境影响，国内直连不通时可配置代理或切换为 AI 翻译。
- 使用 AI 解惑 / AI 精译 / AI 精提时，右键托盘图标打开「设置」，填入任意 OpenAI 兼容多模态接口的 Base URL、API Key 与模型名，点击「测试连接」验证识图连通性即可。

## 运行依赖（从源码运行）

使用 Windows 10/11 和 Python 3.12（推荐使用 `uv` 管理虚拟环境）。Python 依赖见 `requirements.txt`，录屏还需要 FFmpeg，建议同时安装 FFprobe 以读取视频信息。诊断日志保存在 `%LOCALAPPDATA%\SnapAI\logs`。

首次拉取源码后创建环境并安装依赖：

```powershell
uv venv --python 3.12 .venv
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt
```

## 性能与安全说明

- 发送给 AI 的截图长边上限 2048px；大体积截图在 JPEG（质量 90）能节省 30% 以上体积时自动转 JPEG，剪贴板与原位贴图保持原始 PNG。
- 截图、标注、保存和 Windows 本地取字都在本机处理。选区稳定 280ms 后在本地预跑 WinRT OCR。谷歌翻译发送本地识别的文字。AI 翻译也优先发送本地识别的文字，长选区会分批逐段翻译；本地无法取字时才发送截图做识图翻译。AI 请求复用 HTTP 连接，按需在后台编码截图。
- Windows 关闭「动画效果」时，截图工具和设置使用静态状态提示，录屏预览显示首帧，点击播放后才开始播放。
- 结果卡流式输出仅增量更新尾部，标注层独立缓存，兼顾流畅度与低内存占用。

## 启动方式（源码模式）

安装完依赖后，双击目录内的 `启动极简AI截图.vbs`（无黑框启动），或在终端运行：

```powershell
.\.venv\Scripts\pythonw.exe .\main.py
```

## 本地一键打包（生成便携版 exe）

项目提供独立打包脚本（使用隔离的 `.venv-build` 与固定版本的 PyInstaller/FFmpeg，并校验压缩包 SHA256，不改动日常 `.venv`）：

```powershell
.\packaging\build_release.ps1 -Version v1.0.0
```

产出位于 `dist\轻简AI截图\` 与 `release\SnapHint-v1.0.0-win64-portable.zip`。用 `-OutputRoot` 可将构建和发行文件放到独立目录，已经缓存依赖与 FFmpeg 时可加 `-Offline`。向 GitHub 推送 `v*` 标签也会通过 `.github/workflows/release.yml` 自动打包并发布到 GitHub Releases。

## 开源协议与版权

Copyright © 2026 [velaturia](https://github.com/velaturia) · 项目主页：[velaturia/SnapHint](https://github.com/velaturia/SnapHint)

本项目基于 [GNU General Public License v3.0](../LICENSE) 开源；PySide6 采用 [LGPL-3.0](../LICENSE.LGPLv3)，便携版捆绑组件的完整许可与源码出处见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。

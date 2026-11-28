# SnapHint · 轻简 AI 截图

**简体中文** · [English](README.en.md)

给 Windows 的轻量截图工具。框选一块屏幕，就能标注、提取文字、原位翻译，或请 AI 解释画面。

**[下载 Windows 便携版](https://github.com/velaturia/SnapHint/releases/latest)** · [下载演示 MP4](docs/media/demo.mp4?raw=true)

## 16 秒演示

[![16 秒动态预览：AI 解惑、图内取字、原位翻译与区域录屏](docs/media/demo-preview.webp)](docs/media/demo.mp4?raw=true)

## 功能一览

| 一键 AI 解惑 | 图内取字 |
| --- | --- |
| [![截图旁的 AI 解惑卡片展示回答和可点击的追问建议](docs/media/ai-ask.webp)](docs/media/ai-ask.webp) | [![在截图内选中一行文字，浮动栏提供复制选中按钮](docs/media/live-text.webp)](docs/media/live-text.webp) |
| 框选画面后点 **AI 解惑**，直接看回答，也可以点下方的建议继续问。 | 在图里拖选所需文字，直接复制到剪贴板。 |
| **原位翻译** | **区域录屏** |
| [![原图上的英文段落在原位显示为中文译文](docs/media/translation.webp)](docs/media/translation.webp) | [![录屏工具栏显示 MP4、GIF、帧率和系统声音选项](docs/media/recording.webp)](docs/media/recording.webp) |
| 译文覆盖在原文位置，按 **空格**在原图和译文之间切换。 | 录制选区为 **MP4** 或 **GIF**，录完可裁剪或调倍速。 |

演示使用自制浅色桌面与示例文档。AI 回答、取字和翻译画面使用示例结果。

## 开始使用

下载并解压便携版，打开 `轻简AI截图.exe`。应用会驻留在 Windows 系统托盘，默认按 **Alt + A** 开始截图。

**AI 解惑**可解释截图里的报错、设置或图表，也支持继续追问。在托盘的「设置」中填入支持图像输入的 OpenAI 兼容接口、API Key 和模型名，即可使用 AI 功能。

[详细功能、源码运行与打包](docs/details.zh-CN.md) · [第三方组件声明](THIRD_PARTY_NOTICES.md)

© 2026 [velaturia](https://github.com/velaturia) · [GPL-3.0](LICENSE)

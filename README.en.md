# SnapHint

[简体中文](README.md) · **English**

A lightweight Windows screenshot tool. Select any region to annotate it, copy text in place, translate it, or ask AI about what you see.

**[Download for Windows](https://github.com/velaturia/SnapHint/releases/latest)**

## 16-second demo

![16-second animated demo: Ask AI, copy text, translate in place, and record a region](docs/media/demo-preview.webp)

## What you can do

| Ask AI about a screenshot | Copy text in place |
| --- | --- |
| [![An answer card beside the screenshot with suggested follow-up questions](docs/media/ai-ask.webp)](docs/media/ai-ask.webp) | [![A highlighted line of text inside a pinned screenshot with a floating copy button](docs/media/live-text.webp)](docs/media/live-text.webp) |
| Select a region and click **AI 解惑** to get an explanation and see suggestions for follow-up questions. | Drag across the text you want and copy it straight from the image. |
| **Translate in place** | **Record a region** |
| [![Chinese text displayed in the same position as the original English text](docs/media/translation.webp)](docs/media/translation.webp) | [![Recording toolbar with MP4, GIF, frame rate, and system audio options](docs/media/recording.webp)](docs/media/recording.webp) |
| Read translations on top of the original and press **Space** to switch between them. | Record a region as **MP4** or **GIF**, then trim it or adjust playback speed. |

The demo uses a staged desktop, a sample document, and example AI, OCR, and translation results.

## Get started

Extract the Windows portable ZIP and run `轻简AI截图.exe`. SnapHint sits in the Windows system tray. Press **Alt + A** to start a capture. The interface is in Simplified Chinese.

Capturing, annotating, and extracting text with Windows OCR run locally. Online translation and AI actions contact the selected service.

**Ask AI** about an error, a setting, or a chart in the capture and ask follow-up questions. In Settings, enter an OpenAI-compatible endpoint, your API key, and a model that accepts images to enable the AI features.

[Detailed features and build instructions (Chinese)](docs/details.zh-CN.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)

© 2026 [velaturia](https://github.com/velaturia) · [GPL-3.0](LICENSE)

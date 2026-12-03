from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QEvent, QPointF, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QKeyEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTabBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ai_client import test_api_connection
from http_runtime import CancellableRequest
from config import AppConfig, DEFAULT_TRANSLATE_PROMPT
from hotkey import qt_key_event_to_shortcut
from background_tasks import background_tasks
from ui_motion import AppleToggleSwitch, animate_window_pop_in, apply_win11_light_chrome


class HotkeyRecorderButton(QPushButton):
    hotkey_changed = Signal(str)

    def __init__(self, shortcut: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._shortcut = shortcut
        self._recording = False
        self.setText(shortcut or "点击录制快捷键")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self._toggle_recording)

    @property
    def shortcut(self) -> str:
        return self._shortcut

    def _toggle_recording(self) -> None:
        self._recording = not self._recording
        if self._recording:
            self.setText("请按下组合键…（Esc 取消）")
            self.setFocus()
        else:
            self.setText(self._shortcut)

    def event(self, event) -> bool:
        if (self._recording and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)):
            self.keyPressEvent(event)
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self._recording:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Escape:
            self._recording = False
            self.setText(self._shortcut)
            return
        parsed = qt_key_event_to_shortcut(event)
        if parsed:
            self._shortcut = parsed
            self._recording = False
            self.setText(parsed)
            self.hotkey_changed.emit(parsed)

    def focusOutEvent(self, event) -> None:  # type: ignore[override]
        if self._recording:
            self._recording = False
            self.setText(self._shortcut)
        super().focusOutEvent(event)


class _LightComboBox(QComboBox):
    """QComboBox with a crisp vector macOS-style chevron."""

    def paintEvent(self, event) -> None:  # type: ignore[override]
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor("#6E6E73"), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        cx = self.width() - 14.0
        cy = self.height() * 0.5
        p.drawLine(QPointF(cx - 3.6, cy - 1.6), QPointF(cx, cy + 2.0))
        p.drawLine(QPointF(cx, cy + 2.0), QPointF(cx + 3.6, cy - 1.6))
        p.end()


class _TestWorker(QThread):
    done = Signal(bool, str)

    def __init__(self, cfg: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._cfg = cfg
        self._request = CancellableRequest()

    def cancel(self) -> None:
        self._request.cancel()

    def run(self) -> None:
        ok, msg = test_api_connection(self._cfg, self._request)
        if not self._request.cancelled:
            self.done.emit(ok, msg)


class SettingsDialog(QDialog):
    save_requested = Signal(AppConfig)

    def __init__(
        self, cfg: AppConfig, parent: QWidget | None = None, *, active_shortcut: str | None = None
    ) -> None:
        super().__init__(parent)
        self._orig_cfg = cfg
        self._test_worker: _TestWorker | None = None
        self._did_entrance = False
        self.setWindowTitle("轻简AI截图 · 设置")
        self.setMinimumWidth(360)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)
        self._build_ui(active_shortcut)

    def _add_settings_tab(self, title: str) -> QFormLayout:
        page = QWidget()
        page.setObjectName("SettingsPageBody")
        contents = QVBoxLayout(page)
        contents.setContentsMargins(2, 6, 7, 10)
        contents.setSpacing(0)
        card = QFrame()
        card.setObjectName("SettingsGroupCard")
        form = QFormLayout(card)
        form.setContentsMargins(20, 18, 20, 18)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(14)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        contents.addWidget(card)
        contents.addStretch(1)

        scroll = QScrollArea()
        scroll.setObjectName("SettingsPage")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self._settings_pages.addWidget(scroll)
        self._tabs.addTab(title)
        return form

    def _build_ui(self, active_shortcut: str | None) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(23, 18, 23, 16)
        root.setSpacing(12)

        title = QLabel("设置")
        title.setObjectName("SettingsTitle")
        root.addWidget(title)
        self._tabs = QTabBar()
        self._tabs.setObjectName("SettingsTabs")
        self._tabs.setDocumentMode(True)
        self._tabs.setExpanding(False)
        self._tabs.setDrawBase(False)
        self._tabs.setAccessibleName("设置分类")
        root.addWidget(self._tabs)
        self._settings_pages = QStackedWidget()
        root.addWidget(self._settings_pages, 1)
        self._tabs.currentChanged.connect(self._settings_pages.setCurrentIndex)

        form1 = self._add_settings_tab("常规")

        self._hotkey_btn = HotkeyRecorderButton(self._orig_cfg.hotkey)
        self._hotkey_btn.setObjectName("HotkeyBtn")
        self._hotkey_btn.setAccessibleName("录制截图快捷键")
        self._hotkey_btn.setAccessibleDescription(self._orig_cfg.hotkey)
        self._hotkey_btn.hotkey_changed.connect(self._hotkey_btn.setAccessibleDescription)
        form1.addRow("截图快捷键", self._hotkey_btn)
        if active_shortcut is not None and active_shortcut != self._orig_cfg.hotkey:
            if active_shortcut:
                message = f"本次使用 {active_shortcut}。下次启动会重新尝试上方的首选快捷键。"
            else:
                message = "当前没有可用快捷键。可从托盘截图，或录制一个新的组合键。"
            shortcut_status = QLabel(message)
            shortcut_status.setObjectName("ShortcutStatus")
            shortcut_status.setWordWrap(True)
            self._hotkey_btn.setAccessibleDescription(f"{self._orig_cfg.hotkey}。{message}")
            form1.addRow(shortcut_status)

        self._trans_engine_combo = _LightComboBox()
        self._trans_engine_combo.addItem("谷歌翻译", "google")
        self._trans_engine_combo.addItem("AI 识图翻译", "ai")
        t_idx = self._trans_engine_combo.findData(self._orig_cfg.translate_engine)
        self._trans_engine_combo.setCurrentIndex(max(0, t_idx))
        form1.addRow("默认翻译", self._trans_engine_combo)

        self._ocr_engine_combo = _LightComboBox()
        self._ocr_engine_combo.addItem("Windows 本地 OCR", "local")
        self._ocr_engine_combo.addItem("AI 识图提取", "ai")
        o_idx = self._ocr_engine_combo.findData(self._orig_cfg.ocr_engine)
        self._ocr_engine_combo.setCurrentIndex(max(0, o_idx))
        form1.addRow("默认提取文字", self._ocr_engine_combo)

        self._record_capture_combo = _LightComboBox()
        self._record_capture_combo.addItem("自动（显卡优先）", "auto")
        self._record_capture_combo.addItem("兼容模式（CPU 编码）", "compatibility")
        self._record_capture_combo.setCurrentIndex(max(0, self._record_capture_combo.findData(self._orig_cfg.record_capture_mode)))
        self._record_capture_combo.setToolTip("自动模式优先用显卡采集和压缩录像。兼容模式使用传统采集方式和 CPU 编码。")
        form1.addRow("录屏采集", self._record_capture_combo)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self._dir_edit = QLineEdit(self._orig_cfg.save_dir)
        self._dir_edit.setAccessibleName("保存目录")
        dir_row.addWidget(self._dir_edit, 1)
        btn_dir = QPushButton("选择…")
        btn_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_dir.clicked.connect(self._pick_dir)
        dir_row.addWidget(btn_dir)
        form1.addRow("保存目录", dir_row)

        form2 = self._add_settings_tab("AI 与模型")

        self._url_edit = QLineEdit(self._orig_cfg.api_base_url)
        self._url_edit.setPlaceholderText("https://api.deepseek.com/v1")
        form2.addRow("API 地址", self._url_edit)

        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        self._key_edit = QLineEdit(self._orig_cfg.api_key)
        self._key_edit.setAccessibleName("API Key")
        self._key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_edit.setPlaceholderText("sk-...")
        key_row.addWidget(self._key_edit, 1)
        btn_eye = QPushButton("显示")
        btn_eye.setAccessibleName("显示 API Key")
        btn_eye.setCheckable(True)
        btn_eye.setFixedWidth(52)
        btn_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        def show_key(visible: bool) -> None:
            self._key_edit.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
            action = "隐藏" if visible else "显示"
            btn_eye.setText(action)
            btn_eye.setAccessibleName(f"{action} API Key")

        btn_eye.toggled.connect(show_key)
        key_row.addWidget(btn_eye)
        form2.addRow("API Key", key_row)

        self._model_edit = QLineEdit(self._orig_cfg.model)
        self._model_edit.setPlaceholderText("deepseek-flash")
        form2.addRow("模型 ID", self._model_edit)

        test_row = QHBoxLayout()
        test_row.addStretch()
        self._btn_test = QPushButton("测试连接")
        self._btn_test.setToolTip("发送内置测试图，验证接口能否识图")
        self._btn_test.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_test.clicked.connect(self._run_test)
        test_row.addWidget(self._btn_test)
        form2.addRow(test_row)

        self._test_status = QLabel("")
        self._test_status.setTextFormat(Qt.TextFormat.PlainText)
        self._test_status.setWordWrap(True)
        self._test_status.setStyleSheet("color: #6E6E73; font-size: 11px;")
        self._test_status.hide()
        form2.addRow(self._test_status)

        self._effort_combo = _LightComboBox()
        self._effort_combo.setAccessibleName("首次解惑思考强度")
        self._effort_combo.addItem("关闭（推荐，极速秒答）", "off")
        self._effort_combo.addItem("低强度思考", "low")
        self._effort_combo.addItem("高强度思考", "high")
        idx = self._effort_combo.findData(self._orig_cfg.thinking_effort)
        self._effort_combo.setCurrentIndex(max(0, idx))
        self._effort_combo.setToolTip("翻译与提取文字固定关闭思考以保极速；此处控制首次点「?」解惑的思考强度")
        form2.addRow("首次解惑", self._effort_combo)

        self._followup_model_edit = QLineEdit(self._orig_cfg.followup_model)
        self._followup_model_edit.setPlaceholderText("留空沿用主模型（如 gpt-6.1-terra）")
        self._followup_model_edit.setToolTip("在卡片中点击延伸胶囊或继续追问时使用的模型；留空则沿用上方模型 ID")
        form2.addRow("追问模型", self._followup_model_edit)

        self._followup_effort_combo = _LightComboBox()
        self._followup_effort_combo.setAccessibleName("追问思考强度")
        self._followup_effort_combo.addItem("低强度思考（推荐）", "low")
        self._followup_effort_combo.addItem("高强度思考", "high")
        self._followup_effort_combo.addItem("关闭（极速）", "off")
        f_idx = self._followup_effort_combo.findData(self._orig_cfg.followup_thinking_effort)
        self._followup_effort_combo.setCurrentIndex(max(0, f_idx))
        self._followup_effort_combo.setToolTip("在卡片中点击延伸胶囊或继续追问时生效")
        form2.addRow("追问思考", self._followup_effort_combo)

        self._followup_search_chk = AppleToggleSwitch("追问联网", self._orig_cfg.followup_web_search)
        self._followup_search_chk.setToolTip("支持联网的 OpenAI 或 DeepSeek 官方模型可在追问需要实时信息时自动查网页。")
        form2.addRow(self._followup_search_chk)

        form3 = self._add_settings_tab("翻译与系统")

        prompt_wrap = QVBoxLayout()
        prompt_wrap.setSpacing(5)
        self._prompt_edit = QTextEdit(self._orig_cfg.translate_prompt)
        self._prompt_edit.setAccessibleName("翻译提示词")
        self._prompt_edit.setFixedHeight(132)
        prompt_wrap.addWidget(self._prompt_edit)
        btn_reset_prompt = QPushButton("恢复默认翻译提示词")
        btn_reset_prompt.setObjectName("SubtleLinkBtn")
        btn_reset_prompt.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_reset_prompt.clicked.connect(lambda: self._prompt_edit.setPlainText(DEFAULT_TRANSLATE_PROMPT))
        prompt_wrap.addWidget(btn_reset_prompt, 0, Qt.AlignmentFlag.AlignRight)
        form3.addRow("翻译提示词", prompt_wrap)

        self._ocr_autocopy_chk = AppleToggleSwitch(
            "取字后自动复制到剪贴板",
            self._orig_cfg.ocr_auto_copy,
        )
        form3.addRow(self._ocr_autocopy_chk)

        self._autostart_chk = AppleToggleSwitch(
            "开机启动并驻留托盘",
            self._orig_cfg.auto_start,
        )
        form3.addRow(self._autostart_chk)

        self._save_error = QLabel()
        self._save_error.setTextFormat(Qt.TextFormat.PlainText)
        self._save_error.setStyleSheet("color: #B42318; padding: 2px 4px;")
        self._save_error.setWordWrap(True)
        self._save_error.hide()
        root.addWidget(self._save_error)

        # Keep the action buttons visible while a settings page scrolls.
        btns = QHBoxLayout()
        btns.setContentsMargins(0, 4, 0, 0)
        btns.setSpacing(8)
        btn_about = QPushButton("项目主页")
        btn_about.setObjectName("AboutLinkBtn")
        btn_about.setAccessibleName("打开 SnapHint 项目主页")
        btn_about.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_about.setToolTip("打开 GitHub 项目主页：https://github.com/velaturia/SnapHint")
        btn_about.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl("https://github.com/velaturia/SnapHint"))
        )
        btns.addWidget(btn_about)
        btns.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)

        btn_save = QPushButton("保存生效")
        btn_save.setObjectName("PrimaryBtn")
        btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_save.setAutoDefault(False)
        btn_save.clicked.connect(self._on_save)
        btns.addWidget(btn_save)
        root.addLayout(btns)

        self.setStyleSheet(
            """
            QDialog {
                background: #F4F6FA;
                color: #1D1D1F;
                font-family: "Microsoft YaHei UI", "Segoe UI";
                font-size: 12.5px;
            }
            QLabel#SettingsTitle {
                color: #172133;
                font-size: 24px;
                font-weight: 700;
                padding-left: 2px;
            }
            QTabBar#SettingsTabs::tab {
                background: transparent;
                border: 1px solid transparent;
                border-radius: 9px;
                color: #566274;
                min-width: 72px;
                padding: 7px 12px;
                margin-right: 5px;
                font-size: 13px;
            }
            QTabBar#SettingsTabs::tab:hover { background: #E7ECF5; }
            QTabBar#SettingsTabs::tab:selected {
                background: #FFFFFF;
                border-color: #DBE2ED;
                color: #195BB3;
                font-weight: 600;
            }
            QTabBar#SettingsTabs::tab:focus { border-color: #337DF2; }
            QScrollArea#SettingsPage, QWidget#SettingsPageBody { background: #F4F6FA; }
            QFrame#SettingsGroupCard {
                background: #FFFFFF;
                border: 1px solid rgba(15, 23, 42, 18);
                border-radius: 16px;
            }
            QLabel { color: #3A3A3C; }
            QLabel#ShortcutStatus { color: #566274; font-size: 12px; }
            QLineEdit, QTextEdit, QComboBox {
                background: #F9F9FB;
                border: 1px solid rgba(15, 23, 42, 22);
                border-radius: 8px;
                padding: 8px 10px;
                color: #1D1D1F;
                selection-background-color: #CCE4FF;
                selection-color: #1D1D1F;
            }
            QLineEdit:focus, QTextEdit:focus, QComboBox:focus {
                background: #FFFFFF;
                border: 1.5px solid #007AFF;
            }
            QComboBox::drop-down {
                border: none;
                width: 24px;
                subcontrol-origin: padding;
                subcontrol-position: top right;
            }
            QComboBox::down-arrow {
                image: none;
                width: 0px;
                height: 0px;
            }
            QComboBox QAbstractItemView {
                background: #FFFFFF;
                color: #1D1D1F;
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 8px;
                padding: 3px;
                selection-background-color: #175EB8;
                selection-color: #FFFFFF;
                outline: 0;
            }
            QPushButton {
                background: #FFFFFF;
                color: #1D1D1F;
                border: 1px solid rgba(15, 23, 42, 24);
                border-radius: 8px;
                padding: 8px 15px;
            }
            QPushButton:hover { background: #F2F2F7; border-color: rgba(15, 23, 42, 36); }
            QPushButton:pressed { background: #E5E5EA; }
            QPushButton:focus { border-color: #195BB3; }
            QPushButton#SubtleLinkBtn {
                background: transparent;
                border: 1px solid transparent;
                color: #175EB8;
                padding: 2px 6px;
                font-size: 11.5px;
                border-radius: 6px;
            }
            QPushButton#SubtleLinkBtn:hover {
                background: rgba(0, 122, 255, 16);
                border-radius: 6px;
            }
            QPushButton#AboutLinkBtn {
                background: transparent;
                border: 1px solid transparent;
                color: #566274;
                padding: 4px 6px;
                font-size: 11.5px;
                border-radius: 6px;
            }
            QPushButton#AboutLinkBtn:hover {
                color: #0066D6;
                background: rgba(0, 122, 255, 10);
                border-radius: 6px;
            }
            QPushButton#HotkeyBtn {
                background: rgba(0, 122, 255, 14);
                border: 1px solid rgba(0, 122, 255, 88);
                color: #0066D6;
                font-weight: 600;
                text-align: left;
                padding: 6px 10px;
            }
            QPushButton#HotkeyBtn:hover {
                background: rgba(0, 122, 255, 24);
            }
            QPushButton#PrimaryBtn {
                background: #175EB8;
                border: 1px solid #175EB8;
                color: #FFFFFF;
                font-weight: 600;
                padding: 8px 22px;
                border-radius: 9px;
            }
            QPushButton#PrimaryBtn:hover {
                background: #1657A8;
            }
            QPushButton#PrimaryBtn:pressed { background: #134C91; }
            QPushButton#AboutLinkBtn:focus, QPushButton#SubtleLinkBtn:focus,
            QPushButton#HotkeyBtn:focus, QPushButton#PrimaryBtn:focus { border-color: #102849; }
            """
        )
        screen = QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(min(644, available.width() - 34), min(500, available.height() - 46))

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_win11_light_chrome(self, "#F4F6FA")
        if not self._did_entrance:
            self._did_entrance = True
            animate_window_pop_in(self, dy=4, duration=150, start_opacity=0.82)

    def _pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择截图保存目录", self._dir_edit.text())
        if chosen:
            self._dir_edit.setText(chosen)

    def _collect_config(self) -> AppConfig:
        return replace(
            self._orig_cfg,
            hotkey=self._hotkey_btn.shortcut,
            translate_engine=self._trans_engine_combo.currentData(),
            ocr_engine=self._ocr_engine_combo.currentData(),
            api_base_url=self._url_edit.text(),
            api_key=self._key_edit.text(),
            model=self._model_edit.text(),
            followup_model=self._followup_model_edit.text(),
            thinking_effort=self._effort_combo.currentData(),
            followup_thinking_effort=self._followup_effort_combo.currentData(),
            followup_web_search=self._followup_search_chk.isChecked(),
            translate_prompt=self._prompt_edit.toPlainText(),
            ocr_auto_copy=self._ocr_autocopy_chk.isChecked(),
            save_dir=self._dir_edit.text(),
            auto_start=self._autostart_chk.isChecked(),
            record_capture_mode=self._record_capture_combo.currentData(),
        ).normalized()

    def _run_test(self) -> None:
        self._btn_test.setEnabled(False)
        self._test_status.setStyleSheet("color: #6E6E73; font-size: 11px;")
        self._test_status.setText("正在测试连接…")
        self._test_status.show()
        cfg = self._collect_config()
        self._test_worker = _TestWorker(cfg, self)
        self._test_worker.done.connect(self._on_test_done)
        background_tasks().start(self._test_worker)

    def done(self, result: int) -> None:
        if self._test_worker is not None:
            self._test_worker.cancel()
            self._test_worker = None
        super().done(result)

    def _on_test_done(self, ok: bool, msg: str) -> None:
        if self.sender() is not self._test_worker:
            return
        self._test_worker = None
        self._btn_test.setEnabled(True)
        color = "#137347" if ok else "#B42318"
        self._test_status.setStyleSheet(f"color: {color}; font-size: 11px;")
        self._test_status.setText(msg)
        self._test_status.show()

    def show_save_error(self, message: str) -> None:
        self._save_error.setText(message)
        self._save_error.show()

    def _on_save(self) -> None:
        self._save_error.hide()
        cfg = self._collect_config()
        if not cfg.hotkey:
            self.show_save_error("请先录制一个截图快捷键。")
            return
        self.save_requested.emit(cfg)

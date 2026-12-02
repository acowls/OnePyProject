"""Session-based AI dock, settings, and data-sharing disclosure."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QSettings, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDockWidget,
                               QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QToolButton, QVBoxLayout, QWidget, QWidgetAction)

from .diff import compare_plans
from .mentions import ResourceMentionEdit
from .proposals import ProposalError, make_snapshot, plan_revision
from .provider import (DEFAULT_BASE_PROMPT, EFFORTS, MAX_BASE_PROMPT, CredentialStore, ProviderError, discover_models,
                       normalize_config, normalize_gemini_config, request_gemini_proposal, request_proposal,
                       validate_api_key)


DEFAULT_CONTEXT_WINDOW = 1_000_000
MAX_CONTEXT_WINDOW = 2_000_000_000


def _context_window(preferences, provider):
    try:
        value = int(preferences.value(f"ai/{provider}/context_window", DEFAULT_CONTEXT_WINDOW))
        return value if 0 < value <= MAX_CONTEXT_WINDOW else DEFAULT_CONTEXT_WINDOW
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_CONTEXT_WINDOW


def _model_key(endpoint):
    return "ai/models/" + hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


def _models(preferences, config):
    try:
        names = json.loads(preferences.value(_model_key(config.endpoint), "[]", type=str))
    except (ValueError, TypeError):
        names = []
    if not isinstance(names, list):
        names = []
    valid = []
    for name in [config.deployment, *names[:500]]:
        try:
            name = normalize_config(config.endpoint, name).deployment
        except ProviderError:
            continue
        if name not in valid:
            valid.append(name)
    return valid


def _provider(preferences):
    value = preferences.value("ai/provider", "foundry", type=str)
    return value if value in ("foundry", "gemini") else "foundry"


def _current_config(preferences):
    if _provider(preferences) == "gemini":
        return normalize_gemini_config(preferences.value("ai/gemini/project", "", type=str),
                                       preferences.value("ai/gemini/location", "global", type=str),
                                       preferences.value("ai/gemini/model", "", type=str))
    return normalize_config(preferences.value("ai/endpoint", "", type=str),
                            preferences.value("ai/deployment", "", type=str))


def _model_name(config):
    return config.model if hasattr(config, "model") else config.deployment


def _icon(name):
    return QIcon(str(Path(__file__).resolve().parent.parent / "assets" / "ui" / f"ai_{name}.svg"))


class _StatusLabel(QLabel):
    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))


class _ConversationRow(QWidget):
    def __init__(self, role, text):
        super().__init__()
        self.role = role
        self.setObjectName("ai_message_row")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.label = QLabel(text)
        self.label.setObjectName("ai_message_text")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                           Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.label.setAccessibleName(f"{role}: {text}")
        if role == "You":
            bubble = QFrame()
            bubble.setObjectName("ai_user_bubble")
            bubble_layout = QVBoxLayout(bubble)
            bubble_layout.setContentsMargins(12, 9, 12, 9)
            bubble_layout.addWidget(self.label)
            row.addWidget(bubble)
        else:
            if role == "System":
                self.icon = QLabel()
                self.icon.setObjectName("ai_system_icon")
                self.icon.setPixmap(_icon("system").pixmap(QSize(14, 14)))
                self.icon.setAccessibleName("System message")
                row.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(self.label, 1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.role == "You":
            margin = round(self.width() * 0.05)
            if self.layout().contentsMargins().left() != margin:
                self.layout().setContentsMargins(margin, 0, 0, 0)


class _ConversationView(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setObjectName("ai_response")
        self.setAccessibleName("AI session conversation")
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.messages = []
        self._following = True
        self._scrolling_to_end = False
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().rangeChanged.connect(self._scroll_range_changed)
        content = QWidget()
        content.setObjectName("ai_conversation")
        self.rows = QVBoxLayout(content)
        self.rows.setContentsMargins(2, 4, 2, 4)
        self.rows.setSpacing(14)
        self.rows.addStretch()
        self.setWidget(content)

    def append_message(self, role, text):
        row = _ConversationRow(role, text)
        self.messages.append(row)
        self.rows.insertWidget(self.rows.count() - 1, row)

    def _scroll_changed(self, value):
        if not self._scrolling_to_end:
            self._following = value >= self.verticalScrollBar().maximum() - 1

    def _scroll_range_changed(self, minimum, maximum):
        if minimum == maximum:
            self._following = True
        if self._following:
            self._scrolling_to_end = True
            try:
                self.verticalScrollBar().setValue(maximum)
            finally:
                self._scrolling_to_end = False

    def toPlainText(self):
        return "\n\n".join(row.label.text() for row in self.messages)

    def clear(self):
        for row in self.messages:
            self.rows.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.messages.clear()
        self._following = True


def _compact_tokens(value):
    if value is None:
        return "—"
    return f"{(value + 500) // 1000}k" if value > 2000 else f"{value:,}"


def _usage_value(value):
    return f"{value:,}" if value is not None else "Not reported"


class UsageDetailsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("AI usage details")
        self.setAccessibleName("AI usage details")
        self.setStyleSheet("""
            QDialog { background: #1f1f1f; }
            QFrame#usage_card { background: #2a2a2a; border: 0; border-radius: 9px; }
            QLabel { background: transparent; color: #f2f2f2; }
            QLabel#usage_heading, QLabel#usage_label { color: #b3b3b3; }
            QLabel#usage_value { color: #f2f2f2; }
            QProgressBar { background: #383838; border: 0; border-radius: 3px; height: 6px; }
            QProgressBar::chunk { background: #35a9f4; border-radius: 3px; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(9)
        context, context_layout = self._card()
        context_layout.addWidget(self._label("Estimated last request context", "usage_heading"))
        self.context_value = self._label("", "usage_value")
        context_layout.addWidget(self.context_value)
        self.context_progress = QProgressBar()
        self.context_progress.setRange(0, 1000)
        self.context_progress.setFixedHeight(6)
        self.context_progress.setTextVisible(False)
        self.context_progress.setAccessibleName("Estimated context usage")
        context_layout.addWidget(self.context_progress)
        self.context_note = self._label("", "usage_label")
        self.context_note.setWordWrap(True)
        context_layout.addWidget(self.context_note)
        layout.addWidget(context)
        counts = QHBoxLayout()
        counts.setSpacing(8)
        self.count_values = {}
        for key, title in (("messages", "Messages"), ("user", "User"), ("assistant", "Assistant")):
            card, card_layout = self._card()
            card_layout.addWidget(self._label(title, "usage_label"))
            self.count_values[key] = self._label("0", "usage_value")
            card_layout.addWidget(self.count_values[key])
            counts.addWidget(card, 1)
        layout.addLayout(counts)
        self.total_values = self._usage_card(layout, "Session totals (reported)")
        self.last_values = self._usage_card(layout, "Last assistant response")
        self.note = self._label("* Partial total: not every response reported this value.", "usage_label")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.resize(510, 400)

    @staticmethod
    def _label(text, name):
        label = QLabel(text)
        label.setObjectName(name)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    @staticmethod
    def _card():
        frame = QFrame()
        frame.setObjectName("usage_card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(4)
        return frame, layout

    def _usage_card(self, parent_layout, title):
        card, layout = self._card()
        layout.addWidget(self._label(title, "usage_heading"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(3)
        values = {}
        fields = (("input", "Input"), ("output", "Output"), ("reasoning", "Reasoning"),
                  ("cached", "Cache read"), ("cache_write", "Cache write"), ("cache_hit", "Cache hit"))
        for index, (key, label) in enumerate(fields):
            row, column = divmod(index, 3)
            grid.addWidget(self._label(label, "usage_label"), row * 2, column)
            values[key] = self._label("Not reported", "usage_value")
            grid.addWidget(values[key], row * 2 + 1, column)
            grid.setColumnStretch(column, 1)
        layout.addLayout(grid)
        parent_layout.addWidget(card)
        return values

    def update_usage(self, messages, totals, last, complete, context_window, provider):
        roles = [row.role for row in messages]
        for key, value in (("messages", len(roles)), ("user", roles.count("You")), ("assistant", roles.count("AI"))):
            self.count_values[key].setText(f"{value:,}")
        for widgets, data, completeness in ((self.total_values, totals, complete), (self.last_values, last, None)):
            for key in ("input", "output", "reasoning", "cached", "cache_write"):
                value = data[key]
                partial = completeness is not None and value is not None and not completeness[key]
                widgets[key].setText(_usage_value(value) + ("*" if partial else ""))
            input_tokens, cached = data["input"], data["cached"]
            valid = (input_tokens is not None and input_tokens > 0 and cached is not None and cached <= input_tokens
                     and (completeness is None or (completeness["input"] and completeness["cached"])))
            widgets["cache_hit"].setText(f"{cached / input_tokens * 100:.1f}%" if valid else "Not reported")
        self.note.setVisible(any(totals[key] is not None and not complete[key] for key in totals))
        input_tokens, output_tokens = last["input"], last["output"]
        if input_tokens is None:
            self.context_value.setText(f"Not reported / {context_window:,}")
            self.context_progress.setValue(0)
            self.context_note.setText(f"{provider}: input tokens not reported; limit is configured in AI settings.")
        else:
            estimate = input_tokens + (output_tokens or 0)
            percentage = estimate / context_window * 100
            self.context_value.setText(f"{estimate:,} / {context_window:,}")
            self.context_progress.setValue(min(1000, round(percentage * 10)))
            detail = "input + output" if output_tokens is not None else "input only; output not reported"
            self.context_note.setText(f"{percentage:.1f}% estimated ({detail}); {provider} limit from AI settings.")


def _readable_placeholder(widget):
    palette = widget.palette()
    color = "#aeb8c2" if palette.color(QPalette.ColorRole.Base).lightness() < 128 else "#657584"
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(color))
    widget.setPalette(palette)


class AISettingsDialog(QDialog):
    forgotten = Signal(str)

    def __init__(self, preferences, credentials, parent=None):
        super().__init__(parent)
        self.preferences, self.credentials = preferences, credentials
        self.session_key, self.config = "", None
        self.setWindowTitle("AI settings")
        self.resize(650, 560)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.provider = QComboBox()
        self.provider.addItem("Azure AI Foundry", "foundry")
        self.provider.addItem("Gemini Enterprise (Google Cloud)", "gemini")
        self.provider.setCurrentIndex(max(0, self.provider.findData(_provider(preferences))))
        form.addRow("AI provider", self.provider)
        self.endpoint = QLineEdit(preferences.value("ai/endpoint", "", type=str))
        self.endpoint.setPlaceholderText("https://YOUR-RESOURCE.openai.azure.com/openai/v1/")
        self.deployment = QLineEdit(preferences.value("ai/deployment", "", type=str))
        self.deployment.setPlaceholderText("Your deployed model name")
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("Leave blank to keep an existing key")
        for field in (self.endpoint, self.deployment, self.key):
            field.setMinimumHeight(field.sizeHint().height())
            _readable_placeholder(field)
        self.remember = QCheckBox("Remember the key in the operating-system credential store")
        self.foundry_context_window = self._context_input("foundry")
        self.foundry_rows = []
        for label, widget in (("Foundry endpoint", self.endpoint), ("Deployment", self.deployment),
                              ("API key", self.key), ("", self.remember),
                              ("Context window (tokens)", self.foundry_context_window)):
            form.addRow(label, widget)
            self.foundry_rows.append((form.labelForField(widget), widget))
        self.project = QLineEdit(preferences.value("ai/gemini/project", "", type=str))
        self.project.setPlaceholderText("your-google-cloud-project")
        self.location = QLineEdit(preferences.value("ai/gemini/location", "global", type=str))
        self.location.setPlaceholderText("global or us-central1")
        self.gemini_model = QLineEdit(preferences.value("ai/gemini/model", "google/gemini-3.5-flash", type=str))
        self.gemini_model.setPlaceholderText("google/gemini-3.5-flash")
        self.gemini_context_window = self._context_input("gemini")
        self.gemini_rows = []
        for label, widget in (("Google Cloud project ID", self.project), ("Location", self.location),
                              ("Gemini model", self.gemini_model), ("Context window (tokens)", self.gemini_context_window)):
            widget.setMinimumHeight(widget.sizeHint().height())
            _readable_placeholder(widget)
            form.addRow(label, widget)
            self.gemini_rows.append((form.labelForField(widget), widget))
        layout.addLayout(form)
        self.deployments_label = QLabel("Additional deployment names (one per line):")
        layout.addWidget(self.deployments_label)
        self.deployments = QPlainTextEdit()
        self.deployments.setMaximumHeight(80)
        try:
            initial = normalize_config(self.endpoint.text(), self.deployment.text())
            self.deployments.setPlainText("\n".join(_models(preferences, initial)))
        except ProviderError:
            pass
        layout.addWidget(self.deployments)
        self.provider_note = QLabel()
        self.provider_note.setWordWrap(True)
        layout.addWidget(self.provider_note)
        self.google_login = QPushButton("Sign in with Google (SSO)…")
        self.google_login.clicked.connect(self.login_google)
        layout.addWidget(self.google_login, alignment=Qt.AlignmentFlag.AlignLeft)
        self.google_status = QLabel()
        self.google_status.setWordWrap(True)
        layout.addWidget(self.google_status)
        self.forget_button = QPushButton("Forget saved key")
        self.forget_button.clicked.connect(self.forget_key)
        layout.addWidget(self.forget_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.google_process = QProcess(self)
        self.google_process.readyReadStandardOutput.connect(self._discard_google_output)
        self.google_process.readyReadStandardError.connect(self._discard_google_output)
        self.google_process.finished.connect(self._google_login_finished)
        self.google_process.errorOccurred.connect(self._google_login_error)
        self.provider.currentIndexChanged.connect(self._provider_changed)
        label = QLabel("Base planning prompt (appended after fixed safety instructions)")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.base_prompt = QPlainTextEdit(preferences.value("ai/base_prompt", DEFAULT_BASE_PROMPT, type=str))
        self.base_prompt.setAccessibleName("Base planning prompt")
        layout.addWidget(self.base_prompt)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._provider_changed()

    def _context_input(self, provider):
        field = QSpinBox()
        field.setRange(1, MAX_CONTEXT_WINDOW)
        field.setGroupSeparatorShown(True)
        field.setValue(_context_window(self.preferences, provider))
        field.setAccessibleName(f"{provider.title()} context window in tokens")
        field.setToolTip("Configured model context limit; used only for the usage estimate.")
        return field

    def _provider_changed(self, *_):
        is_gemini = self.provider.currentData() == "gemini"
        for label, widget in self.foundry_rows:
            if label is not None:
                label.setVisible(not is_gemini)
            widget.setVisible(not is_gemini)
        for label, widget in self.gemini_rows:
            if label is not None:
                label.setVisible(is_gemini)
            widget.setVisible(is_gemini)
        for widget in (self.deployments_label, self.deployments, self.forget_button):
            widget.setVisible(not is_gemini)
        self.google_login.setVisible(is_gemini)
        self.google_status.setVisible(is_gemini and bool(self.google_status.text()))
        self.provider_note.setText(
            "Uses an API key. A new key is session-only unless remembered; an existing saved key remains until forgotten."
            if not is_gemini else
            "Uses Google Cloud user credentials (ADC); the access token is refreshed for each request and is not saved by OnePyProject. "
            "Gemini Enterprise Agent Platform and Vertex AI permissions must be enabled for this project.")

    @staticmethod
    def _google_cli():
        if executable := shutil.which("gcloud"):
            return executable
        candidates = [Path.home() / "google-cloud-sdk" / "bin" / "gcloud"]
        if sys.platform == "darwin":
            candidates.extend((Path("/opt/homebrew/bin/gcloud"), Path("/usr/local/bin/gcloud")))
        elif sys.platform == "win32":
            root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Google" / "Cloud SDK" / "google-cloud-sdk" / "bin"
            candidates.extend((root / "gcloud.cmd", root / "gcloud.exe"))
        return next((str(path) for path in candidates if path.is_file()), None)

    def login_google(self):
        if self.google_process.state() != QProcess.ProcessState.NotRunning:
            return
        executable = self._google_cli()
        if not executable:
            self.google_status.setText("Google Cloud CLI (gcloud) was not found. Install it, then restart OnePyProject.")
            self.google_status.setVisible(True)
            return
        arguments = ["auth", "application-default", "login", "--quiet",
                     "--scopes=https://www.googleapis.com/auth/cloud-platform"]
        self.google_login.setEnabled(False)
        self.save_button.setEnabled(False)
        self.google_status.setText("Opening Google sign-in in your browser…")
        self.google_status.setVisible(True)
        if sys.platform == "win32" and executable.lower().endswith((".cmd", ".bat")):
            import subprocess
            command = subprocess.list2cmdline([executable, *arguments])
            self.google_process.start(os.environ.get("COMSPEC", "cmd.exe"), ["/d", "/s", "/c", command])
        else:
            self.google_process.start(executable, arguments)

    def _discard_google_output(self):
        self.google_process.readAllStandardOutput()
        self.google_process.readAllStandardError()

    def _google_login_finished(self, exit_code, exit_status):
        self.google_login.setEnabled(True)
        self.save_button.setEnabled(True)
        if exit_status == QProcess.ExitStatus.NormalExit and exit_code == 0:
            self.google_status.setText("Google sign-in completed. Save these settings, then send a request.")
        else:
            self.google_status.setText("Google sign-in did not complete. Check Google Cloud CLI and try again.")
        self.google_status.setVisible(True)

    def _google_login_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.google_login.setEnabled(True)
            self.save_button.setEnabled(True)
            self.google_status.setText("Could not start Google Cloud CLI. Install gcloud and try again.")
            self.google_status.setVisible(True)

    def forget_key(self):
        try:
            config = normalize_config(self.endpoint.text(), self.deployment.text())
            if QMessageBox.question(self, "Forget API key?", "Remove the saved key for this Foundry resource?",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            self.credentials.delete(config)
            self.key.clear()
            self.forgotten.emit(config.endpoint)
            QMessageBox.information(self, "API key removed", "The saved key was removed, if one existed.")
        except ProviderError as exc:
            QMessageBox.warning(self, "Cannot remove key", str(exc))

    def accept(self):
        try:
            provider = self.provider.currentData()
            if provider == "gemini":
                config = normalize_gemini_config(self.project.text(), self.location.text(), self.gemini_model.text())
                key = ""
            else:
                config = normalize_config(self.endpoint.text(), self.deployment.text())
                key = self.key.text().strip()
                if key:
                    key = validate_api_key(key)
            base_prompt = self.base_prompt.toPlainText()
            if len(base_prompt) > MAX_BASE_PROMPT:
                raise ProviderError("The base AI prompt must be at most 4,000 characters.")
            names = None
            if provider == "foundry":
                names = [config.deployment]
                for name in self.deployments.toPlainText().splitlines():
                    if name.strip():
                        name = normalize_config(config.endpoint, name).deployment
                        if name not in names:
                            names.append(name)
                if len(names) > 500:
                    raise ProviderError("At most 500 deployment names can be saved.")
                if key and self.remember.isChecked():
                    self.credentials.set(config, key)
            self.preferences.setValue("ai/provider", provider)
            if provider == "gemini":
                self.preferences.setValue("ai/gemini/project", config.project)
                self.preferences.setValue("ai/gemini/location", config.location)
                self.preferences.setValue("ai/gemini/model", config.model)
            else:
                self.preferences.setValue("ai/endpoint", config.endpoint)
                self.preferences.setValue("ai/deployment", config.deployment)
                self.preferences.setValue(_model_key(config.endpoint), json.dumps(names))
            self.preferences.setValue("ai/base_prompt", base_prompt)
            self.preferences.setValue("ai/foundry/context_window", self.foundry_context_window.value())
            self.preferences.setValue("ai/gemini/context_window", self.gemini_context_window.value())
            self.preferences.sync()
            if self.preferences.status() != QSettings.Status.NoError:
                raise ProviderError("Could not save AI settings in user preferences.")
            self.config, self.session_key = config, key
            self.key.clear()
            super().accept()
        except ProviderError as exc:
            QMessageBox.warning(self, "AI settings", str(exc))


class ConsentDialog(QDialog):
    def __init__(self, config, parent=None, provider="foundry"):
        super().__init__(parent)
        self.setWindowTitle("AI data sharing")
        self.resize(560, 220)
        layout = QVBoxLayout(self)
        if provider == "gemini":
            destination = (f"Google Gemini Enterprise Agent Platform (project {config.project}, location "
                           f"{config.location}, model {config.model})")
            authentication = "Your Google Cloud access token authenticates the connection"
            disclosure_target = "for this Google Cloud project, location, and model"
        else:
            destination = f"{config.endpoint} (deployment {config.deployment})"
            authentication = "Your API key authenticates the connection"
            disclosure_target = "for this endpoint and deployment"
        note = QLabel(f"Requests to {destination} send the project snapshot, "
                      "including names, resources, assignments and dates, your base prompt, request and session "
                      "conversation. Refinements include the staged proposal. No project files are attached. "
                      f"The service may charge and apply its own retention or monitoring policies. {authentication} "
                      f"but is not part of the model prompt. This disclosure is shown once {disclosure_target}.")
        note.setWordWrap(True)
        note.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Agree and send")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class _WorkerSignals(QObject):
    finished = Signal(int, object, str)
    discovered = Signal(str, object, str)


class AIAssistantDock(QDockWidget):
    def __init__(self, window):
        super().__init__("AI project assistant", window)
        self.setObjectName("ai_assistant_dock")
        self.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea)
        self.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)
        self.setTitleBarWidget(QWidget())
        self.window = window
        self.credentials = CredentialStore()
        self.session_endpoint = self.session_key = ""
        self.session_provider = ""
        self._signals = _WorkerSignals(self)
        self._signals.finished.connect(self._finished)
        self._signals.discovered.connect(self._models_discovered)
        self._request_id = 0
        self._busy = self._cancelled = False
        self._thread = None
        self._snapshot = self._source_plan = self._result = None
        self._conversation_source = self._conversation_revision = None
        self._pending_prompt = ""
        self.auto_accept = False
        self._pending_auto = False
        self._discovering = False
        self._discovery_thread = None
        self._discovered = []
        self._discovered_endpoint = ""
        self.effort = None
        self.history = []
        self._usage = dict.fromkeys(("input", "output", "cached", "reasoning", "cache_write"))
        self._last_usage = self._usage.copy()
        self._usage_complete = dict.fromkeys(self._usage, True)
        self._pending_provider = self._last_usage_provider = None
        self._usage_dialog = None

        content = QWidget()
        content.setStyleSheet("""
            QWidget { color: #24354a; background: #f5f7fa; }
            QPlainTextEdit { color: #24354a; background: #ffffff; border: 1px solid #b9c7d2; border-radius: 3px; padding: 4px; }
            QScrollArea#ai_response { background: transparent; border: 0; }
            QWidget#ai_conversation, QWidget#ai_message_row, QLabel#ai_message_text, QLabel#ai_system_icon {
                background: transparent;
            }
            QFrame#ai_user_bubble { background: #fff8dc; border: 0; border-radius: 10px; }
            QToolButton#ai_usage { color: #536b7e; background: transparent; border: 0; padding: 2px 4px; }
            QToolButton#ai_usage:hover { background: #e6edf2; }
            QPushButton { color: #17334a; background: #e8f0f6; border: 1px solid #a3b3bf; border-radius: 4px; padding: 5px; }
            QPushButton:hover { background: #d2e5f3; }
            QPushButton:disabled { color: #81909d; background: #e3e8ec; }
            QWidget#ai_composer { background: #ffffff; border: 1px solid #d6dee5; border-radius: 14px; }
            QWidget#ai_composer:hover { border-color: #c5d1da; }
            QPlainTextEdit#ai_prompt { color: #24354a; background: transparent; border: 0; padding: 5px 6px; }
            QWidget#ai_composer QToolButton {
                color: #53616d; background: transparent; border: 0; border-radius: 7px; padding: 5px;
            }
            QWidget#ai_composer QToolButton:hover { background: #edf2f6; }
            QWidget#ai_composer QToolButton:pressed { background: #e2eaf0; }
            QToolButton#ai_model_button, QToolButton#ai_effort_button {
                background: transparent; border: 0; border-radius: 7px; padding: 5px 6px;
            }
            QToolButton#ai_model_button { color: #405363; font-weight: 600; }
            QToolButton#ai_effort_button { color: #b95d2d; font-weight: 600; }
            QToolButton#ai_model_button:hover, QToolButton#ai_effort_button:hover { background: #edf2f6; }
            QToolButton#ai_model_button::menu-indicator, QToolButton#ai_effort_button::menu-indicator {
                image: none; width: 0;
            }
        """)
        layout = QVBoxLayout(content)
        self.usage = QToolButton()
        self.usage.setObjectName("ai_usage")
        self.usage.setToolTip("Reported session tokens. Click for usage details.")
        self.usage.setCursor(Qt.CursorShape.PointingHandCursor)
        self.usage.clicked.connect(self.show_usage_details)
        self.usage.hide()
        layout.addWidget(self.usage, alignment=Qt.AlignmentFlag.AlignLeft)
        self.response = _ConversationView()
        layout.addWidget(self.response, 1)
        self.status = _StatusLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.hide()
        layout.addWidget(self.status)
        self.changes = QPlainTextEdit()
        self.changes.setReadOnly(True)
        self.changes.setAccessibleName("AI proposal change details")
        self.changes.setMaximumHeight(125)
        self.changes.hide()
        layout.addWidget(self.changes)
        proposal_actions = QHBoxLayout()
        self.discard = QPushButton("Discard preview")
        self.discard.setEnabled(False)
        self.discard.clicked.connect(self.discard_preview)
        self.accept = QPushButton("Accept changes")
        self.accept.setEnabled(False)
        self.accept.clicked.connect(self.accept_changes)
        proposal_actions.addWidget(self.discard)
        proposal_actions.addWidget(self.accept)
        layout.addLayout(proposal_actions)
        self.prompt = ResourceMentionEdit(self.window)
        self.prompt.setObjectName("ai_prompt")
        self.prompt.setPlaceholderText("Ask for a change or refine the preview…")
        self.prompt.setAccessibleName("Ask AI")
        self.prompt.setToolTip("Enter to send; Shift+Enter for a new line")
        self.prompt.submitRequested.connect(self.start_request)
        self.prompt.setMaximumHeight(110)
        _readable_placeholder(self.prompt)
        composer = QWidget()
        composer.setObjectName("ai_composer")
        composer_layout = QVBoxLayout(composer)
        composer_layout.setContentsMargins(9, 7, 9, 6)
        composer_layout.setSpacing(3)
        composer_layout.addWidget(self.prompt)
        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(3)
        self.settings_button = QToolButton()
        self.settings_button.setIcon(QIcon(str(Path(__file__).resolve().parent.parent / "assets" / "flat_color_icons" / "settings.svg")))
        self.settings_button.setAccessibleName("AI settings")
        self.settings_button.setToolTip("AI settings")
        self.settings_button.clicked.connect(self.open_settings)
        self.shield = QToolButton()
        self.shield.setIcon(_icon("shield"))
        self.shield.clicked.connect(self.toggle_mode)
        self.clear = QToolButton()
        self.clear.setIcon(_icon("clear"))
        self.clear.setAccessibleName("Clear session")
        self.clear.setToolTip("Clear session")
        self.clear.clicked.connect(self.clear_session)
        for button in (self.settings_button, self.shield, self.clear):
            button.setIconSize(QSize(20, 20))
            controls.addWidget(button)
        controls.addStretch()
        self.model_button = QToolButton()
        self.model_button.setObjectName("ai_model_button")
        self.model_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.model_button.setAccessibleName("Select AI model")
        self.model_menu = QMenu(self.model_button)
        self.model_menu.aboutToShow.connect(self._populate_models)
        self.model_button.setMenu(self.model_menu)
        self.model_menu.setMinimumWidth(260)
        self.model_menu.setStyleSheet(self._selector_menu_style())
        controls.addWidget(self.model_button)
        self.model_effort_separator = QLabel("/")
        self.model_effort_separator.setStyleSheet("color: #97a3ad; background: transparent;")
        controls.addWidget(self.model_effort_separator)
        self.effort_button = QToolButton()
        self.effort_button.setObjectName("ai_effort_button")
        self.effort_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.effort_button.setAccessibleName("Select reasoning effort")
        self.effort_menu = QMenu(self.effort_button)
        self.effort_menu.aboutToShow.connect(self._populate_efforts)
        self.effort_button.setMenu(self.effort_menu)
        self.effort_menu.setMinimumWidth(190)
        self.effort_menu.setStyleSheet(self._selector_menu_style())
        controls.addWidget(self.effort_button)
        self.send = QToolButton()
        self.send.setIconSize(QSize(20, 20))
        self.send.clicked.connect(self._send_or_stop)
        controls.addWidget(self.send)
        composer_layout.addLayout(controls)
        layout.addWidget(composer)
        self.setWidget(content)
        self._update_controls()
        self._set_buttons()

    def _append(self, who, text):
        self.response.append_message(who, text)
        self._update_usage_dialog()

    @staticmethod
    def _selector_menu_style():
        return """
            QMenu { background: #ffffff; border: 1px solid #d6dee5; border-radius: 11px; padding: 6px; }
            QMenu::item { color: #34495a; padding: 7px 26px 7px 11px; border-radius: 6px; }
            QMenu::item:selected { color: #21394d; background: #eaf1f6; }
            QMenu::item:checked { font-weight: 600; }
            QMenu::item:disabled { color: #8996a0; }
            QMenu::separator { height: 1px; background: #e7edf1; margin: 5px 7px; }
            QLineEdit { color: #34495a; background: #f7f9fb; border: 1px solid #d6dee5;
                        border-radius: 7px; padding: 6px 8px; margin: 3px; }
            QLineEdit:focus { border-color: #9aafbf; }
        """

    @staticmethod
    def _add_selector_heading(menu, text):
        label = QLabel(text)
        label.setStyleSheet("QLabel { color: #7b8994; background: transparent; font-size: 10px; "
                            "font-weight: 600; letter-spacing: 0.6px; padding: 4px 8px 3px; }")
        action = QWidgetAction(menu)
        action.setDefaultWidget(label)
        menu.addAction(action)

    def _update_controls(self):
        try:
            config = _current_config(self.window.preferences)
            model = _model_name(config)
        except ProviderError:
            model = ""
        self.model_button.setText(self.model_button.fontMetrics().elidedText(model or "Choose model", Qt.TextElideMode.ElideRight, 118))
        self.model_button.setMaximumWidth(144)
        provider = _provider(self.window.preferences)
        self.model_button.setToolTip(f"Select a {('Gemini model' if provider == 'gemini' else 'Foundry deployment')}: {model}"
                                     if model else "Choose a model in AI settings")
        self.effort_button.setText(self.effort or "default")
        self.effort_button.setToolTip("Reasoning effort (availability varies by model)")
        mode = "Auto-accept" if self.auto_accept else "Ask before applying"
        self.shield.setToolTip(f"{mode} — click to change")
        self.shield.setAccessibleName(f"Change permission mode: {mode}")
        self.shield.setStyleSheet("background: #ffe4be; border-radius: 4px;" if self.auto_accept else "")
        self.send.setIcon(_icon("stop" if self._busy else "play"))
        self.send.setAccessibleName("Stop request" if self._busy else "Send request")
        self.send.setToolTip("Stop request (the service may still charge)" if self._busy else "Send request")

    def _send_or_stop(self):
        if self._busy:
            self.cancel_request()
        else:
            self.start_request()

    def toggle_mode(self):
        if self._busy:
            return
        self.auto_accept = not self.auto_accept
        self._update_controls()
        self.status.setText("Auto-accept enabled for future requests." if self.auto_accept else "Ask before applying enabled.")
        if self.auto_accept and self.window.ai_preview is not None:
            self.status.setText("The current preview still requires acceptance or discard; auto-accept starts afterwards.")

    def select_effort(self, value):
        if not self._busy:
            if _provider(self.window.preferences) == "gemini" and value in ("none", "xhigh"):
                return
            self.effort = value
            self._update_controls()

    def _populate_efforts(self):
        self.effort_menu.clear()
        efforts = EFFORTS if _provider(self.window.preferences) == "foundry" else ("minimal", "low", "medium", "high")
        self._add_selector_heading(self.effort_menu, "REASONING EFFORT")
        for effort in (None, *efforts):
            label = "Model default" if effort is None else effort.replace("xhigh", "Extra high").title()
            action = self.effort_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.effort == effort)
            action.setToolTip("Use the model's configured default" if effort is None else f"Set reasoning effort to {effort}")
            action.triggered.connect(lambda checked=False, value=effort: self.select_effort(value))

    def _populate_models(self):
        menu = self.model_menu
        menu.clear()
        search = QLineEdit(menu)
        search.setClearButtonEnabled(True)
        search.setPlaceholderText("Search models")
        search.setAccessibleName("Search AI models")
        search_action = QWidgetAction(menu)
        search_action.setDefaultWidget(search)
        menu.addAction(search_action)
        self.model_search = search
        menu.addSeparator()
        self._add_selector_heading(menu, "MODELS")
        self._no_model_match = menu.addAction("No matching models")
        self._no_model_match.setEnabled(False)
        self._no_model_match.setVisible(False)
        try:
            config = _current_config(self.window.preferences)
            if _provider(self.window.preferences) == "gemini":
                current = menu.addAction(config.model)
                current.setCheckable(True)
                current.setChecked(True)
                current.setProperty("model_choice", True)
                menu.addSeparator()
                menu.addAction("Manage Gemini settings…").triggered.connect(self.open_settings)
            else:
                names = _models(self.window.preferences, config)
                for name in names:
                    action = menu.addAction(name)
                    action.setCheckable(True)
                    action.setChecked(name == config.deployment)
                    action.setProperty("model_choice", True)
                    action.triggered.connect(lambda checked=False, value=name: self.select_model(value))
                if self._discovered_endpoint == config.endpoint:
                    new = [name for name in self._discovered if name not in names]
                    if new:
                        menu.addSeparator()
                        self._add_selector_heading(menu, "DISCOVERED MODELS · VERIFY DEPLOYMENT")
                        for name in new:
                            action = menu.addAction(name)
                            action.setProperty("model_choice", True)
                            action.triggered.connect(lambda checked=False, value=name: self.select_model(value))
                menu.addSeparator()
                refresh = menu.addAction("Discover models…")
                refresh.setEnabled(not self._discovering)
                refresh.triggered.connect(self.refresh_models)
        except ProviderError:
            setup = menu.addAction("Choose a model in AI settings")
            setup.setEnabled(False)
        if _provider(self.window.preferences) == "foundry":
            menu.addAction("Manage deployments…").triggered.connect(self.open_settings)
        search.textChanged.connect(self._filter_model_choices)
        self._filter_model_choices(search.text())

    def _filter_model_choices(self, text):
        query = text.strip().casefold()
        choices = [action for action in self.model_menu.actions() if action.property("model_choice")]
        visible_count = 0
        for action in choices:
            visible = query in action.text().casefold()
            action.setVisible(visible)
            visible_count += visible
        self._no_model_match.setVisible(bool(query) and not visible_count)

    def select_model(self, name):
        if self._busy:
            return
        try:
            if _provider(self.window.preferences) == "gemini":
                config = normalize_gemini_config(self.window.preferences.value("ai/gemini/project", "", type=str),
                                                 self.window.preferences.value("ai/gemini/location", "global", type=str), name)
                self.window.preferences.setValue("ai/gemini/model", config.model)
                self.window.preferences.sync()
                if self.window.preferences.status() != QSettings.Status.NoError:
                    raise ProviderError("Could not save the selected Gemini model.")
                self.effort = None
                self._update_controls()
                return
            config = normalize_config(self.window.preferences.value("ai/endpoint", "", type=str), name)
            previous = self.window.preferences.value("ai/deployment", "", type=str)
            try:
                names = _models(self.window.preferences, normalize_config(config.endpoint, previous))
            except ProviderError:
                names = []
            if config.deployment not in names:
                names.append(config.deployment)
            self.window.preferences.setValue(_model_key(config.endpoint), json.dumps(names))
            self.window.preferences.setValue("ai/deployment", config.deployment)
            self.window.preferences.sync()
            if self.window.preferences.status() != QSettings.Status.NoError:
                raise ProviderError("Could not save the selected deployment.")
            self.effort = None
            self._update_controls()
        except ProviderError as exc:
            self.status.setText(str(exc))

    def refresh_models(self):
        if self._discovering or self._busy:
            return
        try:
            if _provider(self.window.preferences) == "gemini":
                raise ProviderError("Gemini model IDs are set in AI settings; model discovery is not available.")
            config = _current_config(self.window.preferences)
            key = self.session_key if self.session_endpoint == config.endpoint else ""
            key = validate_api_key(key or self.credentials.get(config) or "")
        except ProviderError as exc:
            self.status.setText(str(exc))
            return
        self._discovering = True
        self.status.setText("Discovering models…")
        signals = self._signals
        def work():
            try:
                signals.discovered.emit(config.endpoint, discover_models(config, key), "")
            except Exception:
                try:
                    signals.discovered.emit(config.endpoint, [], "Discovery failed. Add deployment names in AI settings.")
                except RuntimeError:
                    pass
        self._discovery_thread = threading.Thread(target=work, daemon=True, name="onepyproject-ai-models")
        self._discovery_thread.start()

    def _models_discovered(self, endpoint, names, error):
        self._discovering = False
        if error:
            self.status.setText(error)
            return
        self._discovered_endpoint, self._discovered = endpoint, names
        self.status.setText("Models loaded. Open the model menu; verify the names are deployed." if names else
                            "No models returned. Add deployment names in AI settings.")

    def open_settings(self):
        dialog = AISettingsDialog(self.window.preferences, self.credentials, self)
        dialog.forgotten.connect(self._forget_session)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                provider = _provider(self.window.preferences)
                if self.session_provider != provider or self.session_endpoint != dialog.config.endpoint:
                    self.session_key = ""
                self.session_provider = provider
                self.session_endpoint = dialog.config.endpoint
                if dialog.session_key:
                    self.session_key = dialog.session_key
                self.effort = None
                self._update_controls()
                self._update_usage_dialog()
                self.status.setText("AI settings saved.")
        finally:
            dialog.key.clear()
            dialog.session_key = ""
            dialog.deleteLater()

    def _forget_session(self, endpoint):
        if self.session_endpoint == endpoint:
            self.session_key = ""

    def _fresh(self):
        try:
            return (self._snapshot is not None and self.window.plan is self._source_plan
                    and plan_revision(self.window.plan) == self._snapshot.revision
                    and plan_revision(self._snapshot.plan) == self._snapshot.revision)
        except ProposalError:
            return False

    def _set_buttons(self):
        staged = self._result is not None and self.window.ai_preview is not None
        self.send.setEnabled(not self._busy or not self._cancelled)
        for button in (self.settings_button, self.shield, self.model_button, self.effort_button):
            button.setEnabled(not self._busy)
        self.accept.setEnabled(staged and not self._busy)
        self.discard.setEnabled(staged and not self._busy)
        self.accept.setVisible(staged)
        self.discard.setVisible(staged)
        self.clear.setEnabled(not self._busy)
        self._update_controls()

    @staticmethod
    def _consent_key(config, provider="foundry"):
        model = _model_name(config)
        identity = (f"{provider}\n{config.endpoint}\n{model}").encode("utf-8")
        return "ai/disclosure/" + hashlib.sha256(identity).hexdigest()

    def start_request(self):
        if self._busy:
            return
        if self.window.tree.state() == QAbstractItemView.State.EditingState:
            self.status.setText("Finish editing the task before asking AI.")
            return
        prompt = self.prompt.toPlainText().strip()
        if not prompt or len(prompt) > 4000:
            self.status.setText("Enter a request of at most 4,000 characters.")
            return
        try:
            provider = _provider(self.window.preferences)
            config = _current_config(self.window.preferences)
            if provider == "foundry":
                key = self.session_key if self.session_provider == provider and self.session_endpoint == config.endpoint else ""
                if not key:
                    key = self.credentials.get(config) or ""
                key = validate_api_key(key)
            else:
                key = ""
            if (self._conversation_source is not None and
                    (self.window.plan is not self._conversation_source or
                     plan_revision(self.window.plan) != self._conversation_revision)):
                if self.window.ai_preview is not None:
                    self.discard_preview()
                self._reset_conversation()
            source = self.window.plan
            baseline = self._snapshot if self._fresh() else make_snapshot(source)
            if self._result is not None:
                if plan_revision(self._result.candidate) != self._result.candidate_revision:
                    raise ProposalError("The staged proposal changed unexpectedly; discard it and try again.")
                snapshot = make_snapshot(self._result.candidate)
            else:
                snapshot = baseline
            base_prompt = self.window.preferences.value("ai/base_prompt", DEFAULT_BASE_PROMPT, type=str)
        except (ProviderError, ProposalError, ValueError, OverflowError, RecursionError) as exc:
            self.status.setText(str(exc))
            return
        consent_key = self._consent_key(config, provider)
        if not self.window.preferences.value(consent_key, False, type=bool):
            if ConsentDialog(config, self, provider=provider).exec() != QDialog.DialogCode.Accepted:
                return
            if self.window.plan is not source or plan_revision(source) != baseline.revision:
                self.status.setText("The project changed; request a new proposal.")
                return
            self.window.preferences.setValue(consent_key, True)
            self.window.preferences.sync()
            if self.window.preferences.status() != QSettings.Status.NoError:
                self.status.setText("Could not save the data-sharing consent; no data was sent.")
                return
        self._snapshot, self._source_plan = baseline, source
        self._conversation_source, self._conversation_revision = source, baseline.revision
        self._request_id += 1
        request_id = self._request_id
        self._busy, self._cancelled = True, False
        self._pending_auto = self.auto_accept and self.window.ai_preview is None
        self._pending_prompt = prompt
        self._pending_provider = provider
        self._append("You", prompt)
        self.prompt.clear()
        self._set_buttons()
        self.status.setText("Waiting for the model; the working plan has not changed.")
        signals = self._signals
        history = [dict(entry) for entry in self.history]
        reserved_tasks = [task.uid for task in baseline.plan.tasks]
        reserved_resources = [resource.uid for resource in baseline.plan.resources]
        effort = self.effort

        def work():
            try:
                if provider == "gemini":
                    result = request_gemini_proposal(config, snapshot, prompt, history=history, base_prompt=base_prompt,
                                                     reserved_task_ids=reserved_tasks,
                                                     reserved_resource_ids=reserved_resources, effort=effort)
                else:
                    result = request_proposal(config, key, snapshot, prompt, history=history, base_prompt=base_prompt,
                                              reserved_task_ids=reserved_tasks,
                                              reserved_resource_ids=reserved_resources, effort=effort)
                signals.finished.emit(request_id, result, "")
            except (ProviderError, ProposalError) as exc:
                try:
                    signals.finished.emit(request_id, None, str(exc))
                except RuntimeError:
                    pass
            except Exception:
                try:
                    signals.finished.emit(request_id, None, "The AI request failed; no changes were applied.")
                except RuntimeError:
                    pass
        self._thread = threading.Thread(target=work, daemon=True, name="onepyproject-ai")
        self._thread.start()

    def cancel_request(self):
        if self._busy:
            self._cancelled = True
            self._set_buttons()
            self.status.setText("Cancelled locally. The request may still complete and incur service charges.")

    def _record_usage(self, result, provider=None):
        values = {"input": result.prompt_tokens, "output": result.completion_tokens,
                  "cached": result.cached_prompt_tokens, "reasoning": result.reasoning_tokens,
                  "cache_write": result.cache_write_tokens}
        for name, value in values.items():
            if type(value) is int and value >= 0:
                self._usage[name] = (self._usage[name] or 0) + value
            else:
                values[name] = None
                self._usage_complete[name] = False
        self._last_usage = values
        self._last_usage_provider = provider or _provider(self.window.preferences)
        input_tokens, output_tokens = self._usage["input"], self._usage["output"]
        if input_tokens is not None or output_tokens is not None:
            self.usage.setText(f"↑ {_compact_tokens(input_tokens)}   ↓ {_compact_tokens(output_tokens)}")
            self.usage.setAccessibleName(f"Reported session tokens: input {_usage_value(input_tokens)}, "
                                         f"output {_usage_value(output_tokens)}. Show usage details")
            self.usage.show()
        self._update_usage_dialog()

    def _update_usage_dialog(self):
        if self._usage_dialog is not None:
            provider = self._last_usage_provider or _provider(self.window.preferences)
            name = "Gemini" if provider == "gemini" else "Foundry"
            self._usage_dialog.update_usage(self.response.messages, self._usage, self._last_usage, self._usage_complete,
                                            _context_window(self.window.preferences, provider), name)

    def show_usage_details(self):
        if self._usage_dialog is None:
            self._usage_dialog = UsageDetailsDialog(self)
        self._update_usage_dialog()
        self._usage_dialog.show()
        self._usage_dialog.raise_()
        self._usage_dialog.activateWindow()

    def _finished(self, request_id, result, error):
        if request_id != self._request_id:
            return
        self._busy = False
        if result is not None:
            self._record_usage(result, self._pending_provider)
        if self._cancelled:
            self._append("System", "Request cancelled; no changes were applied.")
            self.status.setText("Request cancelled; any earlier preview remains available.")
        elif error:
            self._append("System", error)
            self.status.setText(error)
        elif not self._fresh():
            self.discard_preview()
            self.status.setText("The project changed while the model was working. Request a new proposal.")
        elif self.window.tree.state() == QAbstractItemView.State.EditingState:
            self.status.setText("A task is being edited. Finish the edit and request a new proposal.")
        elif QApplication.activeModalWidget() is not None:
            self.status.setText("A dialog is open. Finish it and request a new proposal.")
        else:
            try:
                valid_candidate = (result.candidate is None or (result.candidate_revision is not None and
                                   plan_revision(result.candidate) == result.candidate_revision))
            except ProposalError:
                valid_candidate = False
            if not valid_candidate:
                self.status.setText("The proposal changed unexpectedly; the earlier preview was kept.")
            else:
                self.history.extend([{"role": "user", "content": self._pending_prompt},
                                     {"role": "assistant", "content": result.message}])
                self._append("AI", result.message)
                if result.candidate is not None:
                    try:
                        diff = compare_plans(self._snapshot.plan, result.candidate)
                        if diff.changes:
                            if self._pending_auto:
                                self.window.apply_ai_candidate(self._source_plan, self._snapshot.revision,
                                                               result.candidate, result.candidate_revision)
                                self._snapshot = self._source_plan = None
                                self._conversation_source = self.window.plan
                                self._conversation_revision = plan_revision(self.window.plan)
                                self._append("System", "Changes automatically applied as one undoable action. Save when ready.")
                                self.status.setText("Changes automatically applied. Use Undo to revert.")
                            else:
                                self.window.show_ai_preview(self._snapshot.plan, result.candidate)
                                self._result = result
                                self.changes.setPlainText("\n".join(
                                    f"{c.category} · {c.item} · {c.field}: {c.before} → {c.after}" for c in diff.changes))
                                self.changes.show()
                                self.status.setText("Preview ready. Scroll to review, refine, accept or discard.")
                        else:
                            self.discard_preview()
                            self.status.setText("The refined proposal matches the working plan; no changes remain.")
                    except Exception:
                        self.status.setText("Could not apply the proposal; no changes were kept." if self._pending_auto else
                                            "Could not display the proposal; the earlier preview was kept.")
                else:
                    self.status.setText("No new changes proposed; any earlier preview remains available.")
        self._pending_prompt = ""
        self._set_buttons()

    def discard_preview(self):
        had_preview = self._result is not None
        self.window.clear_ai_preview()
        self._result = None
        self.changes.clear()
        self.changes.hide()
        self._set_buttons()
        self.status.setText("Preview discarded; the working plan is unchanged.")
        if had_preview:
            self._append("System", "The preview was discarded; the working plan is unchanged.")
            self.history.append({"role": "assistant", "content": "The previous preview was discarded; the working plan is unchanged."})

    def accept_changes(self):
        if self._busy or self._result is None:
            return
        try:
            valid = self._fresh() and plan_revision(self._result.candidate) == self._result.candidate_revision
        except ProposalError:
            valid = False
        if not valid:
            self.discard_preview()
            self.status.setText("The project or proposal changed; request a new proposal.")
            return
        candidate, revision = self._result.candidate, self._result.candidate_revision
        self.window.clear_ai_preview()
        try:
            self.window.apply_ai_candidate(self._source_plan, self._snapshot.revision, candidate, revision)
        except (ProposalError, ValueError, OverflowError, RecursionError) as exc:
            self._result = None
            self._set_buttons()
            self.status.setText(str(exc))
            return
        self._result = None
        self._snapshot = self._source_plan = None
        self._conversation_source, self._conversation_revision = self.window.plan, plan_revision(self.window.plan)
        self.changes.clear()
        self.changes.hide()
        self._append("System", "Changes accepted")
        self.status.setText("Changes applied. Save the project when ready.")
        self._set_buttons()

    def _reset_conversation(self):
        self.history.clear()
        self.response.clear()
        self._usage = dict.fromkeys(("input", "output", "cached", "reasoning", "cache_write"))
        self._last_usage = self._usage.copy()
        self._usage_complete = dict.fromkeys(self._usage, True)
        self._pending_provider = self._last_usage_provider = None
        self.usage.hide()
        self.usage.setText("")
        self._update_usage_dialog()
        self._snapshot = self._source_plan = None
        self._conversation_source = self._conversation_revision = None
        self.auto_accept = False
        self._update_controls()

    def clear_session(self):
        if self._busy:
            return
        self.discard_preview()
        self._reset_conversation()
        self.prompt.clear()
        self.status.setText("AI session cleared.")

    def closeEvent(self, event):
        super().closeEvent(event)

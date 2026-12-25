"""Compact audio upload controls for the call panel."""
import os
import re

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import (QCheckBox, QFileDialog, QGroupBox, QHBoxLayout,
                             QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget)

from gsm import audio_utils


def sanitize_name(name: str) -> str:
    """Sanitize a file name for use in AT command parameters."""
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return name or "audio_call.wav"


class AudioUploadWorker(QThread):
    progress = pyqtSignal(int, int)
    completed = pyqtSignal(bool, str, str)
    cleanup_warning = pyqtSignal(str)

    def __init__(self, modem, path: str, parent=None):
        super().__init__(parent)
        self.modem = modem
        self.path = path

    def run(self):
        result = (False, "Audio upload did not complete", "")
        prepared_path = None
        try:
            info = audio_utils.prepare_audio_file(self.path)
            if (info["converted"]
                    and os.path.abspath(info["path"]) != os.path.abspath(self.path)):
                prepared_path = info["path"]
            remote_name = sanitize_name(info["name"])
            ok, message = self.modem.upload_file(
                info["path"],
                remote_name=remote_name,
                progress_callback=self.progress.emit,
            )
            result = (ok, message, remote_name if ok else "")
        except Exception as error:
            result = (False, str(error), "")
        finally:
            if prepared_path and os.path.exists(prepared_path):
                try:
                    os.remove(prepared_path)
                except OSError as error:
                    self.cleanup_warning.emit(
                        f"Could not remove temporary audio file {prepared_path}: {error}")
        self.completed.emit(*result)


class AudioPanel(QWidget):
    def __init__(self, modem, logger, stat_panel=None, parent=None):
        super().__init__(parent)
        self.modem = modem
        self.logger = logger
        self.stat_panel = stat_panel
        self.remote_name = None
        self.audio_ready = False
        self.worker = None
        self._refresh_timer = None
        self._refresh_interval = 30000
        self._refresh_was_active = False
        self._init_ui()

    @property
    def is_uploading(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def _init_ui(self):
        group = QGroupBox("Call audio")
        layout = QVBoxLayout(group)
        layout.setContentsMargins(5, 8, 5, 5)
        layout.setSpacing(3)

        file_row = QHBoxLayout()
        self.file_input = QLineEdit()
        self.file_input.setPlaceholderText("Audio file")
        self.file_input.textChanged.connect(self._on_file_changed)
        self.browse_btn = QPushButton("...")
        self.browse_btn.setFixedWidth(32)
        self.browse_btn.clicked.connect(self._browse_file)
        file_row.addWidget(self.file_input)
        file_row.addWidget(self.browse_btn)
        layout.addLayout(file_row)

        controls = QHBoxLayout()
        self.upload_btn = QPushButton("Upload")
        self.upload_btn.clicked.connect(self._on_upload_clicked)
        self.play_checkbox = QCheckBox("Play audio")
        self.play_checkbox.setChecked(False)
        self.repeat_checkbox = QCheckBox("Repeat")
        self.repeat_checkbox.setChecked(False)
        controls.addWidget(self.upload_btn)
        controls.addWidget(self.play_checkbox)
        controls.addWidget(self.repeat_checkbox)
        layout.addLayout(controls)

        self.status_label = QLabel("Audio not uploaded")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(group)

    def _browse_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select audio file", "", "Audio Files (*.wav *.mp3 *.amr)")
        if path:
            self.file_input.setText(path)

    def _on_file_changed(self):
        self.audio_ready = False
        self.remote_name = None
        self.status_label.setText("Audio not uploaded")

    def _on_upload_clicked(self):
        path = self.file_input.text().strip()
        if not path:
            self.logger.warning("Select an audio file first")
            self.status_label.setText("Select an audio file first")
            return
        if not self.modem.connected:
            self.logger.warning("Modem not connected")
            self.status_label.setText("Modem not connected")
            return
        if self.worker is not None:
            return

        main_window = self.window()
        call_panel = getattr(main_window, "call_panel", None)
        if call_panel and (
                call_panel.calling_active
                or call_panel.manual_call_active
                or call_panel.audio_call_timer.isActive()):
            message = "Hang up the active call before uploading audio"
            self.logger.warning(message)
            self.status_label.setText(message)
            return

        connection_panel = getattr(main_window, "conn_panel", None)
        timer = getattr(connection_panel, "refresh_timer", None)
        self._refresh_timer = timer
        if timer is not None:
            self._refresh_was_active = timer.isActive()
            self._refresh_interval = timer.interval()
            if self._refresh_was_active:
                timer.stop()

        self.upload_btn.setEnabled(False)
        self.browse_btn.setEnabled(False)
        self.status_label.setText("Preparing audio...")
        self.worker = AudioUploadWorker(self.modem, path, self)
        self.worker.progress.connect(self._on_upload_progress)
        self.worker.completed.connect(self._on_upload_completed)
        self.worker.cleanup_warning.connect(self.logger.warning)
        worker = self.worker
        worker.finished.connect(
            lambda completed_worker=worker:
            self._on_upload_worker_finished(completed_worker))
        try:
            worker.start()
        except RuntimeError as error:
            self._on_upload_completed(False, f"Could not start audio upload: {error}", "")
            self._on_upload_worker_finished(worker)

    def _on_upload_progress(self, sent: int, total: int):
        percent = int(sent * 100 / total) if total else 0
        self.status_label.setText(f"Uploading audio... {percent}%")

    def _on_upload_completed(self, success: bool, message: str, remote_name: str):
        if self._refresh_timer is not None and self._refresh_was_active:
            self._refresh_timer.start(self._refresh_interval)
        self._refresh_timer = None
        self._refresh_was_active = False

        if success:
            self.remote_name = remote_name
            self.audio_ready = True
            self.status_label.setText(f"Ready: {remote_name}")
            self.logger.info(message)
            if self.stat_panel is not None:
                self.stat_panel.increment("audio_files")
        else:
            self.audio_ready = False
            self.remote_name = None
            self.status_label.setText(f"Upload failed: {message}")
            self.logger.error(message)

    def _on_upload_worker_finished(self, worker):
        if worker is self.worker:
            self.worker = None
        self.upload_btn.setEnabled(True)
        self.browse_btn.setEnabled(True)
        if worker is not None:
            worker.deleteLater()

    def set_call_status(self, message: str):
        self.status_label.setText(message)

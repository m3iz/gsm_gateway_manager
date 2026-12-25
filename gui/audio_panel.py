"""Compact audio upload controls for the call panel."""
import os
import re

from PyQt6.QtCore import QSettings, QThread, QTimer, pyqtSignal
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
    completed = pyqtSignal(bool, str, str, int, int, object)
    cleanup_warning = pyqtSignal(str)

    def __init__(self, modem, path: str, parent=None, previous_remote_name=None):
        super().__init__(parent)
        self.modem = modem
        self.path = path
        self.previous_remote_name = previous_remote_name

    def run(self):
        result = (False, "Audio upload did not complete", "", 0, 0, 0)
        prepared_path = None
        try:
            source_stat = os.stat(self.path)
            info = audio_utils.prepare_audio_file(self.path)
            if (info["converted"]
                    and os.path.abspath(info["path"]) != os.path.abspath(self.path)):
                prepared_path = info["path"]
            remote_name = sanitize_name(info["name"])
            prepared_size = os.path.getsize(info["path"])
            audio_utils.validate_audio_size(prepared_size)
            upload_options = {"progress_callback": self.progress.emit}
            if (self.previous_remote_name
                    and sanitize_name(self.previous_remote_name) != remote_name):
                upload_options["previous_remote_name"] = self.previous_remote_name
            ok, message = self.modem.upload_file(
                info["path"], remote_name=remote_name, **upload_options)
            result = (
                ok,
                message,
                remote_name if ok else "",
                prepared_size if ok else 0,
                source_stat.st_size,
                source_stat.st_mtime_ns,
            )
        except Exception as error:
            result = (False, str(error), "", 0, 0, 0)
        finally:
            if prepared_path and os.path.exists(prepared_path):
                try:
                    os.remove(prepared_path)
                except OSError as error:
                    self.cleanup_warning.emit(
                        f"Could not remove temporary audio file {prepared_path}: {error}")
        self.completed.emit(*result)


class AudioFileCheckWorker(QThread):
    completed = pyqtSignal(bool, str, str, int)

    def __init__(self, modem, remote_name: str, expected_size: int, parent=None):
        super().__init__(parent)
        self.modem = modem
        self.remote_name = remote_name
        self.expected_size = expected_size

    def run(self):
        try:
            audio_utils.validate_audio_size(self.expected_size)
            actual_size, message = self.modem.get_remote_file_size(self.remote_name)
            if actual_size == self.expected_size:
                self.completed.emit(
                    True, f"Verified {self.remote_name} in modem storage", self.remote_name,
                    actual_size)
            elif actual_size is None:
                self.completed.emit(False, message, self.remote_name, 0)
            else:
                self.completed.emit(
                    False,
                    f"Stored audio size mismatch ({actual_size} bytes; "
                    f"expected {self.expected_size}). Upload it again.",
                    self.remote_name,
                    actual_size,
                )
        except Exception as error:
            self.completed.emit(
                False, f"Could not verify modem audio: {error}", self.remote_name, 0)


class AudioSourceCheckWorker(QThread):
    completed = pyqtSignal(bool, str, str, int, str, int, object)
    cleanup_warning = pyqtSignal(str)

    def __init__(self, modem, path: str, parent=None):
        super().__init__(parent)
        self.modem = modem
        self.path = path

    def run(self):
        prepared_path = None
        result = (False, "Could not verify selected audio", "", 0, self.path, 0, 0)
        try:
            source_stat = os.stat(self.path)
            info = audio_utils.prepare_audio_file(self.path)
            if (info["converted"]
                    and os.path.abspath(info["path"]) != os.path.abspath(self.path)):
                prepared_path = info["path"]
            remote_name = sanitize_name(info["name"])
            expected_size = os.path.getsize(info["path"])
            audio_utils.validate_audio_size(expected_size)
            actual_size, message = self.modem.get_remote_file_size(remote_name)
            if actual_size == expected_size:
                result = (
                    True, f"Using existing modem file {remote_name}",
                    remote_name, expected_size, self.path,
                    source_stat.st_size, source_stat.st_mtime_ns,
                )
            elif actual_size is None:
                result = (
                    False, message, remote_name, expected_size, self.path,
                    source_stat.st_size, source_stat.st_mtime_ns,
                )
            else:
                result = (
                    False,
                    f"Stored file size mismatch ({actual_size} bytes; "
                    f"selected audio needs {expected_size}). Upload it first.",
                    remote_name, expected_size, self.path,
                    source_stat.st_size, source_stat.st_mtime_ns,
                )
        except Exception as error:
            result = (
                False, f"Could not verify selected audio: {error}", "",
                0, self.path, 0, 0,
            )
        finally:
            if prepared_path and os.path.exists(prepared_path):
                try:
                    os.remove(prepared_path)
                except OSError as error:
                    self.cleanup_warning.emit(
                        f"Could not remove temporary audio file {prepared_path}: {error}")
        self.completed.emit(*result)


class AudioPanel(QWidget):
    SETTINGS_PREFIX = "audio/last_upload/"

    def __init__(self, modem, logger, stat_panel=None, parent=None, settings=None):
        super().__init__(parent)
        self.modem = modem
        self.logger = logger
        self.stat_panel = stat_panel
        self.remote_name = None
        self.audio_ready = False
        self.worker = None
        self.settings = (
            settings if settings is not None else QSettings("m3iz", "NX-ICE Manager"))
        self._saved_audio = self._load_saved_audio()
        self._refresh_timer = None
        self._refresh_interval = 30000
        self._refresh_was_active = False
        self._source_check_timer = QTimer(self)
        self._source_check_timer.setSingleShot(True)
        self._source_check_timer.setInterval(400)
        self._source_check_timer.timeout.connect(self._check_selected_file)
        self._init_ui()
        self._restore_saved_audio()

    @property
    def is_uploading(self) -> bool:
        return isinstance(self.worker, AudioUploadWorker) and self.worker.isRunning()

    @property
    def is_busy(self) -> bool:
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

    def _setting_int(self, key: str):
        value = self.settings.value(self.SETTINGS_PREFIX + key, None)
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _load_saved_audio(self):
        remote_name = str(self.settings.value(self.SETTINGS_PREFIX + "remote_name", "") or "")
        remote_size = self._setting_int("remote_size")
        if not remote_name or remote_size is None or remote_size <= 0:
            return None
        return {
            "remote_name": remote_name,
            "remote_size": remote_size,
            "source_path": str(self.settings.value(
                self.SETTINGS_PREFIX + "source_path", "") or ""),
            "source_size": self._setting_int("source_size"),
            "source_mtime_ns": self._setting_int("source_mtime_ns"),
        }

    def _restore_saved_audio(self):
        source_path = (
            self._saved_audio["source_path"] if self._saved_audio
            else str(self.settings.value("audio/selected_source_path", "") or "")
        )
        if source_path:
            self.file_input.blockSignals(True)
            self.file_input.setText(source_path)
            self.file_input.blockSignals(False)
        if self._saved_audio:
            self.status_label.setText(
                f"Saved audio: {self._saved_audio['remote_name']} - connect to verify")
        elif source_path:
            self.status_label.setText("Selected audio - connect modem to check storage")

    @staticmethod
    def _normalized_path(path: str) -> str:
        return os.path.normcase(os.path.abspath(os.path.expanduser(path))) if path else ""

    def _pause_refresh_timer(self):
        main_window = self.window()
        connection_panel = getattr(main_window, "conn_panel", None)
        timer = getattr(connection_panel, "refresh_timer", None)
        self._refresh_timer = timer
        if timer is not None:
            self._refresh_was_active = timer.isActive()
            self._refresh_interval = timer.interval()
            if self._refresh_was_active:
                timer.stop()

    def _resume_refresh_timer(self):
        if self._refresh_timer is not None and self._refresh_was_active:
            self._refresh_timer.start(self._refresh_interval)
        self._refresh_timer = None
        self._refresh_was_active = False

    def _set_operation_controls_enabled(self, enabled: bool):
        self.upload_btn.setEnabled(enabled)
        self.browse_btn.setEnabled(enabled)
        self.file_input.setEnabled(enabled)

    def _remember_audio(self, remote_name: str, remote_size: int, source_path: str,
                        source_size: int, source_mtime_ns: int):
        self._saved_audio = {
            "remote_name": remote_name,
            "remote_size": remote_size,
            "source_path": source_path,
            "source_size": source_size,
            "source_mtime_ns": source_mtime_ns,
        }
        for key, value in self._saved_audio.items():
            self.settings.setValue(self.SETTINGS_PREFIX + key, value)
        self.settings.setValue("audio/selected_source_path", source_path)
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.logger.warning("Could not persist the saved modem audio details")

    def _on_file_changed(self):
        self.audio_ready = False
        self.remote_name = None
        path = self.file_input.text().strip()
        if not path:
            self._source_check_timer.stop()
            self.status_label.setText("Audio not selected")
            return
        self.status_label.setText(
            "Checking selected audio..." if self.modem.connected
            else "Connect modem to check existing audio")
        self._source_check_timer.start()

    def on_modem_connection_changed(self, connected: bool):
        self.audio_ready = False
        self.remote_name = None
        self._source_check_timer.stop()
        if not connected:
            if self._saved_audio:
                self.status_label.setText(
                    f"Saved audio: {self._saved_audio['remote_name']} - modem disconnected")
            return
        path = self.file_input.text().strip()
        if (self._saved_audio
                and (not self._saved_audio["source_path"]
                     or self._normalized_path(path)
                     == self._normalized_path(self._saved_audio["source_path"]))):
            self.status_label.setText(
                f"Checking saved audio: {self._saved_audio['remote_name']}...")
            QTimer.singleShot(0, self._start_saved_file_check)
        elif path:
            self.status_label.setText("Checking selected audio in modem storage...")
            QTimer.singleShot(0, self._start_selected_file_check)

    def _persist_selected_path(self, path: str):
        self.settings.setValue("audio/selected_source_path", path)
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.logger.warning("Could not persist the selected audio path")

    def _check_selected_file(self):
        path = self.file_input.text().strip()
        self._persist_selected_path(path)
        if not path:
            return
        if not os.path.isfile(path):
            message = f"Audio file not found: {path}"
            self.status_label.setText(message)
            self.logger.warning(message)
            return
        if not self.modem.connected:
            self.status_label.setText("Selected audio - connect modem to check storage")
            return
        if (self._saved_audio
                and self._normalized_path(path)
                == self._normalized_path(self._saved_audio["source_path"])):
            self._start_saved_file_check()
        else:
            self._start_selected_file_check()

    def _start_saved_file_check(self):
        saved = self._saved_audio
        if (not saved or not self.modem.connected or self.worker is not None
                or (saved["source_path"]
                    and self._normalized_path(self.file_input.text().strip())
                    != self._normalized_path(saved["source_path"]))):
            return

        main_window = self.window()
        call_panel = getattr(main_window, "call_panel", None)
        if call_panel and (
                call_panel.calling_active
                or call_panel.manual_call_active
                or call_panel.audio_call_timer.isActive()):
            self.status_label.setText("Cannot check modem audio during a call")
            return

        source_path = saved["source_path"]
        if source_path and os.path.isfile(source_path):
            try:
                source_stat = os.stat(source_path)
            except OSError as error:
                self.status_label.setText(f"Cannot verify selected audio source: {error}")
                self.logger.warning(f"Cannot inspect selected audio source: {error}")
                return
            source_changed = (
                saved["source_size"] is not None
                and source_stat.st_size != saved["source_size"]
            ) or (
                saved["source_mtime_ns"] is not None
                and source_stat.st_mtime_ns != saved["source_mtime_ns"]
            )
            if source_changed:
                self.status_label.setText("Audio source changed; upload it again")
                return

        self._pause_refresh_timer()
        self._set_operation_controls_enabled(False)
        self.status_label.setText(f"Checking modem storage for {saved['remote_name']}...")
        self.worker = AudioFileCheckWorker(
            self.modem, saved["remote_name"], saved["remote_size"], self)
        self.worker.completed.connect(self._on_saved_file_check_completed)
        worker = self.worker
        worker.finished.connect(
            lambda completed_worker=worker:
            self._on_upload_worker_finished(completed_worker))
        try:
            worker.start()
        except RuntimeError as error:
            self.worker = None
            self._resume_refresh_timer()
            self._set_operation_controls_enabled(True)
            message = f"Could not start modem audio check: {error}"
            self.status_label.setText(message)
            self.logger.error(message)

    def _on_saved_file_check_completed(
            self, success: bool, message: str, remote_name: str, actual_size: int):
        self._resume_refresh_timer()
        if success:
            self.remote_name = remote_name
            self.audio_ready = True
            self.status_label.setText(f"Ready in modem: {remote_name}")
            self.logger.info(message)
        else:
            self.remote_name = None
            self.audio_ready = False
            self.status_label.setText(f"Saved audio unavailable: {message}")
            self.logger.warning(message)

    def _start_selected_file_check(self):
        path = self.file_input.text().strip()
        if (not path or not self.modem.connected or self.worker is not None
                or not os.path.isfile(path)):
            return

        main_window = self.window()
        call_panel = getattr(main_window, "call_panel", None)
        if call_panel and (
                call_panel.calling_active
                or call_panel.manual_call_active
                or call_panel.audio_call_timer.isActive()):
            self.status_label.setText("Cannot check modem audio during a call")
            return

        self._pause_refresh_timer()
        self._set_operation_controls_enabled(False)
        self.status_label.setText("Checking selected audio in modem storage...")
        self.worker = AudioSourceCheckWorker(self.modem, path, self)
        self.worker.completed.connect(self._on_selected_file_check_completed)
        self.worker.cleanup_warning.connect(self.logger.warning)
        worker = self.worker
        worker.finished.connect(
            lambda completed_worker=worker:
            self._on_upload_worker_finished(completed_worker))
        try:
            worker.start()
        except RuntimeError as error:
            self.worker = None
            self._resume_refresh_timer()
            self._set_operation_controls_enabled(True)
            message = f"Could not start modem audio check: {error}"
            self.status_label.setText(message)
            self.logger.error(message)

    def _on_selected_file_check_completed(
            self, success: bool, message: str, remote_name: str, remote_size: int,
            source_path: str, source_size: int, source_mtime_ns: int):
        self._resume_refresh_timer()
        if success:
            self.remote_name = remote_name
            self.audio_ready = True
            self._remember_audio(
                remote_name, remote_size, source_path, source_size, source_mtime_ns)
            self.status_label.setText(f"Ready in modem: {remote_name}")
            self.logger.info(message)
        else:
            self.remote_name = None
            self.audio_ready = False
            self.status_label.setText(f"Audio not found in modem: {message}")
            self.logger.info(message)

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
        self._source_check_timer.stop()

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

        self._pause_refresh_timer()

        self._set_operation_controls_enabled(False)
        self.status_label.setText("Preparing audio...")
        previous_remote_name = (
            self._saved_audio["remote_name"] if self._saved_audio else None)
        self.worker = AudioUploadWorker(
            self.modem, path, self, previous_remote_name=previous_remote_name)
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
            self._on_upload_completed(
                False, f"Could not start audio upload: {error}", "", 0, 0, 0)
            self._on_upload_worker_finished(worker)

    def _on_upload_progress(self, sent: int, total: int):
        percent = int(sent * 100 / total) if total else 0
        self.status_label.setText(f"Uploading audio... {percent}%")

    def _on_upload_completed(self, success: bool, message: str, remote_name: str,
                             remote_size: int, source_size: int, source_mtime_ns: int):
        self._resume_refresh_timer()
        if success:
            self.remote_name = remote_name
            self.audio_ready = True
            self._remember_audio(
                remote_name, remote_size, self.file_input.text().strip(),
                source_size, source_mtime_ns)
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
        self._set_operation_controls_enabled(True)
        if worker is not None:
            worker.deleteLater()

    def set_call_status(self, message: str):
        self.status_label.setText(message)

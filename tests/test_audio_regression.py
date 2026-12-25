import os
import re
import tempfile
import unittest
import wave
from collections import deque
from unittest.mock import patch

from PyQt6.QtCore import QEventLoop, QSettings, QTimer
from PyQt6.QtWidgets import QApplication

from gsm import audio_utils
from gsm.gsm_modem import GsmModem
from gui.audio_panel import AudioPanel, AudioUploadWorker
from gui.call_panel import CallPanel
from gui.connection_panel import ConnectionPanel


def write_wav(path, rate, channels, frames):
    with wave.open(path, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(rate)
        wav_file.writeframes(frames)


class FakePort:
    is_open = True
    port = "fake"

    def __init__(self):
        self.lines = deque()

    @property
    def in_waiting(self):
        return len(self.lines)

    def readline(self):
        return self.lines.popleft()

    def reset_input_buffer(self):
        self.lines.clear()


class FakeCallSerial:
    def __init__(self):
        self.port = FakePort()
        self.commands = []
        self.clcc_response = ["OK"]

    def send_command(self, command, timeout=1):
        self.commands.append(command)
        if command == "AT+CLCC":
            return self.clcc_response
        return ["OK"]


class FakeCallModem:
    connected = True

    def __init__(self):
        self.serial = FakeCallSerial()
        self.played = []
        self.hangups = 0
        self.play_result = True

    def play_audio(self, name, play_path=1, repeat=0):
        self.played.append((name, play_path, repeat))
        return self.play_result

    def hangup(self):
        self.hangups += 1


class FakeLogger:
    def info(self, message):
        pass

    def warning(self, message):
        pass

    def error(self, message):
        pass

    def rx(self, message):
        pass


class FakeSettings:
    def __init__(self, values=None):
        self.values = values or {}

    def value(self, key, default=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass

    def status(self):
        return QSettings.Status.NoError


class FakeStats:
    def __init__(self):
        self.stats = {}

    def increment(self, key, count=1):
        self.stats[key] = self.stats.get(key, 0) + count


class FakeUploadPort:
    is_open = True

    def __init__(self, final_response=b"\r\nOK\r\n", prompt=b">",
                 short_write=False):
        self.incoming = bytearray()
        self.final_response = final_response
        self.prompt = prompt
        self.short_write = short_write
        self.expected_size = 0
        self.received = bytearray()
        self.on_upload_complete = None
        self.upload_path = None
        self.events = []

    @property
    def in_waiting(self):
        return len(self.incoming)

    def reset_input_buffer(self):
        self.incoming.clear()

    def write(self, data):
        if data.startswith(b"AT+CFTRANRX="):
            match = re.search(rb'AT\+CFTRANRX="([^"]+)",(\d+)\r\n$', data)
            self.upload_path = match.group(1).decode()
            self.expected_size = int(match.group(2))
            self.events.append(data.decode().strip())
            self.incoming.extend(self.prompt)
            return len(data)

        if self.short_write:
            self.received.extend(data[:-1])
            return len(data) - 1

        self.received.extend(data)
        if len(self.received) == self.expected_size:
            self.incoming.extend(self.final_response)
            if (self.on_upload_complete and b"OK" in self.final_response
                    and b"ERROR" not in self.final_response):
                self.on_upload_complete(self.upload_path.rsplit("/", 1)[-1])
        return len(data)

    def flush(self):
        pass

    def read(self, size):
        data = bytes(self.incoming[:size])
        del self.incoming[:size]
        return data


class FakeUploadSerial:
    def __init__(self, port, delete_response=None, verified_size=None,
                 verify_response=None, existing_files=None,
                 leave_file_after_delete=False):
        self.port = port
        self.delete_response = delete_response or ["OK"]
        self.verified_size = verified_size
        self.verify_response = verify_response
        self.leave_file_after_delete = leave_file_after_delete
        self.files = set(
            existing_files if existing_files is not None
            else (["clip.wav"] if verified_size is not None else []))
        self.upload_complete = False
        self.commands = []
        self.port.on_upload_complete = self._mark_uploaded
        self.port.events = self.commands

    def _mark_uploaded(self, name):
        self.files.add(name)
        self.upload_complete = True
        if self.verified_size is None:
            self.verified_size = len(self.port.received)

    def send_command(self, command, timeout=1):
        self.commands.append(command)
        if command == 'AT+FSCD="C:"' or command == "AT+FSCD?":
            return ["+FSCD: C:/", "OK"]
        if command == "AT+FSLS=2":
            if not self.files:
                return ["OK"]
            return ["+FSLS: FILES:", *sorted(self.files), "OK"]
        if command.startswith("AT+FSDEL="):
            if self.delete_response == ["OK"] and not self.leave_file_after_delete:
                self.files.discard(command.split('"', 2)[1])
            return self.delete_response
        if command.startswith("AT+FSATTRI="):
            name = command.split('"', 2)[1]
            if self.verify_response is not None and (
                    self.upload_complete or name not in self.files):
                return self.verify_response
            if name not in self.files:
                return ["ERROR"]
            return [f"+FSATTRI: {self.verified_size}", "OK"]
        return ["OK"]


class AudioCallRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_panel(self):
        modem = FakeCallModem()
        panel = CallPanel(modem, FakeLogger(), FakeStats())
        return panel, modem

    def mark_audio_ready(self, panel):
        panel.audio_panel.audio_ready = True
        panel.audio_panel.remote_name = "clip.wav"
        panel.audio_panel.play_checkbox.setChecked(True)

    def test_manual_call_plays_to_answered_party_and_hangs_up_after_clip(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        panel.quick_number.setText("+79990000000")

        panel.manual_dial()
        modem.serial.port.lines.append(b"+VOICE CALL: BEGIN\r\n")
        panel._monitor_audio_call()

        self.assertEqual(modem.played, [("clip.wav", 1, 0)])
        modem.serial.port.lines.append(b"+AUDIOSTATE: audio play stop\r\n")
        panel._monitor_audio_call()
        self.assertEqual(modem.hangups, 1)

    def test_manual_repeat_replays_until_remote_call_ends(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        panel.audio_panel.repeat_checkbox.setChecked(True)
        panel.quick_number.setText("+79990000000")

        panel.manual_dial()
        modem.serial.port.lines.append(b"+VOICE CALL: BEGIN\r\n")
        panel._monitor_audio_call()
        modem.serial.port.lines.append(b"+AUDIOSTATE: audio play stop\r\n")
        panel._monitor_audio_call()

        self.assertEqual(modem.played, [
            ("clip.wav", 1, 0),
            ("clip.wav", 1, 0),
        ])
        self.assertEqual(modem.hangups, 0)
        modem.serial.port.lines.append(b"NO CARRIER\r\n")
        panel._monitor_audio_call()
        self.assertFalse(panel.audio_call_timer.isActive())
        self.assertEqual(len(modem.played), 2)

    def test_manual_call_polls_clcc_when_answer_urc_is_absent(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        panel.quick_number.setText("+79990000000")
        panel.manual_dial()
        panel._next_audio_clcc_poll = 0
        modem.serial.clcc_response = [
            '+CLCC: 1,0,0,0,0,"+79990000000",145', "OK"]

        panel._monitor_audio_call()

        self.assertIn("AT+CLCC", modem.serial.commands)
        self.assertEqual(modem.played, [("clip.wav", 1, 0)])
        modem.serial.port.lines.append(b"+AUDIOSTATE: audio play stop\r\n")
        panel._monitor_audio_call()

    def test_automated_call_plays_when_clcc_reports_active(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        panel.calling_active = True
        modem.serial.port.lines.append(
            b'+CLCC: 1,0,0,0,0,"+79990000000",145\r\n')

        panel._monitor_call()

        self.assertEqual(modem.played, [("clip.wav", 1, 0)])
        modem.serial.port.lines.append(b"+AUDIOSTATE: audio play stop\r\n")
        panel._monitor_audio_call()
        self.assertEqual(modem.hangups, 1)
        panel.call_timer.stop()

    def test_automated_repeat_replays_after_each_play_stop(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        panel.audio_panel.repeat_checkbox.setChecked(True)
        panel.calling_active = True
        modem.serial.port.lines.append(
            b'+CLCC: 1,0,0,0,0,"+79990000000",145\r\n')

        panel._monitor_call()
        modem.serial.port.lines.append(b"+AUDIOSTATE: audio play stop\r\n")
        panel._monitor_audio_call()

        self.assertEqual(modem.played, [
            ("clip.wav", 1, 0),
            ("clip.wav", 1, 0),
        ])
        self.assertEqual(modem.hangups, 0)
        modem.serial.port.lines.append(b"NO CARRIER\r\n")
        panel._monitor_audio_call()
        self.assertFalse(panel.audio_call_timer.isActive())
        panel.call_timer.stop()

    def test_automated_audio_call_polls_clcc_when_no_answer_urc_arrives(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        panel.calling_active = True
        panel._next_audio_clcc_poll = 0
        modem.serial.clcc_response = [
            '+CLCC: 1,0,0,0,0,"+79990000000",145', "OK"]

        panel._monitor_call()

        self.assertIn("AT+CLCC", modem.serial.commands)
        self.assertEqual(modem.played, [("clip.wav", 1, 0)])
        modem.serial.port.lines.append(b"+AUDIOSTATE: audio play stop\r\n")
        panel._monitor_audio_call()
        panel.call_timer.stop()

    def test_manual_call_without_audio_does_not_start_playback_monitor(self):
        panel, modem = self.make_panel()
        panel.quick_number.setText("+79990000000")

        panel.manual_dial()

        self.assertEqual(modem.played, [])
        self.assertFalse(panel.audio_call_timer.isActive())

    def test_manual_call_with_audio_enabled_requires_successful_upload(self):
        panel, modem = self.make_panel()
        panel.audio_panel.play_checkbox.setChecked(True)
        panel.quick_number.setText("+79990000000")

        panel.manual_dial()

        self.assertEqual(modem.serial.commands, [])
        self.assertEqual(modem.played, [])

    def test_automated_call_without_audio_keeps_existing_answer_path(self):
        panel, modem = self.make_panel()
        panel.calling_active = True
        modem.serial.port.lines.append(
            b'+CLCC: 1,0,0,0,0,"+79990000000",145\r\n')

        with patch("gui.call_panel.time.sleep"):
            panel._monitor_call()

        self.assertEqual(modem.played, [])
        self.assertTrue(panel.call_timer.isActive())
        panel.call_timer.stop()

    def test_automated_no_audio_answer_schedules_next_call_without_playback(self):
        panel, modem = self.make_panel()
        panel.phone_input.setText("9990000000")
        panel.delay_spin.setValue(60)

        with patch("gui.call_panel.time.sleep"):
            panel.start_calling()
            modem.serial.port.lines.append(
                b'+CLCC: 1,0,0,0,0,"+79990000000",145\r\n')
            panel._monitor_call()

        self.assertEqual(
            modem.serial.commands.count("ATD+79990000000;"), 1)
        self.assertEqual(modem.played, [])
        self.assertEqual(panel.stat_panel.stats.get("successful_calls"), 1)
        self.assertTrue(panel.call_timer.isActive())
        self.assertFalse(panel.monitor_timer.isActive())
        self.assertFalse(panel.answer_timer.isActive())
        panel.stop_calling()

    def test_automated_no_audio_cycle_can_dial_again_without_playback(self):
        panel, modem = self.make_panel()
        panel.phone_input.setText("9990000000")
        panel.delay_spin.setValue(60)

        with patch("gui.call_panel.time.sleep"):
            panel.start_calling()
            modem.serial.port.lines.append(
                b'+CLCC: 1,0,0,0,0,"+79990000000",145\r\n')
            panel._monitor_call()
            panel.call_timer.stop()
            panel.place_call()

        self.assertEqual(
            modem.serial.commands.count("ATD+79990000000;"), 2)
        self.assertEqual(modem.played, [])
        self.assertTrue(panel.monitor_timer.isActive())
        self.assertTrue(panel.answer_timer.isActive())
        panel.stop_calling()

    def test_automated_no_audio_answer_timeout_schedules_next_call(self):
        panel, modem = self.make_panel()
        panel.calling_active = True
        panel.delay_spin.setValue(60)

        with patch("gui.call_panel.time.sleep"):
            panel._answer_timeout()

        self.assertEqual(modem.played, [])
        self.assertTrue(panel.call_timer.isActive())
        self.assertFalse(panel.monitor_timer.isActive() if panel.monitor_timer else False)
        self.assertFalse(panel.answer_timer.isActive() if panel.answer_timer else False)
        panel.call_timer.stop()

    def test_country_selection_still_builds_international_number(self):
        panel, modem = self.make_panel()
        panel.phone_input.setText("9990000000")
        panel.calling_active = True

        with patch("gui.call_panel.time.sleep"):
            panel.place_call()

        self.assertIn("ATD+79990000000;", modem.serial.commands)
        if panel.monitor_timer:
            panel.monitor_timer.stop()
        if panel.answer_timer:
            panel.answer_timer.stop()
        panel.call_timer.stop()

    def test_playback_command_failure_hangs_up_and_reports_modem_error(self):
        panel, modem = self.make_panel()
        self.mark_audio_ready(panel)
        modem.play_result = False
        modem.last_error = "+CME ERROR: audio file unavailable"
        panel.calling_active = True
        modem.serial.port.lines.append(
            b'+CLCC: 1,0,0,0,0,"+79990000000",145\r\n')

        panel._monitor_call()

        self.assertEqual(modem.hangups, 1)
        self.assertIn("audio file unavailable", panel.audio_panel.status_label.text())
        self.assertFalse(panel.audio_call_timer.isActive())
        panel.call_timer.stop()


class NetworkRegistrationTests(unittest.TestCase):
    class RegistrationSerial:
        def __init__(self, response):
            self.response = response
            self.commands = []

        def send_command(self, command, timeout=1):
            self.commands.append(command)
            return self.response

    def test_registration_query_distinguishes_registered_and_unregistered(self):
        serial = self.RegistrationSerial(["+CREG: 0,1", "OK"])
        modem = GsmModem()
        modem.connected = True
        modem.serial = serial

        self.assertTrue(modem.is_registered())
        self.assertEqual(serial.commands, ["AT+CREG?"])

        serial.response = ["+CREG: 0,2", "OK"]
        self.assertFalse(modem.is_registered())

    def test_registration_query_does_not_treat_modem_errors_as_unregistered(self):
        modem = GsmModem()
        modem.connected = True
        modem.serial = self.RegistrationSerial(["+CME ERROR: 3"])

        self.assertIsNone(modem.check_network_registration())

    def test_registration_query_requires_a_complete_modem_response(self):
        modem = GsmModem()
        modem.connected = True
        modem.serial = self.RegistrationSerial(["+CREG: 0,1"])

        self.assertIsNone(modem.check_network_registration())

    def test_registration_poll_updates_connection_panel_and_skips_busy_port(self):
        class PanelSerial:
            def get_available_ports(self):
                return []

        class PanelModem:
            connected = True
            operator = "Test operator"
            network_info = {"mcc": "250", "mnc": "01"}
            serial = PanelSerial()

            def __init__(self):
                self.updates = 0
                self.checks = 0
                self.registration = True

            def update_network_info(self):
                self.updates += 1

            def check_network_registration(self):
                self.checks += 1
                return self.registration

            def get_signal_percent(self):
                return 50

        modem = PanelModem()
        panel = ConnectionPanel(modem, FakeLogger())
        panel.refresh_timer.stop()
        panel.update_network_display()

        self.assertEqual(panel.registration_label.text(), "Registered")
        self.assertEqual(modem.checks, 1)

        modem.registration = False
        panel.update_network_display()
        self.assertEqual(panel.registration_label.text(), "Not registered")

        panel._serial_operation_in_progress = lambda: True
        panel.update_network_display()

        self.assertEqual(modem.updates, 2)
        self.assertEqual(modem.checks, 2)
        panel.close()


class AudioUploadRegressionTests(unittest.TestCase):
    def upload(self, port, verified_size, delete_response=None):
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(
            port, delete_response=delete_response, verified_size=verified_size)
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.write(b"audio")
            path = audio.name
        try:
            return modem.upload_file(path, remote_name="clip.wav")
        finally:
            os.unlink(path)

    def test_upload_succeeds_only_after_exact_size_verification(self):
        port = FakeUploadPort()

        success, message = self.upload(port, verified_size=5)

        self.assertTrue(success, message)
        self.assertEqual(port.received, b"audio")

    def test_existing_modem_file_is_deleted_before_replacement(self):
        port = FakeUploadPort()

        success, message = self.upload(
            port, verified_size=5, delete_response=["OK"])

        self.assertTrue(success, message)
        self.assertEqual(port.received, b"audio")

    def test_upload_selects_c_directory_and_verifies_old_file_removal(self):
        port = FakeUploadPort()
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(
            port, verified_size=5, existing_files=["old.wav"])
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.write(b"audio")
            path = audio.name
        try:
            success, message = modem.upload_file(
                path, remote_name="new.wav", previous_remote_name="old.wav")
        finally:
            os.unlink(path)

        self.assertTrue(success, message)
        commands = modem.serial.commands
        self.assertEqual(commands[:2], ['AT+FSCD="C:"', "AT+FSCD?"])
        self.assertIn('AT+FSDEL="old.wav"', commands)
        self.assertNotIn('AT+FSDEL="new.wav"', commands)
        self.assertLess(commands.index('AT+FSDEL="old.wav"'),
                        commands.index('AT+CFTRANRX="C:/new.wav",5'))

    def test_upload_to_missing_destination_does_not_require_delete(self):
        port = FakeUploadPort()
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(port, verified_size=None)
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.write(b"audio")
            path = audio.name
        try:
            success, message = modem.upload_file(path, remote_name="clip.wav")
        finally:
            os.unlink(path)

        self.assertTrue(success, message)
        self.assertFalse(any(command.startswith("AT+FSDEL=")
                             for command in modem.serial.commands))
        self.assertEqual(port.received, b"audio")

    def test_modem_upload_error_is_reported_as_failure(self):
        port = FakeUploadPort(final_response=b"\r\n+CME ERROR: 514\r\n")

        success, message = self.upload(port, verified_size=5)

        self.assertFalse(success)
        self.assertIn("Modem rejected", message)

    def test_short_write_is_reported_as_failure(self):
        port = FakeUploadPort(short_write=True)

        success, message = self.upload(port, verified_size=5)

        self.assertFalse(success)
        self.assertIn("Short modem write", message)

    def test_modem_file_delete_error_is_not_silently_ignored(self):
        port = FakeUploadPort()

        success, message = self.upload(
            port, verified_size=5, delete_response=["+CME ERROR: 3"])

        self.assertFalse(success)
        self.assertIn("failed to delete old file", message)
        self.assertEqual(port.expected_size, 0)

    def test_upload_stops_if_deleted_file_remains_in_directory(self):
        port = FakeUploadPort()
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(
            port, verified_size=5, leave_file_after_delete=True)
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.write(b"audio")
            path = audio.name
        try:
            success, message = modem.upload_file(path, remote_name="clip.wav")
        finally:
            os.unlink(path)

        self.assertFalse(success)
        self.assertIn("still exists after AT+FSDEL", message)
        self.assertEqual(port.expected_size, 0)

    def test_modem_rejection_before_data_prompt_is_reported(self):
        port = FakeUploadPort(prompt=b"\r\n+CME ERROR: 514\r\n")

        success, message = self.upload(port, verified_size=5)

        self.assertFalse(success)
        self.assertIn("No data prompt", message)
        self.assertEqual(port.received, b"")

    def test_verification_error_overrides_a_returned_file_size(self):
        port = FakeUploadPort()
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(
            port,
            verified_size=5,
            verify_response=["+FSATTRI: 5", "+CME ERROR: 3"],
        )
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.write(b"audio")
            path = audio.name
        try:
            success, message = modem.upload_file(path, remote_name="clip.wav")
        finally:
            os.unlink(path)

        self.assertFalse(success)
        self.assertIn("could not verify", message)

    def test_size_response_without_terminal_ok_is_not_success(self):
        port = FakeUploadPort()
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(
            port,
            verified_size=5,
            verify_response=["+FSATTRI: 5"],
        )
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.write(b"audio")
            path = audio.name
        try:
            success, message = modem.upload_file(path, remote_name="clip.wav")
        finally:
            os.unlink(path)

        self.assertFalse(success)
        self.assertIn("did not complete", message)

    def test_size_mismatch_is_reported_as_failure(self):
        port = FakeUploadPort()

        success, message = self.upload(port, verified_size=4)

        self.assertFalse(success)
        self.assertIn("Size verification failed", message)

    def test_audio_size_limit_accepts_exactly_three_mib(self):
        audio_utils.validate_audio_size(audio_utils.MAX_AUDIO_FILE_SIZE_BYTES)
        with self.assertRaisesRegex(ValueError, "3 MiB limit"):
            audio_utils.validate_audio_size(audio_utils.MAX_AUDIO_FILE_SIZE_BYTES + 1)

    def test_upload_rejects_files_over_three_mib_before_modem_commands(self):
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(FakeUploadPort())
        with tempfile.NamedTemporaryFile(delete=False) as audio:
            audio.truncate(audio_utils.MAX_AUDIO_FILE_SIZE_BYTES + 1)
            path = audio.name
        try:
            success, message = modem.upload_file(path, remote_name="large.wav")
        finally:
            os.unlink(path)

        self.assertFalse(success)
        self.assertIn("3 MiB limit", message)
        self.assertEqual(modem.serial.commands, [])

    def test_remote_file_size_requires_a_successful_modem_response(self):
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(FakeUploadPort(), verified_size=5)

        size, message = modem.get_remote_file_size("clip.wav")

        self.assertEqual(size, 5)
        self.assertIn("Found clip.wav", message)

    def test_remote_file_size_reports_missing_file(self):
        modem = GsmModem()
        modem.connected = True
        modem.serial = FakeUploadSerial(
            FakeUploadPort(), verify_response=["+CME ERROR: 3"])

        size, message = modem.get_remote_file_size("clip.wav")

        self.assertIsNone(size)
        self.assertIn("could not inspect", message)

    def test_worker_forwards_modem_error_to_ui_completion_signal(self):
        class RejectingModem:
            def upload_file(self, path, remote_name=None, progress_callback=None):
                return False, "+CME ERROR: storage full"

        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "input.wav")
            write_wav(path, 8000, 1, b"\x00\x00" * 10)
            source_stat = os.stat(path)
            worker = AudioUploadWorker(RejectingModem(), path)
            results = []
            worker.completed.connect(lambda *result: results.append(result))

            worker.run()

        self.assertEqual(
            results[0][:4], (False, "+CME ERROR: storage full", "", 0))
        self.assertEqual(results[0][4:], (source_stat.st_size, source_stat.st_mtime_ns))

    def test_worker_converts_and_cleans_up_temporary_audio(self):
        class InspectingModem:
            uploaded_path = None
            audio_format = None

            def upload_file(self, path, remote_name=None, progress_callback=None):
                self.uploaded_path = path
                with wave.open(path, "rb") as wav_file:
                    self.audio_format = (
                        wav_file.getframerate(),
                        wav_file.getnchannels(),
                        wav_file.getsampwidth(),
                    )
                return True, "Uploaded"

        modem = InspectingModem()
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = os.path.join(temp_dir, "input.wav")
            write_wav(source_path, 44100, 2, b"\x00\x00\x00\x00" * 441)
            worker = AudioUploadWorker(modem, source_path)
            results = []
            worker.completed.connect(lambda *result: results.append(result))

            worker.run()

        self.assertEqual(modem.audio_format, (8000, 1, 2))
        self.assertNotEqual(modem.uploaded_path, source_path)
        self.assertFalse(os.path.exists(modem.uploaded_path))
        self.assertTrue(results[0][0], results)

    def test_audio_panel_reports_completion_and_releases_worker(self):
        settings = FakeSettings({
            AudioPanel.SETTINGS_PREFIX + "remote_name": "old.wav",
            AudioPanel.SETTINGS_PREFIX + "remote_size": 5,
        })

        class AcceptingModem:
            connected = True

            def __init__(self):
                self.previous_remote_name = None

            def upload_file(self, path, remote_name=None, progress_callback=None,
                            previous_remote_name=None):
                self.previous_remote_name = previous_remote_name
                if progress_callback:
                    progress_callback(5, 5)
                return True, f"Uploaded {remote_name}"

        modem = AcceptingModem()
        panel = AudioPanel(modem, FakeLogger(), settings=settings)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "input.wav")
            write_wav(path, 8000, 1, b"\x00\x00" * 10)
            panel.file_input.setText(path)
            panel._on_upload_clicked()
            worker = panel.worker
            loop = QEventLoop()
            worker.finished.connect(loop.quit)
            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(loop.quit)
            timeout.start(5000)
            loop.exec()
            timeout.stop()
            worker.wait()
            QApplication.processEvents()

        self.assertTrue(panel.audio_ready)
        self.assertIn("Ready:", panel.status_label.text())
        self.assertIsNone(panel.worker)
        self.assertTrue(panel.upload_btn.isEnabled())
        self.assertEqual(
            settings.value(AudioPanel.SETTINGS_PREFIX + "remote_name"), "input.wav")
        self.assertEqual(modem.previous_remote_name, "old.wav")
        self.assertGreater(
            settings.value(AudioPanel.SETTINGS_PREFIX + "remote_size"), 0)

    def test_audio_panel_settings_survive_reopening(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "settings.ini")
            source_path = os.path.join(temp_dir, "saved.wav")
            first_settings = QSettings(config_path, QSettings.Format.IniFormat)
            first_panel = AudioPanel(
                FakeCallModem(), FakeLogger(), settings=first_settings)
            first_panel._remember_audio(
                "saved.wav", 123, source_path, 456, 1_798_184_630_665_444_879)

            reopened_settings = QSettings(config_path, QSettings.Format.IniFormat)
            reopened_panel = AudioPanel(
                FakeCallModem(), FakeLogger(), settings=reopened_settings)

            self.assertEqual(reopened_panel.remote_name, None)
            self.assertEqual(reopened_panel.file_input.text(), source_path)
            self.assertEqual(reopened_panel._saved_audio["remote_name"], "saved.wav")
            self.assertEqual(
                reopened_panel._saved_audio["source_mtime_ns"],
                1_798_184_630_665_444_879)

    def test_audio_panel_reuses_saved_audio_after_modem_size_check(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "saved.wav")
            write_wav(path, 8000, 1, b"\x00\x00" * 10)
            source_stat = os.stat(path)
            expected_size = os.path.getsize(path)
            settings = FakeSettings({
                AudioPanel.SETTINGS_PREFIX + "remote_name": "saved.wav",
                AudioPanel.SETTINGS_PREFIX + "remote_size": expected_size,
                AudioPanel.SETTINGS_PREFIX + "source_path": path,
                AudioPanel.SETTINGS_PREFIX + "source_size": source_stat.st_size,
                AudioPanel.SETTINGS_PREFIX + "source_mtime_ns": source_stat.st_mtime_ns,
            })

            class ExistingFileModem:
                connected = True
                checked_name = None

                def get_remote_file_size(self, remote_name):
                    self.checked_name = remote_name
                    return expected_size, "Found saved.wav"

            modem = ExistingFileModem()
            panel = AudioPanel(modem, FakeLogger(), settings=settings)
            panel.on_modem_connection_changed(True)
            panel._start_saved_file_check()
            worker = panel.worker
            loop = QEventLoop()
            worker.finished.connect(loop.quit)
            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(loop.quit)
            timeout.start(5000)
            loop.exec()
            timeout.stop()
            worker.wait()
            QApplication.processEvents()

            self.assertEqual(modem.checked_name, "saved.wav")
            self.assertEqual(panel.file_input.text(), path)
            self.assertTrue(panel.audio_ready)
            self.assertEqual(panel.remote_name, "saved.wav")
            self.assertIn("Ready in modem", panel.status_label.text())
            self.assertIsNone(panel.worker)

    def test_audio_panel_rejects_saved_audio_size_mismatch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "saved.wav")
            write_wav(path, 8000, 1, b"\x00\x00" * 10)
            source_stat = os.stat(path)
            expected_size = os.path.getsize(path)
            settings = FakeSettings({
                AudioPanel.SETTINGS_PREFIX + "remote_name": "saved.wav",
                AudioPanel.SETTINGS_PREFIX + "remote_size": expected_size,
                AudioPanel.SETTINGS_PREFIX + "source_path": path,
                AudioPanel.SETTINGS_PREFIX + "source_size": source_stat.st_size,
                AudioPanel.SETTINGS_PREFIX + "source_mtime_ns": source_stat.st_mtime_ns,
            })

            class ChangedFileModem:
                connected = True

                def get_remote_file_size(self, remote_name):
                    return expected_size + 1, "Found saved.wav"

            panel = AudioPanel(ChangedFileModem(), FakeLogger(), settings=settings)
            panel.on_modem_connection_changed(True)
            panel._start_saved_file_check()
            worker = panel.worker
            loop = QEventLoop()
            worker.finished.connect(loop.quit)
            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(loop.quit)
            timeout.start(5000)
            loop.exec()
            timeout.stop()
            worker.wait()
            QApplication.processEvents()

            self.assertFalse(panel.audio_ready)
            self.assertIsNone(panel.remote_name)
            self.assertIn("size mismatch", panel.status_label.text())
            self.assertIsNone(panel.worker)

    def test_audio_panel_can_adopt_matching_file_from_older_modem_upload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "legacy.wav")
            write_wav(path, 8000, 1, b"\x00\x00" * 10)
            source_stat = os.stat(path)
            expected_size = os.path.getsize(path)

            class ExistingFileModem:
                connected = True

                def get_remote_file_size(self, remote_name):
                    self.checked_name = remote_name
                    return expected_size, "Found legacy.wav"

            modem = ExistingFileModem()
            settings = FakeSettings()
            panel = AudioPanel(modem, FakeLogger(), settings=settings)
            panel.file_input.setText(path)
            panel._source_check_timer.stop()
            panel._check_selected_file()
            worker = panel.worker
            loop = QEventLoop()
            worker.finished.connect(loop.quit)
            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(loop.quit)
            timeout.start(5000)
            loop.exec()
            timeout.stop()
            worker.wait()
            QApplication.processEvents()

            self.assertEqual(modem.checked_name, "legacy.wav")
            self.assertTrue(panel.audio_ready)
            self.assertEqual(panel.remote_name, "legacy.wav")
            self.assertEqual(
                settings.value(AudioPanel.SETTINGS_PREFIX + "source_size"),
                source_stat.st_size)
            self.assertIn("Ready in modem", panel.status_label.text())


if __name__ == "__main__":
    unittest.main()

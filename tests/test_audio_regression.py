import os
import re
import tempfile
import unittest
import wave
from collections import deque
from unittest.mock import patch

from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QApplication

from gsm.gsm_modem import GsmModem
from gui.audio_panel import AudioPanel, AudioUploadWorker
from gui.call_panel import CallPanel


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

    @property
    def in_waiting(self):
        return len(self.incoming)

    def reset_input_buffer(self):
        self.incoming.clear()

    def write(self, data):
        if data.startswith(b"AT+CFTRANRX="):
            self.expected_size = int(re.search(rb",(\d+)\r\n$", data).group(1))
            self.incoming.extend(self.prompt)
            return len(data)

        if self.short_write:
            self.received.extend(data[:-1])
            return len(data) - 1

        self.received.extend(data)
        if len(self.received) == self.expected_size:
            self.incoming.extend(self.final_response)
        return len(data)

    def flush(self):
        pass

    def read(self, size):
        data = bytes(self.incoming[:size])
        del self.incoming[:size]
        return data


class FakeUploadSerial:
    def __init__(self, port, delete_response=None, verified_size=None,
                 verify_response=None):
        self.port = port
        self.delete_response = delete_response or ["ERROR"]
        self.verified_size = verified_size
        self.verify_response = verify_response

    def send_command(self, command, timeout=1):
        if command.startswith("AT+FSDEL="):
            return self.delete_response
        if command.startswith("AT+FSATTRI="):
            if self.verify_response is not None:
                return self.verify_response
            return [f"+FSATTRI: {self.verified_size}", "OK"]
        return ["ERROR"]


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
        self.assertIn("Unexpected response deleting", message)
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

    def test_worker_forwards_modem_error_to_ui_completion_signal(self):
        class RejectingModem:
            def upload_file(self, path, remote_name=None, progress_callback=None):
                return False, "+CME ERROR: storage full"

        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "input.wav")
            write_wav(path, 8000, 1, b"\x00\x00" * 10)
            worker = AudioUploadWorker(RejectingModem(), path)
            results = []
            worker.completed.connect(lambda *result: results.append(result))

            worker.run()

        self.assertEqual(results, [(False, "+CME ERROR: storage full", "")])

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
        class AcceptingModem:
            connected = True

            def upload_file(self, path, remote_name=None, progress_callback=None):
                if progress_callback:
                    progress_callback(5, 5)
                return True, f"Uploaded {remote_name}"

        panel = AudioPanel(AcceptingModem(), FakeLogger())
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


if __name__ == "__main__":
    unittest.main()

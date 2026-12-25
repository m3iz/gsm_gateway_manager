import os
import re
import time
from typing import Optional
from .serial_manager import SerialManager
from . import audio_utils
from . import at_commands as at

class GsmModem:
    def __init__(self, logger=None):
        self.serial = SerialManager()
        self.connected = False
        self.active_sim = 1
        self.signal_strength = 0
        self.operator = "Unknown"
        self.network_info = {}
        self.logger = None  # будет установлен из main_window
        self.last_error = ""
        self.sim_status = "Unknown"
        self.logger = logger

    def set_logger(self, logger):
        self.logger = logger

    def connect(self, port: str, baudrate: int = 115200) -> bool:
        ok, msg = self.serial.connect(port, baudrate)
        if not ok:
            self.last_error = msg
            return False

        time.sleep(1)
        for attempt in range(3):
            resp = self.serial.send_command(at.AT, timeout=3)
            if any('OK' in line for line in resp):
                self.connected = True
                self.serial.send_command(at.ATE0, timeout=2)
            self.serial.send_command("AT+CVHU=0", timeout=2)
            self.serial.send_command("AT+CFUN=1", timeout=5)
            self.check_sim_status()
            self.update_network_info()
            return True
            time.sleep(1)
        self.serial.disconnect()
        self.last_error = "No response to AT command"
        return False

    def disconnect(self):
        if not self.connected:
            return
        self.serial.disconnect()
        self.connected = False

    def check_sim_status(self) -> str:
        if not self.connected:
            return "Not connected"
        resp = self.serial.send_command("AT+CPIN?", timeout=3)
        for line in resp:
            if '+CPIN:' in line:
                parts = line.split(':')
                if len(parts) > 1:
                    status = parts[1].strip()
                    self.sim_status = status
                    return status
            elif '+CME ERROR: SIM not inserted' in line:
                self.sim_status = "SIM NOT INSERTED"
                return self.sim_status
        if self.sim_status == "Unknown":
            self.sim_status = "READY"
        return self.sim_status

    def enter_pin(self, pin: str) -> bool:
        if not self.connected:
            self.last_error = "Modem not connected"
            return False
        cmd = f"AT+CPIN={pin}"
        resp = self.serial.send_command(cmd, timeout=5)
        if any('OK' in line for line in resp):
            self.check_sim_status()
            return True
        else:
            for line in resp:
                if '+CME ERROR' in line:
                    self.last_error = line
                elif 'ERROR' in line:
                    self.last_error = "Invalid PIN"
            return False

    def update_network_info(self):
        if not self.connected:
            return
        # Signal
        resp = self.serial.send_command(at.AT_CSQ)
        for line in resp:
            rssi = at.parse_csq(line)
            if rssi >= 0:
                self.signal_strength = rssi
                break
        # Operator name and code
        resp = self.serial.send_command(at.AT_COPS)
        for line in resp:
            if '+COPS:' in line:
                parts = line.split(':')[1].strip().split(',')
                if len(parts) >= 4:
                    if parts[1].strip() == '2' and len(parts) >= 3:
                        code = parts[2].strip('"')
                        if len(code) >= 5:
                            self.network_info['mcc'] = code[:3]
                            self.network_info['mnc'] = code[3:]

    def get_signal_percent(self) -> int:
        rssi = self.signal_strength
        if rssi == 99 or rssi < 0:
            return 0
        return min(100, int((rssi / 31) * 100))

    def wait_for_alerting(self, timeout=30):
        import time
        start = time.time()
        while time.time() - start < timeout:
            if not self.connected:
                return False
            if self.serial.port and self.serial.port.in_waiting:
                line = self.serial.port.readline().decode('utf-8', errors='ignore').strip()
                if '+CLCC:' in line:
                    parts = line.split(',')
                    if len(parts) >= 3 and parts[2].strip() == '3':
                        return True
                if 'VOICE CALL: BEGIN' in line:
                    return True
            else:
                time.sleep(0.1)
        return False

    def wait_for_connected(self, timeout=30):
        import time
        start = time.time()
        while time.time() - start < timeout:
            if not self.connected:
                return False
            if self.serial.port and self.serial.port.in_waiting:
                line = self.serial.port.readline().decode('utf-8', errors='ignore').strip()
                if '+CLCC:' in line:
                    parts = line.split(',')
                    if len(parts) >= 3 and parts[2].strip() == '0':
                        return True
                if 'VOICE CALL: CONNECTED' in line:
                    return True
            else:
                time.sleep(0.1)
        return False

    def is_registered(self) -> bool:
        return self.check_network_registration() is True

    def check_network_registration(self) -> Optional[bool]:
        """Return registration state, or None when the modem response is unknown."""
        if not self.connected:
            return None
        resp = self.serial.send_command(at.AT_CREG, timeout=3)
        if any("ERROR" in line.upper() for line in resp):
            return None
        if not any(line.strip() == "OK" for line in resp):
            return None
        for line in resp:
            if '+CREG:' in line:
                parts = line.split(':')[1].strip().split(',')
                if len(parts) >= 2:
                    try:
                        stat = int(parts[1].strip())
                    except ValueError:
                        return None
                    return stat in (1, 5)
        return None

    def dial(self, number: str) -> bool:
        if not self.connected:
            return False
        cmd = at.ATD.format(number)
        resp = self.serial.send_command(cmd, timeout=10)
        return any('OK' in line for line in resp)

    def hangup(self):
        if self.connected:
            self.serial.send_command(at.ATH)

    def send_sms(self, number: str, text: str) -> bool:
        if not self.connected:
            return False
        # Set text mode
        self.serial.send_command(at.AT_CMGF.format(1), timeout=3)
        # Send command
        cmd = at.AT_CMGS.format(number)
        self.serial.send_command(cmd, timeout=5)
        # Send message text and Ctrl+Z
        self.serial.port.write((text + '\x1A').encode())
        self.serial.port.flush()
        # Wait a bit for modem to send
        time.sleep(0.5)
        return True

    def wait_for_ready(self, timeout=10):
        start = time.time()
        while time.time() - start < timeout:
            resp = self.serial.send_command("AT", timeout=2)
            if any('OK' in line for line in resp):
                return True
            time.sleep(1)
        return False

    # ---------- Audio upload / playback (SIMCom A76XX) ----------

    def _port_ready(self) -> bool:
        return bool(self.connected and self.serial.port and self.serial.port.is_open)

    def _raw_read_until(self, markers, timeout: float) -> bytes:
        """Read raw bytes until any of markers is seen or timeout expires."""
        deadline = time.time() + timeout
        buf = b""
        while time.time() < deadline:
            if not self._port_ready():
                break
            waiting = self.serial.port.in_waiting
            if waiting:
                chunk = self.serial.port.read(waiting)
                if chunk:
                    buf += chunk
                    if any(m in buf for m in markers):
                        break
            else:
                time.sleep(0.02)
        return buf

    @staticmethod
    def _sanitize_remote_name(name: str) -> str:
        name = os.path.basename((name or "").replace("\\", "/")).strip()
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
        if not name or name in (".", ".."):
            name = "audio_call.wav"
        return name

    def upload_file(self, local_path: str, remote_name: str = None,
                    progress_callback=None, previous_remote_name: str = None):
        """
        Upload a file to the modem EFS (C:/) via AT+CFTRANRX.

        Data is streamed in 256-byte chunks with a 55 ms pause, as required by
        the A76XX manual (sending faster overflows the UART).
        Returns (success, message).
        """
        if not self._port_ready():
            return False, "Modem not connected"
        if not os.path.isfile(local_path):
            return False, f"File not found: {local_path}"
        try:
            audio_utils.validate_audio_size(os.path.getsize(local_path))
        except OSError as e:
            return False, f"Cannot inspect file size: {e}"
        except ValueError as e:
            return False, str(e)
        try:
            with open(local_path, "rb") as f:
                data = f.read()
        except OSError as e:
            return False, f"Cannot read file: {e}"
        try:
            audio_utils.validate_audio_size(len(data))
        except ValueError as e:
            return False, str(e)
        if not data:
            return False, "File is empty"

        name = self._sanitize_remote_name(remote_name or os.path.basename(local_path))
        remote_path = f"C:/{name}"
        port = self.serial.port

        selected, message = self._select_c_directory()
        if not selected:
            return False, message

        files_to_delete = []
        if previous_remote_name:
            previous_name = self._sanitize_remote_name(previous_remote_name)
            if previous_name != name:
                files_to_delete.append(previous_name)
        files_to_delete.append(name)
        deleted_files = []
        for file_name in files_to_delete:
            deleted, message = self._delete_file_in_current_directory(file_name)
            if not deleted:
                return False, message
            if message.startswith("Deleted old modem file "):
                deleted_files.append(file_name)

        try:
            port.reset_input_buffer()
        except Exception as e:
            return False, f"Cannot reset modem input before upload: {e}"

        try:
            command = (at.AT_CFTRANRX.format(remote_path, len(data)) + "\r\n").encode()
            if port.write(command) != len(command):
                return False, "Modem accepted only part of the upload command"
            port.flush()
        except Exception as e:
            return False, f"Upload command failed: {e}"

        try:
            prompt = self._raw_read_until((b">", b"ERROR"), timeout=10)
        except Exception as e:
            return False, f"Serial read failed while waiting for upload prompt: {e}"
        if b">" not in prompt or b"ERROR" in prompt.upper():
            return False, f"No data prompt from modem: {prompt[-150:]!r}"

        total = len(data)
        sent = 0
        try:
            while sent < total:
                part = data[sent:sent + 256]
                written = port.write(part)
                if written != len(part):
                    return False, f"Short modem write: {written} of {len(part)} bytes"
                port.flush()
                sent += len(part)
                if progress_callback:
                    try:
                        progress_callback(sent, total)
                    except Exception as e:
                        if self.logger:
                            self.logger.warning(f"Audio upload progress callback failed: {e}")
                time.sleep(0.055)
        except Exception as e:
            return False, f"Upload write error: {e}"

        try:
            resp = self._raw_read_until((b"OK", b"ERROR"), timeout=20)
        except Exception as e:
            return False, f"Serial read failed while waiting for upload result: {e}"
        response_lines = [
            line.strip() for line in resp.decode("utf-8", errors="replace").splitlines()
        ]
        if any("ERROR" in line.upper() for line in response_lines):
            return False, f"Modem rejected audio upload: {response_lines}"
        if "OK" not in response_lines:
            return False, f"Upload failed: {resp[-150:]!r}"

        # Verify size on the modem filesystem.
        verify = self.serial.send_command(at.AT_FSATTRI.format(name), timeout=3)
        if any("ERROR" in line.upper() for line in verify):
            return False, f"Modem could not verify uploaded file: {verify}"
        if not any(line.strip() == "OK" for line in verify):
            return False, f"Modem did not complete file verification: {verify}"
        size_ok = False
        for line in verify:
            if "+FSATTRI:" in line:
                try:
                    size_ok = int(line.split(":", 1)[1].strip()) == total
                except ValueError:
                    pass
        if not size_ok:
            return False, f"Size verification failed: {verify}"

        message = f"Uploaded {name} ({total} bytes)"
        if deleted_files:
            message += f"; deleted previous modem audio: {', '.join(deleted_files)}"
        return True, message

    def _select_c_directory(self):
        response = self.serial.send_command(at.AT_FSCD.format("C:"), timeout=3)
        if any("ERROR" in line.upper() for line in response):
            return False, f"Modem could not select C:/ as the current directory: {response}"
        if not any(line.strip() == "OK" for line in response):
            return False, f"Modem did not complete C:/ directory selection: {response}"

        response = self.serial.send_command(at.AT_FSCD_QUERY, timeout=3)
        if any("ERROR" in line.upper() for line in response):
            return False, f"Modem could not verify the current directory: {response}"
        if not any(line.strip() == "OK" for line in response):
            return False, f"Modem did not complete the current-directory query: {response}"
        current_directory = next(
            (line.split(":", 1)[1].strip().strip('"')
             for line in response if "+FSCD:" in line),
            "",
        )
        if not current_directory.upper().startswith("C:"):
            return False, f"Modem selected an unexpected directory: {current_directory!r}"
        return True, ""

    def _file_size_in_current_directory(self, name: str):
        response = self.serial.send_command(at.AT_FSATTRI.format(name), timeout=3)
        if response == ["ERROR"]:
            return None, f"{name} is not present in C:/"
        if any("ERROR" in line.upper() for line in response):
            return None, f"Modem could not inspect {name}: {response}"
        if not any(line.strip() == "OK" for line in response):
            return None, f"Modem did not complete file inspection: {response}"

        for line in response:
            if "+FSATTRI:" in line:
                try:
                    return int(line.split(":", 1)[1].strip()), f"Found {name}"
                except ValueError:
                    return None, f"Invalid file size returned by modem: {line}"
        return None, f"Modem did not report a size for {name}: {response}"

    def _file_exists_in_current_directory(self, name: str):
        response = self.serial.send_command(at.AT_FSLS_FILES, timeout=3)
        if any("ERROR" in line.upper() for line in response):
            return None, f"Modem could not list files in C:/: {response}"
        if not any(line.strip() == "OK" for line in response):
            return None, f"Modem did not complete the C:/ file listing: {response}"

        file_lines = []
        found_files_header = False
        for line in response:
            if "FILES:" in line:
                found_files_header = True
                file_lines.append(line.split("FILES:", 1)[1])
            elif found_files_header and line.strip() != "OK":
                file_lines.append(line)
        if not found_files_header:
            # FSLS omits empty categories, so OK without FILES means no files.
            return False, ""

        filename_pattern = re.compile(
            rf"(?<![A-Za-z0-9._-]){re.escape(name)}(?![A-Za-z0-9._-])",
            re.IGNORECASE,
        )
        return any(filename_pattern.search(line) for line in file_lines), ""

    def _delete_file_in_current_directory(self, name: str):
        exists, message = self._file_exists_in_current_directory(name)
        if exists is None:
            return False, message
        if not exists:
            return True, f"{name} is not present in C:/"

        response = self.serial.send_command(at.AT_FSDEL.format(name), timeout=3)
        if any("ERROR" in line.upper() for line in response):
            return False, f"Modem failed to delete old file {name}: {response}"
        if not any(line.strip() == "OK" for line in response):
            return False, f"Modem did not confirm deletion of {name}: {response}"

        still_exists, message = self._file_exists_in_current_directory(name)
        if still_exists is None:
            return False, f"Could not verify deletion of {name}: {message}"
        if still_exists:
            return False, f"Old modem file {name} still exists after AT+FSDEL"
        return True, f"Deleted old modem file {name}"

    def get_remote_file_size(self, remote_name: str):
        """Return (file size, message) for a file in modem storage."""
        if not self._port_ready():
            return None, "Modem not connected"

        name = self._sanitize_remote_name(remote_name)
        selected, message = self._select_c_directory()
        if not selected:
            return None, message
        return self._file_size_in_current_directory(name)

    def play_audio(self, remote_name: str, play_path: int = 1, repeat: int = 1) -> bool:
        """
        Start audio playback with AT+CCMXPLAY.
        play_path: 0 = local (handset), 1 = remote (to callee, during a call).
        repeat: 0 = play once, 1..255 = number of repeats.
        """
        if not self._port_ready():
            self.last_error = "Modem not connected"
            return False
        name = self._sanitize_remote_name(remote_name)
        path = name if ":" in name else f"C:/{name}"
        cmd = at.AT_CCMXPLAY.format(path, int(play_path), int(repeat))
        resp = self.serial.send_command(cmd, timeout=5)
        ok = any("OK" in line for line in resp) and not any("ERROR" in line for line in resp)
        if not ok:
            self.last_error = "; ".join(resp) or "CCMXPLAY failed"
        return ok

    def stop_audio(self) -> bool:
        if not self._port_ready():
            return False
        resp = self.serial.send_command(at.AT_CCMXSTOP, timeout=3)
        return any("OK" in line for line in resp)

    def list_files(self) -> list:
        if not self._port_ready():
            return []
        resp = self.serial.send_command(at.AT_FSLS, timeout=3)
        files = []
        capture = False
        for line in resp:
            if "FILES:" in line:
                capture = True
                continue
            if capture:
                if not line or line == "OK":
                    continue
                files.append(line)
        return files

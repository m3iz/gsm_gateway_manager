"""
Connection panel widget displaying modem status and controls.
"""
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGroupBox,
                             QComboBox, QPushButton, QLabel, QProgressBar,
                             QGridLayout, QMessageBox, QLineEdit, QDialog,
                             QFormLayout, QDialogButtonBox)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer

class PinDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("SIM PIN Required")
        self.setModal(True)
        layout = QVBoxLayout()
        form = QFormLayout()
        self.pin_input = QLineEdit()
        self.pin_input.setPlaceholderText("Enter PIN code")
        self.pin_input.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("PIN:", self.pin_input)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setLayout(layout)
    def get_pin(self):
        return self.pin_input.text().strip()

class ConnectionPanel(QWidget):
    connection_changed = pyqtSignal(bool)

    def __init__(self, modem, logger):
        super().__init__()
        self.modem = modem
        self.logger = logger
        self.init_ui()
        self.refresh_timer = QTimer()
        self.refresh_timer.timeout.connect(self.update_network_display)
        self.refresh_timer.start(30000)
        self.refresh_ports()

    def init_ui(self):
        layout = QVBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(3)

        # Connection group
        conn_group = QGroupBox("Connection")
        conn_layout = QVBoxLayout()
        port_row = QHBoxLayout()
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(150)
        self.refresh_ports_btn = QPushButton("Refresh")
        self.refresh_ports_btn.clicked.connect(self.refresh_ports)
        port_row.addWidget(QLabel("Port:"))
        port_row.addWidget(self.port_combo)
        port_row.addWidget(self.refresh_ports_btn)
        port_row.addStretch()
        
        baud_row = QHBoxLayout()
        self.baud_combo = QComboBox()
        self.baud_combo.addItems(["9600", "19200", "38400", "57600", "115200", "230400"])
        self.baud_combo.setCurrentText("115200")
        baud_row.addWidget(QLabel("Baudrate:"))
        baud_row.addWidget(self.baud_combo)
        baud_row.addStretch()
        
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.clicked.connect(self.toggle_connection)
        self.connect_btn.setMinimumHeight(30)
        
        conn_layout.addLayout(port_row)
        conn_layout.addLayout(baud_row)
        conn_layout.addWidget(self.connect_btn)
        conn_group.setLayout(conn_layout)
        layout.addWidget(conn_group)

        # Status group
        status_group = QGroupBox("Modem Status")
        status_layout = QGridLayout()
        status_layout.setSpacing(2)
        self.conn_status = QLabel("Disconnected")
        self.conn_status.setStyleSheet("color: #ff5555; font-weight: bold;")
        self.signal_bar = QProgressBar()
        self.signal_bar.setRange(0, 100)
        self.signal_bar.setValue(0)
        self.signal_bar.setTextVisible(False)
        self.signal_bar.setFixedHeight(8)
        self.signal_percent_label = QLabel("0%")
        self.operator_label = QLabel("Unknown")
        self.operator_code_label = QLabel("Unknown")
        self.registration_label = QLabel("Unknown")
        self.registration_label.setStyleSheet("color: #888;")
        self.sim_status_label = QLabel("Unknown")
        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #ff5555; font-size: 9pt;")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        row = 0
        status_layout.addWidget(QLabel("Status:   "), row, 0)
        status_layout.addWidget(self.conn_status, row, 1); row += 1
        status_layout.addWidget(QLabel("RSSI:   "), row, 0)
        status_layout.addWidget(self.signal_bar, row, 1)
        status_layout.addWidget(self.signal_percent_label, row, 2); row += 1
        status_layout.addWidget(QLabel("Operator:   "), row, 0)
        status_layout.addWidget(self.operator_label, row, 1, 1, 2); row += 1
        status_layout.addWidget(QLabel("Operator Code:   "), row, 0)
        status_layout.addWidget(self.operator_code_label, row, 1, 1, 2); row += 1
        status_layout.addWidget(QLabel("Network:   "), row, 0)
        status_layout.addWidget(self.registration_label, row, 1, 1, 2); row += 1
        status_layout.addWidget(QLabel("SIM:   "), row, 0)
        status_layout.addWidget(self.sim_status_label, row, 1, 1, 2); row += 1

        self.pin_btn = QPushButton("Enter PIN")
        self.pin_btn.clicked.connect(self.manual_pin_entry)
        self.pin_btn.setVisible(False)
        status_layout.addWidget(QLabel(""), row, 0)
        status_layout.addWidget(self.pin_btn, row, 1, 1, 2); row += 1

        status_layout.addWidget(self.error_label, row, 0, 1, 3)
        status_group.setLayout(status_layout)
        layout.addWidget(status_group)

        # Quick commands
        cmd_group = QGroupBox("Quick Commands")
        cmd_layout = QHBoxLayout()
        self.at_btn = QPushButton("AT")
        self.at_btn.clicked.connect(lambda: self.send_quick_cmd("AT"))
        self.csq_btn = QPushButton("CSQ")
        self.csq_btn.clicked.connect(lambda: self.send_quick_cmd("AT+CSQ"))
        self.cops_btn = QPushButton("COPS")
        self.cops_btn.clicked.connect(lambda: self.send_quick_cmd("AT+COPS?"))
        cmd_layout.addWidget(self.at_btn)
        cmd_layout.addWidget(self.csq_btn)
        cmd_layout.addWidget(self.cops_btn)
        cmd_group.setLayout(cmd_layout)
        layout.addWidget(cmd_group)
        self.setLayout(layout)
    def check_sim_and_pin(self):
        status = self.modem.check_sim_status()
        self.logger.info(f"SIM status: {status}")
        self.update_sim_ui(status)    
    def refresh_ports(self):
        self.port_combo.clear()
        all_ports = self.modem.serial.get_available_ports()
        
        TARGET_VID = 0x0403
        TARGET_PID = 0x6001
        
        filtered_ports = []
        for port_name in all_ports:
            info = self.modem.serial.get_device_info(port_name)
            if info:
                if info.get('vid') == TARGET_VID and info.get('pid') == TARGET_PID:
                    display_name = "NX-ICE"
                    if info.get('product'):
                        display_name = f"{info['product']}"
                    filtered_ports.append((port_name, display_name))
        
        if filtered_ports:
            for port_name, display_name in filtered_ports:
                self.port_combo.addItem(display_name, port_name)
            if self.port_combo.count() > 0:
                self.port_combo.setCurrentIndex(0)
        else:
            self.port_combo.addItem("No NX-ICE devices found")

    def toggle_connection(self):
        if self.modem.connected:
            self.modem.disconnect()
            self.connect_btn.setText("Connect")
            self.conn_status.setText("Disconnected")
            self.conn_status.setStyleSheet("color: #ff5555; font-weight: bold;")
            self._set_registration_status(None)
            self.sim_status_label.setText("Unknown")
            self.pin_btn.setVisible(False)
            self.error_label.hide()
            self.connection_changed.emit(False)
            self.logger.info("Disconnected from modem")
        else:
            port = self.port_combo.currentData()
            if not port or "No NX-ICE" in self.port_combo.currentText():
                QMessageBox.warning(self, "No Device", "No NX-ICE device selected!")
                return
            baudrate = int(self.baud_combo.currentText())
            self.logger.info(f"Connecting to {port} at {baudrate} baud...")
            self.connect_btn.setEnabled(False)
            self.connect_btn.setText("Connecting...")
            QTimer.singleShot(100, lambda: self._do_connect(port, baudrate))

    def _do_connect(self, port, baudrate):
        success = self.modem.connect(port, baudrate)
        if success:
            # Дополнительная проверка: отправить AT и убедиться, что есть ответ
            resp = self.modem.serial.send_command("AT", timeout=2)
            if any('OK' in line for line in resp):
                self.connect_btn.setText("Disconnect")
                self.conn_status.setText("Connected")
                self.conn_status.setStyleSheet("color: #55ff55; font-weight: bold;")
                self.error_label.hide()
                self.connection_changed.emit(True)
                self.logger.info(f"Connected to {port}")
                self.check_sim_and_pin()
                self.update_network_display()
            else:
                self.modem.disconnect()
                self.connect_btn.setText("Connect")
                self.conn_status.setText("Failed")
                self._set_registration_status(None)
                self.error_label.setText("Error: No response to AT after connection")
                self.error_label.show()
                self.logger.error("Connection failed: no AT response")
                QMessageBox.critical(self, "Connection Error", "No response from modem")
        else:
            self.connect_btn.setText("Connect")
            error_msg = getattr(self.modem, 'last_error', 'Unknown error')
            self.conn_status.setText("Failed")
            self._set_registration_status(None)
            self.error_label.setText(f"Error: {error_msg}")
            self.error_label.show()
            self.logger.error(f"Connection failed: {error_msg}")
            QMessageBox.critical(self, "Connection Error", f"Failed to connect to {port}\n\nError: {error_msg}")
        self.connect_btn.setEnabled(True)
        status = self.modem.check_sim_status()
        self.logger.info(f"SIM status: {status}")
        self.update_sim_ui(status)

    def update_sim_ui(self, status):
        if status == "SIM PIN":
            self.sim_status_label.setText("PIN Required")
            self.sim_status_label.setStyleSheet("color: #ff9900; font-weight: bold;")
            self.pin_btn.setVisible(True)
        elif status == "READY":
            self.sim_status_label.setText("Ready")
            self.sim_status_label.setStyleSheet("color: #4CAF50; font-weight: bold;")
            self.pin_btn.setVisible(False)
        elif status == "SIM NOT INSERTED":
            self.sim_status_label.setText("Not inserted")
            self.sim_status_label.setStyleSheet("color: #ff5555; font-weight: bold;")
            self.pin_btn.setVisible(False)
        elif status.startswith("SIM PUK"):
            self.sim_status_label.setText("PUK Required")
            self.sim_status_label.setStyleSheet("color: #ff5555; font-weight: bold;")
            self.pin_btn.setVisible(False)
        else:
            self.sim_status_label.setText(status)
            self.sim_status_label.setStyleSheet("color: #888;")
            self.pin_btn.setVisible(False)

    def manual_pin_entry(self):
        dialog = PinDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            pin = dialog.get_pin()
            if pin:
                self.logger.info("Sending PIN to modem...")
                success = self.modem.enter_pin(pin)
                if success:
                    self.logger.info("PIN accepted")
                    self.check_sim_and_pin()
                    QMessageBox.information(self, "PIN Accepted", "SIM card unlocked successfully.")
                    self.modem.update_network_info()
                    self.update_network_display()
                else:
                    error = getattr(self.modem, 'last_error', 'Unknown error')
                    self.logger.error(f"PIN rejected: {error}")
                    QMessageBox.critical(self, "PIN Error", f"Failed to unlock SIM: {error}")
                    self.manual_pin_entry()
            else:
                QMessageBox.warning(self, "No PIN", "Please enter a PIN code.")

    def update_network_display(self):
        if not self.modem.connected:
            self._set_registration_status(None)
            return
        if self._serial_operation_in_progress():
            return
        self.modem.update_network_info()
        registration = self.modem.check_network_registration()
        self._set_registration_status(registration)
        percent = self.modem.get_signal_percent()
        self.signal_bar.setValue(percent)
        self.signal_percent_label.setText(f"{percent}%")
        self.operator_label.setText(self.modem.operator[:20])
        mcc = self.modem.network_info.get('mcc', '')
        mnc = self.modem.network_info.get('mnc', '')
        if mcc and mnc:
            self.operator_code_label.setText(f"{mcc}{mnc}")
        else:
            self.operator_code_label.setText("Unknown")

    def _set_registration_status(self, registration):
        if registration is True:
            self.registration_label.setText("Registered")
            self.registration_label.setStyleSheet(
                "color: #55ff55; font-weight: bold;")
        elif registration is False:
            self.registration_label.setText("Not registered")
            self.registration_label.setStyleSheet(
                "color: #ff5555; font-weight: bold;")
        else:
            self.registration_label.setText("Unknown")
            self.registration_label.setStyleSheet("color: #888;")

    def _serial_operation_in_progress(self):
        main_window = self.window()
        call_panel = getattr(main_window, "call_panel", None)
        if call_panel and (
                call_panel.calling_active
                or call_panel.manual_call_active
                or call_panel.audio_call_timer.isActive()):
            return True

        audio_panel = getattr(call_panel, "audio_panel", None)
        if audio_panel and audio_panel.is_busy:
            return True

        sms_panel = getattr(main_window, "sms_panel", None)
        sms_worker = getattr(sms_panel, "sms_worker", None)
        return sms_worker is not None and sms_worker.isRunning()

    def send_quick_cmd(self, cmd):
        if not self.modem.connected:
            self.logger.warning("Not connected")
            return
        self.logger.tx(cmd)
        resp = self.modem.serial.send_command(cmd)
        for line in resp:
            self.logger.rx(line)

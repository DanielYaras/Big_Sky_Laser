import time


import BSL_updated
import sys
import re
import threading

from PySide6.QtCore import QThread, Signal,Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel,
    QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QComboBox, QLCDNumber,
    QFrame, QSpinBox, QScrollArea
)

# Default values
Def_voltage = 900
Def_QS_Delay = 140


"""watchdog designed to make sure that the laser stopped firing
 before serial port disconnection is allowed: """

class WatchdogWaiter(QThread):

    stop_checked = Signal(bool)

    def __init__(self, laser):
        super().__init__()
        self.laser = laser

    def run(self):
        thread = getattr(self.laser, "watchdog_thread", None)

        if thread is not None:
            thread.join(timeout=3)

            if thread.is_alive():
                    print("Watchdog is still alive")
                    self.stop_checked.emit(False)
                    return

        # בדיקת סטטוס לאחר סיום ה-Watchdog
        try:
            response = self.laser.send("wor")

            if not isinstance(response, str):
                self.stop_checked.emit(False)
                return

            response = "".join(response.split())

            print("WOR response:", repr(response))

            match = re.fullmatch(
                r"I([01])F([012456])S([01])Q([012456])",
                response
            )

            if match is None:
                print("Invalid WOR response:", repr(response))
                self.stop_checked.emit(False)
                return

            _, flashlamp, _, qswitch = map(int, match.groups())

            stopped = (
                flashlamp in (0, 4)
                and qswitch in (0, 4)
            )

            self.stop_checked.emit(stopped)


        except Exception as e:

            print("WatchdogWaiter error:", repr(e))

            self.stop_checked.emit(False)


class NoScrollSpinBox(QSpinBox):
    def wheelEvent(self, event):
        event.ignore()

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()


        self.bsl = None
        self.CW_FireMode = False
        self.stopping = False


        self.monitor_timer = QTimer(self)
        self.monitor_timer.timeout.connect(self.update_monitor)
        self.monitor_timer.start(500)

        self.setWindowTitle("BSL | Big Sky Laser Control")
        self.resize(850, 760)
        self.setMinimumSize(650, 550)

        self.setStyleSheet(self.stylesheet())

        # Scrollable main window
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.setCentralWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)

        main_layout = QVBoxLayout(container)
        main_layout.setContentsMargins(24, 20, 24, 24)
        main_layout.setSpacing(16)

        # Header
        title = QLabel("BIG SKY LASER")
        title.setObjectName("mainTitle")

        subtitle = QLabel("Laser Control & Monitoring")
        subtitle.setObjectName("subtitle")

        main_layout.addWidget(title)
        main_layout.addWidget(subtitle)



        # Connection / run button
        self.run_button = QPushButton("Connect / Run BSL")
        self.run_button.setObjectName("runButton")
        self.run_button.setMinimumHeight(44)
        self.run_button.clicked.connect(self.connect_toggle)
        main_layout.addWidget(self.run_button)

        # System settings
        main_layout.addWidget(self.system_settings())

        # Monitoring and settings side by side
        middle_layout = QHBoxLayout()
        middle_layout.setSpacing(16)

        middle_layout.addWidget(self.monitoring(), 1)
        middle_layout.addWidget(self.flash_settings(), 1)

        main_layout.addLayout(middle_layout)

        # Error / interlock panel
        main_layout.addWidget(self.error_panel())

        # Operating controls
        main_layout.addWidget(self.operating_mode())

        main_layout.addStretch()

    # -------------------------------------
    # Panel creation helper
    # -------------------------------------
    """typical framing and layout option base for our GUI sections: """
    def create_panel(self, title):
        frame = QFrame()
        frame.setObjectName("panel")

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(12)

        heading = QLabel(title)
        heading.setObjectName("panelTitle")
        layout.addWidget(heading)

        return frame, layout

    # -------------------------------------
    # System settings
    # -------------------------------------

    def system_settings(self):
        frame, layout = self.create_panel("System Settings")

        row = QHBoxLayout()
        row.setSpacing(12)

        self.com_box = QComboBox()
        self.com_box.addItems([
            "-", "COM9", "COM10", "COM11"
        ])


        self.firing_mode = QComboBox()
        self.firing_mode.addItems([
            "10 Hz (continuous internal)",
            "External Single Shot"
        ])

        self.firing_mode.currentTextChanged.connect(self.fire_mode_change)

        com_layout = QVBoxLayout()
        com_layout.addWidget(QLabel("Serial Port"))
        com_layout.addWidget(self.com_box)

        firing_layout = QVBoxLayout()
        firing_layout.addWidget(QLabel("Firing Mode"))
        firing_layout.addWidget(self.firing_mode)

        row.addLayout(com_layout, 1)
        row.addLayout(firing_layout, 2)

        layout.addLayout(row)

        return frame

    def fire_mode_change(self):
        if self.firing_mode.currentText() == "External Single Shot":
            if self.bsl is not None:
                self.bsl.set_params(fl_mode=1, qs_mode=2, fire_mode='ss')
                return
            return

        """(else set 10 hz):"""
        if self.bsl is not None:
            self.bsl.set_params(fl_mode=0,       # 0 = Internal flashlamp trigger
                                qs_mode=0,       # 0 = Internal Q-switch trigger
                                fl_freq=1000,    # 1000 = 10.00 Hz
                                fire_mode='c'   # 'c' = Continuous firing
                            )
        return

    """toggle for the connection of the BSL to a serial port (and update the appropriate widget) : """
    def connect_toggle(self):
        if self.bsl == None:
            if self.com_box.currentText() == "-":
                self.update_widget(self.com_status,"● Disconnected","disconnectedStatus")
                return
            else:
                self.bsl = BSL_updated.bsl(self.com_box.currentText())
                response = self.bsl.send("X")
                print("Laser response :" , repr(response))

                if isinstance(response, str) and response.strip().startswith("SPECTRA-SY"):
                    self.fire_mode_change()
                    self.bsl.start_monitor()
                    self.update_widget(self.com_status,"● connected","connectedStatus")

                    self.update_widget(self.run_button,"Close BSL Connection","runButtonClosed")

                    self.fire_button.setEnabled(True)
                    self.stop_button.setEnabled(True)

                    return

                else:
                    print('disconnect requested')
                    self.bsl.close()
                    if not self.bsl.close():
                        print("Disconnect failed")
                        return
                    self.bsl = None
                    self.update_widget(self.com_status,"● Disconnected","disconnectedStatus")
                    return
        else:
            self.bsl.close()
            if not self.bsl.close():
                print("Disconnect failed")
                return
            self.bsl = None
            self.fire_button.setEnabled(False)
            self.stop_button.setEnabled(False)
            self.set_button.setEnabled(False)


            self.update_widget(self.com_status,"● Disconnected", "disconnectedStatus")



            self.update_widget(self.run_button,"Connect / Run BSL","runButton")










    # -------------------------------------
    # Monitoring
    # -------------------------------------

    def monitoring(self):
        frame, layout = self.create_panel("Monitoring")

        temp_label = QLabel("Temperature")
        temp_label.setObjectName("mutedLabel")
        layout.addWidget(temp_label)

        temp_row = QHBoxLayout()

        self.temperature = QLCDNumber()
        self.temperature.setDigitCount(5)
        self.temperature.display("--")
        self.temperature.setSegmentStyle(
            QLCDNumber.SegmentStyle.Flat
        )
        self.temperature.setMinimumHeight(65)

        unit = QLabel("°C")
        unit.setObjectName("temperatureUnit")

        temp_row.addWidget(self.temperature, 1)
        temp_row.addWidget(unit)

        layout.addLayout(temp_row)

        self.com_status = QLabel("● Disconnected")
        self.com_status.setObjectName("disconnectedStatus")

        layout.addWidget(self.com_status)
        layout.addStretch()

        return frame




    def update_monitor(self):
        if self.bsl is None:
            return

        data = self.bsl.monitor_data
        timestamp = self.bsl.monitor_time

        fresh = (
                data is not None
                and timestamp is not None
                and time.monotonic() - timestamp < 5
                and self.bsl.monitor_error is None
        )

        if not fresh:
            self.temperature.display("--")

            for label in self.error_labels.values():
                label.setProperty("status", "unknown")
                label.style().unpolish(label)
                label.style().polish(label)
            return

        self.temperature.display(data['temperature'])

        for name, label in self.error_labels.items():
            status = "error" if data[name] else "ok"
            label.setProperty("status", status)
            label.style().unpolish(label)
            label.style().polish(label)

    # -------------------------------------
    # Flash lamp settings
    # -------------------------------------

    def flash_settings(self):
        frame, layout = self.create_panel("Flash Lamp Settings")

        grid = QGridLayout()
        grid.setSpacing(12)

        voltage_label = QLabel("Flash Lamp Voltage")
        delay_label = QLabel("Q-Switch Delay")

        self.voltage = NoScrollSpinBox()
        self.voltage.setRange(500, 1400)
        self.voltage.setValue(Def_voltage)
        self.voltage.setSuffix(" V")

        self.voltage.valueChanged.connect(self.volt_change_attemp)

        self.qs_delay = NoScrollSpinBox()
        self.qs_delay.setRange(100, 999)
        self.qs_delay.setValue(Def_QS_Delay)
        self.qs_delay.setSuffix(" µs")
        self.qs_delay.valueChanged.connect(self.delay_change_attemp)

        grid.addWidget(voltage_label, 0, 0)
        grid.addWidget(delay_label, 0, 1)

        grid.addWidget(self.voltage, 1, 0)
        grid.addWidget(self.qs_delay, 1, 1)

        layout.addLayout(grid)
        row = QHBoxLayout()
        default_button = QPushButton("Restore Defaults")
        default_button.clicked.connect(self.restore_defaults)

        self.set_button = QPushButton("Set")
        self.set_button.setEnabled(False)
        self.set_button.clicked.connect(self.set_lamp)




        row.addWidget(self.set_button)
        row.addWidget(default_button)

        layout.addLayout(row)
        layout.addStretch()

        return frame

    """apply changes with set button click (when enabled) after changes made in the
     voltage and delay parameters and then disable the option to set the parameters (they are already set)
     until new changes arrive at the right conditions"""
    def set_lamp(self):
        if self.bsl is None or self.CW_FireMode or self.stopping:
            return
        self.bsl.set_params(
            volt=self.voltage.value(),
            qs_delay=self.qs_delay.value() )
        self.set_button.setEnabled(False)


    def restore_defaults(self):
        self.voltage.setValue(Def_voltage)
        self.qs_delay.setValue(Def_QS_Delay)

    """let the set button be activated if the laser is connected and not in 10Hz operation mode: """

    def volt_change_attemp(self):
        if (self.bsl is not None) and (not self.CW_FireMode):
            self.set_button.setEnabled(True)
        return

    def delay_change_attemp(self):
        if (self.bsl is not None) and (not self.CW_FireMode):
            self.set_button.setEnabled(True)
        return



    # -------------------------------------
    # Error status
    # -------------------------------------

    def error_panel(self):
        frame, layout = self.create_panel("Error Status")

        description = QLabel(
            "Status indicators — awaiting device data"
        )
        description.setObjectName("mutedLabel")
        layout.addWidget(description)

        grid = QGridLayout()
        grid.setHorizontalSpacing(25)
        grid.setVerticalSpacing(12)

        errors = [
            "Low Water Flow",
            "Water Level",
            "Lamp Connector",
            "Auxiliary Connector",
            "External Trigger",
            "Switch Cover Cabinet",
            "Capacitor Load",
            "Simmer Initiation",
            "Water Temperature"
        ]

        self.error_labels = {}

        for i, error in enumerate(errors):
            indicator = QLabel("●  " + error)
            indicator.setProperty("status", "unknown")

            row = i // 3
            col = i % 3

            grid.addWidget(indicator, row, col)
            self.error_labels[error] = indicator

        layout.addLayout(grid)

        return frame

    # -------------------------------------
    # Operating controls
    # -------------------------------------

    """FIRE and STOP firing operations while the laser is connected: """
    def operating_mode(self):
        frame, layout = self.create_panel("Laser Control")

        row = QHBoxLayout()
        row.setSpacing(12)

        self.fire_button = QPushButton("FIRE")
        self.fire_button.setObjectName("fireButton")
        self.fire_button.setMinimumHeight(50)


        self.stop_button = QPushButton("STOP")
        self.stop_button.setObjectName("stopButton")
        self.stop_button.setMinimumHeight(50)


        if self.bsl == None:
            self.fire_button.setEnabled(False)
            self.stop_button.setEnabled(False)

        self.fire_button.clicked.connect(self.BSL_Fire_Status)

        self.stop_button.clicked.connect(self.BSL_stop)

        row.addWidget(self.fire_button)
        row.addWidget(self.stop_button)

        layout.addLayout(row)
        self.laser_status = QLabel("● Not Checked")
        layout.addWidget(self.laser_status)


        return frame

    """check laser status in operation: """

    def update_WOR_status(self):
        if self.bsl is None:
            self.wor_timer.stop()
            return

        if self.bsl.communication_error:
            self.update_widget(
                self.com_status,
                "● Communication Lost",
                "connectionError"
            )
            self.laser_status.setText("● Laser status unknown")
            self.laser_status.setStyleSheet("color: #FF6666;")
            self.wor_timer.stop()
            return

        if not self.bsl.keep_running:
            self.wor_timer.stop()
            return

        response = self.bsl.last_wor

        if (response is not None):
            response = "".join(response.split())

        timestamp = self.bsl.last_wor_time

        if timestamp is None or time.monotonic() - timestamp > 2:
            self.update_widget(
                self.com_status,
                "● Communication Lost",
                "connectionError"
            )
            self.laser_status.setText("● Laser status unknown")
            self.laser_status.setStyleSheet("color: #FF6666;")
            self.wor_timer.stop()
            return

        if response is None:
            return

        expected = "I0F2S1Q2" if self.CW_FireMode else "I0F6S1Q6"
        valid = response == expected

        self.laser_status.setText(f"● WOR: {response}")
        self.laser_status.setStyleSheet(
            "color: #56D6A0;" if valid else "color: #FF6666;"
        )

    """1) stop and fire the laser.
       2) also restrict value changes while on CW 
       3) address not being able to disconnect serial port communication if BSL is on firing mode
       4) check wor status(laser_operationg scheme matches datasheet expected) : """

    def BSL_Fire_Status(self):
        self.firing_mode.setEnabled(False)
        if self.stopping:
            return
        self.CW_FireMode = (
                self.firing_mode.currentText() == "10 Hz (continuous internal)"
        )
        self.run_button.setEnabled(False)
        self.bsl.last_wor = None
        self.bsl.last_wor_time = time.monotonic()
        self.bsl.communication_error = False

        self.bsl.fire_auto()


        self.laser_status.setText("● Activation requested")
        self.laser_status.setStyleSheet("color: #A5AFBD;")

        self.wor_timer = QTimer(self)
        self.wor_timer.timeout.connect(self.update_WOR_status)
        self.wor_timer.start(500)

    def BSL_stop(self):
        if self.stopping:
            return

        self.stopping = True
        self.CW_FireMode = False
        self.run_button.setEnabled(False)
        self.fire_button.setEnabled(False)

        if hasattr(self, "wor_timer"):
            self.wor_timer.stop()

        self.laser_status.setText("● Stopping")
        self.laser_status.setStyleSheet("color: #A5AFBD;")

        self.bsl.stop()

        self.waiter = WatchdogWaiter(self.bsl)

        self.waiter.stop_checked.connect(
            self.watchdog_wait_finished
        )

        self.waiter.start()

    def watchdog_wait_finished(self, stopped):
        self.stopping = False

        confirmed = stopped and not self.bsl.communication_error

        print("Stopped:", stopped)
        print("Communication error:", self.bsl.communication_error)
        print("Confirmed:", confirmed)

        if confirmed:
            self.bsl.stop_requested = False
            self.firing_mode.setEnabled(True)

        self.run_button.setEnabled(confirmed)
        self.fire_button.setEnabled(confirmed)

        if confirmed:
            self.laser_status.setText("● Controller reports stopped")
            self.laser_status.setStyleSheet("color: #A5AFBD;")
        else:
            self.laser_status.setText("● Stop not confirmed")
            self.laser_status.setStyleSheet("color: #FF6666;")



    """Update widget according to event with appropriate text, color and style 
    and update to MainWindow: """
    def update_widget(self, widget, text, object_name):
        widget.setText(text)
        widget.setObjectName(object_name)

        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    # -------------------------------------
    # Stylesheet
    # -------------------------------------

    def closeEvent(self, event):
        if self.bsl is not None:
            event.ignore()
            self.laser_status.setText(
                "● Disconnect BSL before closing"
            )
            self.laser_status.setStyleSheet("color: #FF6666;")
            return

        event.accept()

    def stylesheet(self):
        return """
        QMainWindow, QScrollArea, QWidget {
            background-color: #151B23;
            color: #E5EAF0;
            font-family: 'Segoe UI';
            font-size: 13px;
        }

        QLabel {
            background: transparent;
            color: #E5EAF0;
        }

        QLabel#mainTitle {
            font-size: 25px;
            font-weight: bold;
            color: #FFFFFF;
        }

        QLabel#subtitle {
            font-size: 13px;
            color: #91A0B4;
        }

        QLabel#panelTitle {
            font-size: 15px;
            font-weight: bold;
            color: #FFFFFF;
        }

        QLabel#mutedLabel {
            color: #9BA9BA;
        }

        QLabel#temperatureUnit {
            font-size: 19px;
            font-weight: bold;
            color: #56D6A0;
        }

        QLabel#disconnectedStatus {
            color: #F5B65B;
            font-weight: bold;
        }
        
        QLabel#connectedStatus {
            color: #56D6A0;
            font-weight: bold;
        }

        QFrame#panel {
            background-color: #202B38;
            border: 1px solid #354456;
            border-radius: 12px;
        }

        QComboBox, QSpinBox {
            background-color: #151E29;
            color: #FFFFFF;
            border: 1px solid #45566B;
            border-radius: 7px;
            padding: 8px;
            min-height: 22px;
        }

        QComboBox:hover, QSpinBox:hover {
            border: 1px solid #5E8DB8;
        }

        QComboBox QAbstractItemView {
            background-color: #202B38;
            color: white;
            selection-background-color: #345D82;
        }

        QPushButton {
            background-color: #344255;
            color: white;
            border: 1px solid #4A5D72;
            border-radius: 8px;
            padding: 10px;
            font-weight: bold;
        }

        QPushButton:hover {
            background-color: #455A72;
        }

        QPushButton:pressed {
            background-color: #263547;
        }

        QPushButton:disabled {
            background-color: #303944;
            color: #84909D;
            border-color: #46515E;
        }

        QPushButton#runButton {
            background-color: #226B50;
            border-color: #338B68;
            font-size: 14px;
        }

        QPushButton#runButton:hover {
            background-color: #2D8966;
        }
        
        QPushButton#runButtonClosed {
            background-color: #943A43;
            border-color: #B84C56;
            color: white;
            font-size: 14px; 
        }
        
        QPushButton#runButtonClosed:hover {
            background-color: #B84C56;
        }

        QPushButton#fireButton {
            background-color: #247A52;
            border-color: #39996B;
        }

        QPushButton#stopButton {
            background-color: #943A43;
            border-color: #B84C56;
        }

        QLCDNumber {
            background-color: #111923;
            color: #56D6A0;
            border: 1px solid #34485C;
            border-radius: 8px;
        }

        QLabel[status="unknown"] {
            color: #A5AFBD;
            font-weight: 500;
        }

        QLabel[status="ok"] {
            color: #56D6A0;
            font-weight: 500;
        }

        QLabel[status="error"] {
            color: #FF6666;
            font-weight: bold;
        }
        
        QLabel#connectionError {
            color: #FF6666;
            font-weight: bold;
        }
        """


if __name__ == "__main__":
    app = QApplication.instance()
    
    if app is None:
        app = QApplication(sys.argv)
    
    window = MainWindow()
    window.show()
    app.exec()

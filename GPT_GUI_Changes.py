import time
import threading
import BSL_updated
import sys
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel,
    QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QComboBox, QLCDNumber,
    QFrame, QSpinBox, QScrollArea
)

# Default values
Def_voltage = 900
Def_QS_Delay = 140


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()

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

    # -------------------------------------
    # Monitoring
    # -------------------------------------

    def monitoring(self):
        frame, layout = self.create_panel("Monitoring")

        temp_label = QLabel("Head Temperature")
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

    # -------------------------------------
    # Flash lamp settings
    # -------------------------------------

    def flash_settings(self):
        frame, layout = self.create_panel("Flash Lamp Settings")

        grid = QGridLayout()
        grid.setSpacing(12)

        voltage_label = QLabel("Flash Lamp Voltage")
        delay_label = QLabel("Q-Switch Delay")

        self.voltage = QSpinBox()
        self.voltage.setRange(500, 1400)
        self.voltage.setValue(Def_voltage)
        self.voltage.setSuffix(" V")

        self.qs_delay = QSpinBox()
        self.qs_delay.setRange(100, 999)
        self.qs_delay.setValue(Def_QS_Delay)
        self.qs_delay.setSuffix(" µs")

        grid.addWidget(voltage_label, 0, 0)
        grid.addWidget(delay_label, 0, 1)

        grid.addWidget(self.voltage, 1, 0)
        grid.addWidget(self.qs_delay, 1, 1)

        layout.addLayout(grid)

        default_button = QPushButton("Restore Defaults")
        default_button.clicked.connect(self.restore_defaults)

        layout.addWidget(default_button)
        layout.addStretch()

        return frame

    def restore_defaults(self):
        self.voltage.setValue(Def_voltage)
        self.qs_delay.setValue(Def_QS_Delay)



    # -------------------------------------
    # Interlock status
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

        # Commands are not connected to hardware yet.
        self.fire_button.setEnabled(False)
        self.stop_button.setEnabled(False)

        row.addWidget(self.fire_button)
        row.addWidget(self.stop_button)

        layout.addLayout(row)

        return frame

    # -------------------------------------
    # Stylesheet
    # -------------------------------------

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
        """


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())

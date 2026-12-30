# -*- coding: utf-8 -*-
"""
bsl_gui.py - PySide6 control panel for the Big Sky Laser.

    python bsl_gui.py

Needs: pip install PySide6 pyserial     (bsl_driver.py and bsl_sim.py in the same folder)
Pick "Simulator" in the port list to try everything without a laser.

The GUI never touches the serial port itself.  Every call into the driver that can block
(connect, apply, fire, stop, disconnect) runs in a worker thread; the screen is refreshed
4x per second from an immutable driver snapshot.
"""
from __future__ import annotations  # allow modern type hints on older Python versions

import html  # escape log text before putting it in HTML
import logging  # standard Python logging
import logging.handlers  # rotating log-file handler
import os  # build the log-file path
import sys  # command-line arguments and exit code
import time  # clock for log stamps and timers
from collections import deque  # fixed-length temperature history

from PySide6.QtCore import QPointF, QSettings, Qt, QThread, QTimer, Signal  # core Qt classes
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPen, QPolygonF, QShortcut  # drawing, icons and shortcuts
from PySide6.QtWidgets import (  # widgets used to build the window
    QApplication, QComboBox, QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QLCDNumber, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSpinBox, QVBoxLayout, QWidget,
)

import bsl_driver as drv  # the laser driver module
from bsl_driver import (BSLLaser, BSLSafetyError, BSLStopNotConfirmed, FireMode, Params, State)  # names used often

try:  # pyserial's port lister is optional
    from serial.tools import list_ports  # enumerate COM ports
except ImportError:          # pyserial missing: only the simulator will be offered
    list_ports = None  # remember that no real ports can be listed


# ------------------------------------------------------------------------ helpers
class CallWorker(QThread):
    """Runs one blocking function off the GUI thread and reports back via a signal.
    The result or the exception is stored on the object and `completed` is emitted.
    """
    completed = Signal(object)  # emitted with the worker itself when done

    def __init__(self, fn, ok, err, parent=None):
        """Store the function to run and the success/error callbacks.
        The thread is started separately with start().
        """
        super().__init__(parent)  # initialise QThread
        self.fn, self.ok, self.err = fn, ok, err  # function and callbacks
        self.result = None  # return value of fn
        self.error = None  # exception raised by fn

    def run(self):
        """Thread body: call the function and keep its result or error.
        Always emits `completed` at the end so the GUI can clean up.
        """
        try:  # the function may raise
            self.result = self.fn()  # run the blocking call
        except Exception as e:                  # noqa: BLE001 - reported in the GUI  # keep the error for the GUI
            self.error = e  # store it
        self.completed.emit(self)  # tell the GUI thread we are done


class NoScrollSpinBox(QSpinBox):
    """Integer spin box that ignores the mouse wheel.
    Prevents accidental voltage/delay changes while scrolling the page.
    """

    def wheelEvent(self, event):
        """Ignore wheel events so the parent scroll area handles them."""
        event.ignore()  # do not change the value


class NoScrollDoubleSpinBox(QDoubleSpinBox):
    """Decimal spin box that ignores the mouse wheel.
    Same purpose as NoScrollSpinBox, for the repetition rate.
    """

    def wheelEvent(self, event):
        """Ignore wheel events so the parent scroll area handles them."""
        event.ignore()  # do not change the value


class Sparkline(QWidget):
    """Tiny temperature history graph.
    Draws a green line through the stored values with min/max labels.
    """

    def __init__(self):
        """Create an empty graph with a minimum height."""
        super().__init__()  # initialise QWidget
        self.values = []  # data points to draw
        self.setMinimumHeight(54)  # keep the graph readable

    def set_values(self, values):
        """Replace the data and repaint."""
        self.values = list(values)  # copy the data
        self.update()  # schedule a repaint

    def paintEvent(self, _event):
        """Draw the background, the polyline and the min/max labels.
        Does nothing besides the background until two points exist.
        """
        p = QPainter(self)  # painter for this widget
        p.setRenderHint(QPainter.RenderHint.Antialiasing)  # smooth lines
        p.fillRect(self.rect(), QColor("#111923"))  # dark background
        n = len(self.values)  # number of points
        if n < 2:  # not enough for a line
            return  # stop here
        r = self.rect().adjusted(6, 6, -6, -6)  # drawing area with margins
        lo, hi = min(self.values) - 1, max(self.values) + 1  # padded vertical range
        pts = [QPointF(r.left() + i * r.width() / (n - 1),  # x position of each point
                       r.bottom() - (v - lo) / (hi - lo) * r.height())  # y position (inverted)
               for i, v in enumerate(self.values)]  # for every value
        p.setPen(QPen(QColor("#56D6A0"), 2))  # green 2 px line
        p.drawPolyline(QPolygonF(pts))  # draw the curve
        p.setPen(QColor("#91A0B4"))  # grey text colour
        p.drawText(8, 14, f"{hi - 1:.0f}")  # maximum label (top)
        p.drawText(8, self.height() - 6, f"{lo + 1:.0f}")  # minimum label (bottom)


def repolish(widget):
    """Force Qt to re-apply the stylesheet to a widget.
    Needed after changing a property that the stylesheet depends on.
    """
    widget.style().unpolish(widget)  # drop the old style
    widget.style().polish(widget)  # apply the style again
    widget.update()  # repaint


def set_prop(widget, name, value):
    """Set a dynamic property and re-polish only if it actually changed.
    Used to switch the colour state of labels, buttons and the banner.
    """
    if widget.property(name) != value:  # only when different
        widget.setProperty(name, value)  # store the new value
        repolish(widget)  # refresh the look


# --------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    """The control panel window.
    Builds the widgets, starts worker threads for laser calls, and refreshes the display.
    """

    def __init__(self):
        """Create all widgets, restore the last port and start the refresh timer."""
        super().__init__()  # initialise QMainWindow
        self.laser = None  # BSLLaser when connected
        self._workers = set()  # running worker threads (kept alive)
        self._busy = 0  # number of running worker calls
        self._closing = False  # True while closing the window
        self._close_ok = False  # True when closing may proceed
        self._fire_confirmed = False  # safety dialog already accepted this session
        self._last_tel = 0.0  # time of the last temperature sample
        self._temps = deque(maxlen=240)  # temperature history
        self.settings = QSettings("BSL", "LaserControl")  # persistent user settings

        self.setWindowTitle("BSL | Big Sky Laser Control")  # window title
        self.resize(900, 900)  # initial size
        self.setMinimumSize(700, 600)  # smallest allowed size
        self.setStyleSheet(STYLE)  # apply the dark theme

        scroll = QScrollArea()  # scrollable container
        scroll.setWidgetResizable(True)  # content follows the window width
        scroll.setFrameShape(QFrame.Shape.NoFrame)  # no border
        self.setCentralWidget(scroll)  # make it the main widget
        body = QWidget()  # content holder
        scroll.setWidget(body)  # put it inside the scroll area
        root = QVBoxLayout(body)  # vertical layout for the panels
        root.setContentsMargins(24, 20, 24, 24)  # outer margins
        root.setSpacing(14)  # gap between panels

        root.addLayout(self._build_header())  # title and status pill
        root.addWidget(self._build_connection())  # port selection panel
        root.addWidget(self._build_banner())  # big state banner
        mid = QHBoxLayout()  # row holding two panels
        mid.setSpacing(14)  # gap between them
        mid.addWidget(self._build_parameters(), 1)  # settings panel
        mid.addWidget(self._build_monitoring(), 1)  # monitoring panel
        root.addLayout(mid)  # add the row
        root.addWidget(self._build_interlocks())  # interlock indicators
        root.addWidget(self._build_controls())  # FIRE / STOP buttons
        root.addWidget(self._build_log())  # log view

        QShortcut(QKeySequence("Esc"), self, activated=self.on_stop)  # Esc = STOP

        self.refresh_ports()  # fill the port list
        last = self.settings.value("port", "")  # last used port
        i = self.port_combo.findData(last)  # find it in the list
        if i >= 0:  # still present
            self.port_combo.setCurrentIndex(i)  # select it

        self.timer = QTimer(self)  # periodic refresh timer
        self.timer.timeout.connect(self.refresh)  # call refresh() on each tick
        self.timer.start(250)  # four times per second
        self.refresh()  # draw the initial state

    # ------------------------------------------------------------------ building
    def panel(self, title):
        """Create a framed panel with a title and return (frame, layout).
        Every section of the window is built from this helper.
        """
        frame = QFrame()  # the panel box
        frame.setObjectName("panel")  # name used by the stylesheet
        lay = QVBoxLayout(frame)  # vertical layout inside
        lay.setContentsMargins(18, 14, 18, 16)  # inner margins
        lay.setSpacing(10)  # gap between items
        head = QLabel(title)  # panel heading
        head.setObjectName("panelTitle")  # styled heading
        lay.addWidget(head)  # add it at the top
        return frame, lay  # hand back both

    def _build_header(self):
        """Build the top row: title, subtitle and the connection status pill."""
        row = QHBoxLayout()  # horizontal row
        col = QVBoxLayout()  # title column
        t = QLabel("BIG SKY LASER")  # main title
        t.setObjectName("mainTitle")  # styled title
        s = QLabel("Laser Control & Monitoring")  # subtitle
        s.setObjectName("subtitle")  # styled subtitle
        col.addWidget(t)  # add title
        col.addWidget(s)  # add subtitle
        row.addLayout(col, 1)  # title column takes the free space
        self.pill = QLabel("● Disconnected")  # status pill
        self.pill.setObjectName("pill")  # styled pill
        self.pill.setProperty("status", "off")  # initial colour state
        row.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignTop)  # place at the top right
        return row  # return the finished row

    def _build_connection(self):
        """Build the connection panel: port list, Refresh and Connect/Disconnect buttons."""
        frame, lay = self.panel("Connection")  # titled panel
        row = QHBoxLayout()  # one horizontal row
        row.setSpacing(10)  # gap between items
        self.port_combo = QComboBox()  # list of ports
        self.port_combo.setMinimumWidth(260)  # wide enough for descriptions
        self.btn_refresh = QPushButton("Refresh")  # re-scan ports
        self.btn_refresh.clicked.connect(self.refresh_ports)  # on click, refresh the list
        self.btn_connect = QPushButton("Connect")  # connect/disconnect button
        self.btn_connect.setObjectName("connectButton")  # styled button
        self.btn_connect.setMinimumHeight(40)  # taller button
        self.btn_connect.clicked.connect(self.on_connect_clicked)  # on click, toggle connection
        row.addWidget(QLabel("Serial port"))  # label
        row.addWidget(self.port_combo, 1)  # port list stretches
        row.addWidget(self.btn_refresh)  # refresh button
        row.addWidget(self.btn_connect)  # connect button
        lay.addLayout(row)  # add the row to the panel
        return frame  # return the panel

    def _build_banner(self):
        """Build the large state banner (READY / FIRING / STOPPING / FAULT)."""
        self.banner = QLabel("NOT CONNECTED")  # banner text
        self.banner.setObjectName("banner")  # styled banner
        self.banner.setProperty("state", "off")  # initial colour state
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)  # centred text
        self.banner.setMinimumHeight(64)  # big banner
        return self.banner  # return the label

    def _build_parameters(self):
        """Build the settings panel: mode, voltage, delay, rate, Apply and Restore defaults."""
        frame, lay = self.panel("Laser Settings")  # titled panel
        grid = QGridLayout()  # label/field grid
        grid.setHorizontalSpacing(12)  # column gap
        grid.setVerticalSpacing(8)  # row gap

        self.mode = QComboBox()  # firing-mode selector
        self.mode.addItem("Continuous (internal trigger)", FireMode.CONTINUOUS)  # internal mode
        self.mode.addItem("External single shot", FireMode.EXTERNAL)  # external mode

        self.voltage = NoScrollSpinBox()  # lamp voltage
        self.voltage.setRange(*drv.VOLTAGE_RANGE)  # allowed voltages
        self.voltage.setValue(drv.DEFAULT_PARAMS_VOLTAGE)  # default value
        self.voltage.setSuffix(" V")  # show the unit

        self.delay = NoScrollSpinBox()  # Q-switch delay
        self.delay.setRange(*drv.DELAY_RANGE)  # allowed delays
        self.delay.setValue(drv.DEFAULT_PARAMS_DELAY)  # default value
        self.delay.setSuffix(" µs")  # show the unit

        self.rate = NoScrollDoubleSpinBox()  # repetition rate
        self.rate.setRange(*drv.RATE_RANGE_HZ)  # allowed rates
        self.rate.setDecimals(2)  # two decimals
        self.rate.setSingleStep(0.5)  # step size
        self.rate.setValue(drv.DEFAULT_RATE_HZ)  # default value
        self.rate.setSuffix(" Hz")  # show the unit

        for r, (label, w) in enumerate([("Firing mode", self.mode),  # place each label + field
                                        ("Flash lamp voltage", self.voltage),  # voltage row
                                        ("Q-switch delay", self.delay),  # delay row
                                        ("Repetition rate", self.rate)]):  # rate row
            grid.addWidget(QLabel(label), r, 0)  # label in column 0
            grid.addWidget(w, r, 1)  # field in column 1
        lay.addLayout(grid)  # add the grid to the panel

        for w in (self.mode, self.voltage, self.delay, self.rate):  # watch all editors
            sig = w.currentIndexChanged if isinstance(w, QComboBox) else w.valueChanged  # pick the right signal
            sig.connect(self.on_params_edited)  # call on_params_edited on change

        row = QHBoxLayout()  # button row
        self.btn_apply = QPushButton("Apply")  # send settings to the laser
        self.btn_apply.clicked.connect(self.on_apply)  # on click, apply
        self.btn_defaults = QPushButton("Restore defaults")  # reset the editors
        self.btn_defaults.clicked.connect(self.on_defaults)  # on click, restore
        row.addWidget(self.btn_apply)  # add Apply
        row.addWidget(self.btn_defaults)  # add Restore
        lay.addLayout(row)  # add the row
        self.param_note = QLabel("")  # hint text under the buttons
        self.param_note.setObjectName("mutedLabel")  # grey style
        self.param_note.setWordWrap(True)  # wrap long hints
        lay.addWidget(self.param_note)  # add the hint
        lay.addStretch()  # push everything to the top
        return frame  # return the panel

    def _build_monitoring(self):
        """Build the monitoring panel: temperature display, history graph and WOR status."""
        frame, lay = self.panel("Monitoring")  # titled panel
        lab = QLabel("Cooling group temperature")  # caption
        lab.setObjectName("mutedLabel")  # grey style
        lay.addWidget(lab)  # add caption
        row = QHBoxLayout()  # LCD + unit row
        self.lcd = QLCDNumber()  # seven-segment display
        self.lcd.setDigitCount(4)  # four digits
        self.lcd.setSegmentStyle(QLCDNumber.SegmentStyle.Flat)  # flat look
        self.lcd.setMinimumHeight(60)  # tall display
        self.lcd.display("--")  # no value yet
        unit = QLabel("°C")  # unit label
        unit.setObjectName("temperatureUnit")  # styled unit
        row.addWidget(self.lcd, 1)  # LCD stretches
        row.addWidget(unit)  # unit at the right
        lay.addLayout(row)  # add the row
        self.spark = Sparkline()  # history graph
        lay.addWidget(self.spark)  # add the graph

        grid = QGridLayout()  # status grid
        grid.setHorizontalSpacing(12)  # column gap
        self.wor_labels = {}  # name -> value label
        for r, name in enumerate(("Interlock", "Flashlamp", "Simmer", "Q-switch")):  # one row per WOR field
            grid.addWidget(QLabel(name), r, 0)  # field name
            v = QLabel("—")  # value placeholder
            v.setObjectName("value")  # styled value
            grid.addWidget(v, r, 1)  # value next to the name
            self.wor_labels[name] = v  # remember it for refresh()
        lay.addLayout(grid)  # add the grid
        return frame  # return the panel

    def _build_interlocks(self):
        """Build the interlock panel: one coloured indicator per interlock, 3 per row."""
        frame, lay = self.panel("Interlocks & Faults")  # titled panel
        grid = QGridLayout()  # indicator grid
        grid.setHorizontalSpacing(25)  # column gap
        grid.setVerticalSpacing(10)  # row gap
        self.il_labels = {}  # name -> indicator label
        for i, name in enumerate(drv.INTERLOCK_NAMES):  # every interlock
            lab = QLabel("●  " + name)  # dot + name
            lab.setProperty("status", "unknown")  # grey until data arrives
            grid.addWidget(lab, i // 3, i % 3)  # three per row
            self.il_labels[name] = lab  # remember for refresh()
        lay.addLayout(grid)  # add the grid
        return frame  # return the panel

    def _build_controls(self):
        """Build the control panel with the FIRE and STOP buttons."""
        frame, lay = self.panel("Laser Control")  # titled panel
        row = QHBoxLayout()  # button row
        row.setSpacing(12)  # gap between buttons
        self.btn_fire = QPushButton("FIRE")  # start firing
        self.btn_fire.setObjectName("fireButton")  # styled green
        self.btn_fire.setMinimumHeight(54)  # big button
        self.btn_fire.clicked.connect(self.on_fire)  # on click, fire
        self.btn_stop = QPushButton("STOP  (Esc)")  # stop firing
        self.btn_stop.setObjectName("stopButton")  # styled red
        self.btn_stop.setMinimumHeight(54)  # big button
        self.btn_stop.clicked.connect(self.on_stop)  # on click, stop
        row.addWidget(self.btn_fire, 1)  # add FIRE
        row.addWidget(self.btn_stop, 1)  # add STOP
        lay.addLayout(row)  # add the row
        return frame  # return the panel

    def _build_log(self):
        """Build the log panel: a read-only text view limited to 500 lines."""
        frame, lay = self.panel("Log")  # titled panel
        self.log_view = QPlainTextEdit()  # text view
        self.log_view.setReadOnly(True)  # user cannot edit
        self.log_view.setMaximumBlockCount(500)  # keep only the last 500 lines
        self.log_view.setMinimumHeight(140)  # reasonable height
        lay.addWidget(self.log_view)  # add the view
        return frame  # return the panel

    # ------------------------------------------------------------------ plumbing
    def log(self, level, text):
        """Append a time-stamped, colour-coded line to the log view.
        The text is HTML-escaped so special characters display correctly.
        """
        color = {"error": "#FF6666", "warn": "#F5B65B"}.get(level, "#A5AFBD")  # colour by severity
        stamp = time.strftime("%H:%M:%S")  # current time
        self.log_view.appendHtml(  # add a formatted line
            f'<span style="color:#6F7D8F">{stamp}</span> '  # grey time stamp
            f'<span style="color:{color}">{html.escape(text)}</span>')  # coloured message

    def run_async(self, fn, ok=None, err=None):
        """Run a blocking function in a worker thread.
        `ok(result)` is called on success and `err(exception)` on failure, in the GUI thread.
        """
        w = CallWorker(fn, ok, err, self)  # create the worker
        self._workers.add(w)  # keep a reference so it is not garbage-collected
        self._busy += 1  # one more running call
        w.completed.connect(self._worker_done)  # be told when it finishes
        w.start()  # start the thread

    def _worker_done(self, w):
        """Clean up a finished worker and call its success or error callback.
        Runs in the GUI thread, so callbacks may touch widgets safely.
        """
        w.wait(2000)  # make sure the thread has really ended
        self._workers.discard(w)  # drop our reference
        self._busy -= 1  # one fewer running call
        w.deleteLater()  # let Qt free it
        if w.error is not None:  # the call failed
            (w.err or self.report_error)(w.error)  # use the custom or the default handler
        elif w.ok:  # the call succeeded and a callback exists
            w.ok(w.result)  # pass the result

    def report_error(self, e):
        """Default error handler: log the error and show a dialog for safety/protocol errors."""
        self.log("error", f"{type(e).__name__}: {e}")  # always log
        if isinstance(e, (BSLSafetyError, drv.BSLProtocolError)):  # errors the user must notice
            QMessageBox.warning(self, "Laser", str(e))  # show a dialog

    # ------------------------------------------------------------- port / connect
    def refresh_ports(self):
        """Refill the port list with the detected COM ports plus the simulator.
        Keeps the current selection when it still exists.
        """
        current = self.port_combo.currentData()  # remember the selection
        self.port_combo.clear()  # empty the list
        if list_ports is not None:  # pyserial available
            for p in sorted(list_ports.comports(), key=lambda p: p.device):  # every detected port
                self.port_combo.addItem(f"{p.device} — {p.description}", p.device)  # show name and description
        self.port_combo.addItem("Simulator (no hardware)", drv.SIM_PORT)  # always offer the simulator
        i = self.port_combo.findData(current)  # find the old selection
        if i >= 0:  # still there
            self.port_combo.setCurrentIndex(i)  # reselect it

    def on_connect_clicked(self):
        """Connect if disconnected, otherwise disconnect."""
        if self.laser is None:  # not connected
            self.connect_laser()  # connect
        else:  # connected
            self.disconnect_laser()  # disconnect

    def connect_laser(self):
        """Connect to the selected port in a worker thread and apply the current settings.
        On failure the port is closed again and the error is shown.
        """
        port = self.port_combo.currentData()  # selected port name
        if not port:  # nothing selected
            return  # nothing to do
        self.settings.setValue("port", port)  # remember it for next time
        laser = BSLLaser.open(port)  # create the controller
        params = self.gui_params()  # settings currently in the editors
        self.log("info", f"Connecting to {port} ...")  # tell the user

        def job():
            """Worker function: connect, then program the laser with the GUI values."""
            try:  # clean up on failure
                laser.connect()  # open and identify
                laser.apply_params(params)  # send the settings
            except BaseException:  # anything went wrong
                laser.disconnect(force=True)  # make sure the port is closed
                raise  # report the error
            return laser  # success

        def ok(l):
            """Success callback (GUI thread): store the laser and reset session state."""
            self.laser = l  # now connected
            self._fire_confirmed = False  # ask for safety confirmation again
            self._temps.clear()  # empty the temperature history
            self.log("info", f"Connected: {l.device_id}")  # tell the user

        self.run_async(job, ok)  # run it in the background

    def disconnect_laser(self, force=False):
        """Stop the laser and close the port in a worker thread.
        If the stop is not confirmed, asks whether to disconnect anyway.
        """
        laser = self.laser  # the connected laser

        def ok(_):
            """Success callback: forget the laser and continue closing if requested."""
            self.laser = None  # no longer connected
            self.log("info", "Disconnected")  # tell the user
            if self._closing:  # the window is waiting to close
                self._close_ok = True  # allow closing
                self.close()  # close the window

        def err(e):
            """Error callback: offer a forced disconnect when the stop was not confirmed."""
            if isinstance(e, BSLStopNotConfirmed):  # laser may still be firing
                self.log("error", str(e))  # log it
                answer = QMessageBox.question(  # ask the user
                    self, "Laser did not confirm stop",  # parent and title
                    "The laser did not confirm that it stopped.\n\n"  # message line 1
                    "Disconnect anyway? (The laser may still be firing!)",  # message line 2
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,  # buttons
                    QMessageBox.StandardButton.No)  # default = No
                if answer == QMessageBox.StandardButton.Yes:  # user insists
                    self.disconnect_laser(force=True)  # force it
                    return  # done
                self._closing = False  # cancel closing the window
            else:  # other error
                self.report_error(e)  # show it
                self._closing = False  # cancel closing the window

        self.log("info", "Stopping laser and disconnecting ...")  # tell the user
        self.run_async(lambda: laser.disconnect(force=force), ok, err)  # run in the background

    # ----------------------------------------------------------------- parameters
    def gui_params(self):
        """Read the editors and return them as a Params object."""
        return Params(fire_mode=self.mode.currentData(), voltage=self.voltage.value(),  # mode and voltage
                      qs_delay=self.delay.value(), rep_rate_hz=self.rate.value())  # delay and rate

    def on_params_edited(self, *_):
        """Called when any editor changes: update the rate field and refresh the buttons."""
        self.rate.setEnabled(self.mode.currentData() is FireMode.CONTINUOUS)  # rate only matters in continuous mode
        self.refresh()  # update enabled states and hints

    def on_defaults(self):
        """Reset all editors to their default values (does not send anything)."""
        self.mode.setCurrentIndex(0)  # continuous mode
        self.voltage.setValue(drv.DEFAULT_PARAMS_VOLTAGE)  # default voltage
        self.delay.setValue(drv.DEFAULT_PARAMS_DELAY)  # default delay
        self.rate.setValue(drv.DEFAULT_RATE_HZ)  # default rate

    def on_apply(self):
        """Send the current editor values to the laser in a worker thread.
        Logs what the laser reports back.
        """
        laser, params = self.laser, self.gui_params()  # laser and wanted settings
        if laser is None:  # not connected
            return  # nothing to do
        self.run_async(lambda: laser.apply_params(params),  # background call
                       lambda rep: self.log("info", "Laser reports: " + ", ".join(  # log the read-back
                           f"{k} = {v}" for k, v in rep.items())))  # name = value list

    # ------------------------------------------------------------------- fire / stop
    def on_fire(self):
        """Ask for confirmation (first time per connection), then start firing in a worker.
        Pending parameter edits are applied first.
        """
        laser = self.laser  # connected laser
        if laser is None or self._busy:  # not connected or another call running
            return  # ignore
        if not self._fire_confirmed:  # first fire in this session
            answer = QMessageBox.warning(  # safety question
                self, "Start firing?",  # parent and title
                "The laser is about to start firing.\n\n"  # intro
                "• Is the beam path clear and terminated?\n"  # question 1
                "• Is everyone in the room wearing laser safety eyewear?",  # question 2
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,  # buttons
                QMessageBox.StandardButton.No)  # default = No
            if answer != QMessageBox.StandardButton.Yes:  # user declined
                return  # do not fire
            self._fire_confirmed = True  # do not ask again until reconnect
        params = self.gui_params()  # wanted settings
        dirty = params != laser.params  # differ from what the laser has?

        def job():
            """Worker function: apply pending edits if any, then fire."""
            if dirty:  # there are unsent edits
                laser.apply_params(params)       # pending edits are applied before firing  # send them
            laser.fire()  # start firing

        self.run_async(job)  # run in the background

    def on_stop(self):
        """Stop the laser immediately (worker thread); warn loudly if the stop is not confirmed.
        Works in any state, including while a fire call is still running.
        """
        laser = self.laser  # connected laser
        if laser is None:  # not connected
            return  # nothing to stop

        def ok(confirmed):
            """Success callback: show a critical dialog when the stop was not confirmed."""
            if not confirmed:  # stop failed
                QMessageBox.critical(self, "STOP not confirmed",  # show an error dialog
                                     "The laser did not confirm that it stopped.\n"  # line 1
                                     "Check the laser and use the key switch / interlock if needed.")  # line 2

        self.run_async(laser.stop, ok)           # driver aborts any fire/apply in progress  # run in the background

    # ----------------------------------------------------------------------- refresh
    def refresh(self):
        """Update the whole display from a driver snapshot (called 4x per second).
        Sets the banner, button states, readings, interlock colours and drains the log queue.
        """
        laser = self.laser  # connected laser or None
        snap = laser.snapshot() if laser is not None else None  # current state copy
        connected = snap is not None and snap.state is not State.DISCONNECTED  # connection flag
        idle = connected and snap.state is State.IDLE and not self._busy  # safe to change things

        # banner / pill
        if not connected:  # no connection
            text, state = ("CONNECTING …" if self._busy else "NOT CONNECTED"), "off"  # banner text
            pill, pstat = "● Disconnected", "off"  # pill text
        elif snap.fault:  # a fault is active
            text, state = f"FAULT — {snap.fault}", "fault"  # show the fault
            pill, pstat = ("● Communication lost", "fault") if "ommunication" in snap.fault \
                else ("● Connected", "ok")  # pill depends on the fault type
        elif snap.state is State.FIRING:  # laser firing
            secs = int(snap.firing_seconds or 0)  # elapsed seconds
            text, state = f"FIRING   {secs // 60:02d}:{secs % 60:02d}", "firing"  # show mm:ss
            pill, pstat = "● Connected", "ok"  # pill text
        elif snap.state is State.STOPPING:  # stop running
            text, state = "STOPPING …", "stopping"  # banner text
            pill, pstat = "● Connected", "ok"  # pill text
        else:  # idle
            text, state = "READY — laser stopped", "idle"  # banner text
            pill, pstat = "● Connected", "ok"  # pill text
        self.banner.setText(text)  # set banner text
        set_prop(self.banner, "state", state)  # set banner colour
        self.pill.setText(pill)  # set pill text
        set_prop(self.pill, "status", pstat)  # set pill colour

        # buttons
        self.btn_connect.setText("Disconnect" if self.laser is not None else "Connect")  # label follows state
        set_prop(self.btn_connect, "connected", self.laser is not None)  # colour follows state
        self.btn_connect.setEnabled(not self._busy)  # not while a call is running
        self.port_combo.setEnabled(self.laser is None and not self._busy)  # change port only when disconnected
        self.btn_refresh.setEnabled(self.laser is None and not self._busy)  # same for Refresh
        self.btn_fire.setEnabled(idle)  # FIRE only when idle
        self.btn_stop.setEnabled(connected)          # STOP is available in every state  # always when connected
        for w in (self.mode, self.voltage, self.delay):  # editors
            w.setEnabled(not connected or idle)  # editable when disconnected or idle
        self.rate.setEnabled((not connected or idle) and self.mode.currentData() is FireMode.CONTINUOUS)  # rate: also needs continuous mode
        dirty = connected and self.gui_params() != self.laser.params  # unsent edits?
        self.btn_apply.setEnabled(idle and dirty)  # Apply only when useful
        self.btn_defaults.setEnabled(not connected or idle)  # Restore only when editable
        self.param_note.setText(  # hint text
            "Unsaved changes — press Apply (or FIRE, which applies them first)." if dirty and idle else  # unsent edits
            "Parameters can only be changed while the laser is stopped." if connected and not idle else "")  # locked / nothing

        # monitoring
        if snap is None:  # nothing to show
            self.lcd.display("--")  # blank temperature
            self.spark.set_values([])  # empty graph
            for lab in self.wor_labels.values():  # every status label
                lab.setText("—")  # blank it
            for lab in self.il_labels.values():  # every interlock label
                set_prop(lab, "status", "unknown")  # grey it
            return  # done

        fresh = snap.telemetry_age is not None and snap.telemetry_age < 6  # telemetry recent enough?
        if fresh and snap.temperature is not None:  # valid temperature
            self.lcd.display(snap.temperature)  # show it
            stamp = time.monotonic() - snap.telemetry_age  # time of the sample
            if stamp - self._last_tel > 0.5:  # a new sample, not the same one again
                self._last_tel = stamp  # remember it
                self._temps.append(snap.temperature)  # add to history
                self.spark.set_values(self._temps)  # redraw graph
        else:  # stale or missing
            self.lcd.display("--")  # blank temperature
        for name, lab in self.il_labels.items():  # every interlock indicator
            if fresh and snap.interlocks is not None:  # data is valid
                set_prop(lab, "status", "error" if snap.interlocks.get(name) else "ok")  # red or green
            else:  # no valid data
                set_prop(lab, "status", "unknown")  # grey
        wor_ok = snap.wor is not None and snap.wor_age is not None and snap.wor_age < 3  # status recent enough?
        desc = snap.wor.describe() if wor_ok else {}  # text per field
        for name, lab in self.wor_labels.items():  # every status label
            lab.setText(desc.get(name, "—"))  # show text or dash
        set_prop(self.wor_labels["Interlock"], "status",  # colour the interlock field
                 "error" if desc.get("Interlock") == "FAIL" else "ok" if desc else "unknown")  # red / green / grey

        # driver log
        while True:  # drain the event queue
            try:  # queue may be empty
                _t, level, msg = laser.events.get_nowait()  # next event
            except Exception:                         # queue.Empty  # nothing left
                break  # stop draining
            self.log(level, msg)  # show it

    # ----------------------------------------------------------------------- closing
    def closeEvent(self, event):
        """Window close handler: stop the laser and disconnect first, then really close.
        If the laser is connected the first close request is ignored and a safe disconnect starts.
        """
        if self.laser is None or self._close_ok:  # nothing to stop, or already stopped
            event.accept()  # close now
            return  # done
        event.ignore()                               # stop the laser first, then close  # keep the window open
        if not self._closing:  # not already closing
            self._closing = True  # remember that we want to close
            self.disconnect_laser()  # stop and disconnect


# Qt style sheet (dark theme). Qt style sheets are CSS-like text, kept as one string; each rule
# sets colours/fonts for one widget type or object name (e.g. QLabel#banner[state="firing"]).
STYLE = """
QMainWindow, QScrollArea, QWidget { background-color:#151B23; color:#E5EAF0;
    font-family:'Segoe UI'; font-size:13px; }
QLabel { background:transparent; color:#E5EAF0; }
QLabel#mainTitle { font-size:25px; font-weight:bold; color:#FFFFFF; }
QLabel#subtitle { font-size:13px; color:#91A0B4; }
QLabel#panelTitle { font-size:15px; font-weight:bold; color:#FFFFFF; }
QLabel#mutedLabel { color:#9BA9BA; }
QLabel#value { font-weight:bold; }
QLabel#value[status="error"] { color:#FF6666; }
QLabel#value[status="ok"] { color:#56D6A0; }
QLabel#temperatureUnit { font-size:19px; font-weight:bold; color:#56D6A0; }
QLabel#pill { font-weight:bold; padding:6px 12px; border-radius:12px; background:#2A3544; }
QLabel#pill[status="off"] { color:#F5B65B; }
QLabel#pill[status="ok"] { color:#56D6A0; }
QLabel#pill[status="fault"] { color:#FF6666; }
QLabel#banner { font-size:22px; font-weight:bold; border-radius:12px; border:1px solid #354456;
    background:#202B38; color:#A5AFBD; }
QLabel#banner[state="idle"] { color:#56D6A0; border-color:#2D8966; }
QLabel#banner[state="firing"] { color:#FFFFFF; background:#B8561F; border-color:#E0733A; }
QLabel#banner[state="stopping"] { color:#F5B65B; border-color:#F5B65B; }
QLabel#banner[state="fault"] { color:#FFFFFF; background:#943A43; border-color:#FF6666; }
QLabel[status="unknown"] { color:#A5AFBD; }
QLabel[status="ok"] { color:#56D6A0; }
QLabel[status="error"] { color:#FF6666; font-weight:bold; }
QFrame#panel { background-color:#202B38; border:1px solid #354456; border-radius:12px; }
QComboBox, QSpinBox, QDoubleSpinBox { background-color:#151E29; color:#FFFFFF;
    border:1px solid #45566B; border-radius:7px; padding:6px; min-height:22px; }
QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover { border:1px solid #5E8DB8; }
QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { color:#84909D; }
QComboBox QAbstractItemView { background-color:#202B38; color:white; selection-background-color:#345D82; }
QPushButton { background-color:#344255; color:white; border:1px solid #4A5D72;
    border-radius:8px; padding:9px; font-weight:bold; }
QPushButton:hover { background-color:#455A72; }
QPushButton:pressed { background-color:#263547; }
QPushButton:disabled { background-color:#303944; color:#84909D; border-color:#46515E; }
QPushButton#connectButton { background-color:#226B50; border-color:#338B68; font-size:14px; }
QPushButton#connectButton:hover { background-color:#2D8966; }
QPushButton#connectButton[connected="true"] { background-color:#943A43; border-color:#B84C56; }
QPushButton#fireButton { background-color:#247A52; border-color:#39996B; font-size:16px; }
QPushButton#fireButton:disabled { background-color:#303944; }
QPushButton#stopButton { background-color:#B0303C; border-color:#E0525E; font-size:16px; }
QPushButton#stopButton:hover { background-color:#CC3E4B; }
QPushButton#stopButton:disabled { background-color:#303944; }
QLCDNumber { background-color:#111923; color:#56D6A0; border:1px solid #34485C; border-radius:8px; }
QPlainTextEdit { background-color:#111923; color:#A5AFBD; border:1px solid #34485C;
    border-radius:8px; font-family:Consolas,monospace; font-size:12px; }
"""


def main():
    """Program entry point: set up file logging, create the application and show the window.
    Exits with the Qt event loop's return code.
    """
    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bsl_control.log")  # log file next to this script, whatever the working directory is
    handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3)  # log file, 1 MB x 3 copies
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))  # line format
    logging.getLogger("bsl").addHandler(handler)  # attach to the driver logger
    logging.getLogger("bsl").setLevel(logging.INFO)  # log info and above

    if os.name == "nt":  # Windows only
        try:  # not critical
            import ctypes  # call the Windows API
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("BSL.LaserControl")  # own taskbar identity, so the taskbar shows our icon instead of Python's
        except Exception:  # noqa: BLE001 - cosmetic only
            pass  # ignore failures
    app = QApplication.instance() or QApplication(sys.argv)  # reuse or create the Qt application
    icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bsl.ico")  # icon file next to this script
    if os.path.exists(icon_path):  # only if the file is there
        app.setWindowIcon(QIcon(icon_path))  # window and taskbar icon
    win = MainWindow()  # build the window
    win.show()  # display it
    sys.exit(app.exec())  # run until closed


if __name__ == "__main__":  # only when run as a script
    main()  # start the program

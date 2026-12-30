# -*- coding: utf-8 -*-
"""
bsl_driver.py - driver for the Big Sky Laser (BSL) power supply over RS-232/485.

Protocol (Big Sky "Trouble Shooting Guide, BSS P/S", pp. 9-19):
  * ASCII, upper case, 9600 8N1, every command ends with CRLF
  * ">" prefix = every device on the chain, "$xxx" = device with serial number xxx
  * max command rate 20 Hz  -> this driver spaces commands >= 60 ms apart
  * answer = CRLF + 15 characters; "unknown char." / "overflow" / "not num." on errors

Design
  * ONE background thread (the "poller") owns all periodic traffic: it reads WOR
    every 0.5 s and cooling-group temperature + interlocks every 2 s.  It also does
    the auto re-arm.  (The old code had separate monitor and watchdog threads.)
  * All serial access goes through one lock, so commands from the GUI thread and
    from the poller can never interleave.
  * STOP has priority: it aborts a fire/apply in progress, closes the shutter,
    stops Q-switch and flashlamp and then *verifies* with WOR.
  * The GUI never touches the port; it reads immutable `Snapshot` objects and a
    queue of log events.

Everything that needs hardware can be tried with the simulator: BSLLaser.open("SIM").
"""
from __future__ import annotations

import dataclasses
import enum
import logging
import queue
import re
import threading
import time
from typing import Callable, Dict, Optional, Tuple

try:
    import serial
    from serial import SerialException
except ImportError:                      # lets the simulator / tests run without pyserial
    serial = None

    class SerialException(Exception):
        pass

log = logging.getLogger("bsl")

# --------------------------------------------------------------------------- limits
SIM_PORT = "SIM"
BAUDRATE = 9600
MIN_COMMAND_INTERVAL = 0.06     # s   (manual: 20 Hz max)
REPLY_TIMEOUT = 0.6             # s   to first byte
VOLTAGE_RANGE = (500, 1400)     # V   (manual: 500-1800, limited by factory Vmin/Vmax; kept as in your GUI)
VMO_THRESHOLD = 950             # V   above this the original code sent VMO instead of V
DELAY_RANGE = (100, 999)        # us  (manual p.15)
RATE_RANGE_HZ = (1.0, 30.0)     # Hz  (manual: 0.01-99.99; unit is specified at 28 Hz)
DEFAULT_PARAMS_VOLTAGE = 900
DEFAULT_PARAMS_DELAY = 140
DEFAULT_RATE_HZ = 10.0

# command used to program the Q-switch delay.  Your original code used "WMX"
# (upper limit of the delay).  The manual's command for the delay itself is "W".
QS_DELAY_COMMAND = "WMX"

INTERLOCK_NAMES = (
    "Low Water Flow", "Water Level", "Lamp Connector", "Auxiliary Connector",
    "External Interlock", "Switch Cover Cabinet",
    "Capacitor Load", "Simmer Initiation", "Water Temperature",
)

# words the laser answers with when an interlock refuses an activation (manual p.14)
_REFUSAL_WORDS = ("water", "level", "connector", "cabinet", "interlock", "tp cg")


# ------------------------------------------------------------------------ exceptions
class BSLError(Exception):
    """Base class."""


class BSLCommError(BSLError):
    """Serial port problem or no / garbled answer."""


class BSLProtocolError(BSLError):
    """The laser answered, but with an error or something unexpected."""


class BSLSafetyError(BSLError):
    """Operation refused for safety reasons (interlock, laser already firing...)."""


class BSLAborted(BSLError):
    """Operation cancelled because STOP was pressed."""


class BSLStopNotConfirmed(BSLError):
    """The laser did not confirm that it stopped."""


# ------------------------------------------------------------------------- data types
class FireMode(enum.Enum):
    CONTINUOUS = "continuous"       # internal flashlamp + internal Q-switch at the set rate
    EXTERNAL = "external"           # flashlamp + Q-switch follow external triggers (single shot)


class State(enum.Enum):
    DISCONNECTED = "Disconnected"
    IDLE = "Idle"
    FIRING = "Firing"
    STOPPING = "Stopping"


@dataclasses.dataclass(frozen=True)
class Params:
    fire_mode: FireMode = FireMode.CONTINUOUS
    voltage: int = DEFAULT_PARAMS_VOLTAGE
    qs_delay: int = DEFAULT_PARAMS_DELAY
    rep_rate_hz: float = DEFAULT_RATE_HZ

    @property
    def fl_mode(self) -> int:            # LPM: 0 internal, 1 external trigger
        return 0 if self.fire_mode is FireMode.CONTINUOUS else 1

    @property
    def qs_mode(self) -> int:            # QSM: 0 auto, 1 burst, 2 external
        return 0 if self.fire_mode is FireMode.CONTINUOUS else 2

    def validate(self) -> None:
        lo, hi = VOLTAGE_RANGE
        if not lo <= self.voltage <= hi:
            raise ValueError(f"voltage must be {lo}-{hi} V")
        lo, hi = DELAY_RANGE
        if not lo <= self.qs_delay <= hi:
            raise ValueError(f"Q-switch delay must be {lo}-{hi} us")
        lo, hi = RATE_RANGE_HZ
        if not lo <= self.rep_rate_hz <= hi:
            raise ValueError(f"repetition rate must be {lo}-{hi} Hz")


@dataclasses.dataclass(frozen=True)
class WorStatus:
    """Decoded answer to WOR ("I a F b S c Q d", manual p.11)."""
    interlock_fail: bool
    flash: int          # 0 stop 1 single 2 start (internal sync) | 4 stop 5 single 6 start (external sync)
    simmer: bool
    qs: int             # same coding as flash
    raw: str

    @property
    def flash_stopped(self) -> bool:
        return self.flash in (0, 4)

    @property
    def qs_stopped(self) -> bool:
        return self.qs in (0, 4)

    @property
    def lamp_active(self) -> bool:
        return not self.flash_stopped

    @property
    def dropped(self) -> bool:
        """Laser fell out of the armed state (same rule as the old watchdog: S0, F4 or Q4,
        plus F0).  Q0 is deliberately NOT a drop-out: the Q-switch waits QSW pulses after
        lamp start before it is enabled."""
        return (not self.simmer) or self.flash_stopped or self.qs == 4

    def describe(self) -> Dict[str, str]:
        def mode(code):
            kind = {0: "Stopped", 1: "Single", 2: "Running"}[code % 4]
            sync = "external" if code >= 4 else "internal"
            return f"{kind} ({sync} sync)"
        return {
            "Interlock": "FAIL" if self.interlock_fail else "OK",
            "Flashlamp": mode(self.flash),
            "Simmer": "On" if self.simmer else "Off",
            "Q-switch": mode(self.qs),
        }


@dataclasses.dataclass(frozen=True)
class Snapshot:
    state: State
    fault: Optional[str]
    wor: Optional[WorStatus]
    wor_age: Optional[float]
    temperature: Optional[int]
    interlocks: Optional[Dict[str, bool]]      # name -> True means FAULT
    telemetry_age: Optional[float]
    firing_seconds: Optional[float]
    device_id: str


# --------------------------------------------------------------------------- parsers
_WOR_RE = re.compile(r"I([01])F([012456])S([01])Q([012456])")


def _squash(text: str) -> str:
    return "".join(text.split()).upper()


def parse_wor(reply: str) -> WorStatus:
    s = _squash(reply)
    m = _WOR_RE.fullmatch(s)
    if not m:
        raise BSLProtocolError(f"Invalid WOR reply: {reply!r}")
    i, f, sm, q = m.groups()
    return WorStatus(i == "1", int(f), sm == "1", int(q), s)


def parse_interlock_bits(reply: str, prefix: str) -> str:
    s = _squash(reply)
    m = re.fullmatch(prefix + r"([01]{8})", s)
    if not m:
        raise BSLProtocolError(f"Invalid {prefix} reply: {reply!r}")
    return m.group(1)


def parse_temperature(reply: str) -> int:
    m = re.search(r"CG\s*(\d{1,3})", reply, re.I)
    if m:
        return int(m.group(1))
    if len(reply) >= 11 and reply[9:11].strip().isdigit():     # layout used by the old code
        return int(reply[9:11])
    raise BSLProtocolError(f"Invalid CG reply: {reply!r}")


def parse_number(reply: str) -> float:
    nums = re.findall(r"\d+(?:\.\d+)?", reply)
    if not nums:
        raise BSLProtocolError(f"No number in reply: {reply!r}")
    return float(nums[-1])


# --------------------------------------------------------------------------- transport
class Transport:
    """Serial link: framing, command spacing, error detection.  Thread-safe."""

    def __init__(self, port: str, address: str = ">", serial_factory: Optional[Callable] = None):
        self.port_name = port
        self.address = address
        self._factory = serial_factory
        self._port = None
        self._lock = threading.RLock()
        self._last_io = 0.0

    @property
    def is_open(self) -> bool:
        return self._port is not None and getattr(self._port, "is_open", False)

    def open(self) -> None:
        with self._lock:
            if self._port is not None:
                return
            try:
                if self._factory is not None:
                    self._port = self._factory()
                else:
                    if serial is None:
                        raise BSLCommError("pyserial is not installed (pip install pyserial)")
                    self._port = serial.Serial(
                        port=self.port_name, baudrate=BAUDRATE, bytesize=8, parity="N",
                        stopbits=1, timeout=0.03, write_timeout=1.0)
            except (SerialException, OSError) as e:
                self._port = None
                raise BSLCommError(f"Cannot open {self.port_name}: {e}") from e

    def close(self) -> None:
        with self._lock:
            port, self._port = self._port, None
            if port is not None:
                try:
                    port.close()
                except (SerialException, OSError):
                    pass

    def query(self, command: str, allow_empty: bool = False) -> str:
        """Send one command and return the reply text.  A silent laser raises BSLCommError
        (unless allow_empty, used only for the very first identify)."""
        with self._lock:
            port = self._port
            if port is None:
                raise BSLCommError("Port is not open")
            wait = MIN_COMMAND_INTERVAL - (time.monotonic() - self._last_io)
            if wait > 0:
                time.sleep(wait)
            try:
                port.reset_input_buffer()
                port.write(f"{self.address}{command}\r\n".encode("ascii"))
                port.flush()
                raw = self._read_reply(port)
            except (SerialException, OSError) as e:
                raise BSLCommError(f"Serial error: {e}") from e
            finally:
                self._last_io = time.monotonic()
        text = raw.decode("ascii", errors="replace").strip()
        log.debug("TX %-8s RX %r", command, text)
        if not text and not allow_empty:
            raise BSLCommError(f"No reply to {command!r}")
        low = text.lower()
        if "unknown" in low or "overflow" in low or "not num" in low:
            raise BSLProtocolError(f"Command {command!r} rejected: {text!r}")
        return text

    @staticmethod
    def _read_reply(port) -> bytes:
        buf = bytearray()
        deadline = time.monotonic() + REPLY_TIMEOUT
        while time.monotonic() < deadline:
            chunk = port.read(64)
            if chunk:
                buf += chunk
            elif buf:
                break                    # data arrived and the line went quiet -> done
        return bytes(buf)


# -------------------------------------------------------------------------- the laser
class BSLLaser:
    def __init__(self, transport: Transport, *, auto_rearm: bool = True, max_rearms: int = 3,
                 settle_time: float = 3.0, block_on_interlock: bool = True,
                 close_shutter_on_stop: bool = True,
                 wor_period: float = 0.5, telemetry_period: float = 2.0):
        self._tr = transport
        self.auto_rearm = auto_rearm
        self.max_rearms = max_rearms
        self.settle_time = settle_time
        self.block_on_interlock = block_on_interlock
        self.close_shutter_on_stop = close_shutter_on_stop
        self.wor_period = wor_period
        self.telemetry_period = telemetry_period

        self.events: "queue.Queue[Tuple[float, str, str]]" = queue.Queue()

        self._op_lock = threading.RLock()       # one high-level operation at a time
        self._abort = threading.Event()         # set by stop() to cancel fire()/apply_params()
        self._poll_stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._data_lock = threading.Lock()

        self._connected = False
        self._stopping = False
        self._want_firing = False
        self._stop_pending = False
        self._fault: Optional[str] = None
        self._wor: Optional[WorStatus] = None
        self._wor_time: Optional[float] = None
        self._temp: Optional[int] = None
        self._interlocks: Optional[Dict[str, bool]] = None
        self._tel_time: Optional[float] = None
        self._fire_t0: Optional[float] = None
        self._rearms: list = []
        self._drops = 0
        self._comm_fail = 0
        self._params = Params()
        self.device_id = ""

    # ----------------------------------------------------------------- construction
    @classmethod
    def open(cls, port: str, **kw) -> "BSLLaser":
        """Create a laser object for a COM port name, or for the simulator ("SIM")."""
        if port == SIM_PORT:
            from bsl_sim import SimSerial
            sim = SimSerial()
            tr = Transport(port, serial_factory=lambda: sim)
            obj = cls(tr, **kw)
            obj.sim = sim
            return obj
        return cls(Transport(port), **kw)

    # ------------------------------------------------------------------- logging
    def _log(self, level: str, msg: str) -> None:
        getattr(log, {"warn": "warning"}.get(level, level), log.info)(msg)
        self.events.put((time.time(), level, msg))

    # ------------------------------------------------------------------ low level
    def _q(self, command: str, allow_empty: bool = False) -> str:
        return self._tr.query(command, allow_empty)

    def _q_quiet(self, command: str) -> Optional[str]:
        """Used inside the stop sequence: never raises, so one bad command can't skip the rest."""
        try:
            return self._q(command)
        except BSLError as e:
            self._log("warn", f"{command}: {e}")
            return None

    def _read_wor(self) -> WorStatus:
        wor = parse_wor(self._q("WOR"))
        with self._data_lock:
            self._wor, self._wor_time = wor, time.monotonic()
        return wor

    def _checkpoint(self) -> None:
        if self._abort.is_set():
            raise BSLAborted("Cancelled by STOP")

    def _require_connected(self) -> None:
        if not self._connected:
            raise BSLCommError("Not connected")

    # ------------------------------------------------------------ connect / disconnect
    def connect(self) -> str:
        """Open the port, identify the device, start the poller.  Returns the device id."""
        self._tr.open()
        try:
            reply = self._identify()
        except BaseException:
            self._tr.close()
            raise
        self.device_id = reply
        self._connected = True
        self._fault = None
        self._want_firing = self._stopping = self._stop_pending = False
        self._comm_fail = 0
        self._poll_stop.clear()
        try:
            wor = self._read_wor()
            if wor.lamp_active:
                self._log("warn", f"Laser is already active (WOR {wor.raw}). Press STOP if unintended.")
        except BSLError as e:
            self._log("warn", f"Initial status read failed: {e}")
        self._thread = threading.Thread(target=self._poll_loop, name="bsl-poller", daemon=True)
        self._thread.start()
        self._log("info", f"Connected to {reply!r} on {self._tr.port_name}")
        return reply

    def _identify(self) -> str:
        reply = self._q("X", allow_empty=True)
        if not reply:                         # echo may be switched off: enable it and retry
            self._q("ECH1", allow_empty=True)
            reply = self._q("X", allow_empty=True)
        if "SPECTRA" not in reply.upper():
            raise BSLProtocolError(f"Unexpected device id: {reply!r}" if reply
                                   else "No answer from the laser (check port / cable / RS-232 vs RS-485 switch)")
        return reply

    def disconnect(self, force: bool = False) -> None:
        """Stop the laser (verified), then close the port.  Raises BSLStopNotConfirmed
        and leaves the port open if the stop could not be confirmed, unless force=True."""
        if self._connected:
            ok = False
            try:
                ok = self.stop()
            except BSLError as e:
                self._log("error", f"Stop during disconnect failed: {e}")
            if not ok and not force:
                raise BSLStopNotConfirmed("Laser did not confirm it stopped; port left open")
        self._poll_stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)
        self._thread = None
        self._connected = False
        self._tr.close()
        with self._data_lock:
            self._wor = self._temp = self._interlocks = None
        self._log("info", "Disconnected")

    # -------------------------------------------------------------------- parameters
    @property
    def params(self) -> Params:
        return self._params

    def apply_params(self, p: Params) -> Dict[str, str]:
        """Program the laser.  Not allowed while firing.  Returns a read-back report."""
        p.validate()
        with self._op_lock:
            self._require_connected()
            self._checkpoint()
            if self.snapshot().state is not State.IDLE:
                raise BSLSafetyError("Stop the laser before changing parameters")
            steps = [("lamp trigger mode", f"LPM{p.fl_mode}"),
                     ("repetition rate", f"F{int(round(p.rep_rate_hz * 100))}"),
                     ("Q-switch mode", f"QSM{p.qs_mode}"),
                     ("voltage", (f"VMO{p.voltage}" if p.voltage > VMO_THRESHOLD else f"V{p.voltage}")),
                     ("Q-switch delay", f"{QS_DELAY_COMMAND}{p.qs_delay}")]
            for name, cmd in steps:
                self._checkpoint()
                try:
                    self._q(cmd)
                except BSLProtocolError as e:
                    raise BSLProtocolError(f"Setting {name} failed: {e}") from e
            self._params = p
            self._log("info", f"Parameters applied: {p.fire_mode.value}, {p.voltage} V, "
                              f"{p.qs_delay} us, {p.rep_rate_hz:g} Hz")
            return self._read_back(p)

    def _read_back(self, p: Params) -> Dict[str, str]:
        """Ask the laser what it actually stored; warn about mismatches."""
        report: Dict[str, str] = {}
        checks = [("lamp trigger mode", "LPM", p.fl_mode),
                  ("repetition rate", "F", p.rep_rate_hz),
                  ("Q-switch mode", "QSM", p.qs_mode)]
        if p.voltage <= VMO_THRESHOLD:
            checks.append(("voltage", "V", p.voltage))
        if QS_DELAY_COMMAND.upper() == "W":
            checks.append(("Q-switch delay", "W", p.qs_delay))
        for name, cmd, want in checks:
            try:
                got = parse_number(self._q(cmd))
            except BSLError as e:
                report[name] = f"read-back failed ({e})"
                continue
            report[name] = f"{got:g}"
            if abs(got - want) > 1e-6:
                self._log("warn", f"{name}: set {want:g} but laser reports {got:g}")
        return report

    # -------------------------------------------------------------------- fire / stop
    def fire(self) -> None:
        """Open shutter, start lamp + Q-switch, and verify that the laser really started."""
        with self._op_lock:
            self._require_connected()
            self._checkpoint()
            wor = self._read_wor()
            if wor.lamp_active:
                raise BSLSafetyError("Laser is already active")
            if self.block_on_interlock and wor.interlock_fail:
                raise BSLSafetyError("Interlock fault: " + (self._interlock_text() or "see Interlocks panel"))
            self._want_firing = True
            self._fire_t0 = time.monotonic()
            self._rearms.clear()
            self._drops = 0
            self._fault = None
            try:
                self._arm()
                self._verify_started()
            except BSLAborted:
                raise                                     # stop() is cleaning up
            except BaseException:
                self._want_firing = False
                self._fire_t0 = None
                self._stop_sequence(1.0)                  # best effort: never leave half-armed
                raise
            self._log("info", "FIRING started")

    def _arm(self) -> None:
        for cmd in ("A", "R1", "PQ"):
            self._checkpoint()
            reply = self._q(cmd).lower()
            if any(w in reply for w in _REFUSAL_WORDS):
                raise BSLSafetyError(f"Laser refused '{cmd}': {reply.strip()}")
            if cmd == "R1" and reply and "open" not in reply:
                self._log("warn", f"Shutter reply unexpected: {reply!r}")

    def _verify_started(self, window: float = 5.0) -> None:
        deadline = time.monotonic() + window
        last = None
        while time.monotonic() < deadline:
            self._checkpoint()
            last = self._read_wor()
            if not last.dropped:
                return
            time.sleep(0.2)
        raise BSLSafetyError(f"Laser did not start (WOR {last.raw if last else '?'})")

    def stop(self, timeout: float = 3.0) -> bool:
        """STOP: cancel anything in progress, close shutter, stop Q-switch + lamp, verify.
        Returns True when WOR confirms both are stopped.  Always safe to call."""
        self._abort.set()
        self._want_firing = False
        with self._op_lock:
            self._abort.clear()
            self._stopping = True
            self._log("warn", "STOP requested")
            try:
                ok = self._stop_sequence(timeout)
            finally:
                self._stopping = False
                self._fire_t0 = None
            self._stop_pending = not ok
            if ok:
                if self._fault and self._fault != "Communication lost":
                    self._set_fault(None)
                self._log("info", "Stop confirmed by controller")
            else:
                self._set_fault("Stop NOT confirmed - check the laser!")
            return ok

    def _stop_sequence(self, timeout: float) -> bool:
        cmds = ["SQ"] + (["R0"] if self.close_shutter_on_stop else []) + ["S"]
        for _attempt in range(3):
            answered = 0
            for c in cmds:
                if self._q_quiet(c) is not None:
                    answered += 1
            deadline = time.monotonic() + timeout
            while True:
                try:
                    wor = self._read_wor()
                    answered += 1
                    if wor.flash_stopped and wor.qs_stopped:
                        return True
                except BSLError as e:
                    self._log("warn", f"WOR after stop: {e}")
                    if isinstance(e, BSLCommError):
                        break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
            if answered == 0:                 # link is dead - don't spend 9 s retrying
                return False
        return False

    # -------------------------------------------------------------------- snapshot
    def _set_fault(self, text: Optional[str]) -> None:
        if text != self._fault:
            self._fault = text
            if text:
                self._log("error", text)

    def _interlock_text(self) -> str:
        with self._data_lock:
            faults = [n for n, bad in (self._interlocks or {}).items() if bad]
        return ", ".join(faults)

    def snapshot(self) -> Snapshot:
        now = time.monotonic()
        with self._data_lock:
            wor, wt = self._wor, self._wor_time
            if not self._connected:
                state = State.DISCONNECTED
            elif self._stopping:
                state = State.STOPPING
            elif self._want_firing or (wor is not None and wor.lamp_active):
                state = State.FIRING
            else:
                state = State.IDLE
            return Snapshot(
                state=state, fault=self._fault, wor=wor,
                wor_age=None if wt is None else now - wt,
                temperature=self._temp,
                interlocks=None if self._interlocks is None else dict(self._interlocks),
                telemetry_age=None if self._tel_time is None else now - self._tel_time,
                firing_seconds=None if self._fire_t0 is None else now - self._fire_t0,
                device_id=self.device_id)

    # ---------------------------------------------------------------------- poller
    def _poll_loop(self) -> None:
        next_wor = next_tel = 0.0
        while not self._poll_stop.wait(0.05):
            now = time.monotonic()
            if self._stopping:
                continue
            if now >= next_wor:
                next_wor = now + (self.wor_period if self._comm_fail == 0 else 1.0)
                if not self._poll_wor():
                    continue
            if now >= next_tel and self._comm_fail == 0:
                next_tel = now + self.telemetry_period
                self._poll_telemetry()

    def _comm_failed(self, e: Exception) -> None:
        self._comm_fail += 1
        if self._comm_fail == 3:
            self._set_fault("Communication lost")
            with self._data_lock:
                self._wor = self._temp = self._interlocks = None
        log.debug("poll error: %s", e)

    def _comm_ok(self) -> None:
        if self._comm_fail >= 3:
            self._log("info", "Communication restored")
            if self._fault == "Communication lost":
                self._set_fault(None)
        self._comm_fail = 0

    def _poll_wor(self) -> bool:
        try:
            wor = self._read_wor()
        except (BSLCommError, BSLProtocolError) as e:
            self._comm_failed(e)
            return False
        self._comm_ok()
        self._supervise(wor)
        return True

    def _poll_telemetry(self) -> None:
        try:
            temp = parse_temperature(self._q("CG"))
            b1 = parse_interlock_bits(self._q("IF1"), "IF1")
            b2 = parse_interlock_bits(self._q("IF2"), "IF2")
        except (BSLCommError, BSLProtocolError) as e:
            self._comm_failed(e)
            return
        faults = {
            "Low Water Flow": b1[0] == "1", "Water Level": b1[2] == "1",
            "Lamp Connector": b1[3] == "1", "Auxiliary Connector": b1[4] == "1",
            "External Interlock": b1[5] == "1", "Switch Cover Cabinet": b1[6] == "1",
            "Capacitor Load": b2[2] == "1", "Simmer Initiation": b2[3] == "1",
            "Water Temperature": b2[5] == "1",
        }
        with self._data_lock:
            self._temp, self._interlocks, self._tel_time = temp, faults, time.monotonic()

    def _supervise(self, wor: WorStatus) -> None:
        """Runs after every WOR: retries an unconfirmed stop and handles drop-outs while firing."""
        if self._stop_pending and not self._stopping and self._op_lock.acquire(blocking=False):
            self._op_lock.release()
            self._log("warn", "Retrying unconfirmed stop")
            self.stop()
            return
        if not self._want_firing or self._stopping:
            return
        if time.monotonic() - (self._fire_t0 or 0) < self.settle_time:
            return
        if not wor.dropped:
            self._drops = 0
            return
        self._drops += 1
        if self._drops < 2:                       # require two consecutive bad reads
            return
        self._drops = 0
        if wor.interlock_fail:
            self._want_firing = False
            self._log("error", f"Interlock fault while firing ({self._interlock_text() or wor.raw}) - stopping")
            self.stop()
            self._set_fault("Interlock fault - firing stopped")
            return
        if not self.auto_rearm:
            self._want_firing = False
            self._set_fault(f"Laser dropped out (WOR {wor.raw})")
            self.stop()
            return
        now = time.monotonic()
        self._rearms = [t for t in self._rearms if now - t < 60]
        if len(self._rearms) >= self.max_rearms:
            self._want_firing = False
            self._log("error", f"Laser dropped out {self.max_rearms} times within 60 s - giving up")
            self.stop()
            self._set_fault("Laser keeps dropping out - firing stopped")
            return
        if not self._op_lock.acquire(blocking=False):
            return
        try:
            if not self._want_firing or self._stopping:
                return
            self._rearms.append(now)
            self._log("warn", f"Laser dropped state ({wor.raw}) - re-arming "
                              f"({len(self._rearms)}/{self.max_rearms})")
            try:
                self._arm()
                self._fire_t0 = time.monotonic()
            except BSLAborted:
                pass
            except BSLError as e:
                self._log("error", f"Re-arm failed: {e}")
        finally:
            self._op_lock.release()

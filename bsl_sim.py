# -*- coding: utf-8 -*-
"""
bsl_sim.py - software simulator of the Big Sky Laser power supply.

Behaves like a pyserial port (write / read / reset_input_buffer / close) and
speaks the ASCII protocol from the "Trouble Shooting Guide, BSS P/S"
(commands end with CRLF, answers are CRLF + 15 characters).

Use it to develop and test without a laser attached:
    from bsl_driver import BSLLaser
    laser = BSLLaser.open("SIM")

Fault injection (for tests / demos):
    sim.set_interlock("Low Water Flow", True)
    sim.drop_lamp()
    sim.mute(True)          # device stops answering (cable pulled)
"""
from __future__ import annotations

import re
import threading
import time

# index inside the IF1 / IF2 8-bit strings (see manual p.17)
IF1_BITS = {"Low Water Flow": 0, "Water Level": 2, "Lamp Connector": 3,
            "Auxiliary Connector": 4, "External Interlock": 5,
            "Switch Cover Cabinet": 6}
IF2_BITS = {"Capacitor Load": 2, "Simmer Initiation": 3, "Water Temperature": 5}


class SimSerial:
    def __init__(self, *args, timeout=0.03, **kwargs):
        self.timeout = timeout
        self.is_open = True
        self._lock = threading.RLock()
        self._rx = bytearray()
        self._txbuf = bytearray()
        self.muted = False
        self.log = []                    # every command received
        self.rate_violations = 0         # commands closer than 50 ms (manual: max 20 Hz)
        self._last_cmd_t = 0.0

        self.faults = {n: False for n in list(IF1_BITS) + list(IF2_BITS)}
        self.lamp = False
        self.qs = False
        self.simmer = False
        self.shutter_open = False
        self.voltage = 900
        self.vmo = 900
        self.freq = 1000        # 0.01 Hz units
        self.lpm = 0
        self.qsm = 0
        self.w = 140
        self.wmx = 350
        self.echo = True
        self._t0 = time.monotonic()

    # ------------------------------------------------------------ pyserial API
    @property
    def in_waiting(self):
        return len(self._rx)

    def write(self, data: bytes):
        self._check_open()
        with self._lock:
            self._txbuf += data
            while b"\n" in self._txbuf:
                line, _, rest = bytes(self._txbuf).partition(b"\n")
                self._txbuf = bytearray(rest)
                self._handle(line.decode("ascii", "replace").strip())
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        with self._lock:
            self._rx.clear()

    def read(self, n=1):
        self._check_open()
        with self._lock:
            if self._rx:
                chunk = bytes(self._rx[:n])
                del self._rx[:n]
                return chunk
        time.sleep(self.timeout)
        return b""

    def readall(self):
        with self._lock:
            chunk = bytes(self._rx)
            self._rx.clear()
            return chunk

    def close(self):
        self.is_open = False

    def _check_open(self):
        if not self.is_open:
            raise OSError("port closed")

    # ------------------------------------------------------- fault injection
    def set_interlock(self, name, value=True):
        self.faults[name] = bool(value)
        if value and self.lamp:
            self.drop_lamp()   # a real laser stops when an interlock trips

    def drop_lamp(self):
        self.lamp = self.qs = self.simmer = False

    def mute(self, value=True):
        self.muted = value

    # ------------------------------------------------------------- protocol
    def _reply(self, text):
        if self.muted or not self.echo:
            return
        self._rx += b"\r\n" + text.ljust(15)[:15].encode("ascii") + b"\r\n"

    def _any_interlock(self):
        return any(self.faults.values())

    def _wor(self):
        ext = self.lpm == 1
        if self.lamp:
            f = 6 if ext else 2
        else:
            f = 4 if ext else 0
        if self.qs:
            q = 6 if self.qsm == 2 else 2
        else:
            q = 4 if self.qsm == 2 else 0
        return f"I {int(self._any_interlock())} F {f} S {int(self.simmer)} Q {q}"

    def _bits(self, table):
        bits = ["0"] * 8
        for name, idx in table.items():
            if self.faults[name]:
                bits[idx] = "1"
        s = "".join(bits)
        return s[0:2] + " " + s[2:4] + " " + s[4:6] + " " + s[6:8]

    def _handle(self, line):
        if not self.muted:
            now = time.monotonic()
            if self._last_cmd_t and now - self._last_cmd_t < 0.045:
                self.rate_violations += 1
            self._last_cmd_t = now
        if line.startswith(">"):
            line = line[1:]
        elif line.startswith("$"):
            line = line[4:]
        cmd = line.strip().upper()
        self.log.append(cmd)
        if not cmd:
            return

        def num(prefix):
            m = re.fullmatch(prefix + r"(\d+)", cmd)
            return int(m.group(1)) if m else None

        if cmd == "X":
            self._reply("SPECTRA-SY 1.0")
        elif cmd == "ECH1":
            self.echo = True
            self._reply("echo on")
        elif cmd == "CG":
            temp = 24 + int((time.monotonic() - self._t0) / 20) % 3 + (3 if self.lamp else 0)
            self._reply(f"temp. CG {temp:02d} d")
        elif cmd == "WOR":
            self._reply(self._wor())
        elif cmd == "IF1":
            self._reply("IF1 " + self._bits(IF1_BITS))
        elif cmd == "IF2":
            self._reply("IF2 " + self._bits(IF2_BITS))
        elif cmd == "A":
            if self._any_interlock():
                self._reply("water flow")
            else:
                self.lamp = True
                self.simmer = True
                self._reply("fire auto" if self.lpm == 0 else "fire ext")
        elif cmd == "M":
            self.simmer = True
            self._reply("simmer")
        elif cmd == "S":
            self.lamp = self.qs = self.simmer = False
            self._reply("standby")
        elif cmd == "PQ":
            if self.lamp:
                self.qs = True
            self._reply("fire auto" if self.lpm == 0 else "fire ext")
        elif cmd == "OQ":
            self._reply("fire auto")
        elif cmd == "SQ":
            self.qs = False
            self._reply("fire auto")
        elif cmd == "R1":
            self.shutter_open = True
            self._reply("shutter opened")
        elif cmd == "R0":
            self.shutter_open = False
            self._reply("shutter closed")
        elif cmd == "R":
            self._reply("shutter opened" if self.shutter_open else "shutter closed")
        elif cmd == "V":
            self._reply(f"voltage  {self.voltage:4d} V")
        elif num("V") is not None:
            v = num("V")
            if 500 <= v <= 1800:
                self.voltage = v
                self._reply(f"voltage  {v:4d} V")
            else:
                self._reply("overflow char.")
        elif num("VMO") is not None:
            self.vmo = num("VMO")
            self._reply(f"voltage m {self.vmo:4d} V")
        elif cmd == "F":
            self._reply(f"freq.  {self.freq / 100:5.2f} Hz")
        elif num("F") is not None:
            v = num("F")
            if 1 <= v <= 9999:
                self.freq = v
                self._reply(f"freq.  {v / 100:5.2f} Hz")
            else:
                self._reply("overflow char.")
        elif cmd == "LPM":
            self._reply(f"LP synch. : {self.lpm}")
        elif num("LPM") is not None:
            v = num("LPM")
            if v in (0, 1):
                self.lpm = v
                self._reply(f"LP synch. : {v}")
            else:
                self._reply("overflow char.")
        elif cmd == "QSM":
            self._reply(f"QS mode : {self.qsm}")
        elif num("QSM") is not None:
            v = num("QSM")
            if v in (0, 1, 2):
                self.qsm = v
                self._reply(f"QS mode : {v}")
            else:
                self._reply("overflow char.")
        elif cmd == "W":
            self._reply(f"delay    {self.w:3d} uS")
        elif num("W") is not None:
            v = num("W")
            if 100 <= v <= 999:
                self.w = v
                self._reply(f"delay    {v:3d} uS")
            else:
                self._reply("overflow char.")
        elif num("WMX") is not None:
            v = num("WMX")
            if 100 <= v <= 999:
                self.wmx = v
                self._reply(f"dly QS M {v:3d} uS")
            else:
                self._reply("overflow char.")
        elif cmd == "SAV1":
            self._reply("Save config. 1")
        else:
            self._reply("unknown char.")

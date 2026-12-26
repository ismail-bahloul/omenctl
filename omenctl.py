#!/usr/bin/env python3
"""Omenctl -- tuning for HP OMEN laptops: power limits, clocks, fans. Fan
control is verified on one board and calibrated on the others; power profiles
are portable.

Subcommands:

    start | stop | restart | enable | disable   the fan daemon (stop = the EC
             takes the fans back; enable/disable = at boot, and now)
    watch    re-apply the stored mode when the firmware clobbers the limits
             (run by omenctl-watch.service).
    run      the daemon itself, as run by the systemd unit: owns both fan
             setpoints, 1 Hz, under the safety contract -- 255 on every exit
             path, watchdog.
    reset    alias of stop (`reset --raw`: only write the 255s; the unit's
             stop path and the wrapper use that).
    status   fans + power state: temps, setpoints, profile, limits (-w: live).
    doctor   read-only self-check: model, EC, SMU, dGPU, WiFi, units, fans.
    probe    read-only capability report: fan control, power, dGPU, WiFi.
    calibrate  find out how another OMEN/Victus drives its fans (read-only
             without --run), so the fan commands work there too.
    profile  apply a CPU/GPU power profile (ac|battery|perf|quiet|eco|auto|guard).
             The result is read back; a mismatch is retried once and exit 1.
    tune     set the watts, Tctl and clocks of a profile (profiles.json).
    boost    CPU boost on|off (persistent; off caps at the 3.2 GHz base clock).
    charge   stop charging at a level you choose (held by omenctl-watch).
    keyboard  keyboard light on|off|toggle.

Safety contract, from the measurements in docs/research/safety.md:

    * the setpoint bytes are a latch -- only an explicit 255 releases them to
      the EC, and a killed writer leaves them frozen (measured 2026-10-02);
    * therefore the unit's ExecStopPost ALWAYS runs `reset --raw`, and this daemon
      pings systemd's watchdog every tick. The fallback is the EC's own curve
      (255): steeper than ours -- ~50 % at 65 C -- so louder, never unsafe;
    * a failed EC read fails SAFE: both fans to 100 %;
    * when the EC's own sensors run hot, a fan HP would run faster than our curve
      is released to HP's curve until it cools (88D2 on Linux, see HpHandoff);
    * 5 consecutive failed writes to either fan trigger the stop path.

The curves live in FANS below (ported from nbfc's `my-nbfc` config). CPU
temperature = k10temp; GPU = EC 0x49 + --gpu-offset (NVML API reads ~3 C hotter
on driver 615; calibrated in the P0 load campaign).

EC traffic: every byte read through ec_sys is one ACPI-EC transaction (~170 us,
under the EC lock shared with the kernel's ACPI). The loop therefore reads only
the 4 setpoint/readback bytes + 3 temperatures (~1.3 ms/tick) instead of the whole
256-byte image (~44 ms/tick, measured 2026-10-03), through descriptors opened
once.
"""
import argparse
import contextlib
import ctypes
try:
    import fcntl
except ImportError:          # Windows: the named-mutex lock in omenwinrt is used
    fcntl = None
import glob
import json
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
try:
    import syslog
except ImportError:          # Windows: no syslog; it becomes a no-op
    class _NullSyslog:
        LOG_INFO, LOG_ERR = 6, 3
        def openlog(self, *a, **k): pass
        def syslog(self, *a, **k): pass
        def closelog(self, *a, **k): pass
    syslog = _NullSyslog()
import time

__version__ = "0.15.0"

IS_WIN = os.name == "nt"
if IS_WIN:
    import omenwinrt as winrt
# children of a console-less pythonw must not flash a console window
NO_WINDOW = {"creationflags": 0x08000000} if IS_WIN else {}   # CREATE_NO_WINDOW

ECIO = "/sys/kernel/debug/ec/ec0/io"
HWMON = "/sys/class/hwmon"
LOCK = "/run/omenctl.lock"      # held by the one running daemon: one writer only

CPU_TEMP, GPU_TEMP = 0x57, 0x49
SET_CPU, SET_GPU = 0x2C, 0x2D          # setpoints; readbacks sit at +2
RESET_VALUE = 255          # releases the latch back to the EC
CRITICAL_TEMP = 100.0      # both fans to 100 % at or above this (last-resort fail-safe)
PLAUSIBLE_TEMP = (1.0, 120.0)   # outside this an EC read came back garbled
FAN_OVERRIDE = "/run/omenctl/fans"   # manual speeds, "cpu=40" / "gpu=auto" lines
OVERRIDE_MIN = 0           # % -- manual speeds span the EC's full 0-100 range
FAN_KEYS = {"cpu": SET_CPU, "gpu": SET_GPU}
HP_CURVE_FLAG = "/run/omenctl/hp-curve"   # exists while a hot fan is on HP's curve
CURVE_FILE = os.environ.get("OMENCTL_CURVE_FILE", "/etc/omenctl/fans.json")

stop = False


def on_signal(_sig, _frm):
    global stop
    stop = True


def sd_notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.send(msg.encode())
    except OSError:
        pass


def hwmon_dir(name):
    for d in os.listdir(HWMON):
        try:
            with open("%s/%s/name" % (HWMON, d)) as f:
                if f.read().strip() == name:
                    return "%s/%s" % (HWMON, d)
        except OSError:
            continue
    return None


def cpu_temp_path():
    """The CPU package sensor: k10temp (AMD Tctl) or coretemp (Intel package)."""
    d = hwmon_dir("k10temp") or hwmon_dir("coretemp")
    return d + "/temp1_input" if d else None


def read_int(path):
    try:
        with open(path) as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def wifi_iface():
    """The first wireless netdev (``wlan0`` is not stable across machines)."""
    for path in sorted(glob.glob("/sys/class/net/*/wireless")):
        return os.path.basename(os.path.dirname(path))
    return None


def dgpu_pci():
    """The NVIDIA VGA/3D PCI function, by vendor and class (not by address)."""
    for dev in sorted(glob.glob("/sys/bus/pci/devices/*")):
        if (sysfs(dev + "/vendor") == "0x10de"
                and sysfs(dev + "/class") in ("0x030000", "0x030200")):
            return os.path.basename(dev)
    return None


def dgpu_driver():
    """The driver bound to the dGPU (nvidia, vfio-pci, ...), or None."""
    pci = dgpu_pci()
    if not pci:
        return None
    try:
        return os.path.basename(os.readlink("/sys/bus/pci/devices/%s/driver" % pci))
    except OSError:
        return None


def dgpu_state(pci=None):
    """'awake' or 'asleep' from the kernel's runtime PM, or None if unknown. The
    driver being bound says nothing about it. This file can be read at any time:
    unlike nvidia-smi, it never wakes the card."""
    pci = pci or dgpu_pci()
    if not pci:
        return None
    return {"active": "awake", "resuming": "awake",
            "suspended": "asleep", "suspending": "asleep"}.get(
                sysfs("/sys/bus/pci/devices/%s/power/runtime_status" % pci))


def dgpu_text(driver, state):
    """The dGPU in a few words: 'nvidia asleep', 'nvidia' (state unknown), 'none'."""
    return " ".join(x for x in (driver, state) if x) if driver else state or "none"


def power_supply(kind):
    """The power_supply device of a given type (Battery, Mains), or None."""
    for dev in sorted(glob.glob("/sys/class/power_supply/*")):
        if sysfs(dev + "/type") == kind:
            return dev
    return None


def wifi_ps_state(iface):
    """'on' / 'off' as reported by iw, or None if it cannot be read."""
    if not iface:
        return None
    try:
        out = subprocess.run(["iw", "dev", iface, "get", "power_save"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if "Power save: on" in out:
        return "on"
    if "Power save: off" in out:
        return "off"
    return None


# The fan curves. Each step is (up, down, speed %): move up to this step when
# temp >= up, back down past it when temp <= down (nbfc's hysteresis model).
# The 12 % first step with down=0 avoids the 0<->12 % yo-yo around 48-50 C and the fan never stops once spun up.
FANS = [
    {"name": "CPU fan", "write_reg": SET_CPU, "speed_max": 100,
     "thr": [(50, 0, 12), (60, 49, 16), (65, 58, 20), (69, 63, 24), (74, 67, 28),
             (79, 71, 35), (83, 76, 40), (87, 80, 50), (91, 85, 65), (94, 89, 80),
             (100, 92, 100)]},
    {"name": "GPU fan", "write_reg": SET_GPU, "speed_max": 100,
     "thr": [(50, 0, 12), (60, 49, 16), (65, 58, 22), (69, 63, 26), (74, 67, 28),
             (79, 71, 35), (83, 76, 45), (87, 80, 55), (91, 85, 65), (94, 89, 80),
             (100, 92, 100)]},
]

# The embedded defaults, before any /etc/omenctl/fans.json override. The TUI
# editor's `r` restores one of these.
DEFAULT_THR = [[tuple(x) for x in f["thr"]] for f in FANS]

# The perf-mode curves. Same up/down hysteresis thresholds as the defaults,
# duties shifted up from ~65 C on: perf raises the SMU limits to a 54 W
# sustained / 90 C Tctl envelope (PROFILES below), which the default curve
# only out-cools after the thermal limit is already reached (at 87 C it asks
# for just 50 %). These ask for 70 % at 83 C and 85 % at 87 C on the CPU fan,
# so in a sustained load the fans are already well up before Tctl is reached. The
# 69/74 C steps stay modest: light load (~7 W) hovers around 68-71 C there, and
# the 74 C step only lets go at 67 C. Only
# `perf` uses them; auto/quiet/eco keep the defaults above. A fans.json
# "perf" section overrides this preset (see load_curve_file).
PERF_DEFAULT_THR = [
    [(50, 0, 12), (60, 49, 18), (65, 58, 25), (69, 63, 28), (74, 67, 35),
     (79, 71, 55), (83, 76, 70), (87, 80, 85), (91, 85, 95), (94, 89, 100),
     (100, 92, 100)],
    [(50, 0, 12), (60, 49, 18), (65, 58, 28), (69, 63, 30), (74, 67, 35),
     (79, 71, 55), (83, 76, 65), (87, 80, 80), (91, 85, 92), (94, 89, 100),
     (100, 92, 100)],
]

# The perf curves in force: the preset, unless fans.json carries a "perf"
# section. Mutable so a reload (or the curve editor) can replace it in place.
PERF_THR = [[tuple(x) for x in thr] for thr in PERF_DEFAULT_THR]


def active_thr(fan, mode):
    """The curve `fan` (index into FANS) follows in `mode`: the perf curve in
    perf mode, the default curve otherwise."""
    return PERF_THR[fan] if mode == "perf" else FANS[fan]["thr"]


def coupled_demands(demands, mode):
    """Fan duties after coupling. The OMEN 15's main heatpipes are shared by
    the CPU and the GPU, so in perf (where the noise is accepted) every fan
    runs at the highest duty either curve asks for: the cooler fan's radiator
    then helps the hot die through the shared pipes. Coupling is on duties,
    not raw temperatures: each curve already encodes its own die's thresholds
    (and the GPU sensor's offset). Other modes keep the fans independent,
    which is what quiet/eco are for. Pure; the daemon applies manual speeds
    and the critical-temperature fail-safe after this."""
    if mode == "perf" and demands:
        return [max(demands)] * len(demands)
    return list(demands)


def overrides_read():
    """Manual fan speeds as {SET_CPU|SET_GPU: percent}; absent = follow the curve.
    A text file, not JSON: the daemon reads it every tick and must not pay for an
    import. Written by `omenctl fan` and the TUI (root only: /run/omenctl)."""
    out = {}
    try:
        with open(FAN_OVERRIDE) as f:
            for line in f:
                key, _, val = line.strip().partition("=")
                if key in FAN_KEYS and val.isdigit():
                    out[FAN_KEYS[key]] = max(OVERRIDE_MIN, min(100, int(val)))
    except OSError:
        pass
    return out


def overrides_write(manual):
    """`manual`: {"cpu": 40, "gpu": None}; None/absent = auto. Atomic replace."""
    os.makedirs(os.path.dirname(FAN_OVERRIDE), exist_ok=True)
    tmp = FAN_OVERRIDE + ".tmp"
    with open(tmp, "w") as f:
        for key in FAN_KEYS:
            v = manual.get(key)
            f.write("%s=%s\n" % (key, "auto" if v is None else int(v)))
    os.replace(tmp, FAN_OVERRIDE)


def initial_index(thr, speed):
    for i, t in enumerate(thr):
        if t[2] == speed:
            return i
    return min(range(len(thr)), key=lambda i: abs(thr[i][2] - speed))


def step(thr, temp, idx):
    """One tick of the hysteresis, from the threshold table alone."""
    while idx + 1 < len(thr) and temp >= thr[idx + 1][0]:
        idx += 1
    while idx > 0 and temp <= thr[idx][1]:
        idx -= 1
    return idx


HP_CPU_TEMP, HP_GPU_TEMP = 0x58, 0xB7      # what HP's fan curve reads for each die
HP_SETTLE = 15             # s -- a released fan has reached HP's speed by then


class HpHandoff:
    """When to let HP's own curve run a hot fan. Fed once per second.

    HP's curve (docs/research/safety.md) keeps running in the EC while we hold the
    setpoints, so a released fan goes straight to HP's level. It tops out near 74 %:
    it is worth using only where our curve asks for less, never as a replacement."""
    ENTER_CPU, LEAVE_CPU = 88, 83       # HP's direct jump, then its own way down
    ENTER_GPU, LEAVE_GPU = 83, 75       # above any reading so far, 10 C below HP's protection
    TICKS = 3                           # a one-second burst is not overheating

    def __init__(self):
        self.cpu = self.gpu = False
        self.cpu_hits = self.gpu_hits = 0
        self.speed = {}                 # setpoint register -> least % HP runs now
        self.released = {}              # setpoint register -> seconds on HP's curve
        self.refused = set()            # fans HP ran slower than we asked, until cool

    def update(self, cpu, gpu):
        """Take the EC's two temperatures. A dGPU that is off reads 0, so cold."""
        self.cpu_hits = self.cpu_hits + 1 if cpu >= self.ENTER_CPU else 0
        self.gpu_hits = self.gpu_hits + 1 if gpu >= self.ENTER_GPU else 0
        self.cpu = self.cpu_hits >= self.TICKS or (self.cpu and cpu >= self.LEAVE_CPU)
        self.gpu = self.gpu_hits >= self.TICKS or (self.gpu and gpu >= self.LEAVE_GPU)
        # percent of 5700 and 5500 rpm, rounded down; HP raises both fans together
        if self.gpu:
            self.speed = {SET_CPU: 73, SET_GPU: 72}
        elif self.cpu:
            self.speed = ({SET_CPU: 70, SET_GPU: 69} if cpu >= self.ENTER_CPU
                          else {SET_CPU: 59, SET_GPU: 56})
        else:
            self.speed = {}
            self.refused.clear()

    def target(self, reg, demand, readback):
        """RESET_VALUE to give fan `reg` to HP this second, else `demand`."""
        if reg in self.refused or self.speed.get(reg, 0) <= demand:
            self.released.pop(reg, None)
            return demand
        waited = self.released[reg] = self.released.get(reg, 0) + 1
        if waited > HP_SETTLE and readback < demand:
            # another BIOS may carry another curve: trust the measured speed only
            self.refused.add(reg)
            del self.released[reg]
            print("run: HP's curve gives 0x%02X only %d%%, keeping our %d%%"
                  % (reg, readback, demand), flush=True)
            return demand
        return RESET_VALUE


def hp_curve_flag(on):
    """Tell `status` and the TUI that released setpoints are ours on purpose."""
    with contextlib.suppress(OSError):
        if on:
            os.makedirs(os.path.dirname(HP_CURVE_FLAG), exist_ok=True)
            with open(HP_CURVE_FLAG, "w"):
                pass
        else:
            os.unlink(HP_CURVE_FLAG)


def fans_owned(regs):
    """Whether the daemon runs the fans, HP's curve in a hot spell included."""
    return regs[0] != RESET_VALUE or os.path.exists(HP_CURVE_FLAG)


class Rig:
    """The sensors and the EC, with descriptors held open across ticks."""

    def __init__(self, gpu_offset, writable=False):
        self.gpu_offset = gpu_offset
        self.hp = hwmon_dir("hp")
        self.k10_path = cpu_temp_path()
        self.ec_flags = os.O_RDWR if writable else os.O_RDONLY
        self.ec = self.k10 = None
        self.open()

    def open(self):
        self.close()
        self.ec = os.open(ECIO, self.ec_flags)
        if self.k10_path:
            try:
                self.k10 = os.open(self.k10_path, os.O_RDONLY)
            except OSError:
                self.k10 = None

    def close(self):
        for attr in ("ec", "k10"):
            fd = getattr(self, attr)
            if fd is not None:
                os.close(fd)
                setattr(self, attr, None)

    def ec_read(self, off, n=1):
        if self.ec is None:
            raise OSError("EC not open")
        return os.pread(self.ec, n, off)

    def ec_write(self, off, value):
        if self.ec is None:
            raise OSError("EC not open")
        os.pwrite(self.ec, bytes([value]), off)

    def cpu_temp(self):
        """The CPU's own sensor, or the EC's copy when hwmon has none."""
        if self.k10 is not None:
            try:
                return int(os.pread(self.k10, 16, 0)) / 1000.0
            except (OSError, ValueError):
                pass
        return float(self.ec_read(CPU_TEMP)[0])

    def temps(self):
        """-> (cpu C, gpu C, setpoint/readback block 0x2C..0x2F). Raises OSError."""
        cpu = self.cpu_temp()
        regs = self.ec_read(SET_CPU, 4)
        gpu = self.ec_read(GPU_TEMP)[0] + self.gpu_offset
        if len(regs) != 4:
            raise OSError("short EC read")
        return cpu, gpu, regs


# ------------------------------------------------------------ other boards --
# The 88D2 map above is measured. Other OMEN/Victus laptops share most of it, but
# two things change from board to board: which setpoint pair drives the fans
# (percent at 0x2C or rpm/100 at 0x34) and whether the EC wants manual mode on
# first. `omenctl calibrate` finds both on the machine itself and stores the
# answer; nothing is inferred from a board id. See docs/laptops.md.

OMCC, XFCD = 0x62, 0x63         # manual fan mode, and its countdown in seconds
MANUAL_ON, MANUAL_OFF = 0x06, 0x00
MANUAL_HOLD = 120               # s -- then the EC takes the fans back by itself
MANUAL_REFRESH = 20.0           # s -- how often the daemon renews the countdown
TACHO = 0xB0                    # two u16 LE, rpm: CPU fan then GPU fan
GPU_DIE = 0xB7                  # GPTM; reads 0 while the dGPU is powered down
SETPOINTS = {"percent": 0x2C, "rpm": 0x34}      # XSS (%) and SRP (rpm/100)
BOARD_FILE = "/etc/omenctl/board.json"          # what calibrate proved here
MAP_IN_USE = "/run/omenctl/map.json"            # what the running daemon drives
# The 2025 OMEN MAX lays its EC out differently, and writing these addresses there
# corrupts the controller (OmenCore issue #60, via Ohman). Never written, even
# by `reset --raw`.
BLOCKED_BOARDS = ("8D41", "8D42", "8D87", "8D88")


class FanMap:
    """How one board's fans are driven: the setpoint form, whether manual mode
    must be held, and the level (rpm/100) that stands for 100 %."""

    def __init__(self, form, manual, ceiling=100):
        self.form, self.manual, self.ceiling = form, manual, ceiling

    def __str__(self):
        base = SETPOINTS[self.form]
        return "0x%02X/0x%02X %s%s" % (
            base, base + 1, "in %" if self.form == "percent"
            else "in rpm/100, max %d" % self.ceiling,
            ", manual mode" if self.manual else "")

    def as_dict(self):
        return {"form": self.form, "manual": self.manual, "ceiling": self.ceiling}

    @classmethod
    def from_dict(cls, d):
        """Strict: these values end up in EC writes. ValueError if any is off."""
        if not isinstance(d, dict):
            raise ValueError("not a fan map")
        form, manual, ceiling = d.get("form"), d.get("manual"), d.get("ceiling")
        if (form not in SETPOINTS or not isinstance(manual, bool)
                or type(ceiling) is not int
                or not (ceiling == 100 if form == "percent" else 40 <= ceiling <= 65)):
            raise ValueError("not a fan map")
        return cls(form, manual, ceiling)


class MappedRig(Rig):
    """A Rig for a calibrated board. Callers keep addressing the fans the 88D2
    way (percent at SET_CPU / SET_GPU, 255 = released); this translates to the
    registers the board really uses, and refuses any other register."""

    READABLE = frozenset((CPU_TEMP, GPU_DIE, OMCC, XFCD, 0x2C, 0x2D, 0x2E, 0x2F,
                          0x34, 0x35, 0xB0, 0xB1, 0xB2, 0xB3))
    WRITABLE = frozenset((OMCC, XFCD, 0x2C, 0x2D, 0x34, 0x35))

    def __init__(self, fmap, writable=False):
        self.map = fmap
        self.base = SETPOINTS[fmap.form]
        self.sent = {}              # logical register -> (percent, byte written)
        self.held_at = None         # when the manual countdown was last renewed
        super().__init__(0.0, writable)

    def raw_read(self, off, n=1):
        if not self.READABLE.issuperset(range(off, off + n)):
            raise OSError("EC 0x%02X is not mapped on this board" % off)
        data = super().ec_read(off, n)
        if len(data) != n:
            raise OSError("short EC read")
        return data

    def raw_write(self, off, value):
        if off not in self.WRITABLE:
            raise OSError("EC 0x%02X is not writable on this board" % off)
        super().ec_write(off, value)

    def rpm(self):
        data = self.raw_read(TACHO, 4)
        return (int.from_bytes(data[:2], "little"), int.from_bytes(data[2:], "little"))

    def _decode(self, reg, value):
        if value == RESET_VALUE:
            return RESET_VALUE
        percent, byte = self.sent.get(reg, (None, None))
        if byte == value:           # several percents share one rpm/100 level
            return percent
        return min(100, round(100.0 * value / self.map.ceiling))

    def block(self):
        """The four bytes the 88D2 has at 0x2C..0x2F: setpoints, then readbacks."""
        if self.map.manual and self.raw_read(OMCC)[0] != MANUAL_ON:
            sets = [RESET_VALUE, RESET_VALUE]        # nobody holds the fans
        else:
            raw = self.raw_read(self.base, 2)
            sets = [self._decode(SET_CPU + i, raw[i]) for i in (0, 1)]
        if self.map.form == "percent":
            back = [min(100, v) for v in self.raw_read(0x2E, 2)]
        else:
            back = [min(100, round(v / float(self.map.ceiling))) for v in self.rpm()]
        return bytes(sets + back)

    def ec_read(self, off, n=1):
        if SET_CPU <= off and off + n <= SET_CPU + 4:
            return self.block()[off - SET_CPU:off - SET_CPU + n]
        return self.raw_read(off, n)

    def _hold(self):
        self.raw_write(XFCD, MANUAL_HOLD)
        self.held_at = time.monotonic()

    def ec_write(self, off, value):
        if off not in (SET_CPU, SET_GPU):
            raise OSError("EC 0x%02X is not a fan setpoint" % off)
        reg = self.base + off - SET_CPU
        if value == RESET_VALUE:
            self.raw_write(reg, RESET_VALUE)
            if self.map.manual:
                self.raw_write(OMCC, MANUAL_OFF)
            self.sent.clear()
            self.held_at = None
            return
        byte = max(0, min(self.map.ceiling, round(value * self.map.ceiling / 100.0)))
        if self.map.manual:
            # countdown first: manual mode must never be on without its timeout
            self._hold()
            self.raw_write(OMCC, MANUAL_ON)
        self.raw_write(reg, byte)
        self.sent[off] = (value, byte)

    def temps(self):
        if self.held_at is not None and time.monotonic() - self.held_at >= MANUAL_REFRESH:
            self._hold()
        cpu = self.cpu_temp()
        # a powered-down dGPU reads 0: its fan then follows the CPU
        gpu = float(self.raw_read(GPU_DIE)[0]) or cpu
        return cpu, gpu, self.block()


def board_calibration(board=None):
    """The FanMap `omenctl calibrate` proved on this machine, or None. It only
    counts for the exact board and BIOS it was measured on."""
    if IS_WIN:
        return None
    try:
        with open(BOARD_FILE) as f:
            data = json.load(f)
        if (data["board"] != (board or model_info()[1]) or data["bios"] != bios_version()
                or data["board"] in BLOCKED_BOARDS):
            return None
        return FanMap.from_dict(data["fans"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def open_rig(gpu_offset, writable=False):
    """The Rig for this machine: the measured 88D2 one, or a calibrated map."""
    fmap = None if model_verified() else board_calibration()
    return Rig(gpu_offset, writable=writable) if fmap is None \
        else MappedRig(fmap, writable=writable)


def open_release_rig():
    """The Rig whose latch `reset --raw` must release, or None when there is
    nothing of ours to release. In order: the map the daemon recorded before its
    first write (it outlives a deleted calibration), the measured board, the
    calibration. An unreadable DMI still gets the 255s: that is the emergency
    case. A board that is readable and is none of these was never driven by
    omenctl, so its EC is left alone."""
    board = model_info()[1]
    if board in BLOCKED_BOARDS:
        return None
    fmap = None
    if not IS_WIN:
        with contextlib.suppress(OSError, ValueError):
            with open(MAP_IN_USE) as f:
                fmap = FanMap.from_dict(json.load(f))
    if fmap is not None:
        return MappedRig(fmap, writable=True)
    if board and not model_supported()[0]:
        return None
    return open_rig(0, writable=True)


def record_map_in_use(rig):
    """Tell `reset --raw` which registers the daemon drives (see above)."""
    fmap = getattr(rig, "map", None)
    if fmap is None:
        with contextlib.suppress(OSError):
            os.unlink(MAP_IN_USE)
        return
    os.makedirs(os.path.dirname(MAP_IN_USE), exist_ok=True)
    with open(MAP_IN_USE, "w") as f:
        json.dump(fmap.as_dict(), f)


if IS_WIN:
    Rig = winrt.WinRig  # noqa: F811


def fan_temp(fan, cpu, gpu):
    return cpu if fan["write_reg"] == SET_CPU else gpu


def plausible_temps(cpu, gpu):
    """False when the EC handed back a garbled temperature. On Windows the ACPI
    driver polls the same chip every 3 s without taking the EC mutex, so one
    transaction can be corrupt (0 C, 144 C). Such a value must never reach the
    curve: above CRITICAL_TEMP it would pin both fans at 100 %."""
    low, high = PLAUSIBLE_TEMP
    return low <= cpu <= high and low <= gpu <= high


# --------------------------------------------------------------- fan curve --

def curve_error(thr):
    """Why `thr` is not a valid curve, or None. The rules keep the nbfc
    hysteresis shape: up strictly increases, down sits between the previous
    step's down and up, and duty never decreases with temperature."""
    if not thr:
        return "curve is empty"
    prev_up = prev_down = prev_duty = -1
    for i, row in enumerate(thr):
        try:
            up, down, duty = row
        except (TypeError, ValueError):
            return "step %d: bad row" % (i + 1)
        if not (0 <= down < up <= 120):
            return "step %d: need 0 <= down < up <= 120" % (i + 1)
        if up <= prev_up:
            return "step %d: up must increase" % (i + 1)
        if i and down < prev_down:
            return "step %d: down must not decrease" % (i + 1)
        if i and down > prev_up:
            return "step %d: down must stay below the previous up" % (i + 1)
        if not (0 <= duty <= 100):
            return "step %d: duty must be 0-100" % (i + 1)
        if duty < prev_duty:
            return "step %d: duty must not decrease" % (i + 1)
        prev_up, prev_down, prev_duty = up, down, duty
    return None


def curve_data():
    return {"version": 2,
            "cpu": [list(x) for x in FANS[0]["thr"]],
            "gpu": [list(x) for x in FANS[1]["thr"]],
            "perf": {"cpu": [list(x) for x in PERF_THR[0]],
                     "gpu": [list(x) for x in PERF_THR[1]]}}


def _parse_thr(rows):
    """One curve from JSON rows, or None when it is not a valid curve."""
    try:
        thr = [(int(a), int(b), int(c)) for a, b, c in rows]
    except (TypeError, ValueError):
        return None
    return None if curve_error(thr) else thr


def load_curve_file():
    """Apply /etc/omenctl/fans.json to FANS and PERF_THR.

    v1 files (top-level cpu/gpu only) still load: they become the default
    curves and the embedded perf preset stands. A v2 "perf" section replaces
    the preset. False on missing/invalid, leaving the curves in force alone.
    """
    try:
        with open(CURVE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("version", 1) not in (1, 2):
        return False
    try:
        curves = []
        for key in ("cpu", "gpu"):
            thr = _parse_thr(data[key])
            if thr is None:
                return False
            curves.append(thr)
        perf = [[tuple(x) for x in thr] for thr in PERF_DEFAULT_THR]
        if "perf" in data:
            perf = []
            for key in ("cpu", "gpu"):
                thr = _parse_thr(data["perf"][key])
                if thr is None:
                    return False
                perf.append(thr)
    except (KeyError, TypeError):
        return False
    for i, thr in enumerate(curves):
        FANS[i]["thr"] = thr
    PERF_THR[:] = perf
    return True


def save_curve_file():
    """Validate both curves (default and perf) and replace the file
    atomically. None on success."""
    for key, fan in zip(("cpu", "gpu"), FANS):
        err = curve_error(fan["thr"])
        if err:
            return "%s: %s" % (key, err)
    for key, thr in zip(("cpu", "gpu"), PERF_THR):
        err = curve_error(thr)
        if err:
            return "perf %s: %s" % (key, err)
    try:
        directory = os.path.dirname(CURVE_FILE)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = CURVE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(curve_data(), f, indent=2)
            f.write("\n")
        os.replace(tmp, CURVE_FILE)
    except OSError as e:
        return "cannot write %s: %s" % (CURVE_FILE, e)
    return None


def curve_mtime():
    try:
        return os.stat(CURVE_FILE).st_mtime_ns
    except OSError:
        return None


def curve_current_index(thr, temp):
    """The step the temperature falls in. The daemon's hysteresis state can
    differ by one; the editor labels this as the temperature step."""
    if temp is None:
        return None
    idx = 0
    for i, row in enumerate(thr):
        if temp >= row[0]:
            idx = i
    return idx


def curve_duty_at(thr, temp):
    """The duty the curve asks for at `temp` (up thresholds, no hysteresis)."""
    idx = curve_current_index(thr, temp)
    return thr[idx][2] if idx is not None and thr else 0


def curve_graph(thr, width=40, height=8, tmin=30, tmax=100):
    """Temperature -> duty area chart as `height` rows of `width` cells.

    The area under the curve is filled from the bottom in eighths of a cell,
    so 8 * height duty levels fit. Returns (rows, codes): `codes[y][x]` is the
    severity colour of that column's temperature, or None for the empty part.
    The curve editor paints the cells; this function stays pure and testable.
    """
    if not thr or width < 2 or height < 1 or tmax <= tmin:
        return [], []
    rows = [["·"] * width for _ in range(height)]
    codes = [[None] * width for _ in range(height)]
    for x in range(width):
        temp = tmin + (tmax - tmin) * x / (width - 1)
        duty = curve_duty_at(thr, temp)
        eighths = int(round(duty / 100.0 * height * 8))
        code = _temp_code(temp)
        for yb in range(height):                 # yb: rows from the bottom
            fill = max(0, min(8, eighths - yb * 8))
            if not fill:
                break
            y = height - 1 - yb
            rows[y][x] = "█" if fill == 8 else SPARK[fill - 1]
            codes[y][x] = code
    return rows, codes


# ---------------------------------------------------------------- commands --

def release_latch(rig):
    """Hand both fans back to the EC: write 255 (RESET_VALUE) to both
    setpoints and read both back. Every release path (reset, the daemon's
    clean stop, the Windows supervisor) goes through here, so the contract
    lives in one place. True only if both read back 255."""
    hp_curve_flag(False)
    ok = True
    for reg in (SET_CPU, SET_GPU):
        try:
            rig.ec_write(reg, RESET_VALUE)
            back = rig.ec_read(reg)[0]
        except OSError as e:
            print("reset: 0x%02X FAILED: %s" % (reg, e), flush=True)
            ok = False
            continue
        print("reset: 0x%02X -> %d (readback %d)" % (reg, RESET_VALUE, back), flush=True)
        ok = ok and back == RESET_VALUE
    return ok


def release_now():
    """Write the 255s once, on the registers this machine really uses."""
    try:
        rig = open_release_rig()
        if rig is None:
            print("reset: omenctl does not drive the fans of this board; "
                  "the EC was not touched")
            return 0
    except OSError as e:
        print("reset: cannot open EC: %s" % e)
        return 1
    ok = release_latch(rig)
    rig.close()
    return 0 if ok else 1


def cmd_reset(args):
    """Hand the fans to the EC. By hand this must STICK, so a running daemon is
    stopped first (it would rewrite the setpoints within a second); the unit's
    stop path and the wrapper use --raw, which only writes the 255s."""
    if IS_WIN:
        if not getattr(args, "raw", False) and daemon_running():
            if not winrt.stop_daemon():
                print("reset: could not stop the daemon; try `omenctl stop` first")
                return 1
        return release_now()
    if not getattr(args, "raw", False) and subprocess.run(
            ["systemctl", "is-active", "--quiet", "omenctl"]).returncode == 0:
        rc = subprocess.run(["systemctl", "stop", "omenctl"]).returncode
        print("stopped omenctl: fans are on the EC's own curve "
              "(systemctl start omenctl to take them back)")
        return rc
    return release_now()


SPARK = "▁▂▃▄▅▆▇█"
PARTIAL = " ▏▎▍▌▋▊▉"             # a cell filled in eighths, from the left


def _color(on):
    def paint(code, text):
        return "\033[%sm%s\033[0m" % (_ansi(code), text) if on else text
    return paint


# Semantic colours from the 256-colour cube (>= 16), so a terminal theme cannot
# remap them the way it remaps ANSI 30-37. The text markers (the `!` on a hot
# die, the TUI legend) carry the same meaning without colour.
GREEN, YELLOW, ORANGE, RED, BLUE, PURPLE = (
    "38;5;114", "38;5;221", "38;5;214", "38;5;203", "38;5;39", "38;5;111")
# Temperatures, coolest band first. A theme never changes these: on a blue wallpaper
# a hot die would be a pale lilac, and the reader should not have to learn that.
TEMP_CODES = (GREEN, YELLOW, ORANGE, RED)
# Text and card edges in the TUI, tinted by the Konsole scheme (None = just dim them).
MUTED = OUTLINE = None
# index -> the exact #rrggbb it stands for, for a terminal that can show true colour
THEME_EXACT = {}


def _lab(r, g, b):
    """sRGB 0-255 -> CIELAB, where a distance is close to a perceived difference."""
    def linear(v):
        v /= 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    def f(t):
        return t ** (1 / 3.0) if t > 0.008856 else 7.787 * t + 16 / 116.0
    r, g, b = linear(r), linear(g), linear(b)
    x = f((0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047)
    y = f(0.2126 * r + 0.7152 * g + 0.0722 * b)
    z = f((0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883)
    return 116 * y - 16, 500 * (x - y), 200 * (y - z)


def _xterm_rgb(i):
    """(r, g, b) of an xterm-256 index from 16 up: the colour cube, then the greys."""
    if i >= 232:
        return (8 + 10 * (i - 232),) * 3
    steps, n = (0, 95, 135, 175, 215, 255), i - 16
    return steps[n // 36], steps[n // 6 % 6], steps[n % 6]


def _hex_256(h):
    """Nearest-looking xterm-256 index (16-255) for a #rrggbb colour: plain RGB distance
    would trade a saturated accent for a grey-blue that merely has closer channels."""
    h = h.lstrip("#")
    want = _lab(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    best = (float("inf"), 16)
    for i in range(16, 256):
        d = sum((p - q) ** 2 for p, q in zip(want, _lab(*_xterm_rgb(i))))
        if d < best[0]:
            best = (d, i)
    return best[1]


def _theme_code(h):
    """A theme colour as a "38;5;N" code. N is its nearest 256-colour entry, or, when a
    different theme colour already took that entry, a number from 256 up: the TUI draws
    both exactly (THEME_EXACT), and _ansi() turns the code back into a real one."""
    index = _hex_256(h)
    while THEME_EXACT.get(index, h).lower() != h.lower():
        index = index + 1 if index >= 256 else 256
    THEME_EXACT[index] = h
    return "38;5;%d" % index


_INDEX_RE = re.compile(r"38;5;(\d+)")


def _code_index(code):
    """The colour index in a "38;5;N" code (bold may precede), or None."""
    m = _INDEX_RE.search(code or "")
    return int(m.group(1)) if m else None


def _ansi(code):
    """`code` as something a terminal understands (see _theme_code); bold may precede."""
    def real(m):
        index = int(m.group(1))
        return "38;5;%d" % (_hex_256(THEME_EXACT[index]) if index in THEME_EXACT and index >= 256
                            else index)
    return _INDEX_RE.sub(real, code)


def _mix_hex(a, b, t):
    """Blend two #rrggbb colours, t=0 -> a, t=1 -> b."""
    a, b = a.lstrip("#"), b.lstrip("#")
    av = [int(a[i:i + 2], 16) for i in (0, 2, 4)]
    bv = [int(b[i:i + 2], 16) for i in (0, 2, 4)]
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(av, bv))


def _hls(h):
    import colorsys
    return colorsys.rgb_to_hls(*[int(h.lstrip("#")[i:i + 2], 16) / 255.0 for i in (0, 2, 4)])


def _palette_ramp(colors, steps=4):
    """`steps` colours picked from the scheme itself, coolest first, hottest last: the
    palette sorted by how far its hue is from red, near-duplicates dropped. A wallpaper
    with warm colours gives a real green-to-red ramp; a blue one gives a blue-to-lilac
    ramp. None if the scheme has too few distinct colours."""
    def warmth(c):                       # 0 = red-orange, 180 = the coldest hue
        return abs(((_hls(c)[0] * 360 - 10 + 180) % 360) - 180)
    ramp = []
    for c in sorted(set(colors), key=warmth, reverse=True):
        lab = _lab(*[int(c.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)])
        if all(sum((x - y) ** 2 for x, y in zip(lab, o[1])) > 9 ** 2 for o in ramp):
            ramp.append((c, lab))
    if len(ramp) < steps:
        return None
    return [ramp[round(i * (len(ramp) - 1) / float(steps - 1))][0] for i in range(steps)]


def _user_home():
    home = os.path.expanduser("~")
    user = os.environ.get("SUDO_USER")
    if user:
        try:
            import pwd
            home = pwd.getpwnam(user).pw_dir
        except KeyError:
            pass
    return home


def _theme_path():
    """The KDE colour scheme Material You generated, or None."""
    env = os.environ.get("OMENCTL_THEME")
    if env:
        return None if env.lower() in ("none", "off", "0") else env
    home = _user_home()
    import configparser
    name = None
    try:
        c = configparser.ConfigParser()
        c.read(os.path.join(home, ".config", "kdeglobals"))
        if c.has_section("General") and c.has_option("General", "ColorScheme"):
            name = c.get("General", "ColorScheme")
    except (OSError, configparser.Error):
        pass
    candidates = []
    if name:
        candidates.append(os.path.join(home, ".local", "share", "color-schemes",
                                       name + ".colors"))
    candidates.append(os.path.join(home, ".local", "share", "color-schemes",
                                   "MaterialYouDark.colors"))
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _konsole_theme_path():
    """The Konsole scheme used by Zed/btop/kitty/prompt, or None."""
    env = os.environ.get("OMENCTL_KONSOLE_THEME")
    if env:
        return None if env.lower() in ("none", "off", "0") else env
    home = _user_home()
    for name in ("MaterialYou.colorscheme", "MaterialYouAlt.colorscheme"):
        path = os.path.join(home, ".local", "share", "konsole", name)
        if os.path.exists(path):
            return path
    return None


def _konsole_color(path, section):
    import configparser
    c = configparser.ConfigParser()
    try:
        c.read(path)
        raw = c.get(section, "Color", fallback=None)
    except (OSError, configparser.Error):
        return None
    if not raw:
        return None
    try:
        r, g, b = [int(x) for x in raw.split(",")]
    except ValueError:
        return None
    return "#%02x%02x%02x" % (r, g, b)


def load_theme():
    """Material You colours, from the Konsole scheme: the source Zed, btop, kitty and
    the prompt all derive from, regenerated on every wallpaper change.

    Temperatures stay green to red (TEMP_CODES). Every other good / warning colour is
    the scheme's own, ordered from its coolest hue to its hottest (_palette_ramp): on a
    blue wallpaper that runs blue to lilac. Without a Konsole scheme (or with too few
    colours in it), the semantic roles of the KDE scheme are used (Positive, Neutral,
    Negative).
    """
    global GREEN, YELLOW, ORANGE, RED, BLUE, PURPLE, MUTED, OUTLINE
    THEME_EXACT.clear()
    # taken first, so a theme colour that rounds to one of these gets its own number
    THEME_EXACT.update((i, "#%02x%02x%02x" % _xterm_rgb(i)) for i in map(_code_index, TEMP_CODES))

    path = _theme_path()
    if path:
        import configparser
        c = configparser.ConfigParser()
        try:
            c.read(path)
        except (OSError, configparser.Error):
            c = None
        if c is not None:
            def role(key):
                for section in ("Colors:View", "Colors:Button", "Colors:Window"):
                    if c.has_section(section) and c.has_option(section, key):
                        return c.get(section, key)
                return None

            pos = role("ForegroundPositive")
            neu = role("ForegroundNeutral")
            neg = role("ForegroundNegative")
            if pos:
                GREEN = _theme_code(pos)
            if neu:
                ORANGE = _theme_code(neu)
            if neg:
                RED = _theme_code(neg)
            if pos and neu:
                YELLOW = _theme_code(_mix_hex(pos, neu, 0.5))

    kpath = _konsole_theme_path()
    if kpath:
        accent = _konsole_color(kpath, "Color1") or _konsole_color(kpath, "Color1Intense")
        accent2 = _konsole_color(kpath, "Color3") or _konsole_color(kpath, "Color3Intense")
        if accent:
            BLUE = _theme_code(accent)
            hues = [_konsole_color(kpath, "Color%d%s" % (i, tone))
                    for i in range(1, 8) for tone in ("", "Intense")]
            ramp = _palette_ramp([h for h in hues if h])
            if ramp:
                GREEN, YELLOW, ORANGE, RED = [_theme_code(c) for c in ramp]
        if accent2:
            PURPLE = _theme_code(accent2)
        fg, bg = _konsole_color(kpath, "Foreground"), _konsole_color(kpath, "Background")
        if fg and bg:
            MUTED = _theme_code(_mix_hex(bg, fg, 0.6))
            OUTLINE = _theme_code(_mix_hex(bg, fg, 0.3))


def _temp_code(t):
    return TEMP_CODES[0 if t < 60 else 1 if t < 75 else 2 if t < 85 else 3]


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _vislen(text):
    """Display width of a painted string: ANSI escapes excluded."""
    return len(_ANSI_RE.sub("", text))


def _bar(frac, width, code, paint):
    """A gauge `width` cells wide, filled in eighths of a cell."""
    eighths = max(0, min(width * 8, round(frac * width * 8)))
    full, part = eighths // 8, eighths % 8
    fill = "█" * full + (PARTIAL[part] if part else "")
    return paint(code, fill) + paint("90", "░" * (width - len(fill)))


def _temp_gauge(temp, peak, width, paint):
    """Temperature on a 30-100 °C scale, each cell in the colour of the temperature
    it stands for; a tick marks `peak` while it is above the current reading."""
    def cells(t):
        return (max(30, min(100, t)) - 30) / 70.0 * width
    eighths = round(cells(temp) * 8)
    full, part = eighths // 8, eighths % 8
    tick = min(width - 1, int(cells(peak))) if peak > temp else -1
    out = []
    for x in range(width):
        code = _temp_code(30 + 70 * (x + 0.5) / width)
        if x < full:
            out.append(paint(code, "█"))
        elif x == full and part:
            out.append(paint(code, PARTIAL[part]))
        elif x == tick:
            out.append(paint("1;" + _temp_code(peak), "┃"))
        else:
            out.append(paint("90", "░"))
    return "".join(out)


def sysfs(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def pm_read(nbytes=0x44):
    """The head of the SMU PM table (one read, no SMU command), or None."""
    try:
        with open(PM_TABLE, "rb") as f:
            raw = f.read(nbytes)
    except OSError:
        return None
    return raw if len(raw) >= nbytes else None


PM_LIMITS = {"STAPM LIMIT": 0x00, "PPT LIMIT FAST": 0x08, "PPT LIMIT SLOW": 0x10,
             "PPT LIMIT APU": 0x18, "TDC LIMIT VDD": 0x20, "TDC LIMIT SOC": 0x28,
             "EDC LIMIT VDD": 0x30, "EDC LIMIT SOC": 0x38,
             "THM LIMIT CORE": 0x40}    # docs/research/power-limits.md
# Live twins: every limit is followed by its live reading, at +4.
PM_LIVE = {"STAPM VALUE": 0x04, "PPT VALUE FAST": 0x0C, "PPT VALUE SLOW": 0x14,
           "PPT VALUE APU": 0x1C, "TDC VALUE VDD": 0x24, "TDC VALUE SOC": 0x2C,
           "EDC VALUE VDD": 0x34, "EDC VALUE SOC": 0x3C, "THM VALUE CORE": 0x44}


def pm_limit_values():
    """The SMU power/thermal limits in effect, {name: float} ({} without
    ryzen_smu). Same table ryzenadj --info prints, without the fork.
    Windows has no ryzen_smu: there it IS ryzenadj --info (cached a few s)."""
    if IS_WIN:
        return win_pm_limit_values()
    raw = pm_read()
    if raw is None:
        return {}
    return {k: struct.unpack_from("<f", raw, o)[0] for k, o in PM_LIMITS.items()}


def pm_live_values():
    """The live twins of PM_LIMITS (current draw per limit), read-only.
    {} where there is no ryzen_smu PM table (Windows: not parsed)."""
    if IS_WIN:
        return {}
    raw = pm_read(0x48)
    if raw is None:
        return {}
    return {k: struct.unpack_from("<f", raw, o)[0] for k, o in PM_LIVE.items()}


RAPL = "/sys/class/powercap/intel-rapl:0/"     # package energy counter (Zen: same name)


class PkgPower:
    """CPU package watts from the RAPL energy counter, averaged over the time
    since the previous call -- what btop shows, with no ryzenadj spawn."""

    def __init__(self):
        self.wrap = read_int(RAPL + "max_energy_range_uj") or 0
        self.last = self._read()

    @staticmethod
    def _read():
        e = read_int(RAPL + "energy_uj")
        return None if e is None else (e, time.monotonic())

    def watts(self, settle=0.3):
        if self.last is None:
            return None
        if time.monotonic() - self.last[1] < 0.2:     # first call: take a short sample
            time.sleep(settle)
        now = self._read()
        if now is None:
            return None
        (e0, t0), (e1, t1) = self.last, now
        self.last = now
        if e1 < e0:
            e1 += self.wrap
        return (e1 - e0) / 1e6 / (t1 - t0) if t1 > t0 else None


def current_mode(p):
    """The user-facing profile in effect: auto | quiet | eco | perf."""
    return p["mode"]


def battery_extender(rig):
    """BIOS 'Adaptive Battery Extender' (SHEN, EC 0xC5 bit 7): True = capping the
    charge by lowering the reported full capacity. Read-only -- the EC re-asserts
    the bit within ~150 ms of any write (docs/research/battery.md)."""
    try:
        return bool(rig.ec_read(0xC5)[0] & 0x80)
    except (OSError, IndexError):
        return None


def power_state(ra, rig, pkg_w, extender=None):
    """Platform/power facts for `status`, from sysfs and the SMU PM table. `extender`
    is battery_extender(), read by the caller. There is no battery health here on
    purpose: that BIOS option lowers the reported full capacity, so full / design
    reads as wear the pack does not have (docs/research/battery.md)."""
    if IS_WIN:
        if pkg_w is None:
            pkg_w = win_pkg_watts()   # no RAPL on Windows: ryzenadj --info instead
        return winrt.power_state(ra, rig, pkg_w, extender, read_mode())
    cpu0 = "/sys/devices/system/cpu/cpu0/cpufreq/"
    gov = sysfs(cpu0 + "scaling_governor")
    fmax = read_int(cpu0 + "scaling_max_freq")
    ac = sysfs((power_supply("Mains") or "/sys/class/power_supply/ACAD") + "/online") == "1"
    drv = dgpu_driver()
    dpm = None
    for d in os.listdir("/sys/class/drm"):
        p = "/sys/class/drm/%s/device/" % d
        if os.path.exists(p + "pp_dpm_fclk"):
            dpm = sysfs(p + "power_dpm_force_performance_level")
            break
    bat = (power_supply("Battery") or "/sys/class/power_supply/BAT0") + "/"
    power_now = read_int(bat + "power_now")
    return {"gov": gov, "fmax": fmax, "boost": boost_state() == "1", "ac": ac,
            "mode": read_mode(),
            "dgpu": drv, "dgpu_state": dgpu_state(), "dpm": dpm, "ra": ra,
            "ra_live": pm_live_values(), "pkg_w": pkg_w,
            "bat_pct": read_int(bat + "capacity"),
            "bat_status": sysfs(bat + "status"),
            "bat_w": power_now / 1e6 if power_now else None,
            "bat_wh": (read_int(bat + "energy_now") or 0) / 1e6,
            "bat_extender": extender, "bat_limit": charge_limit(),
            "bat_cycles": read_int(bat + "cycle_count"),
            "profile": sysfs("/sys/firmware/acpi/platform_profile")}


def _section(title, width, paint):
    return (paint("90", "─ ") + paint("1;" + BLUE, title)
            + paint("90", " " + "─" * max(4, width - len(title) - 4)))


def _row(label, text, paint):
    return "  " + paint("90", "%-8s" % label) + text


def render_power(p, bar_w, paint, width):
    ra = p["ra"]
    lines = ["", _section("Power", width, paint)]
    if p["bat_w"] and p["bat_status"] == "Discharging":
        hours = p["bat_wh"] / p["bat_w"]
        # fixed 0-60 W reading scale: the machine has no system power limit
        lines.append(_row("system", "%s %s%s" % (
            _bar(p["bat_w"] / 60.0, bar_w, YELLOW, paint), paint("1", "%4.1f W" % p["bat_w"]),
            paint("90", "  ~%dh%02d left" % (hours, (hours % 1) * 60))), paint))
    pkg = p["pkg_w"]
    lim = ra.get("STAPM LIMIT")
    if pkg is not None and lim:
        lines.append(_row("cpu pkg", "%s %s%s" % (
            _bar(pkg / lim, bar_w, PURPLE, paint),
            paint("1", "%4.1f" % pkg), paint("90", " / %g W" % lim)), paint))
    ghz = "%.2f GHz" % (p["fmax"] / 1e6) if p["fmax"] else "?"
    boost = paint(GREEN, "boost on") if p["boost"] else paint(YELLOW, "boost off")
    lines.append(_row("cpu", "%s · max %s · %s" % (p["gov"], ghz, boost), paint))
    if ra:
        lines.append(_row("limits", paint("90", "slow %g W · fast %g W · apu %g W · tctl %g °C" % (
            ra.get("PPT LIMIT SLOW", 0), ra.get("PPT LIMIT FAST", 0),
            ra.get("PPT LIMIT APU", 0), ra.get("THM LIMIT CORE", 0))), paint))
    live = p.get("ra_live") or {}
    if live:
        lines.append(_row("live", paint("90", "slow %.1f · fast %.1f · apu %.1f · stapm %.1f W" % (
            live.get("PPT VALUE SLOW", 0), live.get("PPT VALUE FAST", 0),
            live.get("PPT VALUE APU", 0), live.get("STAPM VALUE", 0))), paint))
        for kind in ("TDC", "EDC"):     # one row each: both on one line pass 60 columns
            lines.append(_row(kind.lower(), paint("90", "vdd %.1f/%g · soc %.1f/%g A" % (
                live.get(kind + " VALUE VDD", 0), ra.get(kind + " LIMIT VDD", 0),
                live.get(kind + " VALUE SOC", 0), ra.get(kind + " LIMIT SOC", 0))), paint))
    d = dgpu_text(p["dgpu"], p["dgpu_state"])
    if p["dgpu_state"] == "asleep":
        d = paint(GREEN, d)
    lines.append(_row("gpu", "dGPU %s · iGPU dpm %s" % (d, p["dpm"] or "?"), paint))
    if p["bat_pct"] is not None:
        # on AC the sensor reads the power flowing INTO the battery (what btop/KDE
        # show), not what the machine draws -- the adapter reports nothing
        into_battery = (" · %.1f W into the battery" % p["bat_w"]
                        if p["bat_status"] == "Charging" and p["bat_w"] else "")
        lines += ["", _section("Battery", width, paint)]
        lines.append(_row("charge", "%s %s" % (paint("1", "%d%%" % p["bat_pct"]),
                                               paint("90", p["bat_status"] + into_battery)),
                          paint))
        if p["bat_cycles"]:
            lines.append(_row("cycles", "%d" % p["bat_cycles"], paint))
        if p.get("bat_limit"):
            lines.append(_row("stop at", paint("1", "%d%%" % p["bat_limit"])
                              + paint("90", " (omenctl charge)"), paint))
        if p["bat_extender"] is not None:
            lines.append(_row("limit", paint(YELLOW, "adaptive extender on (BIOS caps the charge)")
                              if p["bat_extender"] else paint("90", "adaptive extender off"),
                              paint))
    return lines


def render(fans, cpu, gpu, regs, rpms, hist, width, paint, gpu_offset, ec57, power, live,
           manual=None, fault=None):
    """One frame of `status`, as a list of lines, at most 78 columns wide."""
    width = max(40, min(width, 78)) - 2
    bar_w = max(8, min(24, width - 46))
    mode = current_mode(power).upper()
    src = "AC" if power["ac"] else "BATTERY"
    right = (paint("1;" + BLUE, mode) + paint("90", " · ")
             + paint(GREEN if power["ac"] else YELLOW, "●") + paint("1", " " + src))
    pad = max(1, width - _vislen(" Omenctl") - _vislen(right))
    lines = [paint("1", " Omenctl") + " " * pad + right, "", _section("Thermal", width, paint)]
    for f in fans:
        is_cpu = f["write_reg"] == SET_CPU
        temp = cpu if is_cpu else gpu
        setp = regs[f["write_reg"] - SET_CPU]
        label = "CPU" if is_cpu else "GPU"
        warn = "!" if temp >= 85 else " "
        head = "%s %s  " % (paint("1", label),
                            paint("1;" + _temp_code(temp), "%4.0f°C%s" % (temp, warn)))
        if setp == RESET_VALUE and fans_owned(regs):
            rpm = rpms[0 if is_cpu else 1]
            fan = paint(ORANGE, "HP curve (hot) %5s rpm" % (rpm if rpm is not None else "?"))
        elif setp == RESET_VALUE:
            fan = paint(ORANGE, "EC auto (not owned by omenctl)")
        else:
            rpm = rpms[0 if is_cpu else 1]
            fan = "%s %s %s" % (_bar(setp / f["speed_max"], bar_w, BLUE, paint),
                                paint("1", "%3d%%" % setp),
                                paint("90", "%5s rpm" % (rpm if rpm is not None else "?")))
        if manual and f["write_reg"] in manual and setp != RESET_VALUE:
            fan += paint(ORANGE, " manual")
        # the temperature gauge takes what is left after the fan gauge and the numbers
        room = width - (bar_w + 35)
        peak = max(hist[label][-PEAK_SAMPLES:], default=temp)
        gauge = _temp_gauge(temp, peak, room, paint) if room >= 8 else ""
        lines.append("  " + head + fan + (("  " + gauge) if gauge else ""))
    if fault:
        lines.append("  " + paint(RED, "%s stopped but should be turning" % stuck_fans(rpms)))
    lines += render_power(power, bar_w, paint, width)
    foot = "ec57=%d gpu=%d (+%g)" % (ec57, gpu - gpu_offset, gpu_offset)
    lines += ["", paint("90", "  " + (foot + " · Ctrl-C to quit" if live else foot))]
    return lines


def fan_service(verb):
    """start/stop the fan daemon quietly (the TUI's button). True on success."""
    if IS_WIN:
        script = os.path.abspath(__file__)
        return (winrt.stop_daemon() if verb == "stop"
                else winrt.start_daemon(sys.executable, script))
    return subprocess.run(["systemctl", verb, "omenctl"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def cmd_service(args):
    """start / stop / restart the fan daemon, and enable / disable it at boot
    (both also act now). `stop`/`disable` leave the fans on the EC's own curve
    (the stop path writes the 255s); `start`/`enable` take them back."""
    if IS_WIN:
        return winrt.cmd_service(args.cmd, sys.executable, os.path.abspath(__file__))
    argv = {"enable": ["enable", "--now"], "disable": ["disable", "--now"]}.get(
        args.cmd, [args.cmd])
    rc = subprocess.run(["systemctl"] + argv + ["omenctl"]).returncode
    if rc == 0:
        print({"start": "omenctl owns the fans",
               "restart": "restarted: omenctl owns the fans",
               "enable": "enabled at boot and started: omenctl owns the fans",
               "stop": "stopped: fans are on the EC's own curve "
                       "(omenctl start to take them back)",
               "disable": "disabled at boot and stopped: fans are on the EC's own "
                          "curve (omenctl enable to undo)"}[args.cmd])
    return rc


BATTERY_EVERY = 30.0        # s -- battery capacity and charge cap, read from the EC
HISTORY_SAMPLES = 1000      # enough for a chart across a very wide window
PEAK_SAMPLES = 120          # the "recent peak": 2 minutes at one sample a second


class Monitor:
    """Everything `status` shows, sampled once per call: the single source for the
    text view, the JSON output and the TUI."""

    def __init__(self, gpu_offset):
        self.rig = open_rig(gpu_offset)
        self.gpu_offset = getattr(self.rig, "gpu_offset", gpu_offset)
        self.pkg = PkgPower()
        self.hist = {"CPU": [], "GPU": []}
        self.extender, self.battery_at = None, None

    def sample(self, pkg_settle=0.3):
        rig = self.rig
        cpu, gpu, regs = rig.temps()
        for label, t in (("CPU", cpu), ("GPU", gpu)):
            self.hist[label] = (self.hist[label] + [t])[-HISTORY_SAMPLES:]
        if IS_WIN:
            rpms = winrt.rpms(rig)
        else:
            rpms = fan_rpms(rig)
        # 7 of the 13 EC bytes a sample would read, for values that barely ever change
        if self.battery_at is None or time.monotonic() - self.battery_at >= BATTERY_EVERY:
            self.extender = battery_extender(rig)
            self.battery_at = time.monotonic()
        return {"cpu": cpu, "gpu": gpu, "regs": regs, "rpms": rpms,
                "manual": overrides_read(), "fan_fault": fan_fault(rig),
                "ec57": rig.ec_read(CPU_TEMP)[0],
                "power": power_state(pm_limit_values(), rig, self.pkg.watts(settle=pkg_settle),
                                     self.extender)}

    def lines(self, d, width, paint, live):
        return render(FANS, d["cpu"], d["gpu"], d["regs"], d["rpms"], self.hist, width,
                      paint, self.gpu_offset, d["ec57"], d["power"], live, d["manual"],
                      d["fan_fault"])


def _power_json(p):
    return {"cpu_pkg_w": None if p["pkg_w"] is None else round(p["pkg_w"], 2),
            "governor": p["gov"], "max_mhz": p["fmax"] and p["fmax"] // 1000,
            "boost": p["boost"], "igpu_dpm": p["dpm"], "dgpu_driver": p["dgpu"],
            "dgpu_state": p["dgpu_state"],
            "limits": {k: round(v, 1) for k, v in p["ra"].items()},
            "limits_live": {k: round(v, 1) for k, v in (p.get("ra_live") or {}).items()}}


def _battery_json(p):
    return {"percent": p["bat_pct"], "status": p["bat_status"],
            "power_w": p["bat_w"], "cycles": p["bat_cycles"],
            "adaptive_extender": p["bat_extender"], "charge_limit": p.get("bat_limit")}


def state_json(d):
    """The sample as a plain dict, for `status --json` (and future GUIs)."""
    p, regs = d["power"], d["regs"]
    fans = {}
    for i, (name, temp) in enumerate((("cpu", d["cpu"]), ("gpu", d["gpu"]))):
        fans[name] = {"temp_c": round(temp, 1),
                      "fan_percent": None if regs[i] == RESET_VALUE else regs[i],
                      "fan_rpm": d["rpms"][i], "owned_by_omenctl": regs[i] != RESET_VALUE or fans_owned(regs),
                      "hp_curve": regs[i] == RESET_VALUE and fans_owned(regs),
                      "manual": d["manual"].get(SET_CPU if i == 0 else SET_GPU)}
    return {
        "mode": p["mode"], "source": "ac" if p["ac"] else "battery",
        "fans": fans, "fan_fault": d.get("fan_fault"),
        "power": _power_json(p),
        "battery": _battery_json(p)}


def daemon_running():
    """True if the fan daemon holds its lock (no process spawn)."""
    if IS_WIN:
        return winrt.lock_held()
    try:
        with open(LOCK, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False                      # we got it: nobody else has it
    except OSError:
        return True


def cmd_fan(args):
    """Manual fan speed. The value is applied as asked at any temperature; only
    the critical fail-safe (both fans 100 % at CRITICAL_TEMP) overrides it.
    Manual speeds are forgotten when the daemon restarts or on reboot."""
    manual = overrides_read()
    cur = {k: manual.get(r) for k, r in FAN_KEYS.items()}
    if args.fan is None:
        for k in FAN_KEYS:
            print("%s fan: %s" % (k, "auto (curve)" if cur[k] is None else "%d%% (manual)" % cur[k]))
        return 0
    if not daemon_running():
        print("omenctl is not running the fans: `omenctl start` first")
        return 1
    value = None if args.speed in (None, "auto") else args.speed
    if value is not None:
        if not value.isdigit() or not OVERRIDE_MIN <= int(value) <= 100:
            print("speed must be auto or %d-100 (%%)" % OVERRIDE_MIN)
            return 1
        value = int(value)
    for k in (FAN_KEYS if args.fan == "all" else (args.fan,)):
        cur[k] = value
    overrides_write(cur)
    print("%s fan: %s" % (args.fan, "auto (curve)" if value is None else
          "%d%% manual" % value))
    return 0


def status_degraded(args):
    """`status` on a board without a verified fan map: power and monitoring
    only. The fan section is omitted outright (its EC offsets were measured
    on 88D2 only) rather than filled with unverified bytes, and no Rig is
    constructed -- battery capacity/extender, which live at EC offsets,
    stay unknown. The thermal picture still comes from `doctor` (hwmon)."""
    import json

    pkg = PkgPower()

    def sample_power():
        return power_state(pm_limit_values(), None, pkg.watts(),
                           extender=None)

    if args.json:
        def as_json(p):
            return json.dumps({
                "mode": p["mode"], "source": "ac" if p["ac"] else "battery",
                "fans": {}, "power": _power_json(p), "battery": _battery_json(p)})
        if args.watch or args.log:
            return status_log(sample_power, lambda p, _stamp: as_json(p))
        print(as_json(sample_power()))
        return 0
    tty = sys.stdout.isatty()
    paint = _color(tty and "NO_COLOR" not in os.environ)
    if args.log or (args.watch and not tty):   # a pipe or a file gets lines, not redraws
        return status_log(lambda: {"power": sample_power()},
                          lambda d, stamp: log_line(d, paint, stamp))
    if args.watch:
        sys.stdout.write("\033[?1049h\033[?25l")        # alt screen, hide cursor
    try:
        while True:
            width = max(40, min(shutil.get_terminal_size((80, 24)).columns, 78)) - 2
            bar_w = max(8, min(24, width - 46))
            lines = [paint("1", " Omenctl status (power only: fan control is "
                                "not verified on this board)"),
                     paint("90", " run `sudo omenctl probe` for the capability report")]
            lines += render_power(sample_power(), bar_w, paint, width)
            if not args.watch:
                print("\n".join(lines))
                return 0
            sys.stdout.write("\033[H" + "".join(l + "\033[K\n" for l in lines)
                             + "\033[J")
            sys.stdout.flush()
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        if args.watch:
            sys.stdout.write("\033[?25h\033[?1049l")


def log_line(d, paint, clock):
    """One sample on one line, for `status --log` (and `status -w` into a pipe or a
    file). The columns keep their width, so a run read back lines up like a table.
    `d` is a Monitor sample; without "cpu" (a board with no verified fan map) the
    line holds the power part only."""
    parts = [paint("90", clock)]
    if "cpu" in d:
        for i, (name, temp) in enumerate((("CPU", d["cpu"]), ("GPU", d["gpu"]))):
            reg, rpm = d["regs"][i], d["rpms"][i]
            parts.append("%s %s %4s %4s rpm" % (
                paint("1", name),
                paint(_temp_code(temp), "%3.0f°C%s" % (temp, "!" if temp >= 85 else " ")),
                "auto" if reg == RESET_VALUE else "%d%%" % reg,
                "-" if rpm is None else rpm))
    p = d["power"]
    lim = p["ra"].get("STAPM LIMIT")
    parts.append("pkg %s%s" % (
        "   -" if p["pkg_w"] is None else paint("1", "%4.1f" % p["pkg_w"]),
        paint("90", "/%g W" % lim if lim else " W")))
    parts.append("%s %s" % (p["mode"], "ac" if p["ac"] else paint(YELLOW, "bat")))
    if p["bat_pct"] is not None:
        parts.append("bat %d%%" % p["bat_pct"])
    if d.get("fan_fault"):
        parts.append(paint(RED, "FAN STOPPED"))
    return "  ".join(parts)


def status_log(sample, line):
    """Print line(sample(), "HH:MM:SS") once a second until Ctrl-C, or until the reader
    goes away (`| head`). The next sample starts just after the next second, or at
    once when a slow one ran past it: every line has its own second, with no gap."""
    try:
        while True:
            start = time.time()
            print(line(sample(), time.strftime("%H:%M:%S", time.localtime(start))),
                  flush=True)
            time.sleep(max(0.0, int(start) + 1.02 - time.time()))
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        # the reader is gone: point stdout at nothing, so the exit flush stays quiet
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def cmd_status(args):
    import json
    import shutil                 # lazy: the fan daemon never needs these
    if not model_supported()[0]:
        return status_degraded(args)
    mon = Monitor(args.gpu_offset)
    if args.json:
        if args.watch or args.log:
            return status_log(mon.sample, lambda d, _stamp: json.dumps(state_json(d)))
        print(json.dumps(state_json(mon.sample())))
        return 0
    load_theme()
    tty = sys.stdout.isatty()
    paint = _color(tty and "NO_COLOR" not in os.environ)
    if args.log or (args.watch and not tty):   # a pipe or a file gets lines, not redraws
        return status_log(mon.sample,
                          lambda d, stamp: log_line(d, paint, stamp))
    if args.watch:
        sys.stdout.write("\033[?1049h\033[?25l")        # alt screen, hide cursor
    try:
        while True:
            width = shutil.get_terminal_size((80, 24)).columns
            lines = mon.lines(mon.sample(), width, paint, args.watch)
            if not args.watch:
                print("\n".join(lines))
                return 0
            sys.stdout.write("\033[H" + "".join(l + "\033[K\n" for l in lines)
                             + "\033[J")
            sys.stdout.flush()
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        if args.watch:
            sys.stdout.write("\033[?25h\033[?1049l")


# -------------------------------------------------------------------- tui --
# `omenctl tui`: a dashboard of its own (`status` keeps the plain render() layout).
# Hardware reads and slow actions run on a worker thread, so input never waits on
# them; the screen is only redrawn when something changed, and gauges ease towards
# new values at up to 30 frames per second, only for changes large enough to see.

def _attr_for(code, pairs, color=True):
    """ANSI-ish code ('1;36', '90', '38;5;208') -> curses attribute."""
    import curses
    attr, toks, i = 0, code.split(";"), 0
    while i < len(toks):
        t = toks[i]
        if t == "1":
            attr |= curses.A_BOLD
        elif t == "90":
            attr |= curses.A_DIM
        elif t == "38" and i + 2 < len(toks):
            if color:
                attr |= curses.color_pair(pairs.get(int(toks[i + 2]), pairs[3]))
            i += 2
        elif color and t.isdigit() and 31 <= int(t) <= 37:
            attr |= curses.color_pair(pairs[int(t) - 30])
        i += 1
    return attr


TUI_MODES = (("1", "auto"), ("2", "quiet"), ("3", "eco"), ("4", "perf"))


FAN_ROWS = (("cpu", "CPU", SET_CPU, 0), ("gpu", "GPU", SET_GPU, 1))
SAMPLE_EVERY = 1.0          # s -- hardware is read at this pace, off the UI thread
DRAG_WRITE_EVERY = 0.04     # s -- at most ~25 file writes/s while a fader is dragged
TUI_FRAME = 0.033           # s -- frame time while a gauge is moving
TUI_IDLE = 0.25             # s -- how often an idle UI looks for a new sample
TUI_GLIDE_FROM = 3.0        # °C or % -- smaller changes are drawn at once, not animated
TOAST_SECS = 5.0            # s -- how long a message stays on the status line


def use_direct_color():
    """Before curses starts: pick the terminal description that gives true colour, so
    the theme is drawn exactly and not as its nearest 256-colour entries. The semicolon
    form of konsole-direct is the one every true-colour terminal understands; under sudo
    COLORTERM is usually gone, but kitty still says who it is."""
    term = os.environ.get("TERM", "")
    if term == "xterm-kitty":
        direct = "kitty-direct"
    elif (os.environ.get("COLORTERM") in ("truecolor", "24bit")
          and term.split("-")[0] in ("xterm", "konsole")):
        direct = "konsole-direct"
    else:
        return
    for base in (os.path.expanduser("~/.terminfo"), "/etc/terminfo", "/usr/share/terminfo",
                 "/lib/terminfo", "/usr/lib/terminfo"):
        if os.path.exists(os.path.join(base, direct[0], direct)):
            os.environ["TERM"] = direct
            return


def init_pairs():
    """Initialise the curses colour pairs from the theme roles (load_theme first)."""
    import curses
    pairs = {}
    for n in range(1, 8):
        curses.init_pair(n, n, -1)
        pairs[n] = n
    if curses.COLORS >= 256:
        codes = {_code_index(c) for c in TEMP_CODES +
                 (GREEN, YELLOW, ORANGE, RED, BLUE, PURPLE, MUTED, OUTLINE)}
        for i, code in enumerate(sorted(c for c in codes if c is not None), start=8):
            if curses.COLORS > 256:
                # true colour: curses takes 0xRRGGBB here, so a palette number must be
                # converted too (114 as it is would be #000072, a near-black blue)
                exact = THEME_EXACT.get(code) or "%02x%02x%02x" % _xterm_rgb(code)
                curses.init_pair(i, int(exact.lstrip("#"), 16), -1)
                pairs[code] = i
            else:                                  # 256 colours: the nearest entry
                real = _hex_256(THEME_EXACT[code]) if code >= 256 else code
                if real < curses.COLORS:
                    curses.init_pair(i, real, -1)
                    pairs[code] = i
    return pairs


class TuiCanvas:
    """Curses set up for Omenctl, and what the TUI and the curve view draw with."""

    def __init__(self, stdscr):
        import curses
        self.win = stdscr
        if hasattr(curses, "set_escdelay"):   # ncurses; not every PDCurses build has it
            curses.set_escdelay(25)  # ms ncurses waits to tell Esc from an escape sequence
        curses.curs_set(0)
        curses.use_default_colors()
        load_theme()
        self.pairs = init_pairs()
        self.color = not os.environ.get("NO_COLOR")
        self.attrs = {}
        self.width = stdscr.getmaxyx()[1]
        self.theme_seen = self._theme_stamp()
        curses.mouseinterval(0)                   # raw press/release, no click synthesis
        curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED
                         | curses.BUTTON1_RELEASED | curses.REPORT_MOUSE_POSITION
                         | getattr(curses, "BUTTON4_PRESSED", 0)
                         | getattr(curses, "BUTTON5_PRESSED", 0))
        # ncurses only turns on mouse mode 1000 (press/release): a terminal then never
        # reports motion, so a drag would only show up on release. 1002 adds "motion
        # while a button is held"; the commands turn it off again on the way out.
        # Windows: PDCurses reads the console's own mouse events, which already carry
        # motion; asking the terminal for xterm mouse reports would bypass it.
        if not IS_WIN:
            sys.stdout.write("\x1b[?1002h")
            sys.stdout.flush()

    @staticmethod
    def _theme_stamp():
        try:
            return os.stat(_konsole_theme_path() or "").st_mtime
        except OSError:
            return None

    def follow_theme(self):
        """Take a new wallpaper's colours. Cheap: call it once per sample."""
        stamp = self._theme_stamp()
        if stamp != self.theme_seen:
            self.theme_seen = stamp
            load_theme()
            self.pairs = init_pairs()
            self.attrs.clear()

    def begin(self):
        """Start a frame. -> (height, width)."""
        self.win.erase()
        h, self.width = self.win.getmaxyx()
        return h, self.width

    def attr(self, code):
        if code not in self.attrs:
            themed = self.color and (MUTED if code == "90" else OUTLINE if code == "edge" else None)
            self.attrs[code] = _attr_for(themed or ("90" if code == "edge" else code),
                                         self.pairs, self.color)
        return self.attrs[code]

    def put(self, y, x, text, a=0):       # a too-small terminal must not crash us
        import curses
        try:
            self.win.addnstr(y, x, text, max(0, self.width - x), a)
        except curses.error:
            pass

    def segs(self, y, x, segs, room):
        """Draw [(code, text)], clipped to `room` cells, merging equal neighbours (a
        gauge is one addstr per colour, not one per cell). -> x after the text."""
        merged = []
        for code, text in segs:
            if merged and merged[-1][0] == code:
                merged[-1][1] += text
            else:
                merged.append([code, text])
        for code, text in merged:
            if room <= 0:
                break
            text = text[:room]
            self.put(y, x, text, self.attr(code))
            x += len(text)
            room -= len(text)
        return x

    def runs(self, y, x, row, codes):
        """Draw a row with one colour code per column, skipping blanks: one addstr per
        run of a colour."""
        start = None
        for c in range(len(row) + 1):
            inside = c < len(row) and row[c] != " "
            if start is not None and (not inside or codes[c] != codes[start]):
                self.put(y, x + start, row[start:c], self.attr(codes[start] or ""))
                start = None
            if inside and start is None:
                start = c

    def card(self, y, x, ch, cw, title, code=None, note=None):
        edge = self.attr("edge")
        self.put(y, x, "╭─ ", edge)
        self.put(y, x + 3, title, self.attr("1;" + (code or BLUE)))
        tx = x + 3 + len(title)
        if note:
            self.put(y, tx, " " + note[0], self.attr(note[1]))
            tx += len(note[0]) + 1
        self.put(y, tx, " " + "─" * max(0, x + cw - tx - 2) + "╮", edge)
        for yy in range(y + 1, y + ch - 1):
            self.put(yy, x, "│", edge)
            self.put(yy, x + cw - 1, "│", edge)
        self.put(y + ch - 1, x, "╰" + "─" * max(0, cw - 2) + "╯", edge)


class TuiFeed:
    """Reads the sensors and runs slow actions on one worker thread, one at a time,
    so a mode change never overlaps a read and the UI never waits for either."""

    def __init__(self, mon):
        import queue
        import threading
        self.mon = mon
        self.jobs = queue.Queue()
        self.empty = queue.Empty
        self.lock = threading.Lock()
        self.fresh = None             # (sample, jobs finished before it was read)
        self.notes = []
        self.submitted = self.finished = 0
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def submit(self, job):
        """Queue job() -> message; the returned ticket is passed by take() once a
        sample read after the job is available."""
        self.submitted += 1
        self.jobs.put(job)
        return self.submitted

    def take(self):
        """-> (newest unseen sample or None, tickets it covers, messages)."""
        with self.lock:
            fresh, self.fresh = self.fresh, None
            notes, self.notes = self.notes, []
        sample, done = fresh or (None, 0)
        return sample, done, notes

    def stop(self, timeout=10.0):
        """Let a running job finish: a mode change must not die half-applied."""
        self.jobs.put(None)
        self.thread.join(timeout)

    def _note(self, text):
        with self.lock:
            self.notes.append(text)

    def _run(self):
        next_read = time.monotonic() + SAMPLE_EVERY
        while True:
            try:
                job = self.jobs.get(timeout=max(0.0, next_read - time.monotonic()))
            except self.empty:
                job = False
            if job is None:
                return
            if job:
                try:
                    self._note(job())
                except (Exception, SystemExit) as e:   # keep the UI alive and say so
                    self._note("failed: %s" % e)
                self.finished += 1
            try:
                sample = self.mon.sample()
            except Exception as e:                     # keep showing the last values
                self._note("sensor read failed: %s" % e)
            else:
                with self.lock:
                    self.fresh = (sample, self.finished)
            next_read = time.monotonic() + SAMPLE_EVERY


def _ease(cur, target, dt, tau=0.12, snap=0.1):
    """One animation step of `cur` towards `target` (exponential, `tau` s)."""
    cur += (target - cur) * (1.0 - math.exp(-dt / tau))
    return target if abs(target - cur) < snap else cur


def _trend(hist):
    """'↗' / '↘' / '→' from the last 20 samples, '' with too few of them."""
    if len(hist) < 6:
        return ""
    recent, before = hist[-5:], hist[-20:-5]
    delta = sum(recent) / len(recent) - sum(before) / len(before)
    return "↗" if delta >= 1.5 else "↘" if delta <= -1.5 else "→"


def _temp_graph(hist, width, height, min_span=20):
    """A filled history chart, one column per sample, newest at the right. The scale
    uses round tens of °C and spans `min_span` at least, so it reads like an axis and
    does not jump with every sample.
    -> (rows of text, one colour code per column, scale top, scale bottom)."""
    if width < 1 or height < 1 or not hist:
        return [], [], 0, 0
    samples = hist[-width:]
    lo = int(min(samples) // 10 * 10)
    hi = int(-(-max(samples) // 10) * 10)
    hi = max(hi, lo + min_span)                  # headroom above: heat is what matters
    pad = width - len(samples)
    rows = [[" "] * width for _ in range(height)]
    for i, t in enumerate(samples):
        level = max(1, round((t - lo) / float(hi - lo) * height * 8))  # eighths of a cell
        for r in range(height):
            fill = min(8, max(0, level - (height - 1 - r) * 8))
            if fill:
                rows[r][pad + i] = SPARK[fill - 1]
    codes = [None] * pad + [_temp_code(t) for t in samples]
    return ["".join(r) for r in rows], codes, hi, lo


def _tui_power_rows(p):
    """The Power card, most useful row first: (label, gauge or None, [(code, text)]),
    where gauge = (animation key, fraction, colour code). Only what is worth watching:
    the governor, the TDC/EDC currents and the cycle count are in `status`."""
    ra, rows = p["ra"], []
    pkg, lim = p["pkg_w"], ra.get("STAPM LIMIT")
    if pkg is not None and lim:
        rows.append(("cpu", ("pkg", pkg / lim, PURPLE),
                     [("1", "%4.1f" % pkg), ("90", " / %g W" % lim)]))
    if p["bat_w"] and p["bat_status"] == "Discharging":
        hours = p["bat_wh"] / p["bat_w"]
        # fixed 0-60 W reading scale: the machine has no system power limit
        rows.append(("system", ("system", p["bat_w"] / 60.0, YELLOW),
                     [("1", "%4.1f W" % p["bat_w"]),
                      ("90", "  ~%dh%02d" % (hours, (hours % 1) * 60))]))
    ghz = "%.2f GHz" % (p["fmax"] / 1e6) if p["fmax"] else "?"
    rows.append(("clock", None, [("", "max %s · " % ghz),
                                 (GREEN, "boost on") if p["boost"] else (YELLOW, "boost off")]))
    gpu = [(GREEN if p["dgpu_state"] == "asleep" else "", dgpu_text(p["dgpu"], p["dgpu_state"]))]
    if p["dpm"] not in (None, "auto"):           # auto is the normal state: nothing to say
        gpu.append(("", " · iGPU %s" % p["dpm"]))
    rows.append(("gpu", None, gpu))
    return rows


def _tui_battery_rows(p):
    """The Battery card, same shape as _tui_power_rows(); empty without a battery."""
    pct = p["bat_pct"]
    if pct is None:
        return []
    code = GREEN if pct >= 30 else YELLOW if pct >= 15 else RED
    # on AC the sensor reads the power flowing INTO the battery (what btop/KDE show),
    # not what the machine draws -- the adapter reports nothing
    into = (" · %.1f W in" % p["bat_w"] if p["bat_status"] == "Charging" and p["bat_w"] else "")
    rows = [("charge", ("battery", pct / 100.0, code),
             [("1", "%3d%%" % pct), ("90", " %s%s" % (p["bat_status"] or "?", into))])]
    if p.get("bat_limit"):
        rows.append(("stop at", None, [("", "%d%%" % p["bat_limit"])]))
    if p["bat_extender"]:
        rows.append(("limit", None, [(YELLOW, "adaptive extender on")]))
    return rows


def _tui_plan(h, w, power_rows, battery_rows, debug=False):
    """What fits in an h x w window. The fan faders always stay; then the temperatures,
    then the Power/Battery rows, and all the height left goes to the charts: side by
    side on a wide window, stacked on a narrow one that is tall enough."""
    cols = 2 if w >= 72 else 1
    left = h - 4 - (1 if debug else 0) - 4        # header+gap, message+hint, Fans card
    base = 3 if cols == 2 else 4
    thermal = left >= base
    if thermal:
        left -= base
    want = max(power_rows, battery_rows) if cols == 2 else power_rows + battery_rows
    panel = max(0, min(want, left - 2))
    if panel:
        left -= panel + 2
    if cols == 2:
        graph = left if thermal and left >= 2 else 0
    else:                                         # two cards instead of a shared one: +2
        graph = (left - 2) // 2 if thermal and left >= 6 else 0
    return {"cols": cols, "thermal": thermal, "panel": panel, "graph": graph}


def tui_main(stdscr, args):
    import contextlib
    import curses
    import io
    canvas = TuiCanvas(stdscr)
    put, attr, card, segs_at = canvas.put, canvas.attr, canvas.card, canvas.segs
    wheel_up = getattr(curses, "BUTTON4_PRESSED", 0)
    wheel_down = getattr(curses, "BUTTON5_PRESSED", 0)
    # The RAPL power meter averages over 0.3 s on its first call; that is useful
    # for `status` but would leave the TUI blank. Draw something first, then take
    # the first sample without the settle (the next one, one second later, is
    # accurate).
    stdscr.erase()
    try:
        stdscr.addstr(0, 1, " Omenctl", curses.A_BOLD)
        stdscr.addstr(2, 2, "reading sensors…", curses.A_DIM)
    except curses.error:
        pass
    stdscr.refresh()
    mon = Monitor(args.gpu_offset)
    syslog.openlog("omenctl-profile")
    d = mon.sample(pkg_settle=0.0)
    d["manual"] = overrides_read()
    feed = TuiFeed(mon)

    msg, msg_until, sel, debug = "", 0.0, 0, False
    panels = (None, [], [])      # (sample, Power rows, Battery rows): rebuilt per sample
    drag = None                  # {"i": fan row, "val": %, "wrote": %, "t": s, "x0", "tw"}
    buttons = []                 # (y, x0, x1, action) of the frame on screen
    anim = {}                    # animation key -> value on screen
    moving = False               # some gauge has not reached its value yet
    editor = None                # the curve view, while it is open
    dirty = True
    last_frame = time.monotonic()
    frame_dt = 0.0
    pending_mode, pending_ticket = None, 0

    graphs = {}                  # (position, size) -> (history, its _temp_graph())
    gliding = set()              # animation keys on their way to a far-away value

    def say(text):
        nonlocal msg, msg_until
        msg, msg_until = text, time.monotonic() + TOAST_SECS

    def eased(key, target):
        """The value to draw this frame for `key`, which is heading to `target`."""
        nonlocal moving
        cur = anim.get(key, target)
        if key not in gliding and abs(target - cur) < TUI_GLIDE_FROM:
            anim[key] = target                 # sensor noise: not worth 10 frames
            return target
        gliding.add(key)
        value = _ease(cur, target, frame_dt)
        anim[key] = value
        if value == target:
            gliding.discard(key)
        else:
            moving = True
        return value

    def collect():
        """A paint() for _bar()/_temp_gauge() that records segments, -> (paint, segs)."""
        segs = []

        def paint(code, text):
            segs.append((code, text))
            return text
        return paint, segs

    def temp_row(y, x, room, name, temp, hist, gauge):
        """'48°C ↗ ███▏░░░░░ max 71°', optionally preceded by the sensor's name. No
        gauge above a chart, which shows the same thing; the peak then stays next to
        the temperature, away from the chart's scale."""
        peak = max(hist[-PEAK_SAMPLES:], default=temp)
        code = _temp_code(temp)
        if name:
            put(y, x, name, attr("1"))
            x += len(name) + 1
            room -= len(name) + 1
        put(y, x, "%3.0f°C" % temp, attr("1;" + code))
        put(y, x + 5, "!" if temp >= 85 else " ", attr("1;" + code))
        put(y, x + 6, _trend(hist) or " ", attr("90"))
        tail = "max %.0f°" % peak
        width = room - 8 - len(tail) - 1
        if not gauge:
            put(y, x + 9, tail, attr("90"))
        elif width >= 4:
            paint, segs = collect()
            shown = eased("temp%d,%d" % (y, x), temp)
            _temp_gauge(shown, shown, width, paint)
            segs_at(y, x + 8, segs, width)
            put(y, x + 8 + width + 1, tail, attr("90"))

    def graph(y, x, ch, room, hist):
        """The history under a temperature: its scale at the right, its time span
        in the bottom edge of the card."""
        width = room - 4
        key = (y, x, ch, room)
        if graphs.get(key, (None,))[0] is not hist:   # new samples replace the list
            graphs[key] = (hist, _temp_graph(hist, width, ch))
        rows, codes, top, bottom = graphs[key][1]
        for r, row in enumerate(rows):
            canvas.runs(y + r, x, row, codes)
        if rows:
            taken = set()
            for v in [top, bottom] + list(range(bottom + 10, top, 10)):   # ends first
                line = round((top - v) / float(top - bottom) * (ch - 1))
                if not taken & {line - 1, line, line + 1} or v in (top, bottom):
                    taken.add(line)
                    put(y + line, x + width + 1, "%d°" % v, attr("90"))
            span = "%d s" % (min(len(hist), width) * SAMPLE_EVERY)
            put(y + ch, x + 1, " %s ago " % span, attr("90"))
            put(y + ch, x + width - 4, " now ", attr("90"))

    def info_card(y, x, ch, cw, title, code, rows):
        card(y, x, ch, cw, title, code)
        for r, (label, gauge, segs) in enumerate(rows[:ch - 2]):
            yy, xx, room = y + 1 + r, x + 2, cw - 4
            put(yy, xx, "%-8s" % label, attr("90"))
            xx += 8
            room -= 8
            used = sum(len(t) for _c, t in segs)
            width = room - used - 1
            if gauge and width >= 6:
                paint, cells = collect()
                _bar(eased(gauge[0], max(0.0, min(1.0, gauge[1]))), width, gauge[2], paint)
                segs_at(yy, xx, cells, width)
                xx += width + 1
                room -= width + 1
            segs_at(yy, xx, segs, room)

    def fans_card(y, width):
        owned = fans_owned(d["regs"])
        card(y, 0, 4, width, "Fans", None,
             ("· %s stopped but should be turning" % stuck_fans(d["rpms"]), RED)
             if d.get("fan_fault") else None if owned else ("· EC auto, not owned by omenctl (f to take over)", ORANGE))
        for i, (_key, label, reg, ri) in enumerate(FAN_ROWS):
            yy = y + 1 + i
            manual_v = d["manual"].get(reg)
            dragged = drag is not None and drag["i"] == i
            if dragged:
                manual_v = drag["val"]
            # with the daemon stopped the EC decides: no speed of ours is in effect
            known = owned or dragged
            on_hp = owned and manual_v is None and d["regs"][ri] == RESET_VALUE
            value = (OVERRIDE_MIN if not known
                     else manual_v if manual_v is not None else speed_now(i))
            selected = i == sel
            put(yy, 2, "▸" if selected else " ", attr("1;" + BLUE))
            put(yy, 4, label, attr("1") if selected else (0 if owned else attr("90")))
            if on_hp:
                put(yy, 8, "● HP hot", attr(ORANGE))
            elif manual_v is None:
                put(yy, 8, "● auto", attr("" if owned else "90"))
            else:
                put(yy, 8, "○ manual", attr(ORANGE if owned else "90"))
            buttons.append((yy, 8, 16, ("auto_toggle", i)))
            tx = 18
            tw = max(10, width - tx - 18)
            # a dragged knob stays under the mouse; anything else glides to its value
            shown = value if dragged else eased("fan%d" % i, value)
            if dragged:
                anim["fan%d" % i] = value
            frac = max(0.0, min(1.0, (shown - OVERRIDE_MIN) / float(100 - OVERRIDE_MIN)))
            knob = round(frac * (tw - 1))
            live = owned and manual_v is not None
            fill = attr(("1;" + BLUE) if live else BLUE if owned else "90")
            put(yy, tx, "━" * knob, fill)
            put(yy, tx + knob, "●" if live else "○", fill)
            put(yy, tx + knob + 1, "─" * (tw - knob - 1), attr("90"))
            buttons.append((yy, tx, tx + tw, ("track", i, tx, tw)))
            put(yy, tx + tw + 2, "%3d%%" % value if known else "   -",
                attr("1") if owned else attr("90"))
            rpm = d["rpms"][ri]
            if tx + tw + 16 < width:             # a tiny window keeps the percentage
                put(yy, tx + tw + 7, "%5s rpm" % (rpm if rpm is not None else "?"), attr("90"))

    def header(w):
        put(0, 1, "Omenctl", attr("1"))
        owned = fans_owned(d["regs"])
        shown_mode = pending_mode or d["power"]["mode"]
        x = 10
        for k, m in TUI_MODES:
            label = " %s %s " % (k, m)
            if m == shown_mode:
                put(0, x, label, attr("1;" + BLUE) | curses.A_REVERSE)
            else:
                put(0, x, label, attr("90"))
            buttons.append((0, x, x + len(label), ("mode", m)))
            x += len(label) + 1
        label = " f %s " % ("stop fans" if owned else "start fans")
        src = "AC" if d["power"]["ac"] else "battery"
        right = w - 3 - len(src)
        if x + 2 + len(label) < w:
            bx = x + 2
            put(0, bx, label, attr("") if owned else attr(ORANGE) | curses.A_REVERSE)
            buttons.append((0, bx, bx + len(label), ("fans", owned)))
            if right > bx + len(label):
                put(0, right, "●", attr(GREEN if d["power"]["ac"] else YELLOW))
                put(0, right + 2, src, attr("1"))

    def draw():
        nonlocal moving, frame_dt, last_frame, panels
        now = time.monotonic()
        frame_dt, last_frame = min(0.05, now - last_frame), now
        moving = False
        buttons.clear()
        h, w = canvas.begin()
        if editor:
            editor.draw(canvas, h, w, d["cpu"], d["gpu"])
            if msg and not editor.msg and now < msg_until:   # e.g. a failed sensor read
                put(h - 2, 2, msg[:max(0, w - 3)], attr("1"))
            stdscr.refresh()
            return
        if panels[0] is not d:                 # the rows only change with a new sample
            panels = (d, _tui_power_rows(d["power"]), _tui_battery_rows(d["power"]))
        _d, power_rows, battery_rows = panels
        plan = _tui_plan(h, w, len(power_rows), len(battery_rows), debug)
        header(w)
        y = 2
        temps = (("CPU", d["cpu"]), ("GPU", d["gpu"]))
        if plan["thermal"] and (plan["cols"] == 2 or plan["graph"]):
            ch, left_w = 3 + plan["graph"], w // 2
            if plan["cols"] == 2:
                spots = ((y, 0, left_w), (y, left_w, w - left_w))
                y += ch
            else:
                spots = ((y, 0, w), (y + ch, 0, w))
                y += 2 * ch
            for (name, temp), (cy, x, cw) in zip(temps, spots):
                card(cy, x, ch, cw, name, _temp_code(temp))
                hist = mon.hist[name]
                # the card's title names the sensor
                temp_row(cy + 1, x + 2, cw - 4, None, temp, hist, not plan["graph"])
                if plan["graph"]:
                    graph(cy + 2, x + 2, plan["graph"], cw - 4, hist)
        elif plan["thermal"]:
            card(y, 0, 4, w, "Temperature")
            for r, (name, temp) in enumerate(temps):
                temp_row(y + 1 + r, 2, w - 4, name, temp, mon.hist[name], True)
            y += 4
        fans_card(y, w)
        y += 4
        if plan["panel"]:
            ch = plan["panel"] + 2
            if plan["cols"] == 1 or not battery_rows:
                rows = power_rows[:1] + battery_rows[:1] + power_rows[1:] + battery_rows[1:]
                info_card(y, 0, ch, w, "Power", PURPLE, rows)
            else:
                left_w = w // 2
                info_card(y, 0, ch, left_w, "Power", PURPLE, power_rows)
                info_card(y, left_w, ch, w - left_w, "Battery", GREEN, battery_rows)
        if debug:
            ra = d["power"]["ra"]
            put(h - 3, 2, "ec57=%d gpu=%d (+%g) · slow %g fast %g apu %g W tctl %g °C" % (
                d["ec57"], d["gpu"] - mon.gpu_offset, mon.gpu_offset, ra.get("PPT LIMIT SLOW", 0),
                ra.get("PPT LIMIT FAST", 0), ra.get("PPT LIMIT APU", 0),
                ra.get("THM LIMIT CORE", 0)), attr("90"))
        if msg and time.monotonic() < msg_until:
            put(h - 2, 2, msg[:max(0, w - 3)], attr("1"))
        put(h - 1, 2, "←→ speed · ↑↓ fan · a auto · c curve · q quit", attr("90"))
        stdscr.refresh()

    def pct(value):
        return max(OVERRIDE_MIN, min(100, int(value)))

    def speed_now(i):
        """Fan row i's speed: the manual one if set, else what the EC reports."""
        manual, ri = d["manual"].get(FAN_ROWS[i][2]), FAN_ROWS[i][3]
        if manual is not None:
            return manual
        # released: the setpoint says nothing, the readback next to it does
        return d["regs"][ri + 2] if d["regs"][ri] == RESET_VALUE else d["regs"][ri]

    def store(i, value):
        """Write fan row i's manual speed (None = auto); the daemon applies it."""
        cur = {k: d["manual"].get(r) for k, _l, r, _ri in FAN_ROWS}
        cur[FAN_ROWS[i][0]] = None if value is None else pct(value)
        overrides_write(cur)
        d["manual"] = overrides_read()

    def set_fan(i, value):
        if not fans_owned(d["regs"]):
            return "the fan daemon is stopped: press f to start it"
        store(i, value)
        return "%s fan: %s" % (FAN_ROWS[i][1],
                               "auto (curve)" if value is None else "%d%% manual" % pct(value))

    def pct_at(mx, x0, tw):
        return pct(round((mx - x0) / float(max(1, tw - 1)) * (100 - OVERRIDE_MIN)) + OVERRIDE_MIN)

    def nudge(i, delta):
        say(set_fan(i, speed_now(i) + delta))

    def run_action(action):
        nonlocal sel, pending_mode, pending_ticket
        if action[0] == "mode":
            mode = action[1]

            def apply_job():
                with contextlib.redirect_stdout(io.StringIO()):
                    set_mode(mode, Ops(False))
                return "mode: %s" % mode
            pending_mode, pending_ticket = mode, feed.submit(apply_job)
            say("mode: %s…" % mode)
        elif action[0] == "fans":
            verb = "stop" if action[1] else "start"

            def fans_job():
                if not fan_service(verb):
                    return "fans: %s failed (see omenctl doctor)" % verb
                return "fans: handed to the EC" if verb == "stop" else "fans: omenctl owns them"
            feed.submit(fans_job)
            say("fans: %s…" % ("stopping" if verb == "stop" else "starting"))
        elif action[0] == "auto_toggle":
            sel = action[1]
            auto = d["manual"].get(FAN_ROWS[sel][2]) is None   # auto -> manual at today's speed
            say(set_fan(sel, speed_now(sel) if auto else None))

    def mouse():
        nonlocal sel, drag
        try:
            _id, mx, my, _z, bstate = curses.getmouse()
        except curses.error:
            return
        if wheel_up and bstate & (wheel_up | wheel_down):    # wheel over a fader: +-1 %
            for (yy, _x0, _x1, act) in buttons:
                if act[0] == "track" and my == yy:
                    sel = act[1]
                    nudge(sel, 1 if bstate & wheel_up else -1)
        elif bstate & curses.REPORT_MOUSE_POSITION:          # motion
            if drag:
                drag["val"] = pct_at(mx, drag["x0"], drag["tw"])
                if (drag["val"] != drag["wrote"]
                        and time.monotonic() - drag["t"] >= DRAG_WRITE_EVERY):
                    store(drag["i"], drag["val"])
                    drag["wrote"], drag["t"] = drag["val"], time.monotonic()
        elif bstate & curses.BUTTON1_RELEASED:
            if drag:                       # the value under the release always lands
                drag["val"] = pct_at(mx, drag["x0"], drag["tw"])
                if drag["val"] != drag["wrote"]:
                    store(drag["i"], drag["val"])
                say("%s fan: %d%% manual" % (FAN_ROWS[drag["i"]][1], drag["val"]))
                drag = None
        elif drag:
            pass                                              # a stray press mid-drag
        elif bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
            for (yy, x0, x1, act) in list(buttons):
                if my == yy and x0 <= mx < x1:
                    if act[0] == "track" and fans_owned(d["regs"]):
                        sel = act[1]
                        val = pct_at(mx, act[2], act[3])
                        store(act[1], val)
                        drag = {"i": act[1], "val": val, "wrote": val,
                                "t": time.monotonic(), "x0": act[2], "tw": act[3]}
                        if bstate & curses.BUTTON1_CLICKED:   # no separate release
                            say("%s fan: %d%% manual" % (FAN_ROWS[act[1]][1], val))
                            drag = None
                    elif act[0] == "track":
                        say("the fan daemon is stopped: press f to start it")
                    else:
                        run_action(act)

    def handle(key):
        """One input event. -> True to quit."""
        nonlocal sel, debug, editor
        if editor:                          # the curve view has the keyboard while open
            if editor.handle(key):
                editor = None
            return False
        if key in (ord("q"), 27):
            return True
        if key == curses.KEY_RESIZE:
            graphs.clear()
        elif key in (ord("1"), ord("2"), ord("3"), ord("4")):
            run_action(("mode", TUI_MODES[key - ord("1")][1]))
        elif key == ord("f"):
            run_action(("fans", fans_owned(d["regs"])))
        elif key in (curses.KEY_UP, curses.KEY_DOWN, 9):
            sel = 1 - sel
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_PPAGE, curses.KEY_NPAGE):
            nudge(sel, {curses.KEY_LEFT: -1, curses.KEY_RIGHT: 1,
                        curses.KEY_PPAGE: 10, curses.KEY_NPAGE: -10}[key])
        elif key in (ord("a"), ord(" ")):
            run_action(("auto_toggle", sel))
        elif key == ord("c"):
            editor = CurveEditor(sel)
        elif key == ord("d"):
            debug = not debug
            say("debug: %s" % ("on" if debug else "off"))
        elif key == curses.KEY_MOUSE:
            mouse()
        return False

    feed.start()
    try:
        toast_up = False
        while True:
            sample, done, notes = feed.take()
            if sample is not None:
                canvas.follow_theme()
                sample["manual"] = overrides_read()    # newer than the sample's own copy
                d = sample
                dirty = True
                if pending_mode and done >= pending_ticket:
                    pending_mode = None
            for note in notes:
                say(note)
                dirty = True
            shown = bool(msg) and time.monotonic() < msg_until
            if shown != toast_up:                      # a message just appeared or expired
                toast_up = shown
                dirty = True
            if dirty or moving:
                draw()
                dirty = False
            stdscr.timeout(int((TUI_FRAME if moving else TUI_IDLE) * 1000))
            key = stdscr.getch()
            while key != -1:                 # a burst of mouse motion costs a single frame
                if handle(key):
                    return 0
                dirty = True
                stdscr.timeout(0)
                key = stdscr.getch()
    finally:
        feed.stop()


def _curve_layout(h, w, steps):
    """Where the curve editor's cards go in an h x w window: the table always, the chart
    if it fits. Rows that do not fit scroll; the two status lines go first."""
    avail = max(3, h - 4)                    # header + gap above, message + hint below
    side = w >= 72
    wanted = steps + 5                       # borders, column heading, two status lines
    table_h = avail if side else min(avail, wanted)
    inner = table_h - 2 - 1                  # minus the borders and the heading
    status = max(0, min(2, inner - min(steps, max(1, inner - 2))))
    table_w = 38 if side else w
    if side:
        chart = (2, table_w, avail, w - table_w) if w - table_w >= 20 and avail >= 6 else None
    else:
        chart = (2 + table_h, 0, avail - table_h, w) if avail - table_h >= 6 else None
    return {"table_h": table_h, "table_w": table_w, "visible": max(1, inner - status),
            "status": status, "chart": chart}


def _scroll_first(row, count, visible):
    """The first step to show so that step `row` stays in a list of `visible` rows, kept
    around the middle of it when the list scrolls."""
    if count <= visible:
        return 0
    return max(0, min(count - visible, row - visible // 2))


class CurveEditor:
    """Edit the fan curves in FANS; the daemon reloads /etc/omenctl/fans.json on mtime.
    Used by the TUI's `c` view and by `omenctl curve`. Everything on this thread."""

    COLUMNS = ((9, 5), (16, 7), (26, 6))     # x in the card, width: up, down, duty

    def __init__(self, fan=0):
        for i, f in enumerate(FANS):         # what the file says, not a discarded edit
            f["thr"] = [tuple(x) for x in DEFAULT_THR[i]]
        PERF_THR[:] = [[tuple(x) for x in thr] for thr in PERF_DEFAULT_THR]
        load_curve_file()
        self.fan, self.row, self.col = fan, 0, 0
        self.perf = False                    # editing the perf curve (key p)?
        self.dirty = self.confirm_quit = False
        self.msg = ""
        self.buttons = []                    # (y, x0, x1, action) of the frame on screen
        self.chart_cache = (None, None)

    def editing_thr(self):
        """The curve on screen: the perf one while `perf`, else the default."""
        return PERF_THR[self.fan] if self.perf else FANS[self.fan]["thr"]

    def bump(self, delta):
        thr = self.editing_thr()
        if not thr:
            return
        value = list(thr[self.row])
        if self.col == 0:                    # up
            value[0] = max(value[1] + 1, min(120, value[0] + delta))
        elif self.col == 1:                  # down
            value[1] = max(0, min(value[0] - 1, value[1] + delta))
        else:                                # duty
            value[2] = max(0, min(100, value[2] + delta))
        thr[self.row] = tuple(value)
        self.dirty = True

    def select_fan(self, fan):
        self.fan, self.row, self.col = fan, 0, 0

    def toggle_perf(self):
        self.perf = not self.perf
        self.row = self.col = 0

    def click(self, mx, my, bstate):
        """A mouse event: wheel over a cell is +-1, a click selects a cell or a fan."""
        import curses
        up = getattr(curses, "BUTTON4_PRESSED", 0)
        down = getattr(curses, "BUTTON5_PRESSED", 0)
        for yy, x0, x1, action in self.buttons:
            if my != yy or not x0 <= mx < x1:
                continue
            if action[0] == "fan" and bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                self.select_fan(action[1])
            elif action[0] == "perf" and bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                self.toggle_perf()
            elif action[0] == "cell":
                if bstate & (up | down):
                    self.row, self.col = action[1], action[2]
                    self.bump(1 if bstate & up else -1)
                elif bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                    self.row, self.col = action[1], action[2]
            return

    def handle(self, key):
        """One input event. -> True to leave the editor."""
        import curses
        if key == curses.KEY_RESIZE:
            return False
        confirming, self.confirm_quit = self.confirm_quit, False
        self.msg = ""
        thr = self.editing_thr()
        if key in (ord("q"), 27):
            if self.dirty and not confirming:
                self.msg = "unsaved curve: s save · q again to discard"
                self.confirm_quit = True
                return False
            return True
        if key == ord("Q"):
            return True
        if key == ord("s"):
            err = save_curve_file()
            if err:
                self.msg = err
            else:
                self.dirty = False
                self.msg = "saved; the daemon reloads within 1 s"
        elif key == ord("p"):
            self.toggle_perf()
            self.msg = ("%s curve (s to save)" % ("perf" if self.perf else "default"))
        elif key == ord("r"):
            if self.perf:
                PERF_THR[self.fan] = [tuple(x) for x in PERF_DEFAULT_THR[self.fan]]
                self.msg = "reset to the embedded perf curve (s to save)"
            else:
                FANS[self.fan]["thr"] = [tuple(x) for x in DEFAULT_THR[self.fan]]
                self.msg = "reset to the embedded defaults (s to save)"
            self.row = self.col = 0
            self.dirty = True
        elif key in (ord("1"), ord("2")):
            self.select_fan(key - ord("1"))
        elif key == curses.KEY_UP:
            self.row = max(0, self.row - 1)
        elif key == curses.KEY_DOWN:
            self.row = min(len(thr) - 1, self.row + 1)
        elif key == 9:                       # Tab
            self.col = (self.col + 1) % 3
        elif key == curses.KEY_BTAB:
            self.col = (self.col - 1) % 3
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            self.bump(-1 if key == curses.KEY_LEFT else 1)
        elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
            self.bump(-5 if key == curses.KEY_PPAGE else 5)
        elif key == curses.KEY_MOUSE:
            try:
                _id, mx, my, _z, bstate = curses.getmouse()
            except curses.error:
                return False
            self.click(mx, my, bstate)
        return False

    def _chart(self, thr, width, height):
        key = (tuple(thr), width, height)
        if self.chart_cache[0] != key:
            self.chart_cache = (key, curve_graph(thr, width, height))
        return self.chart_cache[1]

    def draw(self, c, h, w, cpu, gpu):
        import curses
        self.buttons.clear()
        thr = self.editing_thr()
        temp = cpu if self.fan == 0 else gpu
        layout = _curve_layout(h, w, len(thr))
        c.put(0, 1, "Omenctl", c.attr("1"))
        c.put(0, 9, "› curve", c.attr("90"))
        x = 18
        for i, row in enumerate(FAN_ROWS):
            label = " %d %s " % (i + 1, row[1])
            on = i == self.fan
            c.put(0, x, label, c.attr("1;" + BLUE) | curses.A_REVERSE if on else c.attr("90"))
            self.buttons.append((0, x, x + len(label), ("fan", i)))
            x += len(label) + 1
        label = " p perf " if self.perf else " p default "
        c.put(0, x, label, c.attr("1;" + BLUE) | curses.A_REVERSE if self.perf
              else c.attr("90"))
        self.buttons.append((0, x, x + len(label), ("perf",)))
        if self.dirty:
            c.put(0, w - 10, "● unsaved", c.attr(ORANGE))
        self._table(c, thr, temp, layout)
        if layout["chart"]:
            self._graph(c, thr, temp, layout["chart"])
        err = curve_error(thr)
        if self.msg:
            c.put(h - 2, 2, self.msg[:max(0, w - 3)], c.attr("1"))
        elif err:
            c.put(h - 2, 2, ("invalid: " + err)[:max(0, w - 3)], c.attr("1;" + RED))
        hint = ("↑↓ step · Tab column · ←→ ±1 · PgUp/PgDn ±5 · 1/2 fan · p perf/default · s save · r reset · q back"
                if w >= 85 else "↑↓ step · Tab column · ←→ ±1 · p perf/default · s save · q back")
        c.put(h - 1, 2, hint[:max(0, w - 3)], c.attr("90"))

    def _table(self, c, thr, temp, layout):
        import curses
        ch, cw = layout["table_h"], layout["table_w"]
        c.card(2, 0, ch, cw, "Steps")
        heading = c.attr("90")
        c.put(3, 5, "#", heading)
        c.put(3, 9, "up °C", heading)
        c.put(3, 16, "down °C", heading)
        c.put(3, 28, "duty", heading)
        current = curve_current_index(thr, temp)
        first = _scroll_first(self.row, len(thr), layout["visible"])
        for i in range(first, min(len(thr), first + layout["visible"])):
            y = 4 + i - first
            selected = i == self.row
            c.put(y, 2, "▸" if selected else " ", c.attr("1;" + BLUE))
            if i == current:
                c.put(y, 3, "●", c.attr(_temp_code(temp)))
            c.put(y, 4, "%2d" % (i + 1), c.attr("1") if selected else c.attr("90"))
            texts = ("%5d" % thr[i][0], "%7d" % thr[i][1], "%4d %%" % thr[i][2])
            for col, ((x, width), text) in enumerate(zip(self.COLUMNS, texts)):
                a = c.attr("1") if selected else 0
                if selected and col == self.col:
                    a = c.attr("1;" + BLUE) | curses.A_REVERSE
                c.put(y, x, text, a)
                self.buttons.append((y, x, x + width, ("cell", i, col)))
        if layout["status"] and temp is not None and current is not None:
            y = 2 + ch - 1 - layout["status"]
            c.put(y, 2, "now  %3.0f°C → %d %%" % (temp, thr[current][2])
                  + (" !" if temp >= 85 else ""), c.attr("1;" + _temp_code(temp)))
            if layout["status"] > 1 and current + 1 < len(thr):
                nxt = thr[current + 1]
                c.put(y + 1, 2, "next %3d°C → %d %%" % (nxt[0], nxt[2]), c.attr("90"))
        elif layout["status"] and temp is None:
            c.put(2 + ch - 1 - layout["status"], 2, "temperature unavailable", c.attr(ORANGE))

    def _graph(self, c, thr, temp, spot):
        y, x, ch, cw = spot
        c.card(y, x, ch, cw, "Duty by temperature")
        width, height = cw - 9, ch - 3       # room for the labels and the marker row
        rows, codes = self._chart(thr, width, height)
        for r, (row, code) in enumerate(zip(rows, codes)):
            c.runs(y + 2 + r, x + 2, "".join(row).replace("·", " "), code)
        for pct, line in ((100, 0), (50, (height - 1) // 2), (0, height - 1)):
            c.put(y + 2 + line, x + 2 + width + 1, "%3d%%" % pct, c.attr("90"))
        bottom = y + ch - 1
        c.put(bottom, x + 2, " 30° ", c.attr("90"))
        c.put(bottom, x + 2 + width - 6, " 100° ", c.attr("90"))

        def column(t):
            return int(round((t - 30) / 70.0 * (width - 1)))
        up = thr[self.row][0] if thr else None
        if up is not None and 30 <= up <= 100:          # ties the table to the chart
            c.put(bottom, x + 2 + column(up), "┴", c.attr("1;" + BLUE))
        if temp is not None and 30 <= temp <= 100:      # where the temperature is now
            mx = column(temp)
            c.put(y + 1, x + 2 + mx, "▼", c.attr("1;" + _temp_code(temp)))
            for r, row in enumerate(rows):
                if row[mx] == "·":
                    c.put(y + 2 + r, x + 2 + mx, "│", c.attr("edge"))


def curve_main(stdscr, fan_key):
    """`omenctl curve`: the TUI's curve view on its own."""
    canvas = TuiCanvas(stdscr)
    editor = CurveEditor(0 if fan_key == "cpu" else 1)
    rig = None
    try:
        rig = Rig(3.0)
    except OSError:
        pass
    cpu = gpu = None
    next_read = 0.0
    try:
        while True:
            if time.monotonic() >= next_read:
                next_read = time.monotonic() + SAMPLE_EVERY
                canvas.follow_theme()
                if rig is not None:
                    try:
                        cpu, gpu, _ = rig.temps()
                    except OSError:
                        cpu = gpu = None
            h, w = canvas.begin()
            editor.draw(canvas, h, w, cpu, gpu)
            stdscr.refresh()
            stdscr.timeout(max(1, int((next_read - time.monotonic()) * 1000)))
            key = stdscr.getch()
            if key != -1 and editor.handle(key):
                return 0
    finally:
        if rig is not None:
            rig.close()


def import_curses(cmd):
    """curses, or a way out that says how to get it (Windows has no _curses:
    it comes from the windows-curses package, which install-win.ps1 adds)."""
    try:
        import curses
        return curses
    except ImportError:
        if IS_WIN:
            sys.exit("omenctl %s needs curses: rerun install-win.ps1, or "
                     "`python -m pip install windows-curses`" % cmd)
        raise


def cmd_curve(args):
    curses = import_curses("curve")
    if not sys.stdout.isatty():
        sys.exit("omenctl curve needs a terminal")
    use_direct_color()
    try:
        return curses.wrapper(curve_main, args.fan) or 0
    except KeyboardInterrupt:
        return 0
    finally:
        if not IS_WIN:
            sys.stdout.write("\x1b[?1002l")
            sys.stdout.flush()


def cmd_tui(args):
    curses = import_curses("tui")
    if not sys.stdout.isatty():
        sys.exit("omenctl tui needs a terminal")
    use_direct_color()
    try:
        return curses.wrapper(tui_main, args) or 0
    except KeyboardInterrupt:
        return 0
    finally:
        if not IS_WIN:
            sys.stdout.write("\x1b[?1002l")
            sys.stdout.flush()


# ---------------------------------------------------------------- profiles --
# Power profiles for the Ryzen 5800H + RTX 3070 (ported from the power-profile
# bash script; rationale for the numbers is in docs/research/power-limits.md and
# docs/research/dgpu.md). ryzenadj limits are mW; frequencies kHz.

PROFILES = {
    "perf": {
        "label": "4.47 GHz / 54W / GPU unlocked",
        "gov": "performance", "fmax": 4465000, "epp": "performance",
        "ryzenadj": ["--stapm-limit=54000", "--fast-limit=65000",
                     "--slow-limit=54000", "--apu-slow-limit=42000",
                     "--tctl-temp=90"],
        "nvidia": [["-rmc"], ["-lgc", "500,2100"]],   # floor kept: deep P8 = mini-freezes
        "wifi_ps": "off", "igpu_dpm": "auto",
    },
    "ac": {
        "label": "no freq cap / 28W / GPU 500-1800 MHz",
        "gov": "powersave", "fmax": 4465000, "epp": "balance_power",
        "ryzenadj": ["--stapm-limit=28000", "--fast-limit=36000",
                     "--slow-limit=28000", "--apu-slow-limit=22000",
                     "--tctl-temp=85"],
        "nvidia": [["-rmc"], ["-lgc", "500,1800"]],
        "wifi_ps": "off", "igpu_dpm": "auto",
    },
    "battery": {
        "label": "2.4 GHz / 15W / GPU 400 MHz",
        "gov": "powersave", "fmax": 2400000, "epp": "power",
        "ryzenadj": ["--stapm-limit=15000", "--fast-limit=18000",
                     "--slow-limit=15000", "--apu-slow-limit=15000",
                     "--tctl-temp=65", "--power-saving"],
        "nvidia": [["-lgc", "0,400"], ["-lmc", "405"]],
        "wifi_ps": "on", "igpu_dpm": "low",   # ~-3 W idle, costs CPU memory bandwidth
    },
}
# Mode quiet, plugged in: the same envelope, but tuned on its own (a lower GPU clock...).
PROFILES["quiet"] = dict(PROFILES["ac"])

# What `omenctl tune` changes on top of PROFILES, in /etc/omenctl/profiles.json:
# {"version": 1, "perf": {"slow": 45, "gpu": "500-1800"}}. Same names and values
# as on the command line; a setting that is absent keeps its built-in value.
PROFILE_FILE = os.environ.get("OMENCTL_PROFILE_FILE", "/etc/omenctl/profiles.json")
TUNE_LIMITS = {
    # setting -> (ryzenadj argument, unit scale, lowest, highest, unit). The
    # highest values are omenctl's own ceiling, not a promise that a laptop can
    # hold them: the SMU still throttles on Tctl, TDC and EDC, which stay put.
    "stapm": ("--stapm-limit", 1000, 8, 80, "W"),
    "slow": ("--slow-limit", 1000, 8, 80, "W"),
    "fast": ("--fast-limit", 1000, 8, 80, "W"),
    "apu": ("--apu-slow-limit", 1000, 8, 80, "W"),
    "tctl": ("--tctl-temp", 1, 60, 95, "C"),
}
TUNE_KEYS = tuple(TUNE_LIMITS) + ("cpu", "gpu", "gpu_offset")
# The offset is re-applied at boot, so an unstable one would come back after every
# crash: the ceiling is what was measured (docs/research/dgpu.md), not the +1000
# the driver accepts.
CPU_MHZ, GPU_MHZ, GPU_OFFSET_MHZ = (1200, 6500), (0, 4000), (0, 150)
GPU_OFFSET_SET = "/run/omenctl.gpu-offset"  # exists while an offset of ours may be set
BOOT_SEEN = "/run/omenctl.boot-seen"
BOOST = "/sys/devices/system/cpu/cpufreq/boost"
NO_TURBO = "/sys/devices/system/cpu/intel_pstate/no_turbo"     # Intel: inverted
FMAX_UNCAPPED = 4465000     # the 5800H's maximum: "no cap" in the profiles below
MODE_FILE = "/var/lib/omenctl/mode"       # the user's choice: auto|quiet|eco|perf
MODES = ("auto", "quiet", "eco", "perf")
APPLY_LOCK = "/run/omenctl-profile.lock"    # serialises concurrent profile applies
LAST_APPLY = "/run/omenctl-profile.last"    # mtime = end of the last apply
PLATFORM_PROFILE = "/sys/class/platform-profile/platform-profile-0/profile"
PM_TABLE = "/sys/kernel/ryzen_smu_drv/pm_table"
# The EC register map below (fan setpoints 0x2C/0x2D, temps 0x49/0x57, battery
# 0x70...) was measured on this model only. Fan commands are gated on
# SUPPORTED_BOARDS; power profiles, doctor, probe and watch use
# ryzen_smu/ryzenadj and sysfs, and work on other boards without touching it.
SUPPORTED_PRODUCT = "OMEN Laptop 15-en1"       # prefix of DMI product_name
SUPPORTED_BOARDS = ("88D2",)                   # DMI board_name verified so far
FAN_COMMANDS = frozenset({
    "run", "fan", "curve", "tui", "start", "stop", "restart",
    "enable", "disable", "reset",
})  # status is excluded: unrun on unverified boards it degrades to power only
LEGACY_BOOST = "/var/lib/omenctl/boost"   # older per-setting files, migrated once
LEGACY_ECO = "/var/lib/omenctl/eco"


def plog(msg):
    if IS_WIN:                      # no syslog: stderr (daemon.log under pythonw)
        print(msg, file=sys.stderr, flush=True)
        return
    syslog.syslog(msg)


class Ops:
    """Side effects of a profile, executed or (dry-run) just printed."""

    def __init__(self, dry):
        self.dry = dry

    def write(self, path, value):
        if self.dry:
            print("write %s <- %s" % (path, value))
            return True
        try:
            with open(path, "w") as f:
                f.write(str(value))
            return True
        except OSError:
            plog("WARN: %s write failed (%s)" % (path, value))
            return False

    def run(self, argv):
        if self.dry:
            print("run   " + " ".join(argv))
            return 0
        try:
            return subprocess.run(argv, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=30,
                                  **NO_WINDOW).returncode
        except (OSError, subprocess.SubprocessError):
            return 1

    def run_text(self, argv):
        """run(), but keeps stdout: a tool may report success only there."""
        if self.dry:
            print("run   " + " ".join(argv))
            return 0, ""
        try:
            r = subprocess.run(argv, capture_output=True, text=True,
                               errors="replace", timeout=60, **NO_WINDOW)
            return r.returncode, (r.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return 1, ""


def igpu_dpm_path():
    """The amdgpu device that owns pp_dpm_fclk (card numbers are not stable;
    the dGPU has no such node)."""
    for dev in sorted(glob.glob("/sys/class/drm/card*/device")):
        if os.path.exists(dev + "/pp_dpm_fclk"):
            return dev + "/power_dpm_force_performance_level"
    return None


def cpu_vendor():
    for line in (sysfs("/proc/cpuinfo") or "").splitlines():
        if line.startswith("vendor_id"):
            return line.partition(":")[2].strip()
    return ""


def has_smu():
    """The watt limits go through AMD's SMU. On Intel the profiles still set the
    governor, EPP, clocks, boost and GPU; the package limits stay the firmware's."""
    return cpu_vendor() != "GenuineIntel"


def boost_state():
    """'1' / '0' whatever the driver calls it, or None."""
    state = sysfs(BOOST)
    if state is None:
        turbo_off = sysfs(NO_TURBO)
        state = {"0": "1", "1": "0"}.get(turbo_off)
    return state


def write_boost(ops, on):
    if not os.path.exists(BOOST) and os.path.exists(NO_TURBO):
        return ops.write(NO_TURBO, "0" if on else "1")
    return ops.write(BOOST, "1" if on else "0")


def freq_cap(p):
    """The profile's clock cap. "No cap" is this CPU's own maximum, so a faster
    chip than the 5800H is not held back (nor a slower one reported as failed)."""
    hw = read_int("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    if p.get("capped"):             # `tune cpu=`: a cap the user asked for
        return min(p["fmax"], hw or p["fmax"])
    if p["fmax"] >= FMAX_UNCAPPED and hw and abs(hw - p["fmax"]) > 1000:
        return hw
    return p["fmax"]


def profile_values(p):
    """A profile as the `tune` settings: {"slow": 54, ..., "cpu": "max", "gpu": ...}."""
    args = dict(a.split("=", 1) for a in p["ryzenadj"] if "=" in a)
    out = {k: int(args[spec[0]]) // spec[1] for k, spec in TUNE_LIMITS.items()}
    out["cpu"] = ("max" if p["fmax"] >= FMAX_UNCAPPED and not p.get("capped")
                  else p["fmax"] // 1000)
    out["gpu"] = next((a[1].replace(",", "-") for a in p["nvidia"] if a[0] == "-lgc"), "max")
    out["gpu_offset"] = p.get("gpu_offset", 0)
    return out


def parse_setting(key, value):
    """One setting from the file or the command line; ValueError says what is wrong."""
    if key not in TUNE_KEYS:
        raise ValueError("unknown setting %r (choose from %s)" % (key, ", ".join(TUNE_KEYS)))
    text = "" if isinstance(value, bool) else str(value).strip().lower()
    if key in ("cpu", "gpu") and text == "max":
        return "max"
    if key == "gpu":
        m = re.fullmatch(r"(\d{1,5})-(\d{1,5})", text, re.A)
        if not m:
            raise ValueError("gpu: give a range in MHz like 500-1800, or max")
        low, high = int(m[1]), int(m[2])
        if not GPU_MHZ[0] <= low <= high <= GPU_MHZ[1] or not high:
            raise ValueError("gpu: need %d <= low <= high <= %d MHz" % GPU_MHZ)
        return "%d-%d" % (low, high)
    low, high, unit = (CPU_MHZ + ("MHz",) if key == "cpu" else
                       GPU_OFFSET_MHZ + ("MHz",) if key == "gpu_offset" else
                       TUNE_LIMITS[key][2:])
    if not re.fullmatch(r"\d{1,5}", text, re.A) or not low <= int(text) <= high:
        raise ValueError("%s: need a whole number from %d to %d %s%s"
                         % (key, low, high, unit, ", or max" if key == "cpu" else ""))
    return int(text)


def check_settings(name, changes):
    """`changes` parsed and checked as a set, against the built-in profile."""
    if name not in PROFILES:
        raise ValueError("unknown profile %r (choose from %s)" % (name, ", ".join(PROFILES)))
    if not isinstance(changes, dict):
        raise ValueError("%s: need settings like {\"slow\": 45}" % name)
    clean = {k: parse_setting(k, v) for k, v in changes.items()}
    full = dict(profile_values(PROFILES[name]), **clean)
    for key in ("slow", "stapm"):
        if full["fast"] < full[key]:
            raise ValueError("%s: fast (%d W) is the short peak, it cannot be below %s (%d W)"
                             % (name, full["fast"], key, full[key]))
    return clean


def load_tuning():
    """-> ({profile: settings}, error or None). An invalid file is ignored whole:
    half a tuning would be a power envelope nobody chose."""
    try:
        with open(PROFILE_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.pop("version", 1) != 1:
            raise ValueError("not a version 1 profile file")
        return {name: check_settings(name, s) for name, s in data.items()}, None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as e:
        return {}, str(e)


def save_tuning(tuning):
    """Replace the file atomically; without any setting left, remove it."""
    data = {name: s for name, s in tuning.items() if s}
    if not data:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(PROFILE_FILE)
        return
    os.makedirs(os.path.dirname(PROFILE_FILE) or ".", exist_ok=True)
    tmp = PROFILE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(dict({"version": 1}, **data), f, indent=2)
        f.write("\n")
    os.replace(tmp, PROFILE_FILE)


def tuned_profile(name, changes=None):
    """PROFILES[name] with the user's settings on top. Read on every use, so the
    guard and the watcher follow the file without a restart."""
    p = PROFILES[name]
    if changes is None:
        changes = load_tuning()[0].get(name)
    if not changes:
        return p
    p = dict(p)
    limits = {TUNE_LIMITS[k][0]: v * TUNE_LIMITS[k][1]
              for k, v in changes.items() if k in TUNE_LIMITS}
    p["ryzenadj"] = ["%s=%d" % (a.split("=")[0], limits[a.split("=")[0]])
                     if a.split("=")[0] in limits else a for a in p["ryzenadj"]]
    if "cpu" in changes:
        p["capped"] = changes["cpu"] != "max"
        p["fmax"] = changes["cpu"] * 1000 if p["capped"] else FMAX_UNCAPPED
    if "gpu" in changes:
        lock = (["-rgc"] if changes["gpu"] == "max"
                else ["-lgc", changes["gpu"].replace("-", ",")])
        p["nvidia"] = [lock if a[0] == "-lgc" else a for a in p["nvidia"]]
    p["gpu_offset"] = changes.get("gpu_offset", 0)
    v = profile_values(p)
    p["label"] = "%d W / %d W peak / Tctl %d C / CPU %s / GPU %s MHz%s (tuned)" % (
        v["slow"], v["fast"], v["tctl"],
        "max" if v["cpu"] == "max" else "%d MHz" % v["cpu"], v["gpu"],
        " offset +%d" % v["gpu_offset"] if v["gpu_offset"] else "")
    return p


def nvidia_ready():
    """Gate on the PCI binding symlink: when nvidia does not own the dGPU
    (vfio-pci, D3cold) every nvidia-smi call costs ~0.8 s and fails.

    Also require the card to be awake: with runtime PM, an nvidia-smi call on a
    suspended dGPU wakes it (~1.7 s) and the periodic re-apply would then keep
    it out of D3cold. Locked clocks are lost when the card powers down anyway,
    so there is nothing to apply while it sleeps.
    Windows: no binding to read; nvidia-smi being installed is the gate."""
    if IS_WIN:
        return shutil.which("nvidia-smi") is not None
    if os.environ.get("OMENCTL_SKIP_NVIDIA"):
        # Set by the periodic units on an RTD3 machine: even a call on an awake
        # card can make the compositor take a context on it and pin it in D0.
        return False
    if dgpu_driver() != "nvidia":
        return False
    return dgpu_state() != "asleep"


class ClockOffset(ctypes.Structure):
    """nvmlClockOffset_v1_t"""
    _fields_ = [("version", ctypes.c_uint), ("type", ctypes.c_uint),
                ("pstate", ctypes.c_uint), ("mhz", ctypes.c_int),
                ("lowest", ctypes.c_int), ("highest", ctypes.c_int)]


def nvml_gpu_offset(pci, mhz):
    """Shift the graphics V/F curve by `mhz` -> the offset the driver then reports.
    RuntimeError says why not. nvidia-smi has no command for this before Rubin."""
    try:
        nvml = ctypes.CDLL("libnvidia-ml.so.1")
        get, put = nvml.nvmlDeviceGetClockOffsets, nvml.nvmlDeviceSetClockOffsets
    except (OSError, AttributeError) as e:
        raise RuntimeError("this NVIDIA driver has no clock offsets (%s)" % e) from None
    nvml.nvmlErrorString.restype = ctypes.c_char_p

    def check(rc):
        if rc:
            raise RuntimeError(nvml.nvmlErrorString(rc).decode())

    def read():
        check(get(gpu, ctypes.byref(info)))
        return info.mhz

    check(nvml.nvmlInit_v2())
    try:
        gpu = ctypes.c_void_p()
        check(nvml.nvmlDeviceGetHandleByPciBusId_v2(pci.encode(), ctypes.byref(gpu)))
        # type 0 = graphics, pstate 0 = P0, the one that runs under load
        info = ClockOffset(version=ctypes.sizeof(ClockOffset) | 1 << 24)
        if read() != mhz:
            info.mhz = mhz
            check(put(gpu, ctypes.byref(info)))
            read()
        return info.mhz
    finally:
        nvml.nvmlShutdown()


def cmd_gpu_offset(args):
    """Internal, see apply_gpu_offset."""
    try:
        got = nvml_gpu_offset(dgpu_pci() or "", args.mhz)
    except RuntimeError as e:
        print(e)
        return 1
    print("%+d MHz" % got)
    return 0 if got == args.mhz else 1


def apply_gpu_offset(ops, mhz):
    """-> problems. In a child process, like nvidia-smi: a stuck driver then costs a
    timeout, not the watcher. Without an offset of ours to take back, 0 does
    nothing: someone else's (LACT...) is not ours to clear."""
    if not mhz and not os.path.exists(GPU_OFFSET_SET):
        return []
    if not ops.dry:
        open(GPU_OFFSET_SET, "w").close()       # first: a crash must not lose track
    rc, out = ops.run_text([sys.executable, os.path.abspath(__file__), "gpu-offset", str(mhz)])
    if rc:
        return ["gpu_offset %+d MHz not set: %s" % (mhz, out.strip() or "no answer")]
    if not mhz and not ops.dry:
        os.unlink(GPU_OFFSET_SET)
    return []


RYZENADJ_TO_PM = {
    # ryzenadj argument -> (PM-table field, unit scale)
    "--stapm-limit": ("STAPM LIMIT", 0.001),
    "--fast-limit": ("PPT LIMIT FAST", 0.001),
    "--slow-limit": ("PPT LIMIT SLOW", 0.001),
    "--apu-slow-limit": ("PPT LIMIT APU", 0.001),
    "--tctl-temp": ("THM LIMIT CORE", 1.0),   # degrees C, not mW
}


SET_LIMITS = tuple(pm for pm, _ in RYZENADJ_TO_PM.values())    # what a profile writes


def expected_limits(p):
    """The PM-table values a profile's ryzenadj arguments should produce (W)."""
    want = {}
    for arg in p["ryzenadj"]:
        key, _, value = arg.partition("=")
        entry = RYZENADJ_TO_PM.get(key)
        if entry and value.isdigit():
            pm, scale = entry
            want[pm] = int(value) * scale
    return want


RYZENADJ_SET_RE = re.compile(r"^Successfully set (\w+) to\b", re.M)
# The firmware may scale every power limit by one fixed factor before the SMU
# reports it (the HP 88D2 answers 54000 with 48.6 W); it never reports more
# than it was asked.
FIRMWARE_RATIO = (0.80, 1.02)


def ryzenadj_ok(rc, out, argv):
    """Did ryzenadj's writes land? Its process status is not usable: v0.19.0 on
    the 88D2 crashes (0xC0000005) once its writes land, and exits 2816 (0xB00)
    in a console. libryzenadj prints "Successfully set <param> to <value>" per
    argument, once the SMU accepted it, so that is the signal. A flag with no
    value (--power-saving) has no such line: those fall back to the exit code.
    """
    asked = {a[2:].replace("-", "_").split("=", 1)[0]
             for a in argv if a.startswith("--") and "=" in a}
    done = set(RYZENADJ_SET_RE.findall(out))
    if asked:
        return asked <= done
    return rc == 0


def limit_problems(p, got):
    """The PM-table fields that are not where profile `p` puts them.

    On Linux ryzen_smu reports what was asked, so every field must be within
    the SMU's float rounding (1.5). On Windows the 88D2 reports 0.9x of the
    power limits, so there the power fields are also accepted when they all
    moved by the same factor: that is the firmware's own scale, not a failed
    write. A field left behind by the firmware, or one reported above what was
    asked, is still a problem. The ratio stays Windows-only: on Linux a uniform
    rescale would be something else at work, and guard must not adopt it.
    """
    if not got:
        return ["PM table unreadable"]
    want = expected_limits(p)
    problems, power = [], {}
    for key, value in want.items():
        if key not in got:
            return ["%s unreadable" % key]
        if key == "THM LIMIT CORE" or not IS_WIN:
            if abs(got[key] - value) > 1.5:
                unit = "C" if key == "THM LIMIT CORE" else "W"
                problems.append("%s %s != %g %s" % (key, got[key], value, unit))
        elif value:
            power[key] = got[key] / value
    if not power:
        return problems
    seen = sorted(power.values())
    middle, lo, hi = seen[len(seen) // 2], seen[0], seen[-1]
    if hi - lo <= 0.02 and FIRMWARE_RATIO[0] <= lo and hi <= FIRMWARE_RATIO[1]:
        return problems                   # every limit moved by the firmware's ratio
    for key, ratio in power.items():
        if (abs(ratio - middle) > 0.02 or not FIRMWARE_RATIO[0] <= ratio
                <= FIRMWARE_RATIO[1]):
            problems.append("%s %g != %g W" % (key, got[key], want[key]))
    return problems


def verify_profile(name, boost, iface):
    """Read back what apply_profile just wrote: [] means it took.

    This is the repo's own rule applied to the tool: 'applied' is not 'took'.
    The tolerance covers the SMU's float rounding (~1 W).
    """
    p = tuned_profile(name)
    problems = limit_problems(p, pm_limit_values()) if has_smu() else []

    cpu0 = "/sys/devices/system/cpu/cpu0/cpufreq/"
    gov = sysfs(cpu0 + "scaling_governor")
    if gov != p["gov"]:
        problems.append("governor %s != %s" % (gov, p["gov"]))
    fmax = read_int(cpu0 + "scaling_max_freq")
    allowed = [p["fmax"]]
    if boost and boost_state() == "1":
        allowed.append(freq_cap(p))
    if not boost:
        # boost off clamps scaling_max_freq (and cpuinfo_max_freq) back to the
        # base clock; that is the intended state, not a failed write.
        clamped = read_int(cpu0 + "cpuinfo_max_freq")
        if clamped:
            allowed.append(clamped)
    if fmax is None or min(abs(fmax - v) for v in allowed) > 1000:
        problems.append("max_freq %s != %s" % (
            fmax, " or ".join(str(v) for v in allowed)))
    epp = sysfs(cpu0 + "energy_performance_preference")
    if epp != p["epp"]:
        problems.append("epp %s != %s" % (epp, p["epp"]))
    want_boost = "1" if boost else "0"
    if boost_state() != want_boost:
        problems.append("boost %s != %s" % (boost_state(), want_boost))

    path = igpu_dpm_path()
    if path and sysfs(path) != p["igpu_dpm"]:
        problems.append("igpu_dpm %s != %s" % (sysfs(path), p["igpu_dpm"]))

    if iface:
        state = wifi_ps_state(iface)
        if state != p["wifi_ps"]:
            problems.append("wifi_ps %s != %s" % (state, p["wifi_ps"]))
    return problems


def apply_profile(name, ops, boost=True):
    """Apply a profile, then prove it took; retry once on a mismatch."""
    if IS_WIN:
        return apply_profile_win(name, ops, boost)
    p = tuned_profile(name)
    plog("%s profile" % name.upper())
    bad = load_tuning()[1]
    if bad:
        plog("WARN: ignoring %s (%s); built-in limits used" % (PROFILE_FILE, bad))
    iface = wifi_iface()
    problems = []
    for attempt in (1, 2):
        # boost first, so the freq cap below is not clamped under it
        write_boost(ops, boost)
        for f, v in (("scaling_governor", p["gov"]),
                     ("scaling_max_freq", freq_cap(p)),
                     ("energy_performance_preference", p["epp"])):
            paths = glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/" + f)
            if ops.dry:
                ops.write("cpu*/cpufreq/" + f, v)
            else:
                for path in paths:
                    ops.write(path, v)
        ryzenadj = shutil.which("ryzenadj") or "/usr/bin/ryzenadj"
        if has_smu() and ops.run([ryzenadj] + p["ryzenadj"]) != 0:
            plog("WARN: ryzenadj %s failed" % name)
        offset, offset_problems = p.get("gpu_offset", 0), []
        if nvidia_ready():
            if not offset:              # before the clocks: never a higher cap with
                offset_problems = apply_gpu_offset(ops, 0)      # the old offset
            for args in p["nvidia"]:
                if ops.run(["nvidia-smi"] + args) != 0 and not ops.dry:
                    plog("WARN: nvidia-smi %s failed" % " ".join(args))
            if offset:
                offset_problems = apply_gpu_offset(ops, offset)
        if iface:
            if ops.run(["iw", "dev", iface, "set", "power_save", p["wifi_ps"]]) != 0 \
                    and not ops.dry:
                plog("WARN: iw power_save failed on %s" % iface)
        elif not ops.dry:
            plog("WARN: no wireless interface; wifi power save not set")
        path = igpu_dpm_path()
        if path is None:
            plog("WARN: no amdgpu DPM node found")
        elif ops.dry or sysfs(path) != p["igpu_dpm"]:   # already there: no log spam
            if ops.write(path, p["igpu_dpm"]):
                plog("iGPU DPM level -> %s" % p["igpu_dpm"])

        if ops.dry:
            break
        problems = verify_profile(name, boost, iface) + offset_problems
        if not problems:
            break
        if attempt == 1:
            plog("WARN: %s not fully applied (%s); retrying once"
                 % (name, "; ".join(problems)))

    print(">>> %s: %s" % (name.upper(), p["label"] if has_smu() else
                          "clocks, boost and GPU (CPU watt limits: AMD only)"))
    if problems:
        plog("WARN: %s verify failed: %s" % (name, "; ".join(problems)))
        print("!!! %s: not fully applied (%s)"
              % (name.upper(), "; ".join(problems)))
    else:
        plog("OK %s: %s" % (name.upper(), p["label"]))
    return not problems


# ------------------------------------------------------ profiles on Windows --
# No sysfs there. The SMU limits go through ryzenadj.exe (it brings its own
# WinRing0 and reads the PM table itself: `--info` is the read-back), boost /
# max frequency / EPP through the active power scheme (powercfg), the dGPU
# clocks through nvidia-smi as on Linux. The governor, the iGPU DPM level and
# Wi-Fi power save have no counterpart and are left alone.

WIN_BOOST_ON, WIN_BOOST_OFF = 2, 0          # PERFBOOSTMODE: Aggressive / Disabled
# amd-pstate EPP 0/128/191/255 on Windows' 0-100 % PERFEPP scale
WIN_EPP = {"performance": 0, "balance_performance": 50,
           "balance_power": 75, "power": 100}
WIN_FMAX_UNCAPPED = 4465000                 # at the max clock: PROCFREQMAX 0 (none)
RYZENADJ_INFO_TTL = 5.0                     # status -w ticks every second
_ryzenadj_info = [0.0, {}]                  # (when, limits) cache


def ryzenadj_exe():
    """ryzenadj.exe: $OMENCTL_RYZENADJ, the install's ryzenadj\\ folder, PATH."""
    env = os.environ.get("OMENCTL_RYZENADJ")
    if env:
        return env if os.path.isfile(env) else None
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "ryzenadj", "ryzenadj.exe"),
                 os.path.join(here, "ryzenadj.exe")):
        if os.path.isfile(path):
            return path
    return shutil.which("ryzenadj")


def parse_ryzenadj_info(text):
    """`ryzenadj --info` table -> {name: float}; nan rows are dropped (a nan
    would compare as 'not off by more than 1.5' and pass a read-back)."""
    out = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0]:
            continue
        try:
            value = float(cells[1])
        except ValueError:
            continue
        if value == value:
            out[cells[0]] = value
    return out


def win_pm_limit_values(fresh=False):
    """The PM_LIMITS fields from `ryzenadj --info`, {} if it cannot run."""
    now = time.monotonic()
    if not fresh and now - _ryzenadj_info[0] < RYZENADJ_INFO_TTL:
        return dict(_ryzenadj_info[1])
    exe = ryzenadj_exe()
    parsed, got = {}, {}
    if exe:
        try:
            out = subprocess.run([exe, "--info"], capture_output=True, text=True,
                                 timeout=20, **NO_WINDOW).stdout
            parsed = parse_ryzenadj_info(out)
            got = {k: v for k, v in parsed.items() if k in PM_LIMITS}
        except (OSError, subprocess.SubprocessError):
            pass
    _ryzenadj_info[:] = [now, parsed]     # full table: win_pkg_watts reads it too
    return dict(got)


def win_pkg_watts():
    """Package watts on Windows, from the same ryzenadj --info the limits
    come from: PPT VALUE FAST is the measured package power over the fast
    PPT window (STAPM VALUE is the sustained tracker). None without
    ryzenadj or when the table has neither row."""
    win_pm_limit_values()
    full = _ryzenadj_info[1]
    for name in ("PPT VALUE FAST", "STAPM VALUE"):
        if full.get(name) is not None:
            return full[name]
    return None


def parse_powercfg_query(text):
    """(AC, DC) indexes from `powercfg /qh ... <setting>`: the last two hex
    values (the ranges come first). Matching on numbers, not on labels, keeps
    it working on a French or any other Windows."""
    values = re.findall(r"0x([0-9a-fA-F]{8})", text)
    if len(values) < 2:
        return None
    return int(values[-2], 16), int(values[-1], 16)


def pcfg_get(alias):
    """(AC, DC) of a processor power setting in the active scheme, or None."""
    try:
        out = subprocess.run(["powercfg", "/qh", "SCHEME_CURRENT", "SUB_PROCESSOR", alias],
                             capture_output=True, text=True, timeout=15,
                             **NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_powercfg_query(out)


def win_power_settings(p, boost):
    """The power-scheme side of a profile: [(powercfg alias, index)]."""
    return [("PERFBOOSTMODE", WIN_BOOST_ON if boost else WIN_BOOST_OFF),
            ("PROCFREQMAX", 0 if p["fmax"] >= WIN_FMAX_UNCAPPED and not p.get("capped")
             else p["fmax"] // 1000),
            ("PERFEPP", WIN_EPP[p["epp"]])]


def verify_profile_win(name, boost):
    """Windows read-back: the SMU limits and the scheme values. [] = it took."""
    p = tuned_profile(name)
    problems = limit_problems(p, win_pm_limit_values(fresh=True))
    for alias, value in win_power_settings(p, boost):
        cur = pcfg_get(alias)
        if cur is None:
            problems.append("%s unreadable" % alias)
        elif cur != (value, value):
            problems.append("%s %d/%d != %d" % (alias, cur[0], cur[1], value))
    return problems


def win_profile_checks():
    """doctor lines for the profile side on Windows (all read-only)."""
    out = []
    exe = ryzenadj_exe()
    if not exe:
        out.append(("FAIL", "ryzenadj", "ryzenadj.exe not found (install-win.ps1 -RyzenAdj)"))
    else:
        lim = win_pm_limit_values(fresh=True)
        if lim:
            out.append(("OK", "ryzenadj", "STAPM %g W / fast %g W / Tctl %g C" % (
                lim.get("STAPM LIMIT", 0), lim.get("PPT LIMIT FAST", 0),
                lim.get("THM LIMIT CORE", 0))))
        else:
            out.append(("FAIL", "ryzenadj", "%s --info gave no limits" % exe))
    smi = shutil.which("nvidia-smi")
    out.append(("OK" if smi else "WARN", "nvidia-smi", smi or "missing (dGPU clocks not set)"))
    for alias in ("PERFBOOSTMODE", "PROCFREQMAX", "PERFEPP"):
        cur = pcfg_get(alias)
        out.append(("OK", alias, "AC %d / DC %d" % cur) if cur else
                   ("WARN", alias, "not exposed by this power scheme"))
    try:
        task = subprocess.run(["schtasks", "/Query", "/TN", "omenctl-profile"],
                              capture_output=True, timeout=15, **NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        task = False
    out.append(("OK" if task else "WARN", "guard",
                "task omenctl-profile (mode %s)" % read_mode() if task else
                "no omenctl-profile task: the limits are not re-applied"))
    return out


def limits_on_target():
    """True when the SMU limits already match the stored mode (guard's no-op)."""
    got = win_pm_limit_values(fresh=True)
    return bool(got) and not limit_problems(tuned_profile(mode_profile(read_mode())), got)


def apply_profile_win(name, ops, boost=True):
    """apply_profile for Windows: same retry-once and read-back contract."""
    p = tuned_profile(name)
    plog("%s profile" % name.upper())
    bad = load_tuning()[1]
    if bad:
        plog("WARN: ignoring %s (%s); built-in limits used" % (PROFILE_FILE, bad))
    exe = ryzenadj_exe()
    problems, rc, taken = [], 0, False
    for attempt in (1, 2):
        for alias, value in win_power_settings(p, boost):
            for flag in ("/setacvalueindex", "/setdcvalueindex"):
                if ops.run(["powercfg", flag, "SCHEME_CURRENT", "SUB_PROCESSOR",
                            alias, str(value)]) != 0 and not ops.dry:
                    plog("WARN: powercfg %s %s=%d failed" % (flag, alias, value))
        ops.run(["powercfg", "/setactive", "SCHEME_CURRENT"])   # makes them live
        if not exe:
            plog("WARN: ryzenadj.exe not found (install-win.ps1 -RyzenAdj, "
                 "or OMENCTL_RYZENADJ); SMU limits not set")
        else:
            rc, out = ops.run_text([exe] + p["ryzenadj"])
            taken = ryzenadj_ok(rc, out, p["ryzenadj"])   # a hint, not the verdict
        if nvidia_ready():
            for args in p["nvidia"]:
                if ops.run(["nvidia-smi"] + args) != 0 and not ops.dry:
                    plog("WARN: nvidia-smi %s failed" % " ".join(args))
        if ops.dry:
            break
        problems = verify_profile_win(name, boost)
        if not problems:
            break
        if attempt == 1:
            plog("WARN: %s not fully applied (%s); retrying once"
                 % (name, "; ".join(problems)))

    print(">>> %s: %s" % (name.upper(), p["label"]))
    if problems:
        if exe and not ops.dry:
            # v0.19.0 on the 88D2 crashes (0xC0000005) once its writes land, and
            # then exits 2816 in a console: its status says little about the SMU.
            plog("WARN: ryzenadj %s: %s (rc=%d)" % (
                name, "SMU accepted it, the read-back disagrees" if taken
                else "no success reported", rc))
        plog("WARN: %s verify failed: %s" % (name, "; ".join(problems)))
        print("!!! %s: not fully applied (%s)" % (name.upper(), "; ".join(problems)))
    else:
        plog("OK %s: %s" % (name.upper(), p["label"]))
    return not problems


def write_mode(mode):
    os.makedirs(os.path.dirname(MODE_FILE), exist_ok=True)
    with open(MODE_FILE, "w") as f:
        f.write(mode)


def peek_mode():
    """The stored mode, read-only (auto if none/invalid). The fan daemon polls
    this every tick to pick its curve, so unlike read_mode it must not write
    the legacy-file migration on every poll."""
    mode = sysfs(MODE_FILE)
    return mode if mode in MODES else "auto"


def read_mode():
    """The stored mode (auto if none). Migrates the older eco/boost files once."""
    mode = sysfs(MODE_FILE)
    if mode in MODES:
        return mode
    mode = ("eco" if os.path.exists(LEGACY_ECO)
            else "quiet" if sysfs(LEGACY_BOOST) == "off" else "auto")
    try:
        write_mode(mode)
        for old in (LEGACY_BOOST, LEGACY_ECO):
            if os.path.exists(old):
                os.unlink(old)
    except OSError:
        pass
    return mode


def source_profile():
    if IS_WIN:
        return "ac" if winrt.on_ac() else "battery"
    ac = power_supply("Mains") or "/sys/class/power_supply/ACAD"
    return "ac" if sysfs(ac + "/online", "0") == "1" else "battery"


def mode_profile(mode):
    """The PROFILES entry a mode resolves to right now."""
    return ("perf" if mode == "perf" else
            "battery" if mode == "eco" or source_profile() != "ac" else
            "quiet" if mode == "quiet" else "ac")


def apply_mode(mode, ops):
    """auto = the envelope of the power source; quiet = auto with boost off;
    eco = the battery envelope whatever the source; perf = everything unlocked.
    Returns True when the read-back matched (or the run was a dry run)."""
    return apply_profile(mode_profile(mode), ops, boost=(mode != "quiet"))


def log_boot_limits():
    """Once per boot, journal the SMU limits the firmware seeded at POST -- how
    you tell whether a BIOS change took effect, since this overwrites them."""
    if os.path.exists(BOOT_SEEN):
        return
    ra = pm_limit_values()
    if all(k in ra for k in SET_LIMITS):
        plog("firmware/POST limits: " + " ".join("%s=%g" % (k, ra[k]) for k in SET_LIMITS))
    try:
        open(BOOT_SEEN, "w").close()
    except OSError:
        pass


def cmd_boost(args):
    """CPU boost is part of the mode: off = quiet, on = auto. It only matters in
    those two (perf needs it on, eco's 2.4 GHz cap is below the base clock)."""
    mode = read_mode()
    want_boost = None
    if args.state in ("on", "off"):
        want_boost = args.state == "on"
        want = "quiet" if args.state == "off" else "auto"
        if mode in ("auto", "quiet"):
            if mode != want:
                write_mode(want)
                apply_mode(want, Ops(False))
        elif args.state == "off":
            print("boost: mode %s needs it as is; switch with `omenctl profile auto|quiet`"
                  % mode)
            return 1
        mode = read_mode()
    if IS_WIN:
        cur = pcfg_get("PERFBOOSTMODE")
        fmax, actual = None, bool(cur and cur[0])
    else:
        fmax = read_int("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
        actual = boost_state() == "1"
    print("boost %s (mode: %s) · max %s GHz"
          % ("on" if actual else "off", mode,
             "%.2f" % (fmax / 1e6) if fmax else "?"))
    return 0 if want_boost is None or actual == want_boost else 1


PROFILE_HELP = """\
modes (the one you choose is remembered across reboots):
  auto    follows the power source: AC or battery envelope (the default)
  quiet   auto with boost off: cooler and quieter
  eco     battery envelope (15 W, 2.4 GHz) kept even on AC
  perf    everything unlocked (54 W, 4.47 GHz): runs hot, fans ramp up

With no mode, shows the one in effect.
"""


def profile_mode(value):
    if value in MODES or value == "guard":     # guard: internal, unlisted
        return value
    raise argparse.ArgumentTypeError(
        "unknown mode %r (choose from auto, quiet, eco, perf)" % value)


@contextlib.contextmanager
def profile_lock():
    """Serialises profile applies: flock on Linux, a named mutex on Windows."""
    if IS_WIN:
        handle = winrt.wait_mutex("Local\\omenctl-profile", 120000)
        try:
            yield
        finally:
            winrt.release_mutex(handle)
    else:
        with open(APPLY_LOCK, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def apply_stored_mode(ops, quiet_if_recent=0.0):
    """Re-apply the stored mode (what `guard` and the watcher do), serialised
    against any other apply, and skipped when another one finished less than
    `quiet_if_recent` seconds ago (udev and the watcher fire together on a
    plug event: the second one has nothing left to fix)."""
    with profile_lock():
        try:
            age = time.time() - os.stat(LAST_APPLY).st_mtime
        except OSError:
            age = 1e9
        if age < quiet_if_recent:
            return None
        log_boot_limits()
        ok = apply_mode(read_mode(), ops)
        if ok is not False:            # a failed apply must not debounce the retry
            open(LAST_APPLY, "w").close()
    return ok


def set_mode(mode, ops):
    """Store `mode` and apply it, serialised against any other apply."""
    write_mode(mode)
    log_boot_limits()
    with profile_lock():
        ok = apply_mode(mode, ops)
        if ok is not False:
            open(LAST_APPLY, "w").close()
    return ok


def cmd_profile(args):
    """Choosing a mode stores it, so it survives reboots and sleeps. `guard` (the
    timer, udev and the watcher re-applying after the firmware clobbers the
    limits; not listed in the help) just re-applies the stored one."""
    if args.mode is None:
        print("%s  (omenctl profile auto|quiet|eco|perf)" % read_mode())
        return 0
    syslog.openlog("omenctl-profile")
    ops = Ops(args.dry_run)
    mode = args.mode
    if mode == "guard":
        if IS_WIN and not ops.dry and limits_on_target():
            return 0               # no ryzenadj write, no nvidia-smi (wakes the dGPU)
        ok = apply_stored_mode(ops, quiet_if_recent=2.0)
        return 0 if ok is not False else 1
    if not ops.dry:
        ok = set_mode(mode, ops)
    else:
        ok = apply_mode(mode, ops)
    print({"auto": ">>> AUTO: follows the power source",
           "quiet": ">>> QUIET: auto with boost off (the power cap does the cooling)",
           "eco": ">>> ECO: battery envelope kept on AC",
           "perf": ">>> PERF: unlocked, stays until another mode is chosen"}[mode])
    return 0 if ok else 1


TUNE_HELP = """\
profiles: perf (mode perf), ac (auto, plugged in), quiet (quiet, plugged in),
          battery (eco, and auto or quiet on battery)

settings:
  slow, stapm   sustained CPU package power, in W
  fast          short peak power, in W
  apu           APU-only limit, in W
  tctl          temperature the CPU throttles at, in C
  cpu           highest CPU clock in MHz, or max
  gpu           NVIDIA clock range in MHz, like 500-1800, or max
  gpu_offset    NVIDIA undervolt: same clocks at a lower voltage, 0 to 150 MHz.
                Try it under load first: too much crashes the driver (Linux)

examples:
  omenctl tune                          show every profile
  omenctl tune perf slow=45 stapm=45 fast=55 tctl=85
  omenctl tune battery cpu=2000 -n      check it, change nothing
  omenctl tune quiet gpu=500-1200 gpu_offset=50
  omenctl tune perf reset               back to the built-in values

The CPU values and gpu_offset are read back after every apply. Watt limits need an AMD CPU.
"""


def tune_table(tuning):
    """The profiles as aligned rows; * marks a value that is not the built-in one."""
    rows = [["profile"] + list(TUNE_KEYS)]
    for name in PROFILES:
        mine = tuning.get(name, {})
        base = profile_values(PROFILES[name])
        values = dict(base, **mine)
        rows.append([name] + ["%s%s" % (values[k], "*" if values[k] != base[k] else "")
                              for k in TUNE_KEYS])
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) if i == 0 else c.rjust(w)
                      for i, (c, w) in enumerate(zip(r, widths))) for r in rows]


def cmd_tune(args):
    """Show or change the power profiles. A change is checked as a set, saved, and
    applied at once (with the usual read-back) when that profile is in use."""
    tuning, bad = load_tuning()
    if bad:
        print("%s is ignored: %s" % (PROFILE_FILE, bad), file=sys.stderr)
        if args.profile and not args.dry_run:
            print("fix or delete it first", file=sys.stderr)
            return 1
    if args.profile is None or not args.settings:
        print("\n".join(tune_table(tuning)))
        print("W, C and MHz. * = changed. In use: %s (mode %s)"
              % (mode_profile(read_mode()), read_mode()))
        return 1 if bad else 0
    name = args.profile
    try:
        if args.settings == ["reset"]:
            mine = {}
        else:
            given = {}
            for item in args.settings:
                key, eq, value = item.lower().partition("=")
                if not eq:
                    raise ValueError("%r: write settings as name=value, or just reset" % item)
                if key in TUNE_LIMITS and not IS_WIN and not has_smu():
                    raise ValueError("%s: watt and Tctl limits need an AMD CPU" % key)
                if key == "gpu_offset" and IS_WIN:
                    raise ValueError("gpu_offset: Linux only")
                given[key] = value
            mine = check_settings(name, dict(tuning.get(name, {}), **given))
    except ValueError as e:
        print("omenctl tune: %s" % e, file=sys.stderr)
        return 2
    base = profile_values(PROFILES[name])
    tuning[name] = {k: v for k, v in mine.items() if v != base[k]}
    if not args.dry_run:
        save_tuning(tuning)
    print("\n".join(tune_table(tuning)))
    tested = profile_values(PROFILES["perf"])       # the highest values ever measured
    over = [k for k in TUNE_LIMITS if tuning[name].get(k, 0) > tested[k]]
    if over:
        print("note: %s above the highest value tested (%s); watch the temperatures"
              % (", ".join(over), ", ".join("%s %d %s" % (k, tested[k], TUNE_LIMITS[k][4])
                                            for k in over)))
    if args.dry_run:
        print("dry run: nothing saved, nothing applied")
        return 0
    if mode_profile(read_mode()) != name:
        print("saved; used the next time the %s profile applies" % name)
        return 0
    if not IS_WIN:
        syslog.openlog("omenctl-profile")
    if apply_stored_mode(Ops(False)) is False:
        print("saved, but it did not fully apply. To go back: omenctl tune %s reset" % name)
        return 1
    print("saved and applied")
    return 0


# ----------------------------------------------------------------- charge --
# Two means, both forgotten by the EC when the adapter is unplugged, so the watcher sets
# them again (docs/research/battery.md):
# - the EC's own limit, a byte outside the 256 ACPI registers. The EC keeps to it alone.
#   But above that level it runs the laptop from the battery down to it, so omenctl
#   only turns it on at or below the level;
# - HP's "charge inhibit" mode, which stops charging and nothing else. It has no level:
#   omenctl turns it on and off. Used above the level, over 90 %, and where the EC's
#   limit is not recognised.

DEV_MEM, EC_WINDOW, EC_WINDOW_SIZE = "/dev/mem", 0xFE700000, 0x1000

MBDC = 0xA6                 # low five bits: the charge mode; bit 4 is set by the EC
CHARGE_HOLD = 0x0C          # mode 3: do not charge
MBDC_INHIBIT, MBDC_DISCHARGE, MBDC_ACK = 0x04, 0x02, 0x10
CHARGE_RANGE = (50, 95)     # % -- limits accepted
CHARGE_GAP = 5              # % -- charging starts again this far below the limit
CHARGE_EVERY = 10.0         # s -- how often the watcher looks at the level
CHARGE_RETRY = 300.0        # s -- after the EC refused
CHARGE_FILE = "/var/lib/omenctl/charge-limit"
CHARGE_LOCK = "/run/omenctl-charge.lock"

EC_LIMIT, EC_LIMIT_STATE = 0x475, 0x476     # 0x80 | level; what the EC does with it
EC_GAUGE = 0x396                            # %, what the EC compares with the level
EC_POWER, EC_ADAPTER = 0x340, 0x08
EC_LIMIT_ON, EC_LIMIT_IDLE = 0x80, 0x3C
EC_LIMIT_CLEAR = 0x80       # a level the EC refuses: it resets the byte and ends a discharge
EC_LIMIT_RANGE = (20, 90)   # % -- what the EC accepts
ec_limit_refused = False    # set once: this EC does not answer as expected


@contextlib.contextmanager
def ec_window(write=False):
    """The EC's memory 0x000-0xFFF, that the BIOS declares as H2RA. ACPI register NN is
    byte 0x3NN of it."""
    import mmap
    fd = os.open(DEV_MEM, (os.O_RDWR if write else os.O_RDONLY) | os.O_SYNC)
    try:
        window = mmap.mmap(fd, EC_WINDOW_SIZE, offset=EC_WINDOW,
                           access=mmap.ACCESS_WRITE if write else mmap.ACCESS_READ)
    finally:
        os.close(fd)
    with window:
        yield window


def ec_limit_known(ec, mbdc):
    """Whether the bytes look like the limit of the firmware this was read from."""
    level = ec[EC_LIMIT]
    low, high = EC_LIMIT_RANGE
    return (ec[0x300 + MBDC] == mbdc and ec[EC_GAUGE] <= 100
            and (level == EC_LIMIT_IDLE or level & EC_LIMIT_ON and low <= level & 0x7F <= high)
            and ec[EC_LIMIT_STATE] in (0, 0x10, 0x20, 0x40, 0x80))


def ec_limit_set(ec, level):
    """Turn the EC's limit on. False, with the byte put back, if the EC ignores it."""
    ec[EC_LIMIT] = EC_LIMIT_ON | level
    for _ in range(50):             # the EC looks at it once a second
        time.sleep(0.1)
        if ec[EC_LIMIT] != EC_LIMIT_ON | level:
            return False            # the EC refused the level, or the adapter just left
        if ec[EC_LIMIT_STATE] in (0x10, 0x40):
            return True
    ec[EC_LIMIT] = EC_LIMIT_CLEAR
    time.sleep(2)
    if ec[EC_LIMIT] == EC_LIMIT_CLEAR:
        ec[EC_LIMIT] = EC_LIMIT_IDLE
    return False


def ec_limit_clear(ec):
    ec[EC_LIMIT] = EC_LIMIT_CLEAR
    for _ in range(50):
        time.sleep(0.1)
        if (ec[EC_LIMIT] == EC_LIMIT_IDLE and not ec[EC_LIMIT_STATE]
                and not ec[0x300 + MBDC] & MBDC_DISCHARGE):
            return
    raise OSError("the EC did not drop its charge limit")


def charge_limit():
    """The stored limit in %, or None when there is none (or on Windows)."""
    value = None if IS_WIN else read_int(CHARGE_FILE)
    return value if value and CHARGE_RANGE[0] <= value <= CHARGE_RANGE[1] else None


def charge_wanted(limit, pct, held):
    """Whether charging should be off now. Between the two levels nothing changes,
    so the battery is not topped up again and again."""
    if limit is None or pct is None:
        return False
    if pct >= limit:
        return True
    return held and pct > limit - CHARGE_GAP


def charge_step(rig, limit, ec=None):
    """Do what the limit needs now. `ec` is ec_window(), or None to do without the EC's
    own limit. -> 'handed to the EC', 'held', 'released', or None when nothing changed.
    Raises OSError when the EC does not confirm, with the mode cleared."""
    global ec_limit_refused
    reg = rig.ec_read(MBDC)[0]
    if ec is not None and (ec_limit_refused or not ec_limit_known(ec, reg)):
        ec = None
    on = ec is not None and ec[EC_LIMIT] & EC_LIMIT_ON
    # A limit still on means the adapter is in, even while the EC runs from the battery
    # to come down to its level, when Linux sees no adapter.
    if not on and source_profile() != "ac":
        return None                 # nothing charges, and the EC clears both by itself
    own = ec is not None and limit is not None and limit <= EC_LIMIT_RANGE[1]
    done = None
    if on:
        if own and ec[EC_LIMIT] == EC_LIMIT_ON | limit and ec[EC_GAUGE] <= limit:
            return None
        ec_limit_clear(ec)
        reg, done = rig.ec_read(MBDC)[0], "released"
    if reg & MBDC_DISCHARGE:
        return done                 # HP's forced discharge: someone else's
    held = bool(reg & MBDC_INHIBIT)
    idle = reg & 0xE0               # the other bits are not ours
    if own and ec[EC_GAUGE] <= limit:
        if held:
            rig.ec_write(MBDC, idle)        # it would win over the limit
        if ec_limit_set(ec, limit):
            return "handed to the EC"
        if not ec[EC_POWER] & EC_ADAPTER:
            return None             # unplugged meanwhile
        print("charge limit: the EC does not keep it, omenctl does", flush=True)
        ec_limit_refused, own, held = True, False, False
    bat = power_supply("Battery") or "/sys/class/power_supply/BAT0"
    want = own or charge_wanted(limit, read_int(bat + "/capacity"), held)
    if want == held:
        return done
    if not want:
        rig.ec_write(MBDC, idle)
        return "released"
    rig.ec_write(MBDC, idle | CHARGE_HOLD)
    for _ in range(30):             # the EC answers within ~200 ms
        time.sleep(0.1)
        if rig.ec_read(MBDC)[0] & 0x1F == CHARGE_HOLD | MBDC_ACK:
            return "held"
    rig.ec_write(MBDC, rig.ec_read(MBDC)[0] & 0xE0)
    raise OSError("the EC did not accept the charge hold")


def charge_sync(limit):
    """charge_step() on the real EC, one caller at a time. `limit` is a function, read
    under the lock: a watcher tick cannot bring back a limit that was just removed."""
    if not os.path.isdir("/sys/module/ec_sys"):
        subprocess.run(["modprobe", "ec_sys", "write_support=1"], stderr=subprocess.DEVNULL)
    with open(CHARGE_LOCK, "w") as lock, contextlib.ExitStack() as opened:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rig = open_rig(0, writable=True)
        opened.callback(rig.close)
        ec = None
        if model_verified():
            with contextlib.suppress(OSError):      # no /dev/mem: the mode does it alone
                ec = opened.enter_context(ec_window(write=True))
        return charge_step(rig, limit(), ec)


def ec_keeps(limit):
    """Whether the EC holds this limit by itself right now."""
    try:
        with ec_window() as ec:
            return ec[EC_LIMIT] == EC_LIMIT_ON | limit
    except OSError:
        return False


class ChargeKeeper:
    """The watcher's side: with no limit set, it never touches the EC."""

    def __init__(self):
        self.limit, self.next = None, 0.0

    def tick(self):
        limit, now = charge_limit(), time.monotonic()
        if limit == self.limit and (limit is None or now < self.next):
            return
        self.limit, self.next = limit, now + CHARGE_EVERY
        try:
            done = charge_sync(charge_limit)
        except OSError as e:
            self.next = now + CHARGE_RETRY
            print("charge limit: %s" % e, flush=True)
            return
        if done:
            print("charge %s (limit %s)" % (done, "%d%%" % limit if limit else "off"),
                  flush=True)


def charge_percent(value):
    if value in ("off", "release"):     # release: internal, unlisted (see cmd_charge)
        return value
    try:
        pct = int(value.rstrip("%"))
    except ValueError:
        pct = 0
    if not CHARGE_RANGE[0] <= pct <= CHARGE_RANGE[1]:
        raise argparse.ArgumentTypeError("%r: a level from %d to %d, or off"
                                         % (value, *CHARGE_RANGE))
    return pct


def cmd_charge(args):
    """Show, set or remove the charge limit. `release` is the watch unit's stop path: it
    ends a hold but keeps the limit. At shutdown it leaves the EC as it is, so that a
    laptop switched off on its charger is not filled up."""
    def systemctl(*argv):
        try:
            return subprocess.run(["systemctl", *argv], capture_output=True, text=True,
                                  timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return "?"

    if args.level == "release":
        if (charge_limit() is None or not model_verified()
                or systemctl("is-system-running") == "stopping"):
            return 0
        charge_sync(lambda: None)
        return 0
    if IS_WIN or not model_verified():
        print("omenctl charge: only on Linux, on the board it was measured on (%s)"
              % "/".join(SUPPORTED_BOARDS), file=sys.stderr)
        return 1
    if args.level == "off":
        with contextlib.suppress(FileNotFoundError):
            os.unlink(CHARGE_FILE)
        charge_sync(lambda: None)
    elif args.level is not None:
        os.makedirs(os.path.dirname(CHARGE_FILE), exist_ok=True)
        with open(CHARGE_FILE, "w") as f:
            f.write("%d\n" % args.level)
        charge_sync(charge_limit)
    limit = charge_limit()
    bat = power_supply("Battery") or "/sys/class/power_supply/BAT0"
    print("limit %s, battery at %s%% (%s)" % (
        "off: charges to 100%" if limit is None else
        "%d%%, kept by the EC" % limit if ec_keeps(limit) else "%d%%" % limit,
        read_int(bat + "/capacity"), sysfs(bat + "/status", "?")))
    if limit is not None and systemctl("is-active", "omenctl-watch.service") != "active":
        print("omenctl-watch.service is not running, and it is what holds the limit: "
              "sudo systemctl enable --now omenctl-watch.service", file=sys.stderr)
        return 1
    return 0


# --------------------------------------------------------------- keyboard --
# The 88D2's white keyboard light is one byte of the EC's memory: 1 on, 0 off. The
# Fn-row key flips the same byte, and the EC applies a change within 10 ms (checked by
# eye, 2026-12-26). It is not one of the 256 ACPI registers, so ec_sys cannot reach it:
# it sits in the window that the BIOS declares as H2RA. Only that byte is ever written.

KBD_WANTED, KBD_APPLIED = 0x8FF, 0x8FE
KBD_TYPE = 0x3E2            # ACPI byte 0xE2 (KBT0): 0 = plain white


def keyboard_light(state=None):
    """Read the keyboard light, or set it: True, False or "toggle". -> True when on.
    OSError when the bytes do not look as expected, before anything is written."""
    with ec_window(write=state is not None) as ec:
        if ec[KBD_TYPE] != 0 or ec[KBD_WANTED] > 1 or ec[KBD_APPLIED] > 1:
            raise OSError("the EC does not describe a plain white keyboard light")
        if state is not None:
            want = int(not ec[KBD_WANTED] if state == "toggle" else state)
            ec[KBD_WANTED] = want
            for _ in range(20):
                if ec[KBD_APPLIED] == want:
                    break
                time.sleep(0.01)
            else:
                raise OSError("the EC did not apply the change")
        return bool(ec[KBD_APPLIED])


def cmd_keyboard(args):
    if IS_WIN or not model_verified():
        print("omenctl keyboard: only on Linux, on the board it was measured on (%s)"
              % "/".join(SUPPORTED_BOARDS), file=sys.stderr)
        return 1
    try:
        on = keyboard_light({"on": True, "off": False}.get(args.state, args.state))
    except OSError as e:
        print("omenctl keyboard: %s" % e, file=sys.stderr)
        return 1
    print("keyboard light %s" % ("on" if on else "off"))
    return 0


# -------------------------------------------------------------- fan alarm --
# On the 88D2 the EC compares the speed it asks for with the one it measures. A fan
# that should turn and reads 0 rpm is stopped and started again every 3 s; after 16 s
# the EC raises a flag, and drops it when the fan turns. It does so for omenctl's
# setpoints and for HP's own curve, and never for a fan set to 0 %. Read from the
# firmware and replayed offline, never provoked (docs/research/safety.md).

FAN_FAULT, FAN_STUCK = 0x9F, 0x80
FAN_ALARM_EVERY = 5.0       # s -- how often the watcher looks at the flag
FAN_ALARM_QUIET = 600.0     # s -- a fan that comes and goes must not spam the desktop


def fan_fault(rig):
    """True when the EC reports a stuck fan, None where that flag is not known."""
    if IS_WIN or not model_verified():
        return None
    try:
        return bool(rig.ec_read(FAN_FAULT)[0] & FAN_STUCK)
    except (OSError, IndexError):
        return None


def fan_rpms(rig):
    return [read_int(rig.hp + "/fan%d_input" % i) if rig.hp else None for i in (1, 2)]


def stuck_fans(rpms):
    """The flag does not say which fan: the one that reads 0 rpm is."""
    names = [name for name, rpm in zip(("CPU", "GPU"), rpms) if rpm == 0]
    return "%s fan%s" % (" and ".join(names), "s" * (len(names) > 1)) if names else "a fan"


def desktop_notify(title, body, urgency="normal"):
    """Show a notification in every open desktop session, from a system service.
    A session bus only accepts its own user, so notify-send runs as that user.
    -> False when nobody could be told."""
    import pwd
    told = False
    for bus in glob.glob("/run/user/[0-9]*/bus"):
        uid = int(bus.split("/")[3])
        if uid < 1000:              # the login screen
            continue
        try:
            done = subprocess.run(
                ["notify-send", "-a", "omenctl", "-i", "omenctl", "-u", urgency, title, body],
                user=uid, group=pwd.getpwuid(uid).pw_gid, extra_groups=[], timeout=5,
                env={"PATH": "/usr/bin:/bin", "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + bus},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, KeyError, subprocess.SubprocessError):
            continue
        told = told or done.returncode == 0
    return told


class FanAlarm:
    """The watcher's side: reads the flag, writes nothing. Until a session is open to
    show the notification, it is kept and tried again."""

    def __init__(self):
        self.fault = self.told = False
        self.next = self.quiet = 0.0

    def tick(self):
        now = time.monotonic()
        if now < self.next:
            return
        self.next = now + FAN_ALARM_EVERY
        try:
            rig = open_rig(0)
        except OSError:
            return
        try:
            fault, who = fan_fault(rig), stuck_fans(fan_rpms(rig))
        finally:
            rig.close()
        if fault is None:
            return
        if fault != self.fault:
            print("fan alarm: %s" % ("%s stopped but should be turning" % who if fault
                                     else "over, the fans turn as asked"), flush=True)
            self.fault = fault
        if fault and not self.told and now >= self.quiet:
            self.told = desktop_notify(
                "Fan stopped: %s" % who,
                "It should be turning, but it reads 0 rpm. The laptop keeps trying to start it. "
                "If it stays stopped, save your work, shut down and have the fan checked.",
                "critical")
        elif not fault and self.told:
            desktop_notify("Fan turning again", "The laptop no longer reports a stopped fan.")
            self.told, self.quiet = False, now + FAN_ALARM_QUIET


# ------------------------------------------------------------------ watch --
# Re-applies the stored mode the instant the firmware clobbers the limits.
# Ported from power-profile-watch; two independent ways the limits leave the
# profile, with different signatures:
#
# 1. A write to platform_profile. inotify works on that attribute, so it is
#    caught the moment it happens (the EC re-applies its own limits within ~1 s).
# 2. Drift with NOTHING written (seen ~1-2 min after an apply, and after S3
#    resume): invisible to inotify, so the limits are polled. Reading them is
#    nearly free -- the SMU PM table is one read(), no SMU command, no ACPI call.
#
# The same loop looks at the power source, because `auto` and `quiet` follow it and
# the firmware does not always move the limits when the charger comes or goes.
#
# The profile is only re-applied when the values actually move.

IN_MODIFY, IN_CLOSE_WRITE, IN_NONBLOCK = 0x2, 0x8, 0o4000
WATCH_DEBOUNCE = 0.4        # one write = MODIFY then CLOSE_WRITE: coalesce
WATCH_POLL = 1.0
WATCH_MIN_INTERVAL = 3.0    # never re-apply more often: a flapping EC must not spin us
WATCH_BOOT = 180.0          # the firmware's boot-time change comes at 125-130 s
WATCH_RESUME = 10.0         # and its resume-time ones within ~3 s


def pm_limits():
    """Rounded SET_LIMITS values from the PM table, or None."""
    got = pm_limit_values()
    if not all(k in got for k in SET_LIMITS):
        return None
    return tuple(round(got[k], 1) for k in SET_LIMITS)


def describe(lim):
    return "limits unavailable" if lim is None else "/".join("%g" % v for v in lim[:3])


def describe_move(old, new):
    """STAPM/fast/slow before and after, then the APU and Tctl limits if they moved."""
    extra = ["%s %g -> %g %s" % (name, old[i], new[i], unit)
             for i, name, unit in ((3, "apu", "W"), (4, "tctl", "C")) if old[i] != new[i]]
    return "limits moved %s -> %s%s" % (describe(old), describe(new),
                                        " (%s)" % ", ".join(extra) if extra else "")


def slept():
    """Seconds spent suspended since boot: it jumps when the machine wakes."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


def drain(fd):
    try:
        while os.read(fd, 4096):
            pass
    except OSError:
        pass


def target_pm_limits():
    """The PM-table tuple the stored mode should produce (for the watcher)."""
    want = expected_limits(tuned_profile(mode_profile(read_mode())))
    if not all(k in want for k in SET_LIMITS):
        return None
    return tuple(round(want[k], 1) for k in SET_LIMITS)


class Watcher:
    """When the stored mode has to be applied again. `known` is the limits it
    expects to keep seeing, `source` the power source of the last apply."""

    def __init__(self):
        self.last = self.source = self.known = self.woke = None
        self.slept = slept()

    @staticmethod
    def on_target():
        return not limit_problems(tuned_profile(mode_profile(peek_mode())), pm_limit_values())

    def reapply(self, reason):
        """Apply the stored mode. Too soon after the last attempt it does nothing and
        keeps `known` and `source` as they are, so the next tick asks again."""
        if self.last is not None and time.monotonic() - self.last < WATCH_MIN_INTERVAL:
            return
        self.last = t0 = time.monotonic()
        source = source_profile()           # before the apply: a later change must show
        try:
            done = apply_stored_mode(Ops(False), quiet_if_recent=1.0)
        except OSError as e:
            print("FAILED to re-apply after %s: %s" % (reason, e), flush=True)
            done = False
        else:
            print("skipped after %s: another apply just ran" % reason if done is None else
                  "%s after %s in %.2fs" % ("re-applied" if done else "FAILED to apply",
                                            reason, time.monotonic() - t0), flush=True)
        if done is None:
            done = self.on_target()         # did that other apply see this change?
            if not done:
                source = self.source
        self.source = source
        # Never what the table says now: the firmware writes its limits one by one,
        # 0.1 s apart, and one landing after the read-back would become the reference.
        self.known = target_pm_limits()

    def phase(self):
        """When a drift happened, for the journal: the firmware has its own habits."""
        now = time.monotonic()
        if self.woke is not None and now - self.woke < WATCH_RESUME:
            return " [resume]"
        return " [boot]" if now < WATCH_BOOT else ""

    def tick(self, event=None):
        """One look at the machine; `event` names a platform_profile write."""
        asleep = slept()
        if asleep - self.slept > 1.0:
            self.woke = time.monotonic()
        self.slept = asleep
        cur, reason = pm_limits(), event
        if reason is None and peek_mode() in ("auto", "quiet"):
            source = source_profile()
            if source != self.source:
                reason = "power source -> %s" % source
        if reason is None and None not in (cur, self.known) and cur != self.known:
            if not self.on_target():        # on target: someone else applied the mode
                reason = describe_move(self.known, cur) + self.phase()
        if reason is not None:
            self.reapply(reason)
        elif cur is not None:
            self.known = cur


def cmd_watch(_args):
    import ctypes
    import ctypes.util
    import select
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    syslog.openlog("omenctl-profile")
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    fd = libc.inotify_init1(IN_NONBLOCK)
    if fd < 0:
        sys.exit("omenctl watch: inotify_init1 failed")
    if libc.inotify_add_watch(fd, PLATFORM_PROFILE.encode(),
                              IN_MODIFY | IN_CLOSE_WRITE) < 0:
        sys.exit("omenctl watch: cannot watch %s (errno %d)"
                 % (PLATFORM_PROFILE, ctypes.get_errno()))
    print("watching %s, the power source and the SMU limits (now %s)"
          % (PLATFORM_PROFILE, describe(pm_limits())), flush=True)
    # Known-good state first: a watcher started while the limits are already off
    # target would otherwise adopt the wrong values and never correct them.
    watcher = Watcher()
    charge, alarm = ChargeKeeper(), FanAlarm()
    watcher.reapply("startup")
    print("baseline after startup apply: %s" % describe(pm_limits()), flush=True)
    while not stop:
        event = None
        if select.select([fd], [], [], WATCH_POLL)[0]:
            drain(fd)
            time.sleep(WATCH_DEBOUNCE)
            drain(fd)
            event = "platform_profile -> %r" % sysfs(PLATFORM_PROFILE, "?")
        watcher.tick(event)
        charge.tick()
        alarm.tick()
    return 0


def cmd_run(args):
    if IS_WIN:
        if winrt.omenmon_running():
            print("omenctl run: OmenMon is running and writes the same EC "
                  "registers; stop it first (Task Scheduler -> OmenMon)", flush=True)
            return 1
        lock = winrt.acquire_lock()
        if lock is None:
            print("omenctl run: another instance already owns the fans", flush=True)
            return 1
    else:
        lock = open(LOCK, "w")                # kept open (= held) until we exit
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("omenctl run: another instance already owns the fans "
                  "(systemctl stop omenctl, or stop the other one)", flush=True)
            return 1
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    rig = open_rig(args.gpu_offset, writable=True)
    record_map_in_use(rig)          # before the first write
    load_curve_file()
    fans = FANS
    curve_stamp = curve_mtime()

    try:
        regs = rig.ec_read(SET_CPU, 4)
    except OSError as e:
        print("run: initial EC read failed (%s); recovery write" % e, flush=True)
        try:
            for reg in (SET_CPU, SET_GPU):
                rig.ec_write(reg, RESET_VALUE)
            regs = rig.ec_read(SET_CPU, 4)
        except OSError as e2:
            print("run: EC still unavailable (%s); giving up" % e2, flush=True)
            rig.close()
            return 1
    idx = {f["write_reg"]: initial_index(f["thr"], regs[f["write_reg"] - SET_CPU + 2])
           for f in fans}
    # Hysteresis state per curve set: switching modes mid-load then resumes
    # each curve where it left off instead of re-deriving it from the duty.
    perf_idx = {f["write_reg"]: initial_index(
        active_thr(i, "perf"), regs[f["write_reg"] - SET_CPU + 2])
        for i, f in enumerate(fans)}
    # HP's curve was read and measured on this board only
    hp = HpHandoff() if not IS_WIN and getattr(rig, "map", None) is None else None
    hp_curve_flag(False)
    on_hp = set()       # fans on HP's curve; logged on every change
    cur_mode = None     # mode whose curve is active; logged on every change
    notified = False
    read_fails = failsafe_fails = 0
    write_fails = {f["write_reg"]: 0 for f in fans}
    try:
        os.unlink(FAN_OVERRIDE)               # a fresh start is always on the curve
    except OSError:
        pass
    print("run: owning setpoints %s (contract: 255 on exit + watchdog)"
          % getattr(rig, "map", "0x2C/0x2D"), flush=True)

    while not stop:
        try:
            cpu, gpu, regs = rig.temps()
            if not plausible_temps(cpu, gpu):
                # One re-read absorbs a blip; a second bad value counts as a
                # failed read (hold the fans, then fail safe) rather than
                # feeding 144 C to the curve and pinning both fans at 100 %.
                cpu, gpu, regs = rig.temps()
            if not plausible_temps(cpu, gpu):
                raise OSError("implausible EC temperature (cpu %g C, gpu %g C)"
                              % (cpu, gpu))
            if hp:
                hp_temps = [rig.ec_read(r)[0] for r in (HP_CPU_TEMP, HP_GPU_TEMP)]
                hp.update(*(t if t <= PLAUSIBLE_TEMP[1] else 0 for t in hp_temps))
            read_fails = failsafe_fails = 0
        except OSError as e:
            read_fails += 1
            print("read failed (%d): %s" % (read_fails, e), flush=True)
            try:
                rig.open()                         # descriptors may have gone stale
            except OSError:
                pass
            if read_fails >= 3:                    # fail safe: full speed
                failed = 0
                for f in fans:
                    try:
                        rig.ec_write(f["write_reg"], 100)
                    except OSError as e:
                        failed += 1
                        print("fail-safe write failed: %s" % e, flush=True)
                if failed:
                    failsafe_fails += 1
                    if failsafe_fails >= 5:
                        print("giving up; EC unavailable, unit stop path will reset",
                              flush=True)
                        return 1
                else:
                    failsafe_fails = 0
            time.sleep(1)
            continue

        stamp = curve_mtime()
        if stamp != curve_stamp:
            if load_curve_file():
                for i, f in enumerate(fans):
                    wr = f["write_reg"]
                    idx[wr] = min(idx.get(wr, 0), len(f["thr"]) - 1)
                    perf_idx[wr] = min(perf_idx.get(wr, 0),
                                        len(active_thr(i, "perf")) - 1)
                print("run: curve reloaded from %s" % CURVE_FILE, flush=True)
            else:
                print("run: ignoring invalid or missing %s (keeping the old curve)"
                      % CURVE_FILE, flush=True)
            curve_stamp = stamp

        mode = peek_mode()          # perf follows the steeper perf curve
        if mode != cur_mode:
            cur_mode = mode
            print("run: %s fan curve active (mode %s)"
                  % ("perf" if mode == "perf" else "default", mode), flush=True)

        critical = cpu >= CRITICAL_TEMP or gpu >= CRITICAL_TEMP
        manual = overrides_read()
        demands, temps = [], []
        for i, f in enumerate(fans):
            wr = f["write_reg"]
            temp = fan_temp(f, cpu, gpu)
            temps.append(temp)
            thr = active_thr(i, mode)
            state = perf_idx if mode == "perf" else idx
            state[wr] = step(thr, temp, state[wr])     # keeps the curve state warm
            demands.append(thr[state[wr]][2])
        demands = coupled_demands(demands, mode)       # shared heatpipes (perf)
        status, was_on_hp = [], set(on_hp)
        for i, f in enumerate(fans):
            wr = f["write_reg"]
            temp = temps[i]
            target = 100 if critical else demands[i]
            tag = ""
            if wr in manual and not critical:
                target, tag = manual[wr], " manual"
            target = min(target, f["speed_max"])
            if hp and not critical and wr not in manual:
                target = hp.target(wr, target, regs[wr - SET_CPU + 2])
            (on_hp.add if target == RESET_VALUE else on_hp.discard)(wr)
            shown = "HP curve" if target == RESET_VALUE else "%d%%" % target
            status.append("%s %s(%.0fC)%s" % (f["name"].split()[0], shown, temp, tag))
            current = regs[wr - SET_CPU]
            if current != target:
                try:
                    rig.ec_write(wr, target)
                    write_fails[wr] = 0
                    print("set 0x%02X %d -> %d" % (wr, current, target), flush=True)
                except OSError as e:
                    write_fails[wr] += 1
                    print("write failed 0x%02X (%d): %s" % (wr, write_fails[wr], e),
                          flush=True)

        if on_hp != was_on_hp:
            hp_curve_flag(bool(on_hp))
            print("run: HP's curve runs %s (EC: CPU %d C, GPU %d C)"
                  % (" and ".join("0x%02X" % r for r in sorted(on_hp)) or "no fan",
                     *hp_temps), flush=True)

        # Finish both setpoints, even if the first fan just hit its limit.
        if any(count >= 5 for count in write_fails.values()):
            print("giving up; unit stop path will reset", flush=True)
            return 1

        sd_notify("WATCHDOG=1\nSTATUS=%s" % " ".join(status))
        if not notified:
            sd_notify("READY=1")
            notified = True
        time.sleep(1)

    # clean stop: release the latch ourselves before the unit's stop path runs
    if IS_WIN:
        if not release_latch(rig):
            print("reset on exit incomplete (see above)", flush=True)
        rig.close()
        return 0
    rig.close()
    args.raw = True                      # we ARE the daemon: only write the 255s
    return cmd_reset(args)


def cmd_supervise(args):
    """Windows wrapper: run the daemon as a child and release the latch (255)
    when it exits, however it died (crash, OOM, hard kill). The child still
    writes its own 255 on a clean stop; this is the belt to that braces."""
    if not IS_WIN:
        return cmd_run(args)
    if winrt.omenmon_running():
        print("omenctl supervise: OmenMon is running; stop it first", flush=True)
        return 1
    winrt.reset_stop_event()
    cmd = [sys.executable, os.path.abspath(__file__), "run"]
    off = getattr(args, "gpu_offset", None)
    if off is not None:
        cmd += ["--gpu-offset", str(off)]
    child = subprocess.Popen(cmd, stdout=sys.stdout, stderr=sys.stderr)
    try:
        rc = child.wait()
    except KeyboardInterrupt:
        winrt.set_stop_event()
        rc = child.wait()
    # The child is gone. Release only if nobody else owns the fans now: a child
    # that exited because another instance holds the lock (or because OmenMon is
    # running) must not clear the owner's setpoints. Taking the lock ourselves is
    # what proves exclusive ownership, and it also closes the race with a `start`
    # that could grab it between a check and the write.
    if winrt.omenmon_running():
        print("supervisor: OmenMon is running; not releasing", flush=True)
        return rc
    guard = winrt.acquire_lock()          # kept open until this process exits
    if guard is None:
        print("supervisor: another instance owns the fans; not releasing", flush=True)
        return rc
    try:
        rig = Rig(0, writable=True)
        ok = release_latch(rig)
        rig.close()
    except OSError as e:
        print("supervisor: release failed: %s" % e, flush=True)
        return 1
    if not ok:
        print("supervisor: release incomplete (see above)", flush=True)
        return 1
    print("supervisor: released 0x2C/0x2D -> 255", flush=True)
    return rc


def model_info():
    if IS_WIN:
        return winrt.model_info()
    root = os.environ.get("OMENCTL_DMI_DIR", "/sys/class/dmi/id")
    return (sysfs(root + "/product_name", ""),
            sysfs(root + "/board_name", ""))


def bios_version():
    if IS_WIN:
        return winrt.bios_version() or ""
    root = os.environ.get("OMENCTL_DMI_DIR", "/sys/class/dmi/id")
    return sysfs(root + "/bios_version", "")


def model_verified():
    """True on the board the EC map in this file was measured on."""
    product, board = model_info()
    return product.startswith(SUPPORTED_PRODUCT) and board in SUPPORTED_BOARDS


def model_supported():
    """-> (fan control available, product, board): measured in this repo, or
    calibrated on this very machine."""
    product, board = model_info()
    return (model_verified() or board_calibration(board) is not None,
            product, board)


def fan_support():
    """One line for `probe`: where fan control stands on this machine."""
    board = model_info()[1]
    if model_verified():
        return "yes (verified %s)" % board
    fmap = board_calibration(board)
    if fmap:
        return "yes (calibrated on this machine: %s)" % fmap
    if board in BLOCKED_BOARDS:
        return "no (this EC must not be written; see docs/laptops.md)"
    if IS_WIN:
        return "no (board not verified; fan commands are disabled)"
    return "no (not calibrated yet; see `sudo omenctl calibrate`)"


def command_needs_fan_board(args):
    """Fan commands need a verified or calibrated board. `reset --raw` is the
    emergency latch release and skips this gate: it must write the 255s even when
    the DMI is unreadable. It picks its own registers (open_release_rig)."""
    if args.cmd == "reset" and getattr(args, "raw", False):
        return False
    return args.cmd in FAN_COMMANDS


def check_fan_board(cmd):
    """Refuse fan commands on hardware the EC fan map was not measured on.

    Power (`profile`, `boost`, `watch`), `doctor` and `probe` stay available:
    they use ryzen_smu/ryzenadj and sysfs, not the EC fan setpoints.
    OMENCTL_DMI_DIR only exists so the refusal can be tested without such a
    machine; it is not a way around the check."""
    ok, product, board = model_supported()
    if ok:
        return
    if board in BLOCKED_BOARDS:
        tail = ("This model lays its EC out differently and writing it is unsafe, "
                "so fan control stays off.")
    elif IS_WIN:
        tail = ("To report this board, run `omenctl doctor` and `omenctl probe "
                "--json` and open an issue with both outputs.")
    else:
        tail = ("To enable the fans here, run `sudo omenctl calibrate`: it only "
                "reads, and says whether this laptop can be calibrated.")
    sys.exit(
        "omenctl: `%s` needs a verified or calibrated fan board. The built-in EC "
        "map was measured on the %s*xxx (board %s).\n"
        "  this machine: product=%r board=%r\n"
        "Power and monitoring still work: `sudo omenctl profile ...`, "
        "`sudo omenctl boost ...`, `sudo omenctl probe`.\n%s"
        % (cmd, SUPPORTED_PRODUCT, "/".join(SUPPORTED_BOARDS), product, board, tail))


def probe_win(args):
    """Windows half of `probe`: the same capability verdict from registry,
    ryzenadj.exe, nvidia-smi and the WinRing0 driver source. Read-only."""
    fan_ok, product, board = model_supported()
    lim = pm_limit_values()
    ra = ryzenadj_exe()
    smi = shutil.which("nvidia-smi")
    driver = winrt._driver_source()
    p = winrt.power_state(lim, None, None, None, read_mode())
    bat = ("%d%% %s" % (p["bat_pct"], p["bat_status"]) if p["bat_pct"] is not None
           else None)
    data = {
        "model": product or "?",
        "board": board or "?",
        "bios": winrt.bios_version() or "?",
        "fan_control": bool(fan_ok),
        "power": bool(lim) and bool(ra),
        "ryzen_smu": bool(lim),       # limits readable (via ryzenadj --info)
        "ryzenadj": ra,
        "driver": driver,
        "dgpu": smi,
        "dgpu_pci": None,
        "wifi": None,
        "platform_profile": None,
        "ec_sys": None,
        "admin": winrt.is_admin(),
        "omenmon_running": winrt.omenmon_running(),
        "battery": bat,
    }
    data["verdict"] = (
        "full (fans + power)" if data["fan_control"] and data["power"]
        else "power + monitoring" if data["power"]
        else "monitoring only")
    if args.json:
        print(json.dumps(data, sort_keys=True))
        return 0
    print("model:  %s" % data["model"])
    print("board:  %s" % data["board"])
    print("bios:   %s" % data["bios"])
    print("fan control: %s" % fan_support())
    print("power:  %s" % (
        "yes (SMU limits via %s)" % ra if data["power"]
        else "no (need ryzenadj.exe and a readable PM table)"))
    print("driver: %s" % (driver or "not found (set OMENCTL_WINRING0_SYS)"))
    print("dgpu:   nvidia-smi %s" % (smi or "not found"))
    print("omenmon: %s" % ("running (stop it before the daemon)"
                            if data["omenmon_running"] else "not running"))
    print("admin:  %s" % ("yes" if data["admin"] else "no (run elevated)"))
    if bat:
        print("battery: %s" % bat)
    print("verdict: %s" % data["verdict"])
    if not fan_ok:
        print()
        print("fan control is board-gated; run `omenctl doctor` and "
              "`omenctl probe --json` and open an issue with both outputs "
              "if another board should be measured.")
    return 0


def cmd_probe(args):
    """Read-only capability report: what this board can use.

    It never writes the EC, the SMU or an EFI variable. Intended for support
    requests on boards that are not fan-verified yet.
    """
    if IS_WIN:
        return probe_win(args)
    fan_ok, product, board = model_supported()
    lim = pm_limit_values()
    ryzenadj = shutil.which("ryzenadj")
    pci = dgpu_pci()
    driver = dgpu_driver()
    iface = wifi_iface()
    profile = sysfs("/sys/firmware/acpi/platform_profile")
    ec = sysfs("/sys/module/ec_sys/parameters/write_support")
    bat = power_supply("Battery")
    data = {
        "model": product or "?",
        "board": board or "?",
        "bios": sysfs("/sys/class/dmi/id/bios_version", "?"),
        "fan_control": bool(fan_ok),
        "power": bool(lim) and bool(ryzenadj),
        "ryzen_smu": bool(lim),
        "ryzenadj": ryzenadj,
        "dgpu": driver,
        "dgpu_pci": pci,
        "dgpu_state": dgpu_state(pci),
        "wifi": iface,
        "platform_profile": profile,
        "ec_sys": ec,
        "battery": bat,
    }
    data["verdict"] = (
        "full (fans + power)" if data["fan_control"] and data["power"]
        else "power + monitoring" if data["power"]
        else "fans + clocks" if data["fan_control"] and not has_smu()
        else "clocks + monitoring" if not has_smu()
        else "monitoring only")
    if args.json:
        print(json.dumps(data, sort_keys=True))
        return 0
    print("model:  %s" % data["model"])
    print("board:  %s" % data["board"])
    print("bios:   %s" % data["bios"])
    print("fan control: %s" % fan_support())
    if not has_smu():
        print("power:  partial (Intel: clocks, boost and GPU, no CPU watt limits)")
    elif data["power"]:
        print("power:  yes (ryzen_smu + %s)" % ryzenadj)
    elif data["ryzen_smu"]:
        print("power:  partial (PM table readable, ryzenadj missing)")
    elif ryzenadj:
        print("power:  partial (ryzenadj %s, PM table unreadable)" % ryzenadj)
    else:
        print("power:  no (need ryzen_smu and ryzenadj)")
    print("dgpu:   %s%s" % (dgpu_text(driver, data["dgpu_state"]),
                            " (%s)" % pci if pci else ""))
    print("wifi:   %s" % (iface or "none"))
    print("platform_profile: %s" % (profile or "not exposed"))
    print("ec_sys: %s" % (ec or "not loaded"))
    if bat:
        print("battery: %s %s%% %s" % (
            bat, read_int(bat + "/capacity"), sysfs(bat + "/status", "?")))
    print("verdict: %s" % data["verdict"])
    if not fan_ok and board not in BLOCKED_BOARDS:
        print()
        print("next: `sudo omenctl calibrate` checks, read-only, whether the fans "
              "of this laptop can be driven.")
    return 0


def cmd_doctor(_args):
    """Read-only self-check: model, EC, SMU, dGPU, WiFi, units, fans.

    Exit 1 on a FAIL; warnings do not fail. It never writes the EC, the SMU or
    an EFI variable -- the one exception is opening the EC O_RDWR to prove the
    daemon will be able to. Nothing is written through that descriptor.
    """
    if IS_WIN:
        ok, product, board = model_supported()
        return winrt.doctor(ok, product, board, win_profile_checks())
    import shutil
    fails = warns = 0

    def line(tag, label, detail=""):
        nonlocal fails, warns
        if tag == "FAIL":
            fails += 1
        elif tag == "WARN":
            warns += 1
        print("[%s] %-18s %s" % (tag, label, detail))

    fan_ok, product, board = model_supported()
    line("OK" if fan_ok else "WARN", "model",
         "%s / %s%s" % (product or "?", board or "?",
                        "" if model_verified() else " (calibrated here)" if fan_ok
                        else " (power-only; fan control not calibrated)"))
    bios = sysfs("/sys/class/dmi/id/bios_version", "?")
    line("OK" if bios != "?" else "WARN", "bios", bios)

    param = sysfs("/sys/module/ec_sys/parameters/write_support")
    if param is None:
        line("FAIL" if fan_ok else "WARN", "ec_sys",
             "not loaded (modprobe ec_sys write_support=1)")
    elif param != "Y":
        line("FAIL" if fan_ok else "WARN", "ec_sys",
             "write_support=%s (need Y)" % param)
    else:
        line("OK", "ec_sys", "write_support=Y")
    try:
        fd = os.open(ECIO, os.O_RDONLY)
        try:
            temp = os.pread(fd, 1, CPU_TEMP)[0]
        finally:
            os.close(fd)
        line("OK" if fan_ok else "WARN", "EC access",
             "0x%02X = %d C" % (CPU_TEMP, temp) if fan_ok
             else "readable (offset unverified)")
    except (OSError, IndexError) as e:
        line("FAIL", "EC read", str(e))
    try:
        fd = os.open(ECIO, os.O_RDWR)
        os.close(fd)
        line("OK", "EC write", "O_RDWR accepted")
    except OSError as e:
        line("FAIL" if fan_ok else "WARN", "EC write", str(e))

    lim = pm_limit_values()
    if lim:
        line("OK", "ryzen_smu", "STAPM %g W / Tctl %g C" % (
            lim.get("STAPM LIMIT", 0), lim.get("THM LIMIT CORE", 0)))
        live = pm_live_values()
        if live:
            line("OK", "SMU live", "PPT fast %.1f W · TDC VDD %.1f/%g A · EDC VDD %.1f/%g A" % (
                live.get("PPT VALUE FAST", 0), live.get("TDC VALUE VDD", 0),
                lim.get("TDC LIMIT VDD", 0), live.get("EDC VALUE VDD", 0),
                lim.get("EDC LIMIT VDD", 0)))
    else:
        line("FAIL" if has_smu() else "WARN", "ryzen_smu",
             "PM table unreadable (%s)" % PM_TABLE if has_smu()
             else "Intel CPU: the watt limits stay with the firmware")

    found = shutil.which("ryzenadj")
    if has_smu():
        line("OK" if found else "FAIL", "ryzenadj",
             found or "missing (the SMU limits cannot be written)")

    pci = dgpu_pci()
    if not pci:
        line("WARN", "dGPU", "no NVIDIA VGA/3D function found")
    else:
        drv, state = dgpu_driver(), dgpu_state(pci)
        text = "%s: %s" % (pci, dgpu_text(drv or "no driver", state))
        if state == "awake" and sysfs("/sys/bus/pci/devices/%s/power/control" % pci) == "on":
            text += ", sleep disabled"       # runtime PM is off: it stays awake when idle
        smi = drv != "nvidia" or shutil.which("nvidia-smi")
        line("OK" if drv in ("nvidia", "vfio-pci") and smi else "WARN", "dGPU",
             text + ("" if smi else " (nvidia-smi missing)"))

    iface = wifi_iface()
    if not iface:
        line("WARN", "wifi", "no wireless interface")
    elif not shutil.which("iw"):
        line("WARN", "wifi", "%s: iw missing (power_save not applied)" % iface)
    else:
        line("OK", "wifi", "%s: power_save=%s" % (iface, wifi_ps_state(iface) or "?"))

    mains = power_supply("Mains")
    bat = power_supply("Battery")
    line("OK" if mains else "WARN", "AC",
         "%s: online=%s" % (mains, sysfs(mains + "/online", "?")) if mains
         else "no Mains power_supply")
    line("OK" if bat else "WARN", "battery",
         "%s: %s%% %s" % (bat, read_int(bat + "/capacity"), sysfs(bat + "/status"))
         if bat else "no Battery power_supply")

    limit = charge_limit()
    line("OK", "charge limit", "%d%%" % limit if limit else "off")

    profile = sysfs("/sys/firmware/acpi/platform_profile")
    line("OK" if profile else "WARN", "platform_profile", profile or "not exposed")

    tuning, bad = load_tuning()
    line("FAIL" if bad else "OK", "power tuning",
         "ignored: %s" % bad if bad else
         "changed: " + ", ".join(sorted(tuning)) if tuning else "built-in profiles")
    if not os.path.exists(CURVE_FILE):
        line("OK", "fan curve", "embedded defaults (%s absent)" % CURVE_FILE)
    else:
        try:
            with open(CURVE_FILE) as f:
                data = json.load(f)
            errs = []
            sections = [(key, data, key) for key in ("cpu", "gpu")]
            if "perf" in data:
                sections += [("perf " + key, data["perf"], key) for key in ("cpu", "gpu")]
            for label, section, key in sections:
                thr = [(int(a), int(b), int(c)) for a, b, c in section[key]]
                err = curve_error(thr)
                if err:
                    errs.append("%s: %s" % (label, err))
            line("FAIL" if errs else "OK", "fan curve", "; ".join(errs) or CURVE_FILE)
        except (OSError, ValueError, KeyError, TypeError) as e:
            line("FAIL", "fan curve", "invalid %s: %s" % (CURVE_FILE, e))

    def systemctl(*argv):
        try:
            return subprocess.run(["systemctl"] + list(argv), stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True,
                                  timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return "?"

    for unit, wanted in (("omenctl.service", ("enabled", "active")),
                         ("omenctl-watch.service", ("enabled", "active")),
                         ("omenctl-profile.timer", ("enabled", "active"))):
        enabled = systemctl("is-enabled", unit)
        active = systemctl("is-active", unit)
        line("OK" if (enabled, active) == wanted else "WARN", unit,
             "enabled=%s active=%s" % (enabled, active))
    prof = systemctl("is-enabled", "omenctl-profile.service")
    line("OK" if prof == "enabled" else "WARN", "omenctl-profile.service", prof)
    nbfc = systemctl("is-enabled", "nbfc_service") or "not-found"
    line("OK" if nbfc in ("disabled", "not-found") else "WARN", "nbfc_service", nbfc)
    ppd = systemctl("is-enabled", "power-profiles-daemon") or "not-found"
    line("OK" if ppd in ("masked", "disabled", "not-found") else "WARN",
         "power-profiles-daemon", ppd)

    running = daemon_running()
    if running and not fan_ok:
        line("WARN", "fan daemon",
             "running, but fan control is not verified on this board")
    else:
        line("OK" if running else "WARN", "fan daemon",
             "running" if running else "not running")
    if not fan_ok:
        hp = hwmon_dir("hp")
        k10 = hwmon_dir("k10temp")
        fan1 = read_int(hp + "/fan1_input") if hp else None
        fan2 = read_int(hp + "/fan2_input") if hp else None
        tctl = read_int(k10 + "/temp1_input") if k10 else None
        line("OK" if (hp or k10) else "WARN", "fans (hwmon)",
             "fan1=%s fan2=%s  Tctl=%s" % (
                 fan1 if fan1 is not None else "?",
                 fan2 if fan2 is not None else "?",
                 "%.0f C" % (tctl / 1000.0) if tctl is not None else "?"))
    else:
        try:
            rig = open_rig(0)
            try:
                cpu, gpu, regs = rig.temps()
                rpms = fan_rpms(rig)
                cduty = "EC" if regs[0] == RESET_VALUE else "%d%%" % regs[0]
                gduty = "EC" if regs[1] == RESET_VALUE else "%d%%" % regs[1]
                line("OK", "fans", "CPU %.0fC %s %s rpm | GPU %.0fC %s %s rpm" % (
                    cpu, cduty, rpms[0] if rpms[0] is not None else "?",
                    gpu, gduty, rpms[1] if rpms[1] is not None else "?"))
                for name, setp, rpm in (("cpu", regs[0], rpms[0]),
                                        ("gpu", regs[1], rpms[1])):
                    if setp != RESET_VALUE and setp >= 30 and not rpm:
                        line("WARN", "fan %s" % name,
                             "setpoint %d%% but rpm=%s (stall?)" % (setp, rpm))
                fault = fan_fault(rig)
                if fault is not None:
                    line("FAIL" if fault else "OK", "fan alarm",
                         "%s stopped but should be turning" % stuck_fans(rpms) if fault
                         else "the EC reports no stuck fan")
                abe = battery_extender(rig)
                line("OK" if abe is not None else "WARN", "battery extender",
                     "on" if abe else "off" if abe is not None else "unreadable")
            finally:
                rig.close()
        except OSError as e:
            line("WARN", "fans", "EC read failed: %s" % e)

    print()
    print("doctor: %d failure(s), %d warning(s)" % (fails, warns))
    return 1 if fails else 0


# -------------------------------------------------------------- calibrate --
# Fan support for a board nobody measured, in two steps. The first only reads: it
# holds the EC map against the kernel's own sensors. The second drives the fans,
# always faster than they already turn, and keeps the one setpoint form that both
# moves them and lets go of them. Nothing is stored unless every check passed.

CAL_FORMS = (FanMap("percent", False), FanMap("rpm", True, 50),
             FanMap("percent", True))
CAL_SETTLE = 6.0        # s -- a fan reaches its new speed
CAL_RELEASE = 40        # s -- the EC is given this long to slow the fans again
CAL_RISE = 400          # rpm -- a change that is not sensor noise
CAL_MAX_REST = 3500     # rpm -- above this there is no room to see a rise
CAL_MAX_TEMP = 75.0     # C


def gpu_reference():
    """GPU temperature from the NVIDIA driver (this wakes the card), or None."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True,
                             text=True, timeout=20).stdout
        return float(out.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def map_evidence(rig):
    """One sample of the EC next to the kernel's view of the same things."""
    hp, cpu = hwmon_dir("hp"), cpu_temp_path()
    cpu_ref = read_int(cpu) if cpu else None
    ev = {"cpu_ref": cpu_ref and cpu_ref / 1000.0,
          "rpm_ref": [read_int(hp + "/fan%d_input" % i) if hp else None for i in (1, 2)],
          "gpu_ref": gpu_reference()}
    ev["cpu"], ev["gpu"] = rig.raw_read(CPU_TEMP)[0], rig.raw_read(GPU_DIE)[0]
    ev["rpm"], ev["omcc"] = list(rig.rpm()), rig.raw_read(OMCC)[0]
    ev["percent"], ev["speed"] = list(rig.raw_read(0x2C, 4)), list(rig.raw_read(0x34, 2))
    return ev


def map_problems(ev):
    """Why this EC does not match the map ([] = it does). Pure."""
    out = []
    if ev["omcc"] not in (MANUAL_ON, MANUAL_OFF):
        out.append("0x62 reads 0x%02X, which is not a fan-control state" % ev["omcc"])
    if ev["cpu_ref"] is None:
        out.append("no k10temp or coretemp sensor to check the CPU temperature against")
    elif abs(ev["cpu"] - ev["cpu_ref"]) > 12:
        out.append("0x57 reads %d C but the CPU itself reads %.0f C"
                   % (ev["cpu"], ev["cpu_ref"]))
    if ev["gpu_ref"] is None:
        out.append("no GPU temperature from nvidia-smi to check 0xB7 against")
    elif abs(ev["gpu"] - ev["gpu_ref"]) > 10:
        out.append("0xB7 reads %d C but the GPU itself reads %.0f C"
                   % (ev["gpu"], ev["gpu_ref"]))
    for name, got, ref in zip(("CPU", "GPU"), ev["rpm"], ev["rpm_ref"]):
        if ref is None:
            out.append("the kernel reports no %s fan speed (hp-wmi)" % name)
        elif not ref:
            out.append("the %s fan is stopped: warm the laptop up a little and "
                       "try again" % name)
        elif abs(got - ref) > max(250, ref * 0.12):
            out.append("the EC says %d rpm for the %s fan, the kernel %d"
                       % (got, name, ref))
    for off, v in zip((0x2C, 0x2D, 0x2E, 0x2F, 0x34, 0x35), ev["percent"] + ev["speed"]):
        if v > 100 and v != RESET_VALUE:
            out.append("0x%02X reads %d, which is not a fan setpoint" % (off, v))
    return out


def prove_map(rig, tries=3):
    """-> (evidence, problems). Asked again on a mismatch: the two sides are not
    sampled at the same instant and the fans may be changing speed."""
    for n in range(tries):
        if n:
            time.sleep(2)
        ev = map_evidence(rig)
        problems = map_problems(ev)
        if not problems:
            break
    return ev, problems


def _percent_for(fmap, level):
    """The percentage that asks `fmap` for `level` (a % or an rpm/100)."""
    return round(100.0 * level / fmap.ceiling)


def try_form(fmap):
    """Drive the fans through one setpoint form. -> (FanMap or None, what
    happened). Raises RuntimeError when the fans did not come back as expected:
    then no other form must be tried either."""
    rig = MappedRig(fmap, writable=True)
    moved, wrong = False, None
    try:
        rest = rig.rpm()
        try:
            # the CPU fan first, the other only a little above its resting speed
            # (never below it): this tells a swapped pair from a working one
            if fmap.form == "percent":
                half, fast = max(50, min(80, rest[1] // 50 + 5)), 85
            else:
                half = _percent_for(fmap, max(30, rest[1] // 100 + 2))
                fast = _percent_for(fmap, 50)
            rig.ec_write(SET_GPU, half)
            rig.ec_write(SET_CPU, fast)
            time.sleep(CAL_SETTLE)
            first = rig.rpm()
            moved = any(b - a >= CAL_RISE for a, b in zip(rest, first))
            if not moved:
                return None, "no effect on the fans"
            top = first
            if first[0] - rest[0] < CAL_RISE or first[1] > first[0] + CAL_RISE:
                wrong = "moves the wrong fan (%d/%d -> %d/%d rpm)" % (rest + first)
            else:
                rig.ec_write(SET_GPU, fast)
                time.sleep(CAL_SETTLE)
                top = rig.rpm()
                if top[1] - rest[1] < CAL_RISE:
                    wrong = "the GPU fan does not follow (%d -> %d rpm)" % (rest[1], top[1])
            if fmap.form == "rpm" and not wrong:
                # 100 % is what the fans reach when asked for more than they have
                rig.map = FanMap("rpm", fmap.manual, 65)
                for reg in (SET_CPU, SET_GPU):
                    rig.ec_write(reg, 100)
                time.sleep(CAL_SETTLE)
                top = tuple(max(a, b) for a, b in zip(top, rig.rpm()))
                fmap = FanMap("rpm", fmap.manual, max(50, min(65, round(max(top) / 100.0))))
        finally:
            # always the release value, never the bytes found at the start: those
            # can be a low speed, and writing it back would latch the fans there
            # (interrupted run, or a fan too slow to count as moved)
            for reg in (SET_CPU, SET_GPU):
                rig.ec_write(reg, RESET_VALUE)
        # whatever was learned, the fans must come back: every fan that sped up
        # has to slow down again, on the EC's own curve
        for _ in range(CAL_RELEASE):
            time.sleep(1)
            now = rig.rpm()
            if all(b < a - CAL_RISE / 2 for r, a, b in zip(rest, top, now)
                   if a - r >= CAL_RISE):
                break
        else:
            raise RuntimeError("the EC did not take the fans back (%d/%d rpm)" % now)
        time.sleep(CAL_SETTLE)
        now = rig.rpm()
        if min(now) < 300:
            raise RuntimeError("a fan stopped after the release (%d/%d rpm)" % now)
        if wrong:
            return None, wrong
        return fmap, "%d/%d -> %d/%d rpm, released to %d/%d" % (rest + top + now)
    finally:
        rig.close()


def fans_to_max():
    """Last resort when a calibration went wrong: the firmware's own max-fan
    flag, through the kernel (hp-wmi), not through the EC."""
    hp = hwmon_dir("hp")
    try:
        with open(hp + "/pwm1_enable", "w") as f:
            f.write("0")
        return True
    except (OSError, TypeError):
        return False


def cmd_calibrate(args):
    """Find out how this laptop's fans are driven. Without --run it only reads."""
    if IS_WIN:
        print("calibrate: Linux only for now (Windows has no second sensor source "
              "to prove the map against)")
        return 1
    product, board = model_info()
    print("%s / board %s / BIOS %s" % (product or "?", board or "?", bios_version() or "?"))
    if board in BLOCKED_BOARDS:
        print("refused: the 2025 OMEN MAX has another EC layout, and these addresses "
              "corrupt it. Nothing was read or written.")
        return 1
    if not board or not re.search(r"omen|victus", product, re.I) \
            or re.search(r"desktop", product, re.I):
        print("refused: not an HP OMEN or Victus laptop.")
        return 1
    if not os.path.exists(ECIO):
        subprocess.run(["modprobe", "ec_sys", "write_support=1"],
                       stderr=subprocess.DEVNULL)
    rig = MappedRig(CAL_FORMS[0])
    try:
        ev, problems = prove_map(rig)
    finally:
        rig.close()

    def show(v):
        return "?" if v is None else "%.0f" % v

    print("                 EC        kernel / driver")
    print("  CPU temp   %6d C   %6s C" % (ev["cpu"], show(ev["cpu_ref"])))
    print("  GPU temp   %6d C   %6s C" % (ev["gpu"], show(ev["gpu_ref"])))
    for i, name in enumerate(("CPU fan", "GPU fan")):
        print("  %s    %6d rpm %6s rpm" % (name, ev["rpm"][i], show(ev["rpm_ref"][i])))
    print("  raw: 0x2C..2F=%s 0x34..35=%s 0x62=0x%02X" % (
        "/".join(map(str, ev["percent"])), "/".join(map(str, ev["speed"])), ev["omcc"]))
    if problems:
        print("\nThis EC does not match the OMEN map, so the fans stay with HP's firmware:")
        for p in problems:
            print("  - " + p)
        print("Nothing was written. Power modes still work. Please open an issue with "
              "this output.")
        return 1
    print("\nThe EC matches the OMEN map.")
    if model_verified():
        print("This board is already verified: nothing to calibrate.")
        return 0
    if not args.run:
        if board_calibration(board):
            print("Already calibrated: `sudo omenctl start` drives the fans.")
        else:
            print("Nothing was written. Next: `sudo omenctl calibrate --run` (about two "
                  "minutes, the fans get loud).")
        return 0
    return run_calibration(args, product, board, ev)


def run_calibration(args, product, board, ev):
    """The half of calibrate that writes. Everything above already passed."""
    with open(LOCK, "w") as lock:           # the daemon cannot start meanwhile
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("stop the fan daemon first: sudo omenctl stop")
            return 1
        for unit in ("nbfc_service", "ohman-helper"):
            if subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
                print("stop %s first: two programs must not drive the fans" % unit)
                return 1
        try:
            os.close(os.open(ECIO, os.O_RDWR))
        except OSError as e:
            print("the EC is read-only (%s): reload the module with\n"
                  "  sudo modprobe -r ec_sys && sudo modprobe ec_sys write_support=1" % e)
            return 1
        if ev["omcc"] != MANUAL_OFF:
            print("another program holds the fans in manual mode; stop it first")
            return 1
        if ev["cpu_ref"] > CAL_MAX_TEMP or max(ev["rpm"]) > CAL_MAX_REST:
            print("too warm or too loud to measure: let the laptop idle, then try again")
            return 1
        if not args.yes:
            print("\nThis writes the fan registers of a board omenctl has never been "
                  "tested on.\nClose your work first, keep the laptop plugged in and "
                  "idle, and do not interrupt it.")
            try:
                if input("Type yes to start: ").strip().lower() != "yes":
                    print("cancelled, nothing was written")
                    return 1
            except EOFError:
                print("cancelled, nothing was written")
                return 1
        # Ctrl-C and SIGTERM must reach the `finally` that releases the fans
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
        found = None
        try:
            for form in CAL_FORMS:
                print("  trying %s ..." % form, flush=True)
                found, what = try_form(form)
                print("    " + what, flush=True)
                if found or what != "no effect on the fans":
                    break
        except (RuntimeError, OSError) as e:
            print("STOPPED: %s" % e)
            print("The firmware was asked for maximum fan speed." if fans_to_max()
                  else "Could not ask the firmware for maximum fan speed.")
            print("Reboot now: that gives the fans back to HP's firmware. Nothing was "
                  "saved. Please open an issue with this output.")
            return 1
        if not found:
            print("No setpoint drives these fans safely. Nothing was saved; the fans stay "
                  "with HP's firmware. Please open an issue with this output.")
            return 1
        os.makedirs(os.path.dirname(BOARD_FILE), exist_ok=True)
        tmp = BOARD_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"board": board, "bios": bios_version(), "product": product,
                       "date": time.strftime("%Y-%m-%d"), "fans": found.as_dict()},
                      f, indent=2)
        os.replace(tmp, BOARD_FILE)
    print("\nCalibrated: %s" % found)
    print("Saved to %s, for this board and this BIOS version only." % BOARD_FILE)
    print("Start the fan daemon:  sudo systemctl enable --now omenctl")
    print("Please open an issue with this output, so the board can be listed.")
    return 0


def _apply_win_paths():
    """Everything writable lives under %ProgramData%\\omenctl on Windows."""
    global LOCK, FAN_OVERRIDE, CURVE_FILE, MODE_FILE, BOOT_SEEN, APPLY_LOCK, LAST_APPLY
    global PROFILE_FILE
    d = winrt.data_dir()
    LOCK = os.path.join(d, "omenctl.lock")
    FAN_OVERRIDE = os.path.join(d, "fans")
    CURVE_FILE = os.environ.get("OMENCTL_CURVE_FILE", os.path.join(d, "fans.json"))
    PROFILE_FILE = os.environ.get("OMENCTL_PROFILE_FILE", os.path.join(d, "profiles.json"))
    MODE_FILE = os.path.join(d, "mode")
    BOOT_SEEN = os.path.join(d, "boot-seen")
    APPLY_LOCK = os.path.join(d, "profile.lock")
    LAST_APPLY = os.path.join(d, "profile.last")


def _install_stop_watcher():
    """`omenctl stop` sets a named event; the daemon turns it into `stop`."""
    import threading
    handle = winrt.stop_event()

    def watch():
        while True:
            if winrt.wait_handle(handle, 500):
                globals()["stop"] = True
                return

    threading.Thread(target=watch, daemon=True).start()


def main():
    if IS_WIN:
        _apply_win_paths()
        if sys.stdout is None or sys.stderr is None:
            _log_path = os.path.join(winrt.data_dir(), "daemon.log")
            winrt.rotate_log(_log_path)
            _log = open(_log_path, "a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = _log
            if sys.stderr is None:
                sys.stderr = _log
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        winrt.enable_vt()
    ap = argparse.ArgumentParser(
        prog="omenctl",
        description="Tuning for HP OMEN laptops: power limits, clocks and fans. On a model that is not "
                    "verified yet, start with `probe` and `calibrate`. "
                    "(Design notes: see the top of omenctl.py.)")
    ap.add_argument("--version", action="version",
                    version="omenctl %s" % __version__)
    sub = ap.add_subparsers(dest="cmd", required=True, title="commands",
                            metavar="COMMAND")
    p = sub.add_parser("doctor", help="read-only self-check: model, EC, SMU, dGPU, WiFi, units")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("probe", help="read-only capability report for this board")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("calibrate",
                       help="enable fan control on another OMEN/Victus (read-only "
                            "without --run)")
    p.add_argument("--run", action="store_true",
                   help="drive the fans for about two minutes and store the result")
    p.add_argument("--yes", action="store_true", help="with --run: do not ask")
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser("status", help="fans, power, battery (-w: live view, -l: a line a second)")
    p.add_argument("-w", "--watch", action="store_true",
                   help="refresh every second until Ctrl-C")
    p.add_argument("-l", "--log", action="store_true",
                   help="one line per second, kept in the scrollback (also -w into a pipe)")
    p.add_argument("--json", action="store_true",
                   help="machine-readable output (one line per second with -w or -l)")
    p.add_argument("--gpu-offset", type=float, default=3.0, help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("fan", help="manual fan speed: fan cpu|gpu|all 0-100|auto")
    p.add_argument("fan", nargs="?", choices=["cpu", "gpu", "all"])
    p.add_argument("speed", nargs="?", help="percent, or auto (the curve)")
    p.set_defaults(func=cmd_fan)

    p = sub.add_parser("tui", help="live terminal UI: modes as buttons (mouse or keys)")
    p.add_argument("--gpu-offset", type=float, default=3.0, help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_tui)

    p = sub.add_parser("curve", help="edit the fan curve: curve cpu|gpu")
    p.add_argument("fan", nargs="?", default="cpu", choices=["cpu", "gpu"])
    p.set_defaults(func=cmd_curve)

    p = sub.add_parser("profile", formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="apply a CPU/GPU power profile", description=PROFILE_HELP)
    p.add_argument("mode", nargs="?", default=None, metavar="MODE", type=profile_mode)
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="print what would be written/run, change nothing")
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("tune", formatter_class=argparse.RawDescriptionHelpFormatter,
                       help="set the watts, Tctl and clocks of a power profile",
                       description=TUNE_HELP)
    p.add_argument("profile", nargs="?", choices=sorted(PROFILES))
    p.add_argument("settings", nargs="*", metavar="NAME=VALUE|reset")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="check the values, save and apply nothing")
    p.set_defaults(func=cmd_tune)

    p = sub.add_parser("boost", help="CPU boost on|off (off = quiet mode)")
    p.add_argument("state", nargs="?", default="status", choices=["on", "off", "status"])
    p.set_defaults(func=cmd_boost)

    p = sub.add_parser("charge", help="stop charging at a level: charge 80, or off")
    p.add_argument("level", nargs="?", type=charge_percent, metavar="PERCENT|off")
    p.set_defaults(func=cmd_charge)

    p = sub.add_parser("keyboard", help="keyboard light: on|off|toggle")
    p.add_argument("state", nargs="?", choices=["on", "off", "toggle"])
    p.set_defaults(func=cmd_keyboard)

    for name, text in (("start", "take the fans (start the daemon)"),
                       ("stop", "stop the daemon: the EC takes the fans back"),
                       ("restart", "restart the daemon"),
                       ("enable", "start the daemon at every boot (and now)"),
                       ("disable", "don't start at boot (and stop now): the EC keeps the fans")):
        sub.add_parser(name, help=text).set_defaults(func=cmd_service)

    # internal: the systemd unit runs `run` and `reset --raw`; `reset` = `stop`
    p = sub.add_parser("watch")
    p.set_defaults(func=cmd_watch)
    p = sub.add_parser("run")
    p.add_argument("--gpu-offset", type=float, default=3.0, help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("supervise")
    p.add_argument("--gpu-offset", type=float, default=3.0, help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_supervise)
    p = sub.add_parser("gpu-offset")
    p.add_argument("mhz", type=int, choices=range(GPU_OFFSET_MHZ[0], GPU_OFFSET_MHZ[1] + 1))
    p.set_defaults(func=cmd_gpu_offset)
    p = sub.add_parser("reset")
    p.add_argument("--raw", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_reset)

    args = ap.parse_args()
    if IS_WIN:
        if args.cmd == "watch":       # the profile guard task stands in for it
            sys.exit("omenctl watch: not implemented on Windows yet")
        if args.cmd == "run":
            winrt.reset_stop_event()
            _install_stop_watcher()
    if command_needs_fan_board(args):  # reset --raw is the emergency release
        check_fan_board(args.cmd)
    if IS_WIN:
        if not winrt.is_admin():
            sys.exit("administrator rights needed for the EC driver")
    elif os.geteuid() != 0:
        sys.exit("root needed for the EC fan map, ryzenadj and the cpufreq writes")
    try:
        return args.func(args) or 0
    except OSError as e:
        if IS_WIN:
            sys.exit("omenctl: %s" % e)
        raise


if __name__ == "__main__":
    sys.exit(main())

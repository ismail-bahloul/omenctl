#!/usr/bin/env python3
"""Fan control on boards other than the 88D2, on a simulated EC (no hardware, no
root): the read-only proof, the calibration, the daemon on a calibrated map, and
every case where the EC must not be written at all.

    python3 test-boards.py
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("oc", os.path.join(HERE, "omenctl.py"))
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)

TMP = tempfile.mkdtemp()
for name in ("LOCK", "FAN_OVERRIDE", "MODE_FILE", "BOARD_FILE", "MAP_IN_USE", "ECIO"):
    setattr(oc, name, os.path.join(TMP, name.lower()))
open(oc.ECIO, "w").close()
open(oc.MODE_FILE, "w").write("auto\n")
os.environ["OMENCTL_DMI_DIR"] = TMP
oc.sd_notify = lambda msg: None
REST, TOP = (2400, 2300), 5700


class Board:
    """An EC whose fans follow one setpoint form, like a real one: the latch holds
    until it is released, and manual mode ends when its countdown does."""

    def __init__(self, form="rpm", manual=True, swapped=False, sticky=False,
                 stops=False, rpm_reg=0xB0):
        self.form, self.manual, self.swapped = form, manual, swapped
        self.sticky, self.stops = sticky, stops
        self.ram = bytearray(256)
        self.ram[0x57], self.ram[0xB7] = 50, 44
        self.ram[0x2C:0x30] = bytes((255, 255, 40, 38))
        self.ram[0x34:0x36] = b"\xff\xff"
        self.rpm_reg = rpm_reg
        self.writes, self.now, self.driven, self.slowest = [], 0.0, False, 9999
        self.fans(REST)

    def fans(self, rpm):
        self.actual = tuple(rpm)
        self.slowest = min(self.slowest, *rpm)
        for i, v in enumerate(rpm):
            self.ram[self.rpm_reg + 2 * i:self.rpm_reg + 2 * i + 2] = int(v).to_bytes(2, "little")

    def tick(self, seconds):
        self.now += seconds
        if self.ram[0x63] and self.ram[0x62] == 6:
            self.ram[0x63] = max(0, int(self.ram[0x63] - seconds))
            if not self.ram[0x63]:
                self.ram[0x62] = 0
        base = 0x34 if self.form == "rpm" else 0x2C
        pair = list(self.ram[base:base + 2])
        held = (self.form != "none" and pair != [255, 255]
                and (not self.manual or self.ram[0x62] == 6))
        if held:
            self.driven = True
            scale = 100 if self.form == "rpm" else TOP / 100
            rpm = [min(TOP, v * scale) if v != 255 else r for v, r in zip(pair, REST)]
            self.fans(rpm[::-1] if self.swapped else rpm)
        elif not (self.sticky and self.driven):
            self.fans((0, 0) if self.stops and self.driven else REST)


sim = None


def ec_read(_rig, off, n=1):
    return bytes(sim.ram[off:off + n])


def ec_write(_rig, off, value):
    sim.writes.append((off, value))
    sim.ram[off] = value


oc.Rig.open = oc.Rig.close = lambda self: None
oc.Rig.ec_read, oc.Rig.ec_write = ec_read, ec_write
oc.Rig.cpu_temp = lambda self: float(sim.ram[0x57])
oc.time = types.SimpleNamespace(
    sleep=lambda s: sim.tick(s), monotonic=lambda: sim.now, time=lambda: sim.now,
    strftime=lambda f: "2026-01-01")
oc.hwmon_dir = lambda name: {"hp": "/hp", "k10temp": "/k10"}.get(name)
oc.read_int = lambda path: (
    sim.ram[0x57] * 1000 if path == "/k10/temp1_input" else
    int(sim.actual[int(path[7]) - 1]) if path.startswith("/hp/fan") else None)
oc.gpu_reference = lambda: 45.0
oc.subprocess = types.SimpleNamespace(
    run=lambda *a, **k: types.SimpleNamespace(returncode=3, stdout=""),
    SubprocessError=OSError, DEVNULL=None)


def machine(board, product="OMEN by HP Laptop 16", name="8A43", bios="F.10"):
    """Boot a fresh simulated laptop, with nothing calibrated."""
    global sim
    sim = board
    for key, value in (("product_name", product), ("board_name", name),
                       ("bios_version", bios)):
        open(os.path.join(TMP, key), "w").write(value + "\n")
    for path in (oc.BOARD_FILE, oc.MAP_IN_USE):
        if os.path.exists(path):
            os.unlink(path)
    return board


def call(fn, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(types.SimpleNamespace(**kw))
    return rc, out.getvalue()


def calibrate(run=True):
    return call(oc.cmd_calibrate, run=run, yes=True)


def saved():
    if not os.path.exists(oc.BOARD_FILE):
        return None
    with open(oc.BOARD_FILE) as f:
        return json.load(f)["fans"]


def proof_test():
    ec = machine(Board())
    rc, out = calibrate(run=False)
    assert rc == 0 and "matches the OMEN map" in out and "--run" in out, out
    assert not ec.writes and saved() is None and not oc.model_supported()[0]

    ev = oc.map_evidence(oc.MappedRig(oc.CAL_FORMS[0]))
    assert oc.map_problems(ev) == []
    for change, word in (({"omcc": 0x47}, "0x62"), ({"cpu": 0}, "0x57"),
                         ({"cpu_ref": None}, "k10temp"), ({"gpu": 3}, "0xB7"),
                         ({"gpu_ref": None}, "nvidia-smi"), ({"rpm": [60000, 2300]}, "CPU fan"),
                         ({"rpm_ref": [2400, None]}, "hp-wmi"), ({"rpm_ref": [0, 0]}, "stopped"),
                         ({"speed": [180, 255]}, "0x34")):
        assert any(word in p for p in oc.map_problems(dict(ev, **change))), change

    ec = machine(Board(rpm_reg=0xA0))       # another layout: tachometers elsewhere
    rc, out = calibrate()
    assert rc == 1 and "does not match" in out and not ec.writes, out
    print("PASS  read-only proof: a match, every mismatch, and no write in either case")


def calibration_test():
    global REST
    usual = REST
    for form, manual, want, REST in (("percent", False, 100, usual), ("rpm", True, 57, usual),
                                     ("percent", True, 100, usual),
                                     ("percent", False, 100, (3400, 3450)),
                                     ("rpm", True, 57, (3400, 3450))):
        ec = machine(Board(form, manual))
        rc, out = calibrate()
        assert rc == 0, out
        assert saved() == {"form": form, "manual": manual, "ceiling": want}, (saved(), out)
        assert oc.model_supported()[0] and "calibrated" in oc.fan_support()
        assert ec.ram[0x62] == 0 and ec.actual == REST, "the fans are back on the EC"
        assert all(ec.ram[r] == 255 for r in (0x2C, 0x2D, 0x34, 0x35)), "every latch released"
        assert all(off in oc.MappedRig.WRITABLE for off, _ in ec.writes)
        assert ec.slowest >= min(REST), "a fan must never be slowed down or stopped"
    REST = usual
    print("PASS  calibration finds each setpoint form and hands the fans back")


def refused_calibration_test():
    for fault, word in (({"swapped": True}, "wrong fan"), ({"form": "none"}, "No setpoint"),
                        ({"sticky": True}, "did not take the fans back"),
                        ({"stops": True}, "stopped after the release")):
        machine(Board(**fault))
        asked = []
        oc.fans_to_max = lambda: asked.append(1) or True
        rc, out = calibrate()
        assert rc == 1 and word in out and saved() is None, (fault, out)
        assert bool(asked) == ("sticky" in fault or "stops" in fault), fault
        assert not oc.model_supported()[0]
    ec = machine(Board())
    ec.ram[0x57] = 90
    rc, out = calibrate()
    assert rc == 1 and "too warm" in out and not ec.writes, out
    print("PASS  nothing is saved on swapped, dead, stuck or stopping fans, or when hot")


def interrupted_calibration_test():
    """Ctrl-C in the middle, on a board whose setpoints read a low speed at rest:
    the fans go back to the EC, they are not latched at what was found."""
    for form, manual in (("percent", False), ("rpm", True), ("percent", True)):
        ec = machine(Board(form, manual))
        ec.ram[0x2C:0x2E] = bytes((20, 16))
        old = oc.time.sleep

        def interrupt(_seconds):
            raise KeyboardInterrupt
        oc.time.sleep = interrupt
        try:
            calibrate()
            raise AssertionError("not interrupted")
        except KeyboardInterrupt:
            pass
        finally:
            oc.time.sleep = old
        assert ec.ram[0x2C:0x2E] == b"\xff\xff" and ec.ram[0x62] == 0, (form, manual)
        assert ec.ram[0x34:0x36] == b"\xff\xff" and saved() is None
    print("PASS  an interrupted calibration releases the fans, whatever they read before")


def never_write_test():
    for product, name in (("OMEN MAX Gaming Laptop 16", "8D41"), ("HP EliteBook", "1234"),
                          ("OMEN by HP 30L Desktop", "8703")):
        ec = machine(Board(), product=product, name=name)
        rc, out = calibrate()
        assert rc == 1 and "refused" in out, out
        rc, out = call(oc.cmd_reset, raw=True)
        assert rc == 0 and "not touched" in out and not ec.writes, out
        assert not oc.model_supported()[0]
    # a hand-made calibration does not unlock a blocked board
    with open(oc.BOARD_FILE, "w") as f:
        json.dump({"board": "8D41", "bios": "F.10",
                   "fans": {"form": "percent", "manual": False, "ceiling": 100}}, f)
    open(os.path.join(TMP, "board_name"), "w").write("8D41\n")
    assert not oc.model_supported()[0]

    ec = machine(Board(), name="")                    # unreadable DMI: the emergency
    rc, out = call(oc.cmd_reset, raw=True)
    assert ec.writes == [(0x2C, 255), (0x2D, 255)], ec.writes
    print("PASS  blocked, foreign and unknown boards are never written; "
          "an unreadable DMI still gets the 255s")


def validity_test():
    machine(Board())
    assert calibrate()[0] == 0
    good = open(oc.BOARD_FILE).read()
    open(os.path.join(TMP, "bios_version"), "w").write("F.11\n")
    assert not oc.model_supported()[0], "a BIOS update asks for a new calibration"
    open(os.path.join(TMP, "bios_version"), "w").write("F.10\n")
    assert oc.model_supported()[0]
    for bad in ("", "[]", "{}", good.replace('"rpm"', '"volts"'), good.replace("57", "900"),
                good.replace("57", "true"), good.replace("8A43", "8A44")):
        open(oc.BOARD_FILE, "w").write(bad)
        assert not oc.model_supported()[0], bad
    print("PASS  a calibration counts for one board and one BIOS, and only when intact")


def daemon_test():
    """The unchanged daemon on an rpm/100 board that needs manual mode."""
    ec = machine(Board("rpm", True))
    assert calibrate()[0] == 0
    ec.writes.clear()
    seen = {}

    def step(seconds):
        ec.tick(seconds)
        t = ec.now - start
        if t > 15 and ec.ram[0x62] != 6:
            seen["lost"] = t                          # the countdown ran out
        if t == 5:
            seen["warm"] = bytes(ec.ram[0x34:0x36])
            ec.ram[0x57], ec.ram[0xB7] = 101, 0       # critical, dGPU asleep
        elif t == 10:
            seen["critical"] = bytes(ec.ram[0x34:0x36])
            ec.ram[0x57] = 50
            ec.ram[0x62], ec.ram[0x34:0x36] = 0, b"\xff\xff"   # suspend took the latch
        elif t == 15:
            seen["resumed"] = ec.ram[0x62], ec.ram[0x34]
        elif t == 400:
            seen["held"] = ec.ram[0x62]               # well past the 120 s countdown
            os.unlink(oc.BOARD_FILE)                  # must not prevent the release
            oc.stop = True

    start, oc.stop, old = ec.now, False, oc.time.sleep
    ec.ram[0x57], ec.ram[0xB7] = 75, 60
    oc.time.sleep = step
    try:
        rc, out = call(oc.cmd_run, gpu_offset=3.0, raw=True)
    finally:
        oc.time.sleep = old
    assert rc == 0, out
    # coming down from ~40 %, the hysteresis rests at 35 % and 22 % (of 57)
    assert seen["warm"] == bytes((20, 13)), seen
    assert seen["critical"] == bytes((57, 57)), seen
    assert seen["resumed"] == (6, 9), seen        # 16 % at 50 C
    assert seen["held"] == 6 and "lost" not in seen, seen
    levels = [w for w in ec.writes if w[0] in (0x34, 0x35)]
    assert len(levels) < 15, "each level is written once, not every tick: %s" % levels
    assert ec.ram[0x62] == 0 and ec.ram[0x34:0x36] == b"\xff\xff", "released on stop"
    print("PASS  daemon on a calibrated board: curve, 100 C, resume, countdown, release")


def main():
    try:
        proof_test()
        calibration_test()
        refused_calibration_test()
        interrupted_calibration_test()
        never_write_test()
        validity_test()
        daemon_test()
    finally:
        shutil.rmtree(TMP)
    return 0


if __name__ == "__main__":
    sys.exit(main())

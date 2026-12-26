#!/usr/bin/env python3
"""Failure-path tests for the fan daemon, on a simulated EC (no hardware, no root).

These are the paths the safety contract depends on but that cannot be provoked on
the real machine without risk: EC read failures, critical temperatures, EC write
failures, and the clean stop.

    python3 test-failpaths.py
"""
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("oc", os.path.join(HERE, "omenctl.py"))
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)
oc.LOCK = tempfile.mktemp()
oc.FAN_OVERRIDE = tempfile.mktemp()
oc.HP_CURVE_FLAG = tempfile.mktemp()
oc.MODE_FILE = tempfile.mktemp()   # the daemon picks its curve by stored mode
open(oc.MODE_FILE, "w").write("auto\n")
oc.sd_notify = lambda msg: None
time.sleep = lambda s: None

# The clean stop only writes to an EC omenctl knows: be the 88D2 everywhere,
# on a CI runner or on another laptop too.
DMI = tempfile.mkdtemp()
for name, value in (("product_name", oc.SUPPORTED_PRODUCT), ("board_name", "88D2")):
    with open(os.path.join(DMI, name), "w") as f:
        f.write(value + "\n")
os.environ["OMENCTL_DMI_DIR"] = DMI
oc.MAP_IN_USE = tempfile.mktemp()


class FakeRig:
    """The 4 setpoint/readback bytes 0x2C..0x2F live in memory; writes stick."""
    insts = []
    script = None
    ticks = 0
    fail_writes = None
    hp_speed = 73

    def __init__(self, *a, **k):
        self.regs = bytearray([12, 12, 12, 12])
        self.writes = []
        self.ec_temps = (60, 50)
        self.n = 0
        self.hp = None
        FakeRig.insts.append(self)

    def ec_read(self, off, n=1):
        if off in (0x58, 0xB7):
            return bytes([self.ec_temps[off == 0xB7]])
        return bytes(self.regs[off - 0x2C:off - 0x2C + n])

    def ec_write(self, off, v):
        if FakeRig.fail_writes and FakeRig.fail_writes(self.n, off):
            raise OSError("EIO")
        self.writes.append((off, v))
        self.regs[off - 0x2C] = v
        # the readback follows the setpoint, or HP's curve once released
        self.regs[off - 0x2C + 2] = v if v != 255 else FakeRig.hp_speed

    def temps(self):
        self.n += 1
        if self.n > FakeRig.ticks:
            oc.stop = True
        step = FakeRig.script(self.n)
        if step[0] == "readfail":
            raise OSError("EIO")
        self.ec_temps = step[3:] or (60, 50)
        return step[1], step[2], bytes(self.regs)

    def open(self):
        pass

    def close(self):
        pass


oc.Rig = FakeRig


def run(script, ticks, fail_writes=None):
    oc.stop = False
    FakeRig.script, FakeRig.ticks = script, ticks
    FakeRig.fail_writes, FakeRig.insts = fail_writes, []
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = oc.cmd_run(types.SimpleNamespace(gpu_offset=3.0, raw=True))
    daemon = FakeRig.insts[0]
    reset = FakeRig.insts[-1] if len(FakeRig.insts) > 1 else None
    return rc, daemon.writes, (reset.writes if reset else []), out.getvalue()


def run_manual(manual, script, ticks):
    """Daemon run with a manual-speed file already in place (e.g. {"cpu": 30})."""
    oc.overrides_write(manual)
    # cmd_run clears the file at startup, so re-create it on the first tick
    first = {"done": False}
    inner = script

    def with_file(n):
        if not first["done"]:
            first["done"] = True
            oc.overrides_write(manual)
        return inner(n)
    return run(with_file, ticks)


def check(name, cond, extra=""):
    print("%s  %s %s" % ("PASS" if cond else "FAIL", name, extra))
    return cond


def main():
    CPU, GPU = 0x2C, 0x2D
    ok = []
    import re
    ok.append(check("__version__ is a release triple (bump it with the tag)",
                    bool(re.fullmatch(r"\d+\.\d+\.\d+", oc.__version__)),
                    oc.__version__))
    rc, w, r, out = run(lambda n: ("readfail",) if n <= 4 else ("ok", 50, 50), 6)
    ok.append(check("3+ EC read failures force both fans to 100 %",
                    (CPU, 100) in w and (GPU, 100) in w))
    rc, w, r, out = run(lambda n: ("readfail",) if n in (2, 3) else ("ok", 50, 50), 6)
    ok.append(check("2 read failures (below the threshold) do not", all(v != 100 for _, v in w)))
    rc, w, r, out = run(lambda n: ("ok", 101, 60) if n >= 2 else ("ok", 50, 50), 4)
    ok.append(check("CPU at 101 C: both fans 100 %", (CPU, 100) in w and (GPU, 100) in w))
    rc, w, r, out = run(lambda n: ("ok", 60, 100) if n >= 2 else ("ok", 50, 50), 4)
    ok.append(check("GPU reading 100 C: both fans 100 %", (CPU, 100) in w and (GPU, 100) in w))

    def fail_all(n, off):
        return True

    rc, w, r, out = run(lambda n: ("ok", 75, 60), 20, fail_writes=fail_all)
    ok.append(check("both EC writes fail: gives up on tick five",
                    rc == 1 and FakeRig.insts[0].n == 5 and out.count("write failed") == 10))

    def alternating(n):
        # Both setpoints change every tick, so the healthy fan always writes.
        return ("ok", 75, 60) if n % 2 else ("ok", 90, 90)

    for broken, healthy in ((CPU, GPU), (GPU, CPU)):
        rc, w, r, out = run(alternating, 10, fail_writes=lambda n, off: off == broken)
        ok.append(check("0x%02X fails five times despite successful writes to 0x%02X"
                        % (broken, healthy),
                        rc == 1 and FakeRig.insts[0].n == 5 and out.count("write failed") == 5
                        and [off for off, _ in w] == [healthy] * 5, str(w)))

    # Four failures, a successful write, then four more must not trigger exit.
    rc, w, r, out = run(lambda n: ("ok", 101, 60) if n == 5 else ("ok", 75, 60), 9,
                        fail_writes=lambda n, off: off == CPU and 1 <= n <= 9 and n != 5)
    ok.append(check("a successful write clears that fan's failure streak",
                    rc == 0 and out.count("write failed") == 8 and (CPU, 100) in w))
    rc, w, r, out = run(lambda n: ("readfail",), 8, fail_writes=fail_all)
    ok.append(check("EC gone: failed fail-safe writes give up too",
                    rc == 1 and "giving up" in out
                    and out.count("fail-safe write failed") >= 5, str(w)))
    rc, w, r, out = run(lambda n: ("ok", 75, 60), 5)
    ok.append(check("steady 75/60 C: curve written once per fan, not every tick",
                    w == [(CPU, 28), (GPU, 16)], str(w)))
    ok.append(check("clean stop: rc=0 and the reset writes 255 to both",
                    rc == 0 and r == [(CPU, 255), (GPU, 255)], str(r)))
    # ---- mode-dependent curves ----------------------------------------------
    def switch_script(n):
        if n == 3:
            open(oc.MODE_FILE, "w").write("perf\n")
        return ("ok", 75, 60)
    rc, w, r, out = run(switch_script, 6)
    open(oc.MODE_FILE, "w").write("auto\n")
    ok.append(check("auto->perf mid-run: perf curve + coupled fans (75/60 C: 28/16 -> 35/35 %)",
                    w == [(CPU, 28), (GPU, 16), (CPU, 35), (GPU, 35)]
                    and "perf fan curve active (mode perf)" in out, str(w)))
    open(oc.MODE_FILE, "w").write("perf\n")
    rc, w, r, out = run(lambda n: ("ok", 60, 85), 4)
    open(oc.MODE_FILE, "w").write("auto\n")
    ok.append(check("perf, GPU hot (60/85 C): both fans at the GPU demand (65 %)",
                    w == [(CPU, 65), (GPU, 65)], str(w)))
    open(oc.MODE_FILE, "w").write("perf\n")
    rc, w, r, out = run_manual({"cpu": 20}, lambda n: ("ok", 85, 60), 4)
    open(oc.MODE_FILE, "w").write("auto\n")
    ok.append(check("perf coupling: a manual speed still wins for its own fan (CPU 20 %, GPU 70 %)",
                    (CPU, 20) in w and (GPU, 70) in w and (CPU, 70) not in w, str(w)))
    # ---- manual fan speeds --------------------------------------------------
    rc, w, r, out = run_manual({"cpu": 30}, lambda n: ("ok", 60, 60), 4)
    ok.append(check("manual CPU 30 % below the curve (16 %): applied, GPU stays on the curve",
                    (CPU, 30) in w and (GPU, 16) in w and (CPU, 16) not in w, str(w)))
    rc, w, r, out = run_manual({"cpu": 20}, lambda n: ("ok", 85, 60), 4)
    ok.append(check("manual CPU 20 % is kept at 85 C (no auto-drop)",
                    (CPU, 20) in w and "dropped" not in out
                    and oc.overrides_read() == {CPU: 20}, str(w)))
    rc, w, r, out = run_manual({"cpu": 20, "gpu": 25}, lambda n: ("ok", 60, 85), 4)
    ok.append(check("manual GPU 25 % is kept at 85 C too",
                    (CPU, 20) in w and (GPU, 25) in w
                    and oc.overrides_read() == {CPU: 20, GPU: 25}, str(w)))
    rc, w, r, out = run_manual({"cpu": 12, "gpu": 12}, lambda n: ("ok", 101, 60), 4)
    ok.append(check("critical temperature beats any manual speed: both fans 100 %",
                    (CPU, 100) in w and (GPU, 100) in w and (CPU, 12) not in w))
    open(oc.FAN_OVERRIDE, "w").write("cpu=3\ngpu=500\n")
    ok.append(check("out-of-range values are clamped to 0..100",
                    oc.overrides_read() == {CPU: 3, GPU: 100}))
    rc, w, r, out = run_manual({"cpu": 0}, lambda n: ("ok", 60, 60), 4)
    ok.append(check("manual 0 %: a fan can be stopped while cool (60 C)", (CPU, 0) in w, str(w)))
    rc, w, r, out = run_manual({"cpu": 0}, lambda n: ("ok", 66, 60), 4)
    ok.append(check("manual 0 % is kept at 66 C (no low-speed limit)",
                    (CPU, 0) in w and "dropped" not in out
                    and oc.overrides_read() == {CPU: 0}, str(w)))
    rc, w, r, out = run_manual({"cpu": 12}, lambda n: ("ok", 90, 60), 4)
    ok.append(check("12 % is kept at 90 C as well",
                    "dropped" not in out and oc.overrides_read() == {CPU: 12}
                    and (CPU, 50) not in w, str(w)))
    oc.overrides_write({"cpu": 50})
    rc, w, r, out = run(lambda n: ("ok", 60, 60), 3)
    ok.append(check("a daemon start clears manual speeds (always begins on the curve)",
                    (CPU, 50) not in w and (CPU, 16) in w, str(w)))
    # ---- HP's curve in a hot spell -------------------------------------------
    def spell(hot, start=2, end=12, cool=(60, 60, 60, 50)):
        return lambda n: ("ok",) + (hot if start <= n < end else cool)

    rc, w, r, out = run(spell((87, 60, 88, 55)), 16)
    ok.append(check("EC CPU 88 C for 3 s: both fans go to HP's curve, then come back",
                    w == [(CPU, 16), (GPU, 16), (CPU, 50), (CPU, 255), (GPU, 255), (CPU, 20), (GPU, 16)]
                    and "HP's curve runs 0x2C and 0x2D" in out and "runs no fan" in out
                    and not os.path.exists(oc.HP_CURVE_FLAG), str(w)))
    rc, w, r, out = run(spell((87, 60, 88, 55), end=4), 8)
    ok.append(check("a 2 s burst changes nothing", all(v != 255 for _, v in w), str(w)))
    rc, w, r, out = run(spell((60, 80, 60, 83)), 8)
    ok.append(check("GPU 83 C on the EC releases both fans", w[-2:] == [(CPU, 255), (GPU, 255)], str(w)))
    rc, w, r, out = run(spell((95, 60, 93, 55)), 8)
    ok.append(check("a fan our curve runs faster stays ours (CPU 80 %, GPU to HP)",
                    (CPU, 255) not in w and (CPU, 80) in w and (GPU, 255) in w, str(w)))
    open(oc.MODE_FILE, "w").write("perf\n")
    rc, w, r, out = run(spell((92, 60, 93, 55)), 8)
    open(oc.MODE_FILE, "w").write("auto\n")
    ok.append(check("perf is louder than HP when hot: nothing is released",
                    all(v != 255 for _, v in w) and (GPU, 95) in w, str(w)))
    rc, w, r, out = run_manual({"cpu": 20}, spell((87, 60, 88, 55)), 8)
    ok.append(check("a manual speed stays, the other fan goes to HP",
                    (CPU, 255) not in w and (GPU, 255) in w, str(w)))
    rc, w, r, out = run(lambda n: ("ok", 101, 60, 100, 60) if n >= 6 else ("ok", 87, 60, 88, 55), 9)
    ok.append(check("100 C takes the fans back at 100 %", w[-2:] == [(CPU, 100), (GPU, 100)], str(w)))
    rc, w, r, out = run(lambda n: ("readfail",) if n >= 6 else ("ok", 87, 60, 88, 55), 10)
    ok.append(check("read failures on HP's curve still force 100 %",
                    (CPU, 100) in w and (GPU, 100) in w, str(w)))
    FakeRig.hp_speed = 30
    rc, w, r, out = run(lambda n: ("ok", 87, 60, 88, 55), 40)
    FakeRig.hp_speed = 73
    ok.append(check("HP measured slower than us: taken back once, not retried while hot",
                    w[-1] == (CPU, 50) and w.count((CPU, 255)) == 1 and "gives 0x2C only 30%" in out
                    and (GPU, 255) in w, str(w)))
    oc.hp_curve_flag(True)
    ok.append(check("released on purpose still counts as owned", oc.fans_owned([255, 255])))
    oc.release_latch(FakeRig())
    ok.append(check("the final release clears that mark", not oc.fans_owned([255, 255])))
    print("\n%d/%d passed" % (sum(ok), len(ok)))
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Headless tests for the profile read-back -- no hardware, no root.

Covers the unit conversion (mW vs degrees C) and the verify logic: a matching
state must produce no problem, a moved field must name it, and boost off must
accept the base-clock clamp. Run with:

    python3 test-profile.py
"""
import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("oc", os.path.join(HERE, "omenctl.py"))
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)

oc.PROFILE_FILE = tempfile.mktemp()     # never the real machine's tuning
oc.cpu_vendor = lambda: "AuthenticAMD"      # the CI runner may be an Intel
CPU0 = "/sys/devices/system/cpu/cpu0/cpufreq/"


def expected_test():
    want = oc.expected_limits(oc.PROFILES["ac"])
    assert want["STAPM LIMIT"] == 28.0, want
    assert want["PPT LIMIT FAST"] == 36.0, want
    assert want["PPT LIMIT SLOW"] == 28.0, want
    assert want["PPT LIMIT APU"] == 22.0, want
    assert want["THM LIMIT CORE"] == 85.0, want

    perf = oc.expected_limits(oc.PROFILES["perf"])
    assert perf["STAPM LIMIT"] == 54.0, perf
    assert perf["THM LIMIT CORE"] == 90.0, perf   # degrees C, not 0.090
    print("PASS  ryzenadj -> PM table units (W and degrees C)")


def verify_test():
    old = (oc.pm_limit_values, oc.sysfs, oc.read_int,
           oc.igpu_dpm_path, oc.wifi_ps_state)
    limits = {"STAPM LIMIT": 28.0, "PPT LIMIT FAST": 36.0,
              "PPT LIMIT SLOW": 28.0, "PPT LIMIT APU": 22.0,
              "THM LIMIT CORE": 85.0}
    state = {CPU0 + "scaling_governor": "powersave",
             CPU0 + "energy_performance_preference": "balance_power",
             oc.BOOST: "1", "/dpm": "auto"}
    ints = {CPU0 + "scaling_max_freq": 4465000,
            CPU0 + "cpuinfo_max_freq": 4465000}

    oc.pm_limit_values = lambda: dict(limits)
    oc.sysfs = lambda path, default=None: state.get(path, default)
    oc.read_int = lambda path: ints.get(path)
    oc.igpu_dpm_path = lambda: "/dpm"
    oc.wifi_ps_state = lambda iface: "off"
    try:
        assert oc.verify_profile("ac", True, "wlan0") == []

        # boost off: the kernel clamps max_freq to the base clock; accepted.
        state[oc.BOOST] = "0"
        ints[CPU0 + "scaling_max_freq"] = 3201000
        ints[CPU0 + "cpuinfo_max_freq"] = 3201000
        assert oc.verify_profile("ac", False, "wlan0") == []

        # but with boost on, the same 3.2 GHz is a real mismatch.
        assert any("max_freq" in p for p in oc.verify_profile("ac", True, "wlan0"))

        limits["STAPM LIMIT"] = 15.0
        assert any("STAPM" in p for p in oc.verify_profile("ac", True, "wlan0"))

        limits["STAPM LIMIT"] = 28.0
        # the Windows-only firmware ratio: on Linux a uniform 0.9x is not "took"
        scaled = {k: (v if k == "THM LIMIT CORE" else round(v * 0.9, 1))
                  for k, v in limits.items()}
        oc.pm_limit_values = lambda: dict(scaled)
        problems = oc.verify_profile("ac", True, "wlan0")
        assert len([p for p in problems if "LIMIT" in p]) == 4, problems
        oc.pm_limit_values = lambda: dict(limits)

        oc.wifi_ps_state = lambda iface: "on"
        assert any("wifi_ps" in p for p in oc.verify_profile("ac", True, "wlan0"))
    finally:
        oc.pm_limit_values, oc.sysfs, oc.read_int, \
            oc.igpu_dpm_path, oc.wifi_ps_state = old
    print("PASS  verify_profile: match, boost-off clamp, moved limit, WiFi")


def other_cpu_test():
    """No SMU on Intel: the profile must not ask for one, and boost is no_turbo.
    "No cap" is the CPU's own maximum, not the 5800H's."""
    old = (oc.cpu_vendor, oc.pm_limit_values, oc.sysfs, oc.read_int,
           oc.igpu_dpm_path, oc.os.path.exists)
    state = {CPU0 + "scaling_governor": "powersave",
             CPU0 + "energy_performance_preference": "balance_power",
             oc.NO_TURBO: "0"}
    ints = {CPU0 + "scaling_max_freq": 5000000, CPU0 + "cpuinfo_max_freq": 5000000}
    oc.cpu_vendor = lambda: "GenuineIntel"
    oc.pm_limit_values = dict
    oc.sysfs = lambda path, default=None: state.get(path, default)
    oc.read_int = lambda path: ints.get(path)
    oc.igpu_dpm_path = lambda: None
    writes = []

    class Recorder:
        def write(self, path, value):
            writes.append((path, value))
    try:
        assert oc.freq_cap(oc.PROFILES["ac"]) == 5000000
        assert oc.freq_cap(oc.PROFILES["battery"]) == 2400000
        assert oc.verify_profile("ac", True, None) == []
        state[oc.NO_TURBO] = "1"
        assert any("boost" in p for p in oc.verify_profile("ac", True, None))
        oc.os.path.exists = lambda path: path == oc.NO_TURBO
        oc.write_boost(Recorder(), True)
        oc.write_boost(Recorder(), False)
        assert writes == [(oc.NO_TURBO, "0"), (oc.NO_TURBO, "1")], writes
        oc.cpu_vendor = lambda: "AuthenticAMD"
        ints[CPU0 + "cpuinfo_max_freq"] = 4465261          # what the 5800H reports
        assert oc.freq_cap(oc.PROFILES["perf"]) == 4465000
        assert any("PM table" in p for p in oc.verify_profile("ac", True, None))
    finally:
        (oc.cpu_vendor, oc.pm_limit_values, oc.sysfs, oc.read_int,
         oc.igpu_dpm_path, oc.os.path.exists) = old
    print("PASS  other CPUs: no SMU on Intel, no_turbo, the CPU's own maximum clock")


def tune_test():
    """profiles.json: what it changes, what it refuses, and what `tune` applies."""
    import json

    def put(text):
        with open(oc.PROFILE_FILE, "w") as f:
            f.write(text)

    def tune(profile, *settings, dry=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = oc.cmd_tune(types.SimpleNamespace(profile=profile, dry_run=dry,
                                                   settings=list(settings)))
        return rc, out.getvalue()

    for name, p in oc.PROFILES.items():       # nothing tuned: the built-in profile itself
        assert oc.tuned_profile(name) is p
        assert oc.check_settings(name, oc.profile_values(p)) == oc.profile_values(p)

    put('{"version": 1, "perf": {"slow": 45, "tctl": 85, "cpu": 4000, "gpu": "600-1500"}}')
    p = oc.tuned_profile("perf")
    want = oc.expected_limits(p)
    assert (want["PPT LIMIT SLOW"], want["THM LIMIT CORE"]) == (45.0, 85.0), want
    assert want["PPT LIMIT FAST"] == 65.0, "an absent setting keeps its built-in value"
    assert p["nvidia"] == [["-rmc"], ["-lgc", "600,1500"]] and p["fmax"] == 4000000
    assert "45 W" in p["label"] and "tuned" in p["label"]
    assert oc.tuned_profile("ac") is oc.PROFILES["ac"]
    assert oc.PROFILES["perf"]["nvidia"][1] == ["-lgc", "500,2100"], "built-ins untouched"

    put('{"quiet": {"gpu": "500-1200"}}')
    old = oc.source_profile, oc.apply_profile
    try:
        used = []
        oc.apply_profile = lambda name, ops, boost=True: used.append((name, boost))
        for source in ("ac", "battery"):
            oc.source_profile = lambda s=source: s
            for mode in oc.MODES:
                oc.apply_mode(mode, None)
        assert used == [("ac", True), ("quiet", False), ("battery", True), ("perf", True),
                        ("battery", True), ("battery", False), ("battery", True),
                        ("perf", True)], used
    finally:
        oc.source_profile, oc.apply_profile = old
    assert oc.tuned_profile("quiet")["nvidia"][1] == ["-lgc", "500,1200"]
    assert oc.tuned_profile("ac") is oc.PROFILES["ac"], "quiet is tuned on its own"

    old_int = oc.read_int
    try:
        oc.read_int = lambda path: 5000000                # a faster CPU than the 5800H
        assert oc.freq_cap(oc.PROFILES["perf"]) == 5000000
        assert oc.freq_cap(oc.tuned_profile("perf", {"cpu": 4600})) == 4600000
        assert oc.freq_cap(oc.tuned_profile("perf", {"cpu": 6000})) == 5000000
        assert oc.freq_cap(oc.tuned_profile("battery", {"cpu": "max"})) == 5000000
    finally:
        oc.read_int = old_int
    assert dict(oc.win_power_settings(oc.tuned_profile("perf", {"cpu": 4600}), True))[
        "PROCFREQMAX"] == 4600
    assert ["-rgc"] in oc.tuned_profile("ac", {"gpu": "max"})["nvidia"]
    assert "--power-saving" in oc.tuned_profile("battery", {"slow": 12})["ryzenadj"]

    for bad in ('{"perf": {"slow": 200}}', '{"perf": {"slow": true}}', "[]", "{",
                '{"perf": {"slow": 4}}', '{"perf": {"slow": 45.5}}', '{"perf": []}',
                '{"perf": {"tctl": 100}}', '{"perf": {"fast": 40}}', '{"turbo": {}}',
                '{"perf": {"volts": 1}}', '{"perf": {"gpu": "1800-500"}}',
                '{"perf": {"gpu": "500,1800"}}', '{"perf": {"cpu": 100}}',
                '{"perf": {"gpu": "0-0"}}', '{"version": 2}',
                '{"ac": {"slow": 25}, "perf": {"slow": "--foo"}}'):
        put(bad)
        assert oc.load_tuning()[0] == {} and oc.load_tuning()[1], bad
        assert oc.tuned_profile("ac") is oc.PROFILES["ac"], "a bad file is ignored whole"
    assert tune("perf", "slow=45")[0] == 1, "a broken file is not silently replaced"
    os.unlink(oc.PROFILE_FILE)

    old = oc.read_mode, oc.source_profile, oc.apply_stored_mode
    applied, result = [], [True]
    oc.read_mode, oc.source_profile = lambda: "perf", lambda: "ac"
    oc.apply_stored_mode = lambda ops: applied.append(1) or result[0]
    try:
        rc, out = tune("perf", "slow=45", "STAPM=45", dry=True)
        assert rc == 0 and "45*" in out and not os.path.exists(oc.PROFILE_FILE) and not applied
        rc, out = tune("perf", "slow=45", "STAPM=45")
        assert rc == 0 and len(applied) == 1 and "saved and applied" in out, out
        assert json.load(open(oc.PROFILE_FILE)) == {"version": 1,
                                                    "perf": {"slow": 45, "stapm": 45}}
        rc, out = tune("ac", "fast=40")                   # not the profile in use
        assert rc == 0 and len(applied) == 1 and "next time" in out, out
        for wrong in ("slow=70", "slow", "slow=", "slow=abc", "nope=1", "reset"):
            before = open(oc.PROFILE_FILE).read()
            rc, out = tune("perf", "cpu=4000", wrong)
            assert rc == 2 and open(oc.PROFILE_FILE).read() == before, (wrong, out)
        rc, out = tune("perf", "slow=60")
        assert rc == 0 and "above the highest value tested (slow 54 W)" in out, out
        result[0] = False
        rc, out = tune("perf", "tctl=80")
        assert rc == 1 and "omenctl tune perf reset" in out, "a failed read-back is said"
        result[0] = True
        assert tune("perf", "slow=54", "stapm=54", "tctl=90")[0] == 0
        assert "perf" not in json.load(open(oc.PROFILE_FILE)), "built-in values are not stored"
        assert tune("ac", "reset")[0] == 0 and not os.path.exists(oc.PROFILE_FILE)
        oc.cpu_vendor = lambda: "GenuineIntel"
        rc, out = tune("perf", "slow=45")
        assert rc == 2 and "AMD" in out
        assert tune("perf", "cpu=4000")[0] == 0
        assert tune("perf", "reset")[0] == 0
    finally:
        oc.cpu_vendor = lambda: "AuthenticAMD"
        oc.read_mode, oc.source_profile, oc.apply_stored_mode = old
    print("PASS  tune: settings, bounds, bad files, apply, reset, Intel")


def gpu_offset_test():
    """tune gpu_offset: bounds, order around the clocks, take-back, failures."""
    old = {n: getattr(oc, n) for n in ("GPU_OFFSET_SET", "nvidia_ready", "verify_profile",
                                       "wifi_iface", "igpu_dpm_path", "plog", "IS_WIN")}
    oc.GPU_OFFSET_SET = marker = tempfile.mktemp()
    oc.nvidia_ready, oc.verify_profile = lambda: True, lambda *a: []
    oc.wifi_iface = oc.igpu_dpm_path = lambda: None
    oc.plog = lambda msg: None

    class Fake:
        dry, rc = False, 0

        def __init__(self):
            self.calls = []

        def write(self, path, value):
            return True

        def run(self, argv):
            if argv[0] == "nvidia-smi":
                self.calls.append(argv[1])
            return 0

        def run_text(self, argv):
            assert argv[-2] == "gpu-offset", argv
            self.calls.append(int(argv[-1]))
            return self.rc, "Not Supported\n" if self.rc else ""

    def put(text):
        with open(oc.PROFILE_FILE, "w") as f:
            f.write(text)

    def apply(name, rc=0):
        ops = Fake()
        ops.rc = rc
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ok = oc.apply_profile(name, ops)
        return ok, ops.calls, out.getvalue()
    try:
        assert apply("ac") == (True, ["-rmc", "-lgc"], apply("ac")[2]), "unused: NVML untouched"
        put('{"ac": {"gpu": "500-1200", "gpu_offset": 100}}')
        ok, calls, out = apply("ac")
        assert ok and calls == ["-rmc", "-lgc", 100] and "offset +100" in out, (calls, out)
        assert os.path.exists(marker)
        ok, calls, _ = apply("perf")                # no offset there: taken back, and first
        assert ok and calls == [0, "-rmc", "-lgc"] and not os.path.exists(marker), calls
        assert apply("perf")[1] == ["-rmc", "-lgc"], "taken back once"

        ok, calls, out = apply("ac", rc=1)
        assert not ok and calls.count(100) == 2 and "Not Supported" in out, (calls, out)
        ok, calls, _ = apply("perf", rc=1)
        assert not ok and os.path.exists(marker), "a failed take-back is tried again"
        assert apply("perf")[1][0] == 0 and not os.path.exists(marker)

        oc.nvidia_ready = lambda: False
        assert apply("ac")[:2] == (True, []), "a sleeping card is left alone"

        for bad in ("151", "-15", "true", '"max"', "7.5"):
            put('{"ac": {"gpu_offset": %s}}' % bad)
            assert oc.load_tuning()[1], bad
        os.unlink(oc.PROFILE_FILE)
        oc.IS_WIN = True
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = oc.cmd_tune(types.SimpleNamespace(profile="ac", dry_run=True,
                                                   settings=["gpu_offset=50"]))
        assert rc == 2 and "Linux only" in err.getvalue(), err.getvalue()
    finally:
        for n, v in old.items():
            setattr(oc, n, v)
        for path in (marker, oc.PROFILE_FILE):
            if os.path.exists(path):
                os.unlink(path)
    print("PASS  gpu_offset: bounds, order, take-back, failure, sleeping card, Windows")


def target_test():
    old_mode, old_source = oc.read_mode, oc.source_profile
    oc.read_mode = lambda: "eco"
    oc.source_profile = lambda: "ac"
    try:
        assert oc.target_pm_limits() == (15.0, 18.0, 15.0, 15.0, 65.0), oc.target_pm_limits()
        oc.read_mode = lambda: "auto"
        assert oc.target_pm_limits() == (28.0, 36.0, 28.0, 22.0, 85.0), oc.target_pm_limits()
    finally:
        oc.read_mode, oc.source_profile = old_mode, old_source
    print("PASS  watcher target limits follow the stored mode")


def watcher_test():
    """What makes the watcher apply again, on a fake clock and fake limits."""
    names = ("pm_limit_values", "source_profile", "peek_mode", "read_mode",
             "apply_stored_mode", "time", "slept")
    old = {n: getattr(oc, n) for n in names}

    class World:
        now, source, mode, result, smu = 100.0, "ac", "auto", True, True
        limits, applies, late, slept = {}, 0, None, 0.0

        def set(self, name):
            self.limits = dict(oc.expected_limits(oc.PROFILES[name]))

        def apply(self, ops, quiet_if_recent=0.0):
            self.applies += 1
            if self.result:
                self.set(oc.mode_profile(self.mode))
            if self.late:                 # a firmware write right after the read-back
                self.limits.update(self.late)
                self.late = None
            return self.result

    w = World()
    oc.pm_limit_values = lambda: dict(w.limits) if w.smu else {}
    oc.slept = lambda: w.slept
    oc.source_profile = lambda: w.source
    oc.peek_mode = oc.read_mode = lambda: w.mode
    oc.apply_stored_mode = w.apply
    oc.time = type("Clock", (), {"monotonic": staticmethod(lambda: w.now)})

    log = io.StringIO()

    def ticks(n=1, event=None):
        """`n` ticks one second apart -> how many applies they caused."""
        before = w.applies
        log.seek(0)
        log.truncate()
        with contextlib.redirect_stdout(log):
            for _ in range(n):
                w.now += 1
                dog.tick(event)
        return w.applies - before

    def start():
        with contextlib.redirect_stdout(io.StringIO()):
            d = oc.Watcher()
            d.reapply("startup")
        w.now += 10
        return d
    try:
        w.set("perf")
        dog = start()
        assert w.applies == 1 and w.limits["STAPM LIMIT"] == 28.0
        assert ticks(20) == 0, "nothing moved, nothing to do"

        w.source = "battery"                      # unplugged; the firmware does nothing
        assert ticks(1) == 1 and w.limits["STAPM LIMIT"] == 15.0
        w.source = "ac"                           # plugged back within 3 s: late, not lost
        assert ticks(1) == 0 and ticks(4) == 1 and w.limits["STAPM LIMIT"] == 28.0
        assert ticks(20) == 0

        w.set("perf")                             # the firmware moves the limits
        assert ticks(1) == 1 and w.limits["STAPM LIMIT"] == 28.0
        assert "[boot]" in log.getvalue(), log.getvalue()
        w.set("perf")                             # and again at once: not adopted
        assert ticks(1) == 0 and ticks(4) == 1 and w.limits["STAPM LIMIT"] == 28.0
        w.now += 10
        assert ticks(1, "platform_profile -> 'balanced'") == 1

        w.now += 10                               # a write lands just after the read-back
        w.set("perf")
        w.late = {"PPT LIMIT SLOW": 54.0}
        assert ticks(1) == 1 and w.limits["PPT LIMIT SLOW"] == 54.0
        assert ticks(4) == 1 and w.limits["PPT LIMIT SLOW"] == 28.0, "drift adopted"

        w.now += 10                               # only the APU limit moves
        w.limits["PPT LIMIT APU"] = 54.0
        assert ticks(1) == 1 and w.limits["PPT LIMIT APU"] == 22.0
        assert "limits moved 28/36/28 -> 28/36/28 (apu 22 -> 54 W) in" in log.getvalue(), \
            log.getvalue()

        w.now += 10                               # wake: five limits, tagged as such
        w.slept += 30
        w.limits.update({"STAPM LIMIT": 50.0, "PPT LIMIT FAST": 65.0, "PPT LIMIT SLOW": 54.0,
                         "PPT LIMIT APU": 54.0, "THM LIMIT CORE": 100.0})
        assert ticks(1) == 1
        assert ("limits moved 28/36/28 -> 50/65/54 (apu 22 -> 54 W, tctl 85 -> 100 C) [resume]"
                in log.getvalue()), log.getvalue()
        w.now += 20                               # long after the wake: a plain drift
        w.limits["STAPM LIMIT"] = 45.0
        assert ticks(1) == 1 and "[" not in log.getvalue(), log.getvalue()

        w.now += 10                               # `omenctl profile perf` in a terminal
        w.mode = "perf"
        w.set("perf")
        assert ticks(5) == 0, "someone else applied the stored mode"
        w.source = "battery"
        assert ticks(5) == 0, "perf does not follow the power source"
        w.mode, w.source = "auto", "ac"
        w.set("ac")
        ticks(5)

        w.result = None                           # a udev rule was faster...
        w.source = "battery"
        w.set("battery")
        assert ticks(5) == 1, "...and did the job"
        w.source = "ac"                           # ...or ran before the change showed
        assert ticks(1) == 1
        w.result = True
        assert ticks(5) == 1 and w.limits["STAPM LIMIT"] == 28.0

        w.now += 10
        w.result = False                          # refused: keeps trying, every 3 s at most
        w.source = "battery"
        assert 3 <= ticks(12) <= 4
        w.result = True
        assert ticks(4) == 1 and ticks(10) == 0

        w.smu = False                             # Intel: no limits to read
        dog = start()
        assert ticks(10) == 0
        w.source = "ac"
        assert ticks(10) == 1
    finally:
        for name, value in old.items():
            setattr(oc, name, value)
    print("PASS  watcher: power source, drift, late writes, APU, resume, retries, no SMU")


def stored_mode_test():
    """A failed apply must not debounce the next attempt; a skip must."""
    old = (oc.APPLY_LOCK, oc.LAST_APPLY, oc.BOOT_SEEN, oc.apply_mode, oc.read_mode)
    tmp = tempfile.mkdtemp()
    oc.APPLY_LOCK = os.path.join(tmp, "lock")
    oc.LAST_APPLY = os.path.join(tmp, "last")
    oc.BOOT_SEEN = os.path.join(tmp, "boot")
    open(oc.BOOT_SEEN, "w").close()
    oc.read_mode = lambda: "auto"
    calls = []
    oc.apply_mode = lambda mode, ops: calls.append(mode) or False
    try:
        assert oc.apply_stored_mode(oc.Ops(True), quiet_if_recent=1.0) is False
        assert not os.path.exists(oc.LAST_APPLY), "a failed apply must not debounce"

        oc.apply_mode = lambda mode, ops: True
        assert oc.apply_stored_mode(oc.Ops(True), quiet_if_recent=1.0) is True
        assert os.path.exists(oc.LAST_APPLY)

        assert oc.apply_stored_mode(oc.Ops(True), quiet_if_recent=1.0) is None
        assert calls == ["auto"], calls
    finally:
        oc.APPLY_LOCK, oc.LAST_APPLY, oc.BOOT_SEEN, \
            oc.apply_mode, oc.read_mode = old
        shutil.rmtree(tmp)
    print("PASS  failed apply does not debounce; a recent success does")


def capability_gate_test():
    """Fan commands are board-gated; power, doctor and probe are not.
    Status is not gated either: it degrades to power-only (see below)."""
    from types import SimpleNamespace
    for cmd in ("run", "fan", "curve", "tui", "start", "stop",
                "restart", "enable", "disable", "reset"):
        assert oc.command_needs_fan_board(SimpleNamespace(cmd=cmd, raw=False)), cmd
    assert not oc.command_needs_fan_board(SimpleNamespace(cmd="reset", raw=True))
    for cmd in ("status", "doctor", "probe", "profile", "boost", "watch", "charge",
                "keyboard"):
        assert not oc.command_needs_fan_board(SimpleNamespace(cmd=cmd, raw=False)), cmd
    print("PASS  capability gate: fan commands gated; status degraded, power/probe not")


def degraded_status_test():
    """On an unverified board, status shows power+monitoring and no fans,
    and never constructs a Monitor (which would open the EC Rig)."""
    import json
    from types import SimpleNamespace

    canned = {"gov": "schedutil", "fmax": 4465000, "boost": True, "ac": True,
              "mode": "auto", "dgpu": "nvidia", "dgpu_state": "asleep", "dpm": None,
              "ra": {"STAPM LIMIT": 28.0, "PPT LIMIT FAST": 36.0,
                     "PPT LIMIT SLOW": 28.0, "PPT LIMIT APU": 22.0,
                     "THM LIMIT CORE": 85.0},
              "pkg_w": 12.5, "bat_pct": 87, "bat_status": "Full", "bat_w": None,
              "bat_wh": 61.0, "bat_extender": None,
              "bat_cycles": None, "profile": "balanced"}

    class FakePkg:
        def watts(self, settle=0.3):
            return None

    def boom(*a, **k):
        raise AssertionError("Monitor must not be constructed when degraded")

    old = (oc.model_supported, oc.PkgPower, oc.pm_limit_values,
           oc.power_state, oc.Monitor)
    oc.model_supported = lambda: (False, "Other Laptop", "XXXX")
    oc.PkgPower = FakePkg
    oc.pm_limit_values = lambda: canned["ra"]
    oc.power_state = lambda ra, rig, pkg_w, extender=None: canned
    oc.Monitor = boom
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = oc.cmd_status(SimpleNamespace(json=True, watch=False, log=False, gpu_offset=3.0))
        data = json.loads(out.getvalue())
        assert rc == 0, out.getvalue()
        assert data["fans"] == {}, data
        assert data["power"]["limits"]["STAPM LIMIT"] == 28.0, data
        assert data["power"]["dgpu_state"] == "asleep", data
        assert data["mode"] == "auto" and data["source"] == "ac", data

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = oc.cmd_status(SimpleNamespace(json=False, watch=False, log=False, gpu_offset=3.0))
        text = out.getvalue()
        assert rc == 0, text
        assert "power only" in text and "Power" in text, text
        assert "Thermal" not in text, text   # no fan section at all

        # -w into a pipe: power-only lines, no screen redraws
        def stop(_):
            raise KeyboardInterrupt
        old_sleep, oc.time.sleep = oc.time.sleep, stop
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = oc.cmd_status(SimpleNamespace(json=False, watch=True, log=False,
                                                   gpu_offset=3.0))
        finally:
            oc.time.sleep = old_sleep
        text = out.getvalue()
        assert rc == 0 and "\x1b" not in text, repr(text)
        assert len(text.splitlines()) == 1 and "pkg" in text and "CPU" not in text, text
    finally:
        (oc.model_supported, oc.PkgPower, oc.pm_limit_values,
         oc.power_state, oc.Monitor) = old
    print("PASS  status degraded on unverified board: power only, no Rig, no fans section")


def probe_test():
    """On an unverified board the probe reports power but no fan control."""
    from types import SimpleNamespace

    old = (oc.model_supported, oc.pm_limit_values, oc.dgpu_pci,
           oc.dgpu_driver, oc.wifi_iface, oc.sysfs, oc.power_supply,
           oc.shutil.which)
    oc.model_supported = lambda: (False, "OMEN Laptop 15-en1xxx", "88D2")
    oc.pm_limit_values = lambda: {"STAPM LIMIT": 28.0, "THM LIMIT CORE": 85.0}
    oc.dgpu_pci = lambda: "0000:01:00.0"
    oc.dgpu_driver = lambda: "nvidia"
    oc.wifi_iface = lambda: "wlan0"
    oc.sysfs = lambda path, default=None: {
        "/sys/class/dmi/id/bios_version": "F.30",
        "/sys/firmware/acpi/platform_profile": "balanced",
        "/sys/module/ec_sys/parameters/write_support": "Y",
        "/sys/bus/pci/devices/0000:01:00.0/power/runtime_status": "suspended",
    }.get(path, default)
    oc.power_supply = lambda kind: ("/sys/class/power_supply/BAT0"
                                    if kind == "Battery" else None)
    oc.shutil.which = lambda name: "/usr/bin/ryzenadj" if name == "ryzenadj" else None
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = oc.cmd_probe(SimpleNamespace(json=False))
        text = out.getvalue()
        assert rc == 0, text
        assert "fan control: no" in text, text
        assert "power:  yes" in text, text
        assert "dgpu:   nvidia asleep (0000:01:00.0)" in text, text
        assert "verdict: power + monitoring" in text, text
    finally:
        (oc.model_supported, oc.pm_limit_values, oc.dgpu_pci,
         oc.dgpu_driver, oc.wifi_iface, oc.sysfs, oc.power_supply,
         oc.shutil.which) = old
    print("PASS  probe: unverified board -> fan no, power yes")


def dgpu_state_test():
    """The real state of the dGPU, and no nvidia-smi on a card that sleeps."""
    old = (oc.dgpu_pci, oc.dgpu_driver, oc.sysfs)
    env = os.environ.pop("OMENCTL_SKIP_NVIDIA", None)
    status = [None]
    oc.dgpu_pci, oc.dgpu_driver = (lambda: "0000:01:00.0"), (lambda: "nvidia")
    oc.sysfs = lambda path, default=None: status[0]
    try:
        for status[0], state, ready in (
                ("active", "awake", True), ("resuming", "awake", True),
                ("suspended", "asleep", False), ("suspending", "asleep", False),
                ("unsupported", None, True), (None, None, True)):
            assert oc.dgpu_state() == state, status
            assert oc.nvidia_ready() is ready, status
        oc.dgpu_driver = lambda: "vfio-pci"
        assert not oc.nvidia_ready()
        oc.dgpu_pci = lambda: None
        assert oc.dgpu_state() is None
    finally:
        oc.dgpu_pci, oc.dgpu_driver, oc.sysfs = old
        if env is not None:
            os.environ["OMENCTL_SKIP_NVIDIA"] = env
    print("PASS  dGPU state: runtime PM, not the driver; a sleeping card is left alone")


def charge_test():
    """The charge limit on a fake EC: levels, refusals, and who may release the hold."""
    from types import SimpleNamespace
    names = ("source_profile", "power_supply", "read_int", "sysfs", "time", "open_rig",
             "model_verified", "CHARGE_FILE", "CHARGE_LOCK", "subprocess", "ec_window")
    old = {n: getattr(oc, n) for n in names}

    @contextlib.contextmanager
    def no_window(write=False):
        raise OSError("no /dev/mem")
        yield

    class World:
        now, source, pct, reg, answers, writes = 100.0, "ac", 70, 0x00, True, []
        system = "running"

        def ec_read(self, off, n=1):
            assert off == 0xA6, hex(off)
            return bytes([self.reg])

        def ec_write(self, off, value):
            assert off == 0xA6, "only the charge register"
            self.writes = self.writes + [value]
            # like the EC: it confirms a mode, or drops the request bits
            ok = value & 0x08 and self.answers
            self.reg = value | 0x10 if ok else value & 0xE5

        def close(self):
            pass

        def run(self, argv, **_kw):
            out = {"is-system-running": self.system, "is-active": "active"}.get(argv[1], "")
            return SimpleNamespace(stdout=out + "\n", returncode=0)

    w = World()
    tmp = tempfile.mkdtemp()
    oc.CHARGE_FILE, oc.CHARGE_LOCK = os.path.join(tmp, "limit"), os.path.join(tmp, "lock")
    real_int = oc.read_int
    oc.source_profile = lambda: w.source
    oc.power_supply = lambda kind: "/bat"
    oc.sysfs = lambda path, default=None: "Charging"
    oc.read_int = lambda path: w.pct if path == "/bat/capacity" else real_int(path)
    oc.open_rig = lambda *a, **k: w
    oc.model_verified, oc.ec_window = lambda: True, no_window
    oc.subprocess = SimpleNamespace(run=w.run, DEVNULL=None, SubprocessError=OSError)
    oc.time = SimpleNamespace(sleep=lambda s: None, monotonic=lambda: w.now)

    def charge(level):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            assert oc.cmd_charge(SimpleNamespace(level=level)) == 0
        return out.getvalue()

    def ticks(n=1):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for _ in range(n):
                w.now += 1
                keeper.tick()
        return out.getvalue()
    try:
        keeper = oc.ChargeKeeper()
        w.pct = 100
        ticks(100)
        assert w.writes == [], "no limit set: the EC is left alone"

        w.pct = 70
        assert "80%" in charge(80) and oc.charge_limit() == 80 and w.writes == []
        w.pct, w.reg = 79, 0xE0                       # bits that are not ours stay
        ticks(20)
        assert w.writes == []
        w.pct = 80
        assert "charge held (limit 80%)" in ticks(12)
        assert w.writes == [0xEC] and w.reg == 0xFC
        w.pct = 76
        ticks(30)
        assert w.writes == [0xEC], "held between the two levels"
        w.pct = 75
        assert "charge released" in ticks(12) and w.reg == 0xE0
        w.pct = 78
        ticks(30)
        assert w.reg == 0xE0, "and charging in between on the way up"

        w.pct = 90
        ticks(12)
        w.source, w.reg, w.writes = "battery", 0x10, []     # the EC cleared it by itself
        ticks(30)
        assert w.writes == []
        w.source = "ac"
        ticks(12)
        assert w.reg == 0x1C, "back after the adapter returned"

        w.system = "stopping"
        charge("release")
        assert w.reg == 0x1C, "kept at shutdown"
        w.system = "running"
        charge("release")
        assert w.reg == 0x00 and oc.charge_limit() == 80, "released, limit kept"
        ticks(12)
        assert w.reg == 0x1C
        assert "off" in charge("off") and w.reg == 0x00 and oc.charge_limit() is None
        ticks(30)
        assert w.reg == 0x00

        w.reg, w.writes = 0x1A, []                    # HP's forced discharge
        charge(80)
        assert w.writes == [], "another mode is not ours to change"

        w.reg, w.answers = 0x00, False                # an EC that refuses
        keeper = oc.ChargeKeeper()
        w.writes = []
        assert "did not accept" in ticks(1) and w.reg & 0x1F == 0, hex(w.reg)
        count = len(w.writes)
        assert ticks(200) == "" and len(w.writes) == count, "no retry loop"
        assert "did not accept" in ticks(120)

        for text in ("49", "96", "abc", "-5"):
            try:
                oc.charge_percent(text)
                raise SystemExit("accepted " + text)
            except oc.argparse.ArgumentTypeError:
                pass
        assert oc.charge_percent("80%") == 80 and oc.charge_percent("off") == "off"
        with open(oc.CHARGE_FILE, "w") as f:
            f.write("3")
        assert oc.charge_limit() is None, "a value out of range is no limit"
        oc.model_verified = lambda: False
        w.writes = []
        with contextlib.redirect_stderr(io.StringIO()):
            assert oc.cmd_charge(SimpleNamespace(level=80)) == 1
        assert w.writes == [] and oc.charge_limit() is None, "another board: refused"
    finally:
        for name, value in old.items():
            setattr(oc, name, value)
        shutil.rmtree(tmp)
    print("PASS  charge limit: levels, unplug, shutdown, refusals, other modes and boards")


def ec_limit_test():
    """The EC's own charge limit, on a fake that follows the decoded firmware."""
    from types import SimpleNamespace
    names = ("source_profile", "power_supply", "read_int", "time", "ec_limit_refused")
    old = {n: getattr(oc, n) for n in names}

    class Ec(dict):
        """Bytes of the EC memory. Each second of sleep, the EC looks at them once."""
        obeys, clock, writes, drained = True, 0.0, 0, False

        def __setitem__(self, at, value):
            assert at == 0x475, "only the limit byte: %03X" % at
            self.writes += 1
            super().__setitem__(at, value)

        def put(self, **bytes_):
            self.update({int(k[1:], 16): v for k, v in bytes_.items()})

        def sleep(self, seconds):
            self.clock += seconds
            if self.clock < 1 or not self.obeys:
                return
            self.clock = 0.0
            level, gauge = self[0x475], self[0x396]
            if not level & 0x80 or not 20 <= level & 0x7F <= 90:
                self.put(x475=0x3C, x476=0, x3A6=self[0x3A6] & ~2)
            elif gauge > level & 0x7F:
                self.put(x476=0x20, x3A6=self[0x3A6] | 2)
                self.drained = True
            else:
                self.put(x476=0x40 if gauge == level & 0x7F else 0x10, x3A6=self[0x3A6] & ~2)

        def unplug(self):
            self.put(x475=0x3C, x476=0, x3A6=0, x340=0x03)

        # what charge_step() sees as the rig: the ACPI registers
        def ec_read(self, off, n=1):
            return bytes([self[0x300 + off]])

        def ec_write(self, off, value):
            assert off == 0xA6
            self.put(x3A6=value | 0x10 if value & 0x08 else value & 0xE5)

    def fresh(gauge, **more):
        ec = Ec()
        ec.put(x475=0x3C, x476=0, x3A6=0, x340=0x0B, x396=gauge)
        ec.put(**more)
        oc.time = SimpleNamespace(sleep=ec.sleep)
        oc.read_int = lambda path: ec[0x396]
        oc.source_profile = lambda: ("ac" if ec[0x340] & 8 and not ec[0x3A6] & 2 else "battery")
        oc.ec_limit_refused = False
        return ec

    def step(ec, limit):
        with contextlib.redirect_stdout(io.StringIO()):
            return oc.charge_step(ec, limit, ec)
    oc.power_supply = lambda kind: "/bat"
    try:
        for gauge, state in ((60, 0x10), (80, 0x40)):
            ec = fresh(gauge)
            assert step(ec, 80) == "handed to the EC"
            assert (ec[0x475], ec[0x476], ec[0x3A6]) == (0xD0, state, 0)
            assert step(ec, 80) is None and ec.writes == 1, "written once"
        ec.unplug()
        assert step(ec, 80) is None and ec[0x475] == 0x3C, "nothing to do on battery"
        ec.put(x340=0x0B)
        assert step(ec, 80) == "handed to the EC" and ec[0x475] == 0xD0, "back on the adapter"
        assert step(ec, None) == "released" and ec[0x475] == 0x3C and ec[0x476] == 0

        ec = fresh(95)
        assert step(ec, 80) == "held" and ec[0x3A6] == 0x1C and ec.writes == 0
        assert step(ec, 80) is None and not ec.drained, "above the level: never discharged"
        ec.put(x396=80)
        assert step(ec, 80) == "handed to the EC" and ec[0x3A6] == 0, "the mode makes way"
        assert step(ec, 60) == "held" and ec[0x475] == 0x3C and not ec.drained, "level lowered"
        assert step(ec, 95) == "released" and ec[0x475] == 0x3C, "the EC stops at 90"

        ec = fresh(80, x475=0xD0, x476=0x40)
        ec.put(x396=81)
        ec.sleep(1)
        assert oc.source_profile() == "battery", "a discharge hides the adapter"
        assert step(ec, 80) == "held" and ec[0x475] == 0x3C and ec[0x3A6] == 0x1C

        ec = fresh(70)
        ec.obeys = False                                    # an EC with something else there
        assert step(ec, 80) is None and ec[0x475] == 0x3C, "byte put back"
        count = ec.writes
        ec.put(x396=80)
        assert step(ec, 80) == "held" and ec.writes == count, "then the mode, for good"
        for odd in ({"x475": 0x12}, {"x476": 0x33}, {"x396": 200}):
            ec = fresh(80, **odd)
            step(ec, 80)
            assert ec.writes == 0, "unexpected bytes: never written"
        ec = fresh(70, x3A6=0x1A)                           # HP's forced discharge
        ec.put(x340=0x0B)
        assert step(ec, 80) is None and ec.writes == 0
    finally:
        for name, value in old.items():
            setattr(oc, name, value)
    print("PASS  EC charge limit: hand-over, unplug, no discharge, unknown firmware")


def fan_alarm_test():
    """The stuck fan alarm on a fake EC: it reads one byte, writes nothing, tells once."""
    from types import SimpleNamespace
    names = ("open_rig", "model_verified", "desktop_notify", "read_int", "time", "glob", "subprocess")
    old = {n: getattr(oc, n) for n in names}

    class World:
        hp, now, reg, rpms, open, sent, reachable = "/hp", 100.0, 0x00, [0, 1500], 0, [], True

        def ec_read(self, off, n=1):
            assert off == 0x9F, hex(off)
            return bytes([self.reg])

        def ec_write(self, off, value):
            raise AssertionError("the alarm never writes the EC")

        def close(self):
            self.open -= 1

    w = World()

    def open_rig(_offset, writable=False):
        assert not writable
        w.open += 1
        return w

    def notify(title, body, urgency="normal"):
        w.sent = w.sent + [(title, urgency)]
        return w.reachable

    def ticks(n):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for _ in range(n):
                w.now += 1
                alarm.tick()
        assert w.open == 0, "the EC is closed after each look"
        return out.getvalue()
    try:
        oc.open_rig, oc.desktop_notify, oc.model_verified = open_rig, notify, lambda: True
        oc.read_int = lambda path: w.rpms[int(path[-7]) - 1]
        oc.time = SimpleNamespace(monotonic=lambda: w.now)
        alarm = oc.FanAlarm()
        w.reg = 0x7F                                    # every bit but the right one
        assert ticks(30) == "" and w.sent == [], "a fan at 0 rpm alone is no alarm"
        w.reg, w.reachable = 0x80, False                # nobody is logged in yet
        assert "CPU fan stopped" in ticks(6)
        first = len(w.sent)
        assert ticks(10) == "" and len(w.sent) == first + 2, "logged once, but told again and again"
        w.reachable = True
        ticks(60)
        count = len(w.sent)
        assert count == first + 3 and w.sent[-1] == ("Fan stopped: CPU fan", "critical"), w.sent
        w.reg = 0x00
        assert "over" in ticks(6) and w.sent[-1] == ("Fan turning again", "normal")
        w.reg = 0x80
        assert "stopped" in ticks(300) and len(w.sent) == count + 1, "quiet after a fan that comes and goes"
        ticks(400)
        assert len(w.sent) == count + 2

        oc.model_verified = lambda: False               # 0x9F means nothing known elsewhere
        alarm = oc.FanAlarm()
        assert ticks(30) == "" and len(w.sent) == count + 2 and oc.fan_fault(w) is None
        assert [oc.stuck_fans(r) for r in ([0, 1], [1, 0], [0, 0], [1, 1], [None, None])] == [
            "CPU fan", "GPU fan", "CPU and GPU fans", "a fan", "a fan"]

        # the notification runs as the user of each session, never as root
        oc.desktop_notify, calls = old["desktop_notify"], []
        uid = os.getuid() or 1000
        oc.glob = SimpleNamespace(glob=lambda pat: ["/run/user/120/bus", "/run/user/%d/bus" % uid])

        def run(argv, **kw):
            calls.append((argv, kw))
            return SimpleNamespace(returncode=0)
        oc.subprocess = SimpleNamespace(run=run, DEVNULL=None, SubprocessError=OSError)
        import pwd
        known = uid >= 1000 and any(p.pw_uid == uid for p in pwd.getpwall())
        assert oc.desktop_notify("t", "b") == known and len(calls) == known
        if known:
            argv, kw = calls[0]
            assert argv[0] == "notify-send" and kw["user"] == uid and kw["extra_groups"] == []
            assert kw["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/%d/bus" % uid
    finally:
        for name, value in old.items():
            setattr(oc, name, value)
    print("PASS  fan alarm: told once, kept until a session is open, no writes, other boards")


def keyboard_test():
    """The keyboard light on a fake EC memory: one byte written, nothing else."""
    from types import SimpleNamespace
    names = ("DEV_MEM", "EC_WINDOW", "model_verified", "time")
    old = {n: getattr(oc, n) for n in names}
    path = tempfile.mktemp()
    blank = bytearray(0x1000)
    blank[0x8FE] = blank[0x8FF] = 1

    def put(image):
        with open(path, "wb") as f:
            f.write(image)

    def get():
        with open(path, "rb") as f:
            return f.read()

    def ec_applies(_seconds):
        image = bytearray(get())
        image[0x8FE] = image[0x8FF]
        with open(path, "r+b") as f:            # in place: the file is mapped
            f.write(image)

    def run(state=None, rc=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            assert oc.cmd_keyboard(SimpleNamespace(state=state)) == rc, out.getvalue()
        return out.getvalue()
    try:
        oc.DEV_MEM, oc.EC_WINDOW = path, 0
        oc.model_verified = lambda: True
        oc.time = SimpleNamespace(sleep=ec_applies)
        put(blank)
        assert "light on" in run() and get() == blank, "reading writes nothing"
        for state, value in (("off", 0), ("off", 0), ("on", 1), ("toggle", 0), ("toggle", 1)):
            assert ("on" if value else "off") in run(state)
            want = bytearray(blank)
            want[0x8FE] = want[0x8FF] = value
            assert get() == want, "only the light changed"

        for off, value in ((0x3E2, 2), (0x8FF, 0x80), (0x8FE, 0xFF)):
            odd = bytearray(blank)
            odd[off] = value
            put(odd)
            run("off", rc=1)
            assert get() == odd, "unexpected bytes: refused before writing"

        put(blank)
        oc.time = SimpleNamespace(sleep=lambda s: None)
        assert "did not apply" in run("off", rc=1)
        put(blank)
        oc.model_verified = lambda: False
        run("off", rc=1)
        assert get() == blank, "another board: refused"
        oc.model_verified = lambda: True
        oc.DEV_MEM = path + "-missing"
        run("off", rc=1)
    finally:
        for name, value in old.items():
            setattr(oc, name, value)
        if os.path.exists(path):
            os.unlink(path)
    print("PASS  keyboard light: on, off, toggle, one byte only, refusals")


def main():
    expected_test()
    verify_test()
    other_cpu_test()
    tune_test()
    gpu_offset_test()
    target_test()
    watcher_test()
    stored_mode_test()
    capability_gate_test()
    degraded_status_test()
    probe_test()
    dgpu_state_test()
    charge_test()
    ec_limit_test()
    fan_alarm_test()
    keyboard_test()
    return 0


if __name__ == "__main__":
    sys.exit(main())

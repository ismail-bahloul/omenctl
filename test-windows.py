#!/usr/bin/env python3
"""Headless tests for the Windows profile path -- run on Linux, no hardware.

omenwinrt needs ctypes.WinDLL, so it is replaced by a fake; ryzenadj.exe,
powercfg and nvidia-smi are simulated at the function boundary. What is
checked: the parsers (any Windows language), the Linux -> Windows mapping of
a profile, the read-back, the retry-once contract, and guard's no-op.

    python3 test-windows.py
"""
import contextlib
import importlib.util
import io
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("oc", os.path.join(HERE, "omenctl.py"))
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)
oc.PROFILE_FILE = os.path.join(HERE, "no-such-profiles.json")    # never the real tuning

RYZENADJ_INFO = """\
CPU Family: Cezanne
SMU BIOS Interface Version: 18
Version: v0.16.0
PM Table Version: 400005
|        Name         |   Value   |     Parameter      |
|---------------------|-----------|--------------------|
| STAPM LIMIT         |    28.000 | stapm-limit        |
| STAPM VALUE         |     9.871 |                    |
| PPT LIMIT FAST      |    36.000 | fast-limit         |
| PPT VALUE FAST      |    10.212 |                    |
| PPT LIMIT SLOW      |    28.000 | slow-limit         |
| PPT LIMIT APU       |    22.000 | apu-slow-limit     |
| THM LIMIT CORE      |    85.000 | tctl-temp          |
| VRM CURRENT         |       nan | vrm-current        |
"""

POWERCFG_EN = """\
Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)
  Subgroup GUID: 54533251-82be-4824-96c1-47b60b740d00  (Processor power management)
    GUID Alias: SUB_PROCESSOR
    Power Setting GUID: 36687f9e-e3a5-4dbf-b1dc-15eb381c6863  (Processor energy performance preference policy)
      GUID Alias: PERFEPP
      Minimum Possible Setting: 0x00000000
      Maximum Possible Setting: 0x00000064
      Possible Settings increment: 0x00000001
      Possible Settings units: %
    Current AC Power Setting Index: 0x0000004b
    Current DC Power Setting Index: 0x00000064
"""

POWERCFG_FR = """\
GUID du mode de gestion de l'alimentation : 381b4222-f694-41f0-9685-ff5bb260df2e  (Utilisation normale)
  GUID du sous-groupe : 54533251-82be-4824-96c1-47b60b740d00  (Gestion de l'alimentation du processeur)
    Alias GUID : SUB_PROCESSOR
    GUID du paramètre d'alimentation : be337238-0d82-4146-a960-4f3749d470c7  (Mode de performance optimisée du processeur)
      Alias GUID : PERFBOOSTMODE
      Index de paramètre possible : 000
      Nom convivial du paramètre possible : Désactivé
      Index de paramètre possible : 002
      Nom convivial du paramètre possible : Agressif
    Index des paramètres de courant alternatif actuel : 0x00000002
    Index des paramètres de courant continu actuel : 0x00000000
"""


class FakeWinrt(types.SimpleNamespace):
    pass


class RecordingOps(oc.Ops):
    def __init__(self):
        super().__init__(False)
        self.calls = []

    def run(self, argv):
        self.calls.append(list(argv))
        return 0

    def run_text(self, argv):
        """ryzenadj as the 88D2 behaves: success on stdout, 2816 as the code."""
        self.calls.append(list(argv))
        if os.path.basename(argv[0]).lower() == "ryzenadj.exe":
            return 2816, "".join(
                "Successfully set %s to %s\n"
                % (a[2:].replace("-", "_").split("=", 1)[0], a.split("=", 1)[1])
                for a in argv[1:] if a.startswith("--") and "=" in a)
        return 0, ""


@contextlib.contextmanager
def windows(scheme, limits, ac=True, mode="auto"):
    """Pretend to be Windows: `scheme` {alias: (ac, dc)} and `limits` are the
    live state the read-back sees; a RecordingOps run updates neither unless
    the test does it."""
    saved = {k: getattr(oc, k) for k in (
        "IS_WIN", "pcfg_get", "win_pm_limit_values", "ryzenadj_exe", "read_mode",
        "nvidia_ready")}
    saved_winrt = getattr(oc, "winrt", None)
    mutex = []
    oc.winrt = FakeWinrt(on_ac=lambda: ac,
                         wait_mutex=lambda name, ms: mutex.append(name) or "h",
                         release_mutex=lambda h: mutex.append("release"))
    oc.IS_WIN = True
    oc.pcfg_get = lambda alias: scheme.get(alias)
    oc.win_pm_limit_values = lambda fresh=False: dict(limits)
    oc.ryzenadj_exe = lambda: r"C:\omenctl\ryzenadj\ryzenadj.exe"
    oc.read_mode = lambda: mode
    oc.nvidia_ready = lambda: True
    try:
        yield mutex
    finally:
        for k, v in saved.items():
            setattr(oc, k, v)
        oc.winrt = saved_winrt


def target_scheme(name, boost=True):
    return {alias: (v, v) for alias, v in
            oc.win_power_settings(oc.PROFILES[name], boost)}


def target_limits(name):
    return oc.expected_limits(oc.PROFILES[name])


def parser_test():
    got = oc.parse_ryzenadj_info(RYZENADJ_INFO)
    assert got["STAPM LIMIT"] == 28.0 and got["THM LIMIT CORE"] == 85.0, got
    assert got["PPT LIMIT APU"] == 22.0, got
    assert "VRM CURRENT" not in got, "a nan must not reach the read-back"
    assert "Name" not in got and "CPU Family: Cezanne" not in got
    assert oc.parse_ryzenadj_info("") == {}

    assert oc.parse_powercfg_query(POWERCFG_EN) == (0x4B, 0x64)   # ranges skipped
    assert oc.parse_powercfg_query(POWERCFG_FR) == (2, 0)         # any language
    assert oc.parse_powercfg_query("The system cannot find the file") is None
    print("PASS  ryzenadj --info and powercfg /qh parsers (nan dropped, FR/EN)")


def mapping_test():
    perf = dict(oc.win_power_settings(oc.PROFILES["perf"], True))
    assert perf == {"PERFBOOSTMODE": 2, "PROCFREQMAX": 0, "PERFEPP": 0}, perf
    ac_quiet = dict(oc.win_power_settings(oc.PROFILES["ac"], False))
    assert ac_quiet == {"PERFBOOSTMODE": 0, "PROCFREQMAX": 0, "PERFEPP": 75}, ac_quiet
    eco = dict(oc.win_power_settings(oc.PROFILES["battery"], True))
    assert eco == {"PERFBOOSTMODE": 2, "PROCFREQMAX": 2400, "PERFEPP": 100}, eco
    for p in oc.PROFILES.values():          # every profile's EPP has a mapping
        assert p["epp"] in oc.WIN_EPP
    print("PASS  profile -> PERFBOOSTMODE / PROCFREQMAX / PERFEPP")


def verify_test():
    scheme, limits = target_scheme("ac"), target_limits("ac")
    with windows(scheme, limits):
        assert oc.verify_profile_win("ac", True) == []

        limits["STAPM LIMIT"] = 45.0                     # firmware put its own back
        problems = oc.verify_profile_win("ac", True)
        assert len(problems) == 1 and "STAPM LIMIT" in problems[0], problems
        limits["STAPM LIMIT"] = 28.4                     # SMU float rounding: fine
        assert oc.verify_profile_win("ac", True) == []

        # the 88D2 reports 0.9x of what the SMU was asked: that is "took"
        limits.update({k: (v if k == "THM LIMIT CORE" else round(v * 0.9, 1))
                       for k, v in target_limits("ac").items()})
        assert oc.verify_profile_win("ac", True) == []

        limits["PPT LIMIT SLOW"] = 48.6                  # firmware left one behind
        assert any("PPT LIMIT SLOW" in p for p in oc.verify_profile_win("ac", True))

        scheme["PERFEPP"] = (75, 33)                     # DC side not written
        assert any("PERFEPP" in p for p in oc.verify_profile_win("ac", True))
        scheme["PERFEPP"] = (75, 75)

        del scheme["PROCFREQMAX"]                        # unreadable is not "ok"
        assert any("PROCFREQMAX unreadable" in p
                   for p in oc.verify_profile_win("ac", True))
        scheme.update(target_scheme("ac"))

        limits.clear()                                   # ryzenadj --info failed
        assert oc.verify_profile_win("ac", True) == ["PM table unreadable"]
    print("PASS  verify_profile_win: match, moved limit, rounding, DC, unreadable")


def apply_test():
    scheme, limits = target_scheme("perf"), target_limits("perf")
    with windows(scheme, limits):
        ops = RecordingOps()
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            assert oc.apply_profile("perf", ops) is True   # dispatches to the Win path
        exe = r"C:\omenctl\ryzenadj\ryzenadj.exe"
        assert [exe] + oc.PROFILES["perf"]["ryzenadj"] in ops.calls, ops.calls
        assert ["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_PROCESSOR",
                "PROCFREQMAX", "0"] in ops.calls
        assert ["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_PROCESSOR",
                "PERFEPP", "0"] in ops.calls
        # setactive after the indexes, ryzenadj after setactive
        flat = [" ".join(c) for c in ops.calls]
        assert flat.index("powercfg /setactive SCHEME_CURRENT") > max(
            i for i, c in enumerate(flat) if "valueindex" in c)
        assert ["nvidia-smi", "-lgc", "500,2100"] in ops.calls
        assert not any(c[0] in ("iw",) or "cpufreq" in " ".join(c) for c in ops.calls)
        assert len([c for c in ops.calls if c[0] == exe]) == 1, "took: no retry"

        limits["STAPM LIMIT"] = 45.0                     # never takes: retry once, fail
        ops = RecordingOps()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert oc.apply_profile("perf", ops) is False
        assert len([c for c in ops.calls if c[0] == exe]) == 2, "exactly one retry"
        assert "not fully applied" in out.getvalue()

    with windows(target_scheme("perf"), target_limits("perf")):
        oc.ryzenadj_exe = lambda: None                   # not installed: said, not hidden
        ops = RecordingOps()
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            oc.apply_profile("perf", ops)
        assert "ryzenadj.exe not found" in err.getvalue()
    print("PASS  apply_profile on Windows: commands, order, retry once, missing ryzenadj")


def ryzenadj_test():
    args = ["--stapm-limit=54000", "--tctl-temp=90"]
    took = ("Successfully set stapm_limit to 54000\n"
            "Successfully set tctl_temp to 90\n")
    assert oc.ryzenadj_ok(2816, took, args), "the 88D2's exit code is not a signal"
    assert not oc.ryzenadj_ok(0, "Successfully set stapm_limit to 54000\n", args)
    assert not oc.ryzenadj_ok(1, "error: no ryzenadj driver", args)
    assert oc.ryzenadj_ok(0, "", ["--power-saving"]), "a flag falls back to rc"
    print("PASS  ryzenadj success comes from its stdout, not its exit code")


def sanity_test():
    """A garbled EC read must not reach the fan curve."""
    assert oc.plausible_temps(58.0, 45.0)
    assert oc.plausible_temps(1.0, 120.0), "the range bounds are inclusive"
    assert not oc.plausible_temps(0.0, 45.0), "seen on this board"
    assert not oc.plausible_temps(58.0, 144.0), "ditto"
    assert not oc.plausible_temps(255.0, 45.0)
    print("PASS  implausible EC temperatures are rejected before the curve")


def mode_test():
    with windows({}, {}, ac=False, mode="auto"):
        assert oc.source_profile() == "battery"
        assert oc.mode_profile("auto") == "battery"
        assert oc.mode_profile("perf") == "perf"
    with windows({}, {}, ac=True):
        assert oc.mode_profile("auto") == "ac"
        assert oc.mode_profile("eco") == "battery"
    print("PASS  modes follow GetSystemPowerStatus")


def guard_test():
    args = types.SimpleNamespace(mode="guard", dry_run=False)
    old_apply = oc.apply_stored_mode
    calls = []
    oc.apply_stored_mode = lambda ops, quiet_if_recent=0.0: calls.append(1) or True
    try:
        with windows({}, target_limits("ac"), ac=True, mode="auto"):
            assert oc.limits_on_target()
            assert oc.cmd_profile(args) == 0
            assert calls == [], "on target: guard must not touch ryzenadj/nvidia-smi"
        with windows({}, target_limits("ac"), ac=False, mode="auto"):   # unplugged
            assert not oc.limits_on_target()
            assert oc.cmd_profile(args) == 0
            assert calls == [1]
        with windows({}, {}, ac=True, mode="auto"):     # unreadable: apply anyway
            assert not oc.limits_on_target()
            oc.cmd_profile(args)
            assert calls == [1, 1]
    finally:
        oc.apply_stored_mode = old_apply
    print("PASS  guard: no-op on target, applies on a switch or unreadable limits")


def pkg_watts_test():
    """win_pkg_watts reads the PPT VALUE rows the limits read-back ignores."""
    import time
    saved = list(oc._ryzenadj_info)
    try:
        with windows({}, {}):
            oc._ryzenadj_info[:] = [time.monotonic(), oc.parse_ryzenadj_info(RYZENADJ_INFO)]
            assert oc.win_pkg_watts() == 10.212, oc.win_pkg_watts()
            oc._ryzenadj_info[:] = [time.monotonic(), {"STAPM VALUE": 9.871}]
            assert oc.win_pkg_watts() == 9.871            # fallback row
            oc._ryzenadj_info[:] = [time.monotonic(), {}]
            assert oc.win_pkg_watts() is None
    finally:
        oc._ryzenadj_info[:] = saved
    print("PASS  package watts from ryzenadj --info VALUE rows (fallback, none)")


def lock_test():
    with windows({}, {}) as mutex:
        with oc.profile_lock():
            assert mutex == ["Local\\omenctl-profile"]
        assert mutex[-1] == "release"
    print("PASS  profile lock is the named mutex on Windows")


def tui_service_test():
    """The TUI's fan button drives the Windows supervisor, not systemctl."""
    calls = []
    old_run = oc.subprocess.run
    oc.subprocess.run = lambda *a, **k: calls.append(("subprocess", a)) or None
    try:
        with windows({}, {}):
            oc.winrt.stop_daemon = lambda: calls.append("stop") or True
            oc.winrt.start_daemon = lambda py, script: calls.append(("start", script)) or False
            assert oc.fan_service("stop") is True
            assert oc.fan_service("start") is False          # a failure is reported
    finally:
        oc.subprocess.run = old_run
    assert calls[0] == "stop", calls
    assert calls[1][0] == "start" and calls[1][1].endswith("omenctl.py"), calls
    assert not any(c[0] == "subprocess" for c in calls if isinstance(c, tuple)), calls
    print("PASS  TUI fan button: supervisor start/stop on Windows, failure reported")


def curses_missing_test():
    """No windows-curses: a message that says how to get it, not a traceback."""
    import builtins
    real_import = builtins.__import__

    def no_curses(name, *a, **k):
        if name == "curses":
            raise ImportError("No module named '_curses'")
        return real_import(name, *a, **k)

    builtins.__import__ = no_curses
    try:
        with windows({}, {}):
            try:
                oc.import_curses("tui")
                raise AssertionError("import_curses must exit without curses")
            except SystemExit as e:
                assert "windows-curses" in str(e) and "tui" in str(e), e
        oc.IS_WIN = False                     # Linux: the real ImportError surfaces
        try:
            oc.import_curses("tui")
            raise AssertionError("expected ImportError")
        except ImportError:
            pass
    finally:
        builtins.__import__ = real_import
    print("PASS  tui/curve without curses on Windows: install hint, no traceback")


def main():
    parser_test()
    mapping_test()
    verify_test()
    ryzenadj_test()
    sanity_test()
    apply_test()
    mode_test()
    guard_test()
    pkg_watts_test()
    lock_test()
    tui_service_test()
    curses_missing_test()


if __name__ == "__main__":
    sys.exit(main())

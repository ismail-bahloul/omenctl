#!/usr/bin/env python3
"""Headless tests for omenctl_winrt -- the real module, with its Windows
bindings (ctypes.WinDLL, winreg) stubbed before import so this runs on
Linux. The fake EC sits at the port level, so the ACPI transaction
sequence in read_byte/write_byte/_drain is exercised, not bypassed.

Also covered: RPM clamping, driver-source resolution, data_dir, log
rotation, registry model/BIOS reads, and `omenctl probe` through its
Windows branch with this module behind it.

    python3 test-winrt.py
"""
import contextlib
import ctypes
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))


# ------------------------------------------------------------ fake bindings --
class _FakeFunc:
    def __call__(self, *a, **k):
        return 1


class _FakeDLL:
    def __init__(self, *a, **k):
        pass

    def __getattr__(self, name):
        fn = _FakeFunc()
        self.__dict__[name] = fn
        return fn


ctypes.WinDLL = _FakeDLL


class _FakeKey:
    def __init__(self):
        self.values = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_fake_key = _FakeKey()
_winreg = types.ModuleType("winreg")
_winreg.HKEY_LOCAL_MACHINE = "HKLM"
_winreg.OpenKey = lambda *a, **k: _fake_key


def _query_value_ex(key, name):
    if name not in key.values:
        raise OSError(2, "value not found")
    return (key.values[name],)


_winreg.QueryValueEx = _query_value_ex
sys.modules["winreg"] = _winreg


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


winrt = _load("winrt", "omenctl_winrt.py")


# ---------------------------------------------------------------- fake EC --
class FakeEC:
    """Port-level fake ACPI EC. Status port 0x66: bit1 (IBF) clear means
    ready unless `busy`. Data port 0x62 carries register/browse values."""

    def __init__(self, regs=None, busy=False):
        self.regs = dict(regs or {})
        self.busy = busy
        self.writes = []
        self.cmd = None
        self.cur = None
        self.data_reads = 0
        self.drain_status = []

    def read_port(self, port):
        if port == 0x66:
            if self.drain_status:
                return self.drain_status.pop(0)
            return 0x02 if self.busy else 0x00
        if port == 0x62:
            self.data_reads += 1
            return self.regs.get(self.cur, 0)
        raise AssertionError("bad port %#x" % port)

    def write_port(self, port, value):
        self.writes.append((port, value))
        if port == 0x66:
            self.cmd = value
            self.cur = None          # a new command resets the address latch
        elif port == 0x62:
            if self.cmd == 0x80:
                self.cur = value
            elif self.cmd == 0x81:
                if self.cur is None:
                    self.cur = value
                else:
                    self.regs[self.cur] = value
                    self.cur = None


def winring(fake):
    w = winrt.WinRing0.__new__(winrt.WinRing0)
    w.h = object()
    w._mtx = None
    w._read_fail_count = 0
    w._installed = False
    w.read_port = fake.read_port
    w.write_port = fake.write_port
    return w


# ------------------------------------------------------------------- tests --
def ec_transaction_test():
    fake = FakeEC({0x57: 61, 0x2C: 20})
    w = winring(fake)
    assert w.read_byte(0x57) == 61
    assert fake.writes == [(0x66, 0x80), (0x62, 0x57)], fake.writes

    fake.writes.clear()
    w.write_byte(0x2C, 33)
    assert fake.writes == [(0x66, 0x81), (0x62, 0x2C), (0x62, 33)], fake.writes
    assert fake.regs[0x2C] == 33

    # stuck IBF: three attempts, no command ever written, then OSError
    fake2 = FakeEC(busy=True)
    real_sleep = time.sleep
    time.sleep = lambda s: None
    try:
        try:
            winring(fake2).read_byte(0x57)
            raise AssertionError("busy EC read must fail")
        except OSError as e:
            assert "EC read 0x57 failed" in str(e), e
    finally:
        time.sleep = real_sleep
    assert fake2.writes == [], fake2.writes

    # _drain consumes one stale output byte, then stops
    fake3 = FakeEC({0x57: 55})
    fake3.drain_status = [0x01, 0x00]       # OBF set, then clear
    winring(fake3)._drain()
    assert fake3.data_reads == 1, fake3.data_reads
    print("PASS  EC transaction sequence (read/write/busy-fail/drain) at the port level")


def rpms_test():
    class FakeRig:
        def __init__(self, table):
            self.table = table

        def ec_read(self, off, n=1):
            return self.table[off]

    def rpm(v):
        return v.to_bytes(2, "little")

    got = winrt.rpms(FakeRig({0xB0: rpm(1120), 0xB2: rpm(874)}))
    assert got == [1120, 874], got
    got = winrt.rpms(FakeRig({0xB0: rpm(23939), 0xB2: rpm(8000)}))
    assert got == [None, 8000], got            # garbled tacho dropped, bound kept
    got = winrt.rpms(FakeRig({0xB0: rpm(8001), 0xB2: rpm(0)}))
    assert got == [None, 0], got

    class DeadRig:
        def ec_read(self, off, n=1):
            raise OSError("gone")

    assert winrt.rpms(DeadRig()) == [None, None]
    print("PASS  rpms: clamping at RPM_MAX, EC failure -> [None, None]")


def paths_test():
    tmp = tempfile.mkdtemp()
    os.environ["OMENCTL_DATA_DIR"] = os.path.join(tmp, "data")
    assert winrt.data_dir() == os.path.join(tmp, "data")
    assert os.path.isdir(os.path.join(tmp, "data"))

    drv = os.path.join(tmp, "WinRing0x64.sys")
    with open(drv, "wb") as f:
        f.write(b"fake driver")
    os.environ["OMENCTL_WINRING0_SYS"] = drv
    assert winrt._driver_source() == drv

    # missing env file falls through the whole candidate list
    real_expanduser = os.path.expanduser
    os.path.expanduser = lambda p: "/nonexistent-home"
    os.environ["OMENCTL_WINRING0_SYS"] = os.path.join(tmp, "missing.sys")
    try:
        assert winrt._driver_source() is None
    finally:
        os.path.expanduser = real_expanduser
        os.environ["OMENCTL_WINRING0_SYS"] = drv

    # log rotation: one .old generation past the cap, untouched below it
    log = os.path.join(tmp, "daemon.log")
    with open(log, "wb") as f:
        f.write(b"x" * 100)
    winrt.rotate_log(log, max_bytes=10)
    assert not os.path.exists(log)
    assert os.path.getsize(log + ".old") == 100
    with open(log, "wb") as f:
        f.write(b"small")
    winrt.rotate_log(log, max_bytes=10)
    assert os.path.exists(log) and not os.path.exists(log + ".old.tmp")
    print("PASS  data_dir / driver source (env, missing) / log rotation")


def registry_test():
    _fake_key.values = {"SystemProductName": "OMEN Laptop 15-en1xxx",
                        "BaseBoardProduct": "88D2", "BIOSVersion": "F.30"}
    assert winrt.model_info() == ("OMEN Laptop 15-en1xxx", "88D2")
    assert winrt.bios_version() == "F.30"
    _fake_key.values = {}
    assert winrt.model_info() == ("", "")
    assert winrt.bios_version() == ""
    _fake_key.values = {"SystemProductName": "OMEN Laptop 15-en1xxx",
                        "BaseBoardProduct": "88D2", "BIOSVersion": "F.30"}
    print("PASS  model_info / bios_version from the fake registry (and missing values)")


def probe_win_test():
    """omenctl.cmd_probe through its Windows branch, real winrt behind it."""
    oc = _load("oc_win", "omenctl.py")
    oc.IS_WIN = True
    oc.winrt = winrt
    oc.model_supported = lambda: (True, "OMEN Laptop 15-en1xxx", "88D2")
    oc.pm_limit_values = lambda: {"STAPM LIMIT": 28.0, "THM LIMIT CORE": 85.0}
    oc.ryzenadj_exe = lambda: r"C:\omenctl\ryzenadj\ryzenadj.exe"
    oc.read_mode = lambda: "auto"
    winrt.omenmon_running = lambda: False

    drv = os.environ["OMENCTL_WINRING0_SYS"]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = oc.cmd_probe(types.SimpleNamespace(json=True))
    data = json.loads(out.getvalue())
    assert rc == 0, out.getvalue()
    assert data["fan_control"] is True and data["power"] is True, data
    assert data["verdict"] == "full (fans + power)", data
    assert data["driver"] == drv and data["bios"] == "F.30", data
    assert data["omenmon_running"] is False, data

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = oc.cmd_probe(types.SimpleNamespace(json=False))
    text = out.getvalue()
    assert rc == 0 and "fan control: yes" in text and "verdict: full" in text, text
    print("PASS  probe (Windows branch): full verdict, driver/bios reported, JSON + text")


def main():
    ec_transaction_test()
    rpms_test()
    paths_test()
    registry_test()
    probe_win_test()
    return 0


if __name__ == "__main__":
    sys.exit(main())

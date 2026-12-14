"""omenctl Windows backend: WinRing0 EC access, paths, locks, daemon helpers.

Imported by omenctl.py only when os.name == "nt"; the Linux code paths there
stay untouched. The EC protocol is the standard ACPI one that Linux's ec_sys
also uses: port 0x66 (command/status), 0x62 (data), commands 0x80 (read) and
0x81 (write).

The kernel driver is WinRing0. If OmenMon is installed its OmenMon.sys (which
is WinRing0 1.2.0.5) is reused; otherwise set OMENCTL_WINRING0_SYS to another
copy. A service named R0OmenCtl is created on demand and removed on close.

Safety: like the Linux daemon, only one writer owns the setpoints 0x2C/0x2D.
Stop OmenMon before running the daemon: it writes the same registers.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import time
import winreg

IS_WIN = os.name == "nt"

# --------------------------------------------------------------------- EC --
CPU_TEMP, GPU_TEMP = 0x57, 0x49
SET_CPU, SET_GPU = 0x2C, 0x2D
RESET_VALUE = 255
RPM_CPU, RPM_GPU = 0xB0, 0xB2
RPM_MAX = 8000                 # a corrupted tacho must not be shown as a speed

EC_SC, EC_DATA = 0x66, 0x62
IN_FULL, OUT_FULL = 0x02, 0x01
CMD_READ, CMD_WRITE = 0x80, 0x81
WAIT_LIMIT, RETRY_LIMIT = 100, 3
EC_MUTEX_NAME = "Global\\Access_EC"     # the same lock OmenMon uses

# --------------------------------------------------------------- WinRing0 --
OLS_TYPE = 40000
IOCTL_OLS_READ_IO_PORT_BYTE = 0x9C4060CC
IOCTL_OLS_WRITE_IO_PORT_BYTE = 0x9C40A0D8
DEVICE = r"\\.\WinRing0_1_2_0"
SERVICE = "R0OmenCtl"

GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL = 3, 0x80
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
SC_MANAGER_ALL_ACCESS = 0x000F003F
SERVICE_KERNEL_DRIVER = 0x00000001
SERVICE_DEMAND_START = 0x00000003
SERVICE_ERROR_NORMAL = 0x00000001
SERVICE_ALL_ACCESS = 0x000F01FF
SERVICE_CONTROL_STOP = 0x00000001
ERROR_SERVICE_EXISTS = 1073
ERROR_SERVICE_ALREADY_RUNNING = 1056
WAIT_OBJECT_0, WAIT_ABANDONED, WAIT_TIMEOUT = 0x0, 0x80, 0x102

EVENT_MODIFY_STATE = 0x0002
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_adv = ctypes.WinDLL("advapi32", use_last_error=True)
_shell = ctypes.WinDLL("shell32", use_last_error=True)

_k32.CreateFileW.restype = ctypes.c_void_p
_k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                             ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                             ctypes.c_void_p]
_k32.DeviceIoControl.restype = ctypes.c_int
_k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                 ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                 ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]
_k32.CreateMutexW.restype = ctypes.c_void_p
_k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
_k32.OpenMutexW.restype = ctypes.c_void_p
_k32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
_k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
_k32.WaitForSingleObject.restype = ctypes.c_uint32
_k32.ReleaseMutex.argtypes = [ctypes.c_void_p]
_k32.CreateEventW.restype = ctypes.c_void_p
_k32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                              ctypes.c_wchar_p]
_k32.OpenEventW.restype = ctypes.c_void_p
_k32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
_k32.SetEvent.argtypes = [ctypes.c_void_p]
_k32.ResetEvent.argtypes = [ctypes.c_void_p]
_k32.GetSystemPowerStatus.argtypes = [ctypes.c_void_p]
_k32.GetSystemPowerStatus.restype = ctypes.c_int
_k32.GetStdHandle.restype = ctypes.c_void_p
_k32.GetStdHandle.argtypes = [ctypes.c_uint32]
_k32.GetConsoleMode.restype = ctypes.c_int
_k32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
_k32.SetConsoleMode.restype = ctypes.c_int
_k32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]

_adv.OpenSCManagerW.restype = ctypes.c_void_p
_adv.OpenSCManagerW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
_adv.CreateServiceW.restype = ctypes.c_void_p
_adv.CreateServiceW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                ctypes.c_wchar_p]
_adv.OpenServiceW.restype = ctypes.c_void_p
_adv.OpenServiceW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
_adv.StartServiceW.restype = ctypes.c_int
_adv.StartServiceW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
_adv.ControlService.restype = ctypes.c_int
_adv.ControlService.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
_adv.DeleteService.restype = ctypes.c_int
_adv.DeleteService.argtypes = [ctypes.c_void_p]
_adv.CloseServiceHandle.argtypes = [ctypes.c_void_p]

_shell.IsUserAnAdmin.restype = ctypes.c_int


class _ServiceStatus(ctypes.Structure):
    _fields_ = [("dwServiceType", ctypes.c_uint32),
                ("dwCurrentState", ctypes.c_uint32),
                ("dwControlsAccepted", ctypes.c_uint32),
                ("dwWin32ExitCode", ctypes.c_uint32),
                ("dwServiceSpecificExitCode", ctypes.c_uint32),
                ("dwCheckPoint", ctypes.c_uint32),
                ("dwWaitHint", ctypes.c_uint32)]


class _PowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("Reserved1", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_uint32),
                ("BatteryFullLifeTime", ctypes.c_uint32)]


class _WritePortInput(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("port", ctypes.c_uint32), ("value", ctypes.c_ubyte)]


def data_dir():
    """Writable state: %ProgramData%\\omenctl (or $OMENCTL_DATA_DIR)."""
    base = os.environ.get("OMENCTL_DATA_DIR") or os.path.join(
        os.environ.get("ProgramData", r"C:\ProgramData"), "omenctl")
    os.makedirs(base, exist_ok=True)
    return base


def rotate_log(path, max_bytes=1_000_000):
    """Keep daemon.log to one backup generation: past max_bytes it becomes
    path + '.old'. Best effort only -- a rotation that fails (the daemon
    has the file open) must never stop a start."""
    try:
        if os.path.getsize(path) > max_bytes:
            os.replace(path, path + ".old")
    except OSError:
        pass


def is_admin():
    try:
        return bool(_shell.IsUserAnAdmin())
    except Exception:
        return False


# ------------------------------------------------------------- WinRing0 I/O --
def _try_open():
    h = _k32.CreateFileW(DEVICE, GENERIC_READ | GENERIC_WRITE, 0, None,
                         OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if not h or h == INVALID_HANDLE_VALUE:
        return None
    return h


def _driver_source():
    env = os.environ.get("OMENCTL_WINRING0_SYS")
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [env] if env else []
    candidates += [
        os.path.join(data_dir(), "WinRing0.sys"),
        os.path.join(here, "WinRing0x64.sys"),
        # the RyzenAdj release ships the same driver: no need for OmenMon
        os.path.join(here, "ryzenadj", "WinRing0x64.sys"),
        os.path.join(here, "OmenMon.sys"),
        os.path.join(os.path.expanduser("~"), "Documents", "OmenMon", "OmenMon.sys"),
        os.path.join(os.path.expanduser("~"), "Documents", "OmenMon", "WinRing0x64.sys"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


# WinRing0 is on Microsoft's blocklist of vulnerable drivers and is refused
# under Memory Integrity. Both arrive here as a bare Win32 error, so they get a
# sentence: without one, "StartService failed (1275)" is a dead end.
_DRIVER_HINTS = {
    5: " (access denied: run omenctl as administrator)",
    577: " (WinRing0 was refused: turn off Memory Integrity in Windows Security,"
         " reboot, then retry)",
    1275: " (WinRing0 is on the driver blocklist: turn off Memory Integrity in"
          " Windows Security, reboot, then retry)",
}


def _driver_hint(err):
    return _DRIVER_HINTS.get(err, "")


def _install_service():
    """Install and start R0OmenCtl. Returns True if this call created it."""
    src = _driver_source()
    if not src:
        raise OSError("WinRing0 driver not found; set OMENCTL_WINRING0_SYS "
                      "to a WinRing0/OmenMon.sys copy")
    dst = os.path.join(data_dir(), "WinRing0.sys")
    if os.path.abspath(src) != os.path.abspath(dst):
        if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copy2(src, dst)

    scm = _adv.OpenSCManagerW(None, None, SC_MANAGER_ALL_ACCESS)
    if not scm:
        raise OSError("OpenSCManager failed (%d)" % ctypes.get_last_error())
    created = False
    try:
        svc = _adv.OpenServiceW(scm, SERVICE, SERVICE_ALL_ACCESS)
        if not svc:
            svc = _adv.CreateServiceW(
                scm, SERVICE, SERVICE, SERVICE_ALL_ACCESS, SERVICE_KERNEL_DRIVER,
                SERVICE_DEMAND_START, SERVICE_ERROR_NORMAL, dst,
                None, None, None, None, None)
            if not svc:
                err = ctypes.get_last_error()
                raise OSError("CreateService failed (%d)%s"
                              % (err, _driver_hint(err)))
            created = True
        try:
            if not _adv.StartServiceW(svc, 0, None):
                err = ctypes.get_last_error()
                if err != ERROR_SERVICE_ALREADY_RUNNING:
                    raise OSError("StartService failed (%d)%s"
                                  % (err, _driver_hint(err)))
        finally:
            _adv.CloseServiceHandle(svc)
    finally:
        _adv.CloseServiceHandle(scm)
    return created


def _remove_service():
    scm = _adv.OpenSCManagerW(None, None, SC_MANAGER_ALL_ACCESS)
    if not scm:
        return
    try:
        svc = _adv.OpenServiceW(scm, SERVICE, SERVICE_ALL_ACCESS)
        if svc:
            try:
                status = _ServiceStatus()
                _adv.ControlService(svc, SERVICE_CONTROL_STOP, ctypes.byref(status))
                _adv.DeleteService(svc)
            finally:
                _adv.CloseServiceHandle(svc)
    finally:
        _adv.CloseServiceHandle(scm)


class WinRing0:
    """One WinRing0 handle. Shares the loaded driver if another tool has it."""

    def __init__(self):
        self.h = None
        self._read_fail_count = 0
        self._mtx = (_k32.CreateMutexW(None, False, EC_MUTEX_NAME) or
                     _k32.CreateMutexW(None, False, "Local\\Access_EC"))
        self._installed = False

    def open(self):
        if self.h:
            return
        self.h = _try_open()
        if self.h:
            return
        self._installed = _install_service()
        for _ in range(50):
            self.h = _try_open()
            if self.h:
                return
            time.sleep(0.1)
        raise OSError("WinRing0 device unavailable (is another EC tool holding it?)")

    def close(self):
        if self.h:
            _k32.CloseHandle(self.h)
            self.h = None
        if self._mtx:
            _k32.CloseHandle(self._mtx)
            self._mtx = None
        if self._installed:
            _remove_service()
            self._installed = False

    def read_port(self, port):
        inp = ctypes.c_uint32(port)
        out = ctypes.c_uint32(0)
        ret = ctypes.c_uint32(0)
        ok = _k32.DeviceIoControl(self.h, IOCTL_OLS_READ_IO_PORT_BYTE,
                                  ctypes.byref(inp), ctypes.sizeof(inp),
                                  ctypes.byref(out), ctypes.sizeof(out),
                                  ctypes.byref(ret), None)
        if not ok:
            raise OSError("WinRing0 read port 0x%02X failed (%d)"
                          % (port, ctypes.get_last_error()))
        return out.value & 0xFF

    def write_port(self, port, value):
        inp = _WritePortInput(port, value & 0xFF)
        ret = ctypes.c_uint32(0)
        ok = _k32.DeviceIoControl(self.h, IOCTL_OLS_WRITE_IO_PORT_BYTE,
                                  ctypes.byref(inp), ctypes.sizeof(inp),
                                  None, 0, ctypes.byref(ret), None)
        if not ok:
            raise OSError("WinRing0 write port 0x%02X failed (%d)"
                          % (port, ctypes.get_last_error()))

    def _wait(self, bit, want_set, limit=None):
        for _ in range(limit or WAIT_LIMIT):
            value = self.read_port(EC_SC)
            if bool(value & bit) == bool(want_set):
                return True
            time.sleep(0.0005)      # the EC needs ~170 us per transaction
        return False

    def _lock_ec(self):
        if self._mtx:
            rc = _k32.WaitForSingleObject(self._mtx, 1000)
            if rc not in (WAIT_OBJECT_0, WAIT_ABANDONED):
                raise OSError("EC busy (another tool holds the EC mutex)")

    def _unlock_ec(self):
        if self._mtx:
            _k32.ReleaseMutex(self._mtx)

    def _drain(self):
        """Clear a stale output byte / a half-finished transaction."""
        for _ in range(16):
            value = self.read_port(EC_SC)
            if value & OUT_FULL:
                self.read_port(EC_DATA)
            elif not (value & IN_FULL):
                return
            time.sleep(0.001)

    def read_byte(self, reg):
        self._lock_ec()
        try:
            self._drain()
            for _ in range(RETRY_LIMIT):
                if not self._wait(IN_FULL, False):
                    continue
                self.write_port(EC_SC, CMD_READ)
                if not self._wait(IN_FULL, False):
                    continue
                self.write_port(EC_DATA, reg)
                if not self._wait(IN_FULL, False):
                    continue
                # The Windows ACPI EC driver can clear OBF before we poll it.
                # The data port still holds the response (OmenMon reads it the
                # same way), so a short poll is enough and OBF is not required.
                self._wait(OUT_FULL, True, 8)
                return self.read_port(EC_DATA)
            raise OSError("EC read 0x%02X failed" % reg)
        finally:
            self._unlock_ec()

    def write_byte(self, reg, value):
        self._lock_ec()
        try:
            self._drain()
            for _ in range(RETRY_LIMIT):
                if not self._wait(IN_FULL, False):
                    continue
                self.write_port(EC_SC, CMD_WRITE)
                if not self._wait(IN_FULL, False):
                    continue
                self.write_port(EC_DATA, reg)
                if not self._wait(IN_FULL, False):
                    continue
                self.write_port(EC_DATA, value)
                return
            raise OSError("EC write 0x%02X failed" % reg)
        finally:
            self._unlock_ec()


# ------------------------------------------------------------- Rig adapter --
class WinRig:
    """Drop-in for the Linux Rig: ec_read/ec_write/temps over WinRing0."""

    def __init__(self, gpu_offset, writable=False):
        self.gpu_offset = gpu_offset
        self.writable = writable
        self.hp = None          # no hwmon on Windows: RPMs come from the EC
        self.k10_path = None
        self.ec = None
        self._drv = None
        self.open()

    def open(self):
        self.close()
        self._drv = WinRing0()
        self._drv.open()
        self.ec = self._drv

    def close(self):
        self.ec = None
        if self._drv is not None:
            try:
                self._drv.close()
            except Exception:
                pass
            self._drv = None

    def ec_read(self, off, n=1):
        if self.ec is None:
            raise OSError("EC not open")
        return bytes(self._drv.read_byte((off + i) & 0xFF) for i in range(n))

    def ec_write(self, off, value):
        if self.ec is None:
            raise OSError("EC not open")
        if not self.writable:
            raise OSError("EC not writable")
        self._drv.write_byte(off, int(value) & 0xFF)

    def temps(self):
        cpu = float(self.ec_read(CPU_TEMP)[0])
        regs = self.ec_read(SET_CPU, 4)
        gpu = self.ec_read(GPU_TEMP)[0] + self.gpu_offset
        if len(regs) != 4:
            raise OSError("short EC read")
        return cpu, gpu, regs


def rpms(rig):
    """[CPU, GPU] fan RPM from the EC (0xB0/0xB2, little-endian). An impossible
    value is dropped rather than displayed: the ACPI driver's interference once
    turned a tacho read into 23939 rpm."""
    out = []
    try:
        for reg in (RPM_CPU, RPM_GPU):
            value = int.from_bytes(rig.ec_read(reg, 2), "little")
            out.append(value if 0 <= value <= RPM_MAX else None)
    except (OSError, IndexError):
        return [None, None]
    return out


# ------------------------------------------------------------------ model --
def model_info():
    """(product_name, board_name) from the SMBIOS registry keys."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\BIOS") as key:
            product = winreg.QueryValueEx(key, "SystemProductName")[0]
            board = winreg.QueryValueEx(key, "BaseBoardProduct")[0]
    except OSError:
        return "", ""
    return product, board


def bios_version():
    """BIOS version string from the same registry key as model_info."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\BIOS") as key:
            return winreg.QueryValueEx(key, "BIOSVersion")[0]
    except OSError:
        return ""


# ------------------------------------------------------------------ power --
def power_state(ra, rig, pkg_w, cap, extender, mode):
    st = _PowerStatus()
    ok = bool(_k32.GetSystemPowerStatus(ctypes.byref(st)))
    ac = bool(ok and st.ACLineStatus == 1)
    pct = st.BatteryLifePercent if ok and st.BatteryLifePercent != 255 else None
    status = ("Discharging" if not ac else
              "Full" if pct is not None and pct >= 99 else "Charging")
    try:
        ac_boost, _dc_boost = boost_value()
        boost = bool(ac_boost)
    except OSError:
        boost = None
    dgpu = "nvidia" if shutil.which("nvidia-smi") else None
    return {"gov": "n/a", "fmax": None, "boost": boost, "ac": ac, "mode": mode,
            "dgpu": dgpu, "dpm": None, "ra": ra, "pkg_w": pkg_w,
            "bat_pct": pct, "bat_status": status, "bat_w": None, "bat_wh": None,
            "bat_cap": cap, "bat_extender": extender, "bat_cycles": None,
            "profile": None}


def on_ac():
    """True on mains power (GetSystemPowerStatus); unknown counts as AC."""
    st = _PowerStatus()
    if not _k32.GetSystemPowerStatus(ctypes.byref(st)):
        return True
    return st.ACLineStatus != 0


# ------------------------------------------------------------------- lock --
def wait_mutex(name, ms):
    """Block until the named mutex is ours (profile applies); raise on timeout."""
    h = _k32.CreateMutexW(None, False, name)
    if not h:
        raise OSError("CreateMutex %s failed (%d)" % (name, ctypes.get_last_error()))
    if _k32.WaitForSingleObject(h, ms) not in (WAIT_OBJECT_0, WAIT_ABANDONED):
        _k32.CloseHandle(h)
        raise OSError("timed out waiting for %s" % name)
    return h


def release_mutex(h):
    _k32.ReleaseMutex(h)
    _k32.CloseHandle(h)


MUTEX_NAME = "Local\\omenctl-fan-lock"


def _mutex():
    return _k32.CreateMutexW(None, False, MUTEX_NAME)


def lock_held():
    h = _mutex()
    if not h:
        return False
    try:
        rc = _k32.WaitForSingleObject(h, 0)
        if rc in (WAIT_OBJECT_0, WAIT_ABANDONED):
            _k32.ReleaseMutex(h)
            return False
        return True
    finally:
        _k32.CloseHandle(h)


def acquire_lock():
    """Hold the single-writer mutex; returns the handle, or None if taken."""
    h = _mutex()
    if not h:
        return None
    if _k32.WaitForSingleObject(h, 0) in (WAIT_OBJECT_0, WAIT_ABANDONED):
        return h                    # kept open: released when the process exits
    _k32.CloseHandle(h)
    return None


# ------------------------------------------------------------------- stop --
EVENT_NAME = "Local\\omenctl-stop"


def stop_event(reset=False):
    h = _k32.CreateEventW(None, 1, 0, EVENT_NAME)   # manual reset, not signaled
    if h and reset:
        _k32.ResetEvent(h)
    return h


def reset_stop_event():
    h = stop_event(reset=True)
    if h:
        _k32.CloseHandle(h)


def set_stop_event():
    h = _k32.OpenEventW(EVENT_MODIFY_STATE, 0, EVENT_NAME)
    if h:
        _k32.SetEvent(h)
        _k32.CloseHandle(h)


def wait_handle(h, ms):
    return _k32.WaitForSingleObject(h, ms) == WAIT_OBJECT_0


# ---------------------------------------------------------------- daemon --
def omenmon_running():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq OmenMon.exe", "/NH"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "OmenMon.exe" in out


def _pythonw(python):
    """pythonw.exe: a console-less interpreter for the daemon and the task."""
    candidate = os.path.join(os.path.dirname(python), "pythonw.exe")
    return candidate if os.path.isfile(candidate) else python


def start_daemon(python, script):
    if lock_held():
        return True
    reset_stop_event()
    log_path = os.path.join(data_dir(), "daemon.log")
    rotate_log(log_path)
    log = open(log_path, "ab")
    try:
        subprocess.Popen([_pythonw(python), script, "supervise"],
                         stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, close_fds=True,
                         creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    finally:
        log.close()
    for _ in range(100):
        if lock_held():
            return True
        time.sleep(0.1)
    return False


def stop_daemon(timeout=12.0):
    if not lock_held():
        return True
    set_stop_event()
    end = time.time() + timeout
    while time.time() < end:
        if not lock_held():
            time.sleep(1.0)          # let the supervisor finish the 255 write
            return True
        time.sleep(0.1)
    return False


def _task(action, python=None, script=None):
    if action == "delete":
        subprocess.run(["schtasks", "/Delete", "/TN", "omenctl", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    tr = '"%s" "%s" supervise' % (_pythonw(python), script)
    subprocess.run(["schtasks", "/Create", "/TN", "omenctl", "/TR", tr,
                    "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd_service(cmd, python, script):
    if cmd in ("start", "enable"):
        ok = start_daemon(python, script)
        if cmd == "enable":
            _task("create", python, script)
        print("omenctl owns the fans" if ok else
              "could not start the daemon (see %s)" % os.path.join(data_dir(), "daemon.log"))
        return 0 if ok else 1
    if cmd in ("stop", "disable"):
        if cmd == "disable":
            _task("delete")
        ok = stop_daemon()
        print("fans are on the EC's own curve (255/255)" if ok else
              "could not stop the daemon cleanly; run `omenctl reset --raw`")
        return 0 if ok else 1
    if cmd == "restart":
        stop_daemon()
        ok = start_daemon(python, script)
        print("restarted: omenctl owns the fans" if ok else
              "could not restart the daemon (see daemon.log)")
        return 0 if ok else 1
    return 1


# ------------------------------------------------------------ console VT --
STD_OUTPUT_HANDLE = 0xFFFFFFF5
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


def enable_vt():
    """Turn on ANSI escape handling so `status -w` can redraw in place."""
    handle = _k32.GetStdHandle(STD_OUTPUT_HANDLE)
    mode = ctypes.c_uint32(0)
    if handle and _k32.GetConsoleMode(handle, ctypes.byref(mode)):
        _k32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)


# -------------------------------------------------------------- powercfg --
POWER_KEY = r"SYSTEM\CurrentControlSet\Control\Power\User\PowerSchemes"
SUB_PROCESSOR = "54533251-82be-4824-96c1-47b60b740d00"
PERFBOOST = "be337238-0d82-4146-a960-4f3749d470c7"
BOOST_ON, BOOST_OFF = 2, 0          # Aggressive / Disabled


def _active_scheme():
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, POWER_KEY) as key:
        return winreg.QueryValueEx(key, "ActivePowerScheme")[0]


def boost_value():
    scheme = _active_scheme()
    path = "%s\\%s\\%s\\%s" % (POWER_KEY, scheme, SUB_PROCESSOR, PERFBOOST)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
        ac = winreg.QueryValueEx(key, "ACSettingIndex")[0]
        dc = winreg.QueryValueEx(key, "DCSettingIndex")[0]
    return ac, dc


def set_boost(value):
    scheme = _active_scheme()
    for flag in ("/setacvalueindex", "/setdcvalueindex"):
        subprocess.run(["powercfg", flag, scheme, SUB_PROCESSOR, PERFBOOST, str(value)],
                       capture_output=True, text=True)
    subprocess.run(["powercfg", "/setactive", scheme], capture_output=True, text=True)


def cmd_boost(state):
    """CPU boost via the Windows power scheme (PERFBOOSTMODE), driverless."""
    try:
        ac, dc = boost_value()
    except OSError:
        ac = dc = None
    if state == "status":
        if ac is None:
            print("boost: unknown (PERFBOOSTMODE is not exposed)")
            return 1
        print("boost: %s (AC=%d DC=%d, PERFBOOSTMODE)" %
              ("on" if ac else "off", ac, dc))
        return 0
    value = BOOST_ON if state == "on" else BOOST_OFF
    set_boost(value)
    try:
        ac, dc = boost_value()
    except OSError:
        print("boost: set to %d, but the readback failed" % value)
        return 1
    print("boost: %s (AC=%d DC=%d)" % (state, ac, dc))
    return 0 if ac == value else 1


# ---------------------------------------------------------------- doctor --
def doctor(ok, product, board, extra=()):
    """Read-only self-check for Windows (never writes the EC). `extra`: more
    (level, name, text) lines from omenctl.py (the profile side)."""
    fails = warns = 0

    def line(level, name, text=""):
        nonlocal fails, warns
        if level == "FAIL":
            fails += 1
        elif level == "WARN":
            warns += 1
        print("%-4s %-11s %s" % (level, name, text))

    line("OK" if is_admin() else "FAIL", "admin",
         "elevated" if is_admin() else "run as administrator")
    line("OK" if ok else "FAIL", "model", "%s / %s" % (product or "?", board or "?"))
    src = _driver_source()
    line("OK" if src else "FAIL", "driver", src or "not found")
    try:
        rig = WinRig(0, writable=True)
        cpu = rig.ec_read(CPU_TEMP)[0]
        gpu = rig.ec_read(GPU_TEMP)[0]
        regs = list(rig.ec_read(SET_CPU, 4))
        speed = rpms(rig)
        rig.close()
        line("OK", "EC", "cpu=%dC gpu=%dC setp=%s rpm=%s" % (cpu, gpu, regs, speed))
    except OSError as e:
        line("FAIL", "EC", str(e))
    running = omenmon_running()
    line("WARN" if running else "OK", "OmenMon",
         "running: stop it before the daemon" if running else "not running")
    st = _PowerStatus()
    if _k32.GetSystemPowerStatus(ctypes.byref(st)):
        line("OK", "power", "%s%% %s" % (
            st.BatteryLifePercent, "AC" if st.ACLineStatus == 1 else "battery"))
    else:
        line("WARN", "power", "GetSystemPowerStatus failed")
    line("OK" if lock_held() else "WARN", "daemon",
         "running" if lock_held() else "stopped")
    for level, name, text in extra:
        line(level, name, text)
    print()
    print("doctor: %d failure(s), %d warning(s)" % (fails, warns))
    return 1 if fails else 0

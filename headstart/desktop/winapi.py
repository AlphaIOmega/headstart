"""The few Windows system calls the app needs, through ctypes, with every signature declared.

Declaring argtypes/restype matters: without them ctypes passes and returns C ints, and on 64-bit Windows a
HANDLE or pointer is cut to 32 bits. Only importable on Windows; callers check `sys.platform` first.
"""
from __future__ import annotations

import ctypes
import os
import winreg
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

HANDLE = wintypes.HANDLE
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0x0
WAIT_TIMEOUT = 0x102
ERROR_ALREADY_EXISTS = 183
ERROR_CANCELLED = 1223
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = HANDLE
kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = HANDLE
kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.OpenEventW.restype = HANDLE
kernel32.SetEvent.argtypes = [HANDLE]
kernel32.SetEvent.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = HANDLE
kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = HANDLE
kernel32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
kernel32.SetThreadExecutionState.restype = wintypes.DWORD
user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
user32.MessageBoxW.restype = ctypes.c_int


def _check(handle, what: str):
    if not handle:
        raise OSError(ctypes.get_last_error(), f"{what} failed")
    return handle


# ---- single instance and signalling between our own processes -------------------------------------
# Names without "Global\" live in the signed-in session's namespace, so two people signed in to the same
# PC (fast user switching) each get their own app.

class Mutex:
    """Held for the life of the process. `.existed` is True when another process already holds it."""

    def __init__(self, name: str):
        self.handle = _check(kernel32.CreateMutexW(None, True, name), "CreateMutexW")
        self.existed = ctypes.get_last_error() == ERROR_ALREADY_EXISTS

    def close(self) -> None:
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


class Event:
    """An auto-reset named event: one set() wakes one wait()."""

    def __init__(self, name: str, create: bool = True):
        if create:
            self.handle = _check(kernel32.CreateEventW(None, False, False, name), "CreateEventW")
        else:
            self.handle = _check(kernel32.OpenEventW(EVENT_MODIFY_STATE | SYNCHRONIZE, False, name), "OpenEventW")

    def set(self) -> None:
        kernel32.SetEvent(self.handle)

    def wait(self, timeout_ms: int = INFINITE) -> bool:
        return kernel32.WaitForSingleObject(self.handle, timeout_ms) == WAIT_OBJECT_0

    def close(self) -> None:
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


def signal_event(name: str) -> bool:
    """Set an event another process created. False if no process is waiting on that name."""
    try:
        ev = Event(name, create=False)
    except OSError:
        return False
    try:
        ev.set()
        return True
    finally:
        ev.close()


def process_state(pid: int) -> str:
    """"alive", "gone" or "unknown" for process `pid`, without touching it. (os.kill(pid, 0) is not a check on
    Windows: signal 0 is CTRL_C_EVENT there, so it would interrupt the process.)"""
    h = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not h:
        return "gone" if ctypes.get_last_error() == 87 else "unknown"     # 87: no such process; 5: not ours
    try:
        return "gone" if kernel32.WaitForSingleObject(h, 0) == WAIT_OBJECT_0 else "alive"
    finally:
        kernel32.CloseHandle(h)


def wait_for_process_exit(pid: int, timeout_ms: int = INFINITE) -> bool:
    """True once process `pid` has exited (or never existed); False on timeout."""
    h = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not h:
        return True
    try:
        return kernel32.WaitForSingleObject(h, timeout_ms) == WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(h)


# ---- a job object: child processes die with us --------------------------------------------------------

class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                  "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class KillOnCloseJob:
    """Processes assigned here are ended by Windows when this process ends, however it ends."""

    def __init__(self):
        self.handle = _check(kernel32.CreateJobObjectW(None, None), "CreateJobObjectW")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(self.handle, JobObjectExtendedLimitInformation,
                                                ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")

    def assign(self, process_handle: int) -> None:
        if not kernel32.AssignProcessToJobObject(self.handle, HANDLE(process_handle)):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")


# ---- power ---------------------------------------------------------------------------------------------

class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", wintypes.DWORD),
                ("BatteryFullLifeTime", wintypes.DWORD)]


kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(_SYSTEM_POWER_STATUS)]
kernel32.GetSystemPowerStatus.restype = wintypes.BOOL

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def on_mains_power() -> bool:
    """True when plugged in. A desktop PC without a battery reports 1 (online) as well; 255 (unknown)
    counts as plugged in only when the machine has no battery."""
    s = _SYSTEM_POWER_STATUS()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return False
    if s.ACLineStatus == 1:
        return True
    return s.ACLineStatus == 255 and s.BatteryFlag == 128      # 128 = no system battery


def hold_awake(on: bool) -> None:
    """Keep the computer from sleeping while `on` (the display may still turn off). Applies to the calling
    thread, so call it from one long-lived thread."""
    kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


# ---- start at sign-in ------------------------------------------------------------------------------

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
RUN_NAME = "Headstart"


def run_at_sign_in() -> str | None:
    """The command registered to start at sign-in, or None."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            value, kind = winreg.QueryValueEx(k, RUN_NAME)
            return str(value) if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else None
    except OSError:
        return None


def startup_disabled_in_windows() -> bool:
    """True when the person switched Headstart off under Settings > Apps > Startup (or Task Manager)."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY) as k:
            value, kind = winreg.QueryValueEx(k, RUN_NAME)
    except OSError:
        return False
    return kind == winreg.REG_BINARY and bool(value) and (value[0] & 1) == 1


def set_run_at_sign_in(command: str | None) -> None:
    """Register `command` to start at sign-in, or remove it (None). Ticking it on in Headstart also clears
    a "disabled" mark Windows keeps for it: that is the person's explicit choice."""
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if command:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_NAME)
    except OSError:
        pass


# ---- WebView2 present? ----------------------------------------------------------------------------
# Microsoft's documented check: the runtime's "pv" (version) value under EdgeUpdate\Clients\{GUID}.

_WEBVIEW2 = r"\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def webview2_version() -> str | None:
    places = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node" + _WEBVIEW2),
              (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE" + _WEBVIEW2),
              (winreg.HKEY_CURRENT_USER, r"Software" + _WEBVIEW2)]
    for root, path in places:
        try:
            with winreg.OpenKey(root, path) as k:
                v, _ = winreg.QueryValueEx(k, "pv")
        except OSError:
            continue
        if v and str(v) != "0.0.0.0":
            return str(v)
    return None


# ---- dialogs and elevation --------------------------------------------------------------------------

MB_OK, MB_OKCANCEL, MB_YESNO = 0x0, 0x1, 0x4
MB_ICONWARNING, MB_ICONINFORMATION = 0x30, 0x40
MB_SETFOREGROUND, MB_TOPMOST = 0x10000, 0x40000
IDOK, IDYES = 1, 6


def message_box(text: str, title: str = "Headstart", flags: int = MB_OK | MB_ICONINFORMATION) -> int:
    return user32.MessageBoxW(None, text, title, flags | MB_SETFOREGROUND | MB_TOPMOST)


def ask_yes_no(text: str, title: str = "Headstart") -> bool:
    return message_box(text, title, MB_YESNO | MB_ICONINFORMATION) == IDYES


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", wintypes.LPVOID), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", HANDLE), ("hProcess", HANDLE)]


shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
shell32.ShellExecuteExW.restype = wintypes.BOOL
SEE_MASK_NOCLOSEPROCESS, SEE_MASK_NOASYNC = 0x40, 0x100
SW_HIDE = 0


class ElevationCancelled(Exception):
    """The person said No at the Windows administrator prompt."""


def run_elevated(exe: str, params: str, timeout_ms: int = 120_000) -> int:
    """Run `exe params` as administrator (one UAC prompt) with no window, wait, return its exit code."""
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = params
    info.nShow = SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        if err == ERROR_CANCELLED:
            raise ElevationCancelled()
        raise OSError(err, "ShellExecuteExW failed")
    if not info.hProcess:
        raise OSError(0, "no process handle from ShellExecuteExW")
    try:
        if kernel32.WaitForSingleObject(info.hProcess, timeout_ms) != WAIT_OBJECT_0:
            raise TimeoutError("the administrator step did not finish")
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


def system32(name: str) -> str:
    """Full path of a program in System32, so a same-named file elsewhere on PATH is never run."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name)

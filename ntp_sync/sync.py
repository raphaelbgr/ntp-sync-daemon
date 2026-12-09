"""NTP time query and system clock adjustment."""

import ctypes
import logging
import math
import ntplib
import platform
import subprocess
import time
from datetime import datetime, timezone

logger = logging.getLogger("ntp-sync")

TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_QUERY = 0x0008
SE_PRIVILEGE_ENABLED = 0x00000002
ERROR_NOT_ALL_ASSIGNED = 1300
SE_SYSTEMTIME_NAME = "SeSystemtimePrivilege"
POWERSHELL_TIMEOUT_S = 30
TICKS_PER_SECOND = 10_000_000  # .NET TimeSpan tick = 100 ns


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", ctypes.c_uint32)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", ctypes.c_uint32),
        ("Privileges", _LUID_AND_ATTRIBUTES * 1),
    ]


class _SYSTEMTIME(ctypes.Structure):
    _fields_ = [
        ("wYear", ctypes.c_uint16),
        ("wMonth", ctypes.c_uint16),
        ("wDayOfWeek", ctypes.c_uint16),
        ("wDay", ctypes.c_uint16),
        ("wHour", ctypes.c_uint16),
        ("wMinute", ctypes.c_uint16),
        ("wSecond", ctypes.c_uint16),
        ("wMilliseconds", ctypes.c_uint16),
    ]


def query_ntp(server: str, timeout: float = 5.0) -> float:
    """Query an NTP server and return the offset in seconds.

    Raises ntplib.NTPException or socket errors on failure.
    """
    client = ntplib.NTPClient()
    response = client.request(server, version=3, timeout=timeout)
    logger.debug(
        "Server %s | offset=%.6fs stratum=%d delay=%.6fs",
        server,
        response.offset,
        response.stratum,
        response.delay,
    )
    return response.offset


def _load_win_dlls():
    """Return (kernel32, advapi32) with every argtypes/restype declared.

    Separate function so tests can replace it and never touch the real API.
    """
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    ptr = ctypes.POINTER

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.SetSystemTime.argtypes = [ptr(_SYSTEMTIME)]
    kernel32.SetSystemTime.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ptr(wintypes.HANDLE)
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.LookupPrivilegeValueW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, ptr(_LUID)
    ]
    advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL
    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ptr(_TOKEN_PRIVILEGES),
        wintypes.DWORD, ptr(_TOKEN_PRIVILEGES), ptr(wintypes.DWORD),
    ]
    advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL
    return kernel32, advapi32


def _enable_systemtime_privilege(kernel32, advapi32) -> None:
    """Enable SeSystemtimePrivilege on this process token.

    Raises PermissionError if the token does not hold the privilege.
    """
    from ctypes import wintypes

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
        ctypes.byref(token),
    ):
        raise OSError(f"OpenProcessToken failed: error {ctypes.get_last_error()}")
    try:
        luid = _LUID()
        if not advapi32.LookupPrivilegeValueW(
            None, SE_SYSTEMTIME_NAME, ctypes.byref(luid)
        ):
            raise OSError(
                f"LookupPrivilegeValueW failed: error {ctypes.get_last_error()}"
            )
        tp = _TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        ctypes.set_last_error(0)
        if not advapi32.AdjustTokenPrivileges(
            token, False, ctypes.byref(tp), 0, None, None
        ):
            raise OSError(
                f"AdjustTokenPrivileges failed: error {ctypes.get_last_error()}"
            )
        # AdjustTokenPrivileges returns TRUE even when the privilege is not held.
        err = ctypes.get_last_error()
        if err == ERROR_NOT_ALL_ASSIGNED:
            raise PermissionError(
                "SeSystemtimePrivilege is not held by this process token "
                "(ERROR_NOT_ALL_ASSIGNED)"
            )
    finally:
        kernel32.CloseHandle(token)


def _set_windows_time(offset: float) -> float:
    """Set the Windows clock to time.time() + offset via SetSystemTime.

    The target is computed immediately before the call, with millisecond
    resolution. Returns the target epoch (seconds, UTC).
    Raises PermissionError if the privilege is missing, OSError if the call fails.
    """
    kernel32, advapi32 = _load_win_dlls()
    _enable_systemtime_privilege(kernel32, advapi32)

    target = time.time() + offset
    whole = math.floor(target)
    millis = min(int((target - whole) * 1000), 999)
    dt = datetime.fromtimestamp(whole, tz=timezone.utc)
    st = _SYSTEMTIME(
        wYear=dt.year,
        wMonth=dt.month,
        wDayOfWeek=(dt.weekday() + 1) % 7,  # Windows: 0 = Sunday
        wDay=dt.day,
        wHour=dt.hour,
        wMinute=dt.minute,
        wSecond=dt.second,
        wMilliseconds=millis,
    )
    ctypes.set_last_error(0)
    if not kernel32.SetSystemTime(ctypes.byref(st)):
        raise OSError(f"SetSystemTime failed: error {ctypes.get_last_error()}")
    return target


def _set_windows_time_powershell(offset: float) -> None:
    """Fallback: adjust by ticks so no locale parsing and no stale target."""
    ticks = int(round(offset * TICKS_PER_SECOND))
    subprocess.run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            f"Set-Date -Adjust ([TimeSpan]::FromTicks({ticks}))",
        ],
        check=True,
        capture_output=True,
        timeout=POWERSHELL_TIMEOUT_S,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def set_system_time(offset: float) -> None:
    """Adjust the system clock by the given offset (seconds).

    NTP offset is relative to UTC (time.time()). Each platform's date command
    expects local time, so we convert to the system's local timezone before
    applying.

    Requires elevated privileges (root/admin).
    """
    now = time.time() + offset
    # Local time — what the OS date commands expect
    dt_local = datetime.fromtimestamp(now)
    # UTC — for logging
    dt_utc = datetime.fromtimestamp(now, tz=timezone.utc)
    system = platform.system()

    if system == "Darwin":
        # macOS date expects: MMDDhhmm[[CC]YY][.ss] in local time
        date_str = dt_local.strftime("%m%d%H%M%Y.%S")
        subprocess.run(
            ["sudo", "-n", "date", date_str],
            check=True,
            capture_output=True,
        )

    elif system == "Linux":
        date_str = dt_local.strftime("%Y-%m-%d %H:%M:%S")
        try:
            # Try timedatectl first (systemd)
            subprocess.run(
                ["sudo", "-n", "timedatectl", "set-ntp", "false"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["sudo", "-n", "timedatectl", "set-time", date_str],
                check=True,
                capture_output=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            # Fallback to date command
            subprocess.run(
                ["sudo", "-n", "date", "-s", date_str],
                check=True,
                capture_output=True,
            )

    elif system == "Windows":
        try:
            now = _set_windows_time(offset)
        except PermissionError:
            raise
        except Exception as e:
            logger.warning(
                "SetSystemTime path failed (%s); falling back to PowerShell Set-Date -Adjust",
                e,
            )
            _set_windows_time_powershell(offset)
        else:
            logger.debug("Clock set via SetSystemTime")
        dt_local = datetime.fromtimestamp(now)
        dt_utc = datetime.fromtimestamp(now, tz=timezone.utc)

    else:
        raise OSError(f"Unsupported platform: {system}")

    logger.info(
        "System clock adjusted by %.6fs -> %s (local) / %s (UTC)",
        offset,
        dt_local.strftime("%Y-%m-%d %H:%M:%S"),
        dt_utc.strftime("%Y-%m-%d %H:%M:%S"),
    )

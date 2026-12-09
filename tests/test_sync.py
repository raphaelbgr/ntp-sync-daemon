"""Tests for ntp_sync.sync — Darwin/Linux date commands and timezone handling.

The old Windows tests (ISO date string passed to PowerShell Set-Date) were
removed when the Windows path moved to SetSystemTime/ticks; the Windows
locale-safety guarantee now holds by construction (UTC SYSTEMTIME fields and
an integer tick count, no date string) and is tested in test_windows_set_time.py.
"""

import platform
import subprocess
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, call, patch

import pytest

from ntp_sync.sync import set_system_time


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_timestamp(year, month, day, hour=12, minute=0, second=0):
    """Return a UTC POSIX timestamp for the given local naive datetime."""
    dt = datetime(year, month, day, hour, minute, second)
    return dt.timestamp()


# ---------------------------------------------------------------------------
# Darwin
# ---------------------------------------------------------------------------

class TestDarwin:
    def test_darwin_uses_date_command(self):
        ts = _make_timestamp(2026, 4, 7, 12, 0, 0)
        with patch("platform.system", return_value="Darwin"), \
             patch("time.time", return_value=ts), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            set_system_time(0.0)

        cmd = mock_run.call_args[0][0]
        assert cmd[:3] == ["sudo", "-n", "date"]

    def test_darwin_format_MMDDhhmm(self):
        """macOS date expects MMDDhhmm[[CC]YY][.ss]."""
        ts = _make_timestamp(2026, 4, 7, 15, 30, 45)
        with patch("platform.system", return_value="Darwin"), \
             patch("time.time", return_value=ts), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            set_system_time(0.0)

        date_str = mock_run.call_args[0][0][3]
        # Format: MMDDhhmm YYYY .ss -> "04071530 2026.45"
        assert date_str.startswith("0407"), f"Expected MMDDhhmm starting with 0407, got: {date_str}"
        assert "2026" in date_str


# ---------------------------------------------------------------------------
# Linux
# ---------------------------------------------------------------------------

class TestLinux:
    def test_linux_timedatectl_primary(self):
        ts = _make_timestamp(2026, 4, 7, 12, 0, 0)
        with patch("platform.system", return_value="Linux"), \
             patch("time.time", return_value=ts), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            set_system_time(0.0)

        calls = [c[0][0] for c in mock_run.call_args_list]
        assert any("timedatectl" in str(c) for c in calls)

    def test_linux_falls_back_to_date_command(self):
        ts = _make_timestamp(2026, 4, 7, 12, 0, 0)
        with patch("platform.system", return_value="Linux"), \
             patch("time.time", return_value=ts), \
             patch("subprocess.run") as mock_run:
            # set-ntp false fails -> except block -> date -s succeeds (2 calls total)
            mock_run.side_effect = [
                subprocess.CalledProcessError(1, "timedatectl"),
                MagicMock(returncode=0),  # date -s succeeds
            ]
            set_system_time(0.0)

        calls = [c[0][0] for c in mock_run.call_args_list]
        assert any("date" in str(c) for c in calls)

    def test_linux_iso_date_format(self):
        """Linux timedatectl set-time uses YYYY-MM-DD HH:MM:SS."""
        ts = _make_timestamp(2026, 4, 7, 15, 30, 45)
        with patch("platform.system", return_value="Linux"), \
             patch("time.time", return_value=ts), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            set_system_time(0.0)

        calls = mock_run.call_args_list
        set_time_call = next(
            c for c in calls if "set-time" in str(c[0][0])
        )
        date_arg = set_time_call[0][0][-1]
        assert date_arg == "2026-04-07 15:30:45", f"Got: {date_arg}"


# ---------------------------------------------------------------------------
# Unsupported platform
# ---------------------------------------------------------------------------

class TestUnsupportedPlatform:
    def test_raises_os_error(self):
        ts = _make_timestamp(2026, 4, 7, 12, 0, 0)
        with patch("platform.system", return_value="FreeBSD"), \
             patch("time.time", return_value=ts):
            with pytest.raises(OSError, match="Unsupported platform"):
                set_system_time(0.0)


# ---------------------------------------------------------------------------
# Timezone / GMT handling
# ---------------------------------------------------------------------------

class TestTimezoneHandling:
    """Verify the Darwin/Linux code passes LOCAL time to the OS date commands.

    The Windows path no longer formats a date string (it uses SetSystemTime
    with a UTC SYSTEMTIME); see test_windows_set_time.py.
    """




    def test_darwin_uses_local_not_utc(self):
        """macOS date command also receives local time."""
        from datetime import datetime as real_datetime

        fake_local = real_datetime(2026, 4, 7, 9, 0, 0)
        fake_utc   = real_datetime(2026, 4, 7, 12, 0, 0)

        with patch("platform.system", return_value="Darwin"), \
             patch("time.time", return_value=0.0), \
             patch("ntp_sync.sync.datetime") as mock_dt, \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            mock_dt.fromtimestamp.side_effect = lambda ts, tz=None: (
                fake_utc.replace(tzinfo=timezone.utc) if tz is not None else fake_local
            )
            set_system_time(0.0)

        date_str = mock_run.call_args[0][0][3]
        # MMDDhhmm format from local 09:00: 04070900
        assert date_str.startswith("0407"), f"Wrong date: {date_str}"
        assert "0900" in date_str, f"Expected local 09:00, got: {date_str}"

    def test_linux_uses_local_not_utc(self):
        """Linux timedatectl set-time also receives local time."""
        from datetime import datetime as real_datetime

        fake_local = real_datetime(2026, 4, 7, 9, 0, 0)
        fake_utc   = real_datetime(2026, 4, 7, 12, 0, 0)

        with patch("platform.system", return_value="Linux"), \
             patch("time.time", return_value=0.0), \
             patch("ntp_sync.sync.datetime") as mock_dt, \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            mock_dt.fromtimestamp.side_effect = lambda ts, tz=None: (
                fake_utc.replace(tzinfo=timezone.utc) if tz is not None else fake_local
            )
            set_system_time(0.0)

        calls = mock_run.call_args_list
        set_time_call = next(c for c in calls if "set-time" in str(c[0][0]))
        date_arg = set_time_call[0][0][-1]
        assert "09:00:00" in date_arg, f"Expected local 09:00, got: {date_arg}"


# ---------------------------------------------------------------------------
# Global timezone coverage
# ---------------------------------------------------------------------------

class TestGlobalTimezones:
    """Parametrized across representative UTC offsets.

    We mock datetime.fromtimestamp to simulate being in each timezone
    WITHOUT changing the OS timezone.  The key assertion: whatever local
    time fromtimestamp returns is exactly what reaches the OS command.

    Timezones tested:
      UTC-12:00  Baker Island (westernmost)
      UTC-5:00   Eastern Standard Time (US/Canada)
      UTC-3:30   Newfoundland (Canada) -- half-hour
      UTC+0:00   UTC / GMT / London (winter)
      UTC+1:00   Central Europe (winter)
      UTC+3:30   Iran -- half-hour
      UTC+5:30   India -- half-hour
      UTC+5:45   Nepal -- quarter-hour
      UTC+8:00   China / Australia (West)
      UTC+9:30   Australia Central (South Australia) -- half-hour
      UTC+13:45  Chatham Islands, NZ -- quarter-hour
      UTC+14:00  Line Islands, Kiribati (easternmost)
    """

    # (offset_hours, offset_minutes, label)
    UTC_OFFSETS = [
        (-12,   0, "Baker Island UTC-12"),
        ( -5,   0, "Eastern Standard UTC-5"),
        ( -3, -30, "Newfoundland UTC-3:30"),
        (  0,   0, "UTC/GMT UTC+0"),
        (  1,   0, "Central Europe UTC+1"),
        (  3,  30, "Iran UTC+3:30"),
        (  5,  30, "India UTC+5:30"),
        (  5,  45, "Nepal UTC+5:45"),
        (  8,   0, "China UTC+8"),
        (  9,  30, "Australia Central UTC+9:30"),
        ( 13,  45, "Chatham Islands UTC+13:45"),
        ( 14,   0, "Line Islands UTC+14"),
    ]


    @pytest.mark.parametrize("offset_h,offset_m,label", UTC_OFFSETS)
    def test_linux_passes_local_time_for_timezone(self, offset_h, offset_m, label):
        from datetime import datetime as real_datetime

        total_offset_seconds = (abs(offset_h) * 3600 + abs(offset_m) * 60)
        if offset_h < 0 or (offset_h == 0 and offset_m < 0):
            total_offset_seconds = -total_offset_seconds

        utc_ts = 1744027200.0
        local_ts = utc_ts + total_offset_seconds
        local_dt = real_datetime.fromtimestamp(local_ts, tz=timezone.utc).replace(tzinfo=None)
        expected = local_dt.strftime("%Y-%m-%d %H:%M:%S")

        with patch("platform.system", return_value="Linux"), \
             patch("time.time", return_value=utc_ts), \
             patch("ntp_sync.sync.datetime") as mock_dt, \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            mock_dt.fromtimestamp.side_effect = lambda ts, tz=None: (
                local_dt.replace(tzinfo=timezone.utc) if tz is not None else local_dt
            )
            set_system_time(0.0)

        calls = mock_run.call_args_list
        set_time_call = next(c for c in calls if "set-time" in str(c[0][0]))
        date_arg = set_time_call[0][0][-1]
        assert date_arg == expected, (
            f"[{label}] Expected '{expected}', got: '{date_arg}'"
        )

"""Tests for the Windows clock path, sync_once timing and the resume-aware wait.

Nothing here touches the real clock: the Win32 DLLs are replaced by fakes
(`ntp_sync.sync._load_win_dlls`), subprocess and time are mocked.
"""

import ctypes
import logging
import subprocess
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from ntp_sync import daemon, sync
from ntp_sync.servers import NTP_SERVERS

BASE_TS = 1_780_000_000.0  # fixed epoch for the tests


def _fake_dlls():
    kernel32 = MagicMock(name="kernel32")
    advapi32 = MagicMock(name="advapi32")
    for fn in (
        advapi32.OpenProcessToken,
        advapi32.LookupPrivilegeValueW,
        advapi32.AdjustTokenPrivileges,
        kernel32.SetSystemTime,
    ):
        fn.return_value = 1
    return kernel32, advapi32


def _st_fields(st):
    return (st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute,
            st.wSecond, st.wMilliseconds)


class TestSetWindowsTime:
    def test_enables_privilege_then_sets_systemtime_with_millis(self):
        k32, adv = _fake_dlls()
        order = []
        adv.AdjustTokenPrivileges.side_effect = lambda *a: order.append("adjust") or 1
        captured = {}

        def fake_set(ref):
            order.append("set")
            captured["st"] = ref._obj  # byref() keeps the struct in ._obj
            return 1

        k32.SetSystemTime.side_effect = fake_set
        calls = []

        def fake_time():
            calls.append(1)
            return BASE_TS + 0.4567

        with patch.object(sync, "_load_win_dlls", return_value=(k32, adv)), \
             patch.object(sync.ctypes, "get_last_error", return_value=0), \
             patch("time.time", side_effect=fake_time):
            target = sync._set_windows_time(2.0)

        assert order == ["adjust", "set"]
        assert target == pytest.approx(BASE_TS + 2.4567)
        dt = datetime.fromtimestamp(BASE_TS + 2.4567, tz=timezone.utc)
        ms = int(((BASE_TS + 2.4567) % 1) * 1000)
        assert _st_fields(captured["st"]) == (
            dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, ms)
        assert len(calls) == 1  # target computed once, right before the call
        # privilege requested with the right name and the enabled attribute
        luid_name = adv.LookupPrivilegeValueW.call_args[0][1]
        assert luid_name == "SeSystemtimePrivilege"
        tp = adv.AdjustTokenPrivileges.call_args[0][2]._obj
        assert tp.PrivilegeCount == 1
        assert tp.Privileges[0].Attributes == sync.SE_PRIVILEGE_ENABLED
        k32.CloseHandle.assert_called_once()

    def test_not_all_assigned_raises_permission_error_and_closes_token(self):
        k32, adv = _fake_dlls()
        with patch.object(sync, "_load_win_dlls", return_value=(k32, adv)), \
             patch.object(sync.ctypes, "get_last_error", return_value=1300):
            with pytest.raises(PermissionError):
                sync._set_windows_time(1.0)
        k32.SetSystemTime.assert_not_called()
        k32.CloseHandle.assert_called_once()

    def test_set_system_time_does_not_call_powershell_on_permission_error(self):
        with patch("platform.system", return_value="Windows"), \
             patch.object(sync, "_set_windows_time", side_effect=PermissionError("x")), \
             patch("subprocess.run") as run:
            with pytest.raises(PermissionError):
                sync.set_system_time(1.0)
        run.assert_not_called()

    def test_setsystemtime_failure_raises_oserror(self):
        k32, adv = _fake_dlls()
        k32.SetSystemTime.return_value = 0
        with patch.object(sync, "_load_win_dlls", return_value=(k32, adv)), \
             patch.object(sync.ctypes, "get_last_error", return_value=0), \
             patch("time.time", return_value=BASE_TS):
            with pytest.raises(OSError, match="SetSystemTime"):
                sync._set_windows_time(0.0)

    def test_fallback_to_powershell_adjust_ticks(self, caplog):
        k32, adv = _fake_dlls()
        k32.SetSystemTime.return_value = 0
        with patch("platform.system", return_value="Windows"), \
             patch.object(sync, "_load_win_dlls", return_value=(k32, adv)), \
             patch.object(sync.ctypes, "get_last_error", return_value=0), \
             patch("time.time", return_value=BASE_TS), \
             patch("subprocess.run") as run, \
             caplog.at_level(logging.WARNING, logger="ntp-sync"):
            run.return_value = MagicMock(returncode=0)
            sync.set_system_time(-1.2345678)

        args, kwargs = run.call_args
        cmd = args[0]
        assert cmd[0] == "powershell"
        assert "-NoProfile" in cmd and "-NonInteractive" in cmd
        assert "Set-Date -Adjust ([TimeSpan]::FromTicks(-12345678))" in cmd[-1]
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert kwargs["timeout"] == 30
        assert kwargs["check"] is True
        assert kwargs["capture_output"] is True
        assert any("falling back to PowerShell" in r.message for r in caplog.records)

    def test_fallback_on_arbitrary_error(self):
        with patch("platform.system", return_value="Windows"), \
             patch.object(sync, "_set_windows_time", side_effect=AttributeError("no WinDLL")), \
             patch("subprocess.run") as run:
            sync.set_system_time(2.0)
        assert "FromTicks(20000000)" in run.call_args[0][0][-1]

    def test_success_path_does_not_call_powershell(self):
        with patch("platform.system", return_value="Windows"), \
             patch.object(sync, "_set_windows_time", return_value=BASE_TS), \
             patch("subprocess.run") as run:
            sync.set_system_time(2.0)
        run.assert_not_called()


class TestSyncOnce:
    def test_waits_server_gap_between_failed_servers(self):
        with patch.object(daemon, "query_ntp", side_effect=OSError("down")), \
             patch.object(daemon.time, "sleep") as sleep:
            ok = daemon.sync_once(iter(NTP_SERVERS * 2), retry_delay=30, dry_run=False)
        assert ok is False
        assert sleep.call_count == len(NTP_SERVERS)
        assert all(c.args == (1.0,) for c in sleep.call_args_list)
        assert daemon.SERVER_GAP_S == 1.0

    def test_logs_post_sync_residual(self, caplog):
        with patch.object(daemon, "query_ntp", side_effect=[0.5, 0.0012]) as q, \
             patch.object(daemon, "set_system_time") as setter, \
             caplog.at_level(logging.INFO, logger="ntp-sync"):
            ok = daemon.sync_once(iter(["a.example"]), 30, dry_run=False)
        assert ok is True
        setter.assert_called_once_with(0.5)
        assert q.call_count == 2
        assert q.call_args_list[1].args == ("a.example",)
        assert any("post-sync residual offset 1.20ms from a.example" in r.message
                   for r in caplog.records)

    def test_residual_failure_is_warning_and_still_true(self, caplog):
        with patch.object(daemon, "query_ntp", side_effect=[0.5, OSError("x")]), \
             patch.object(daemon, "set_system_time"), \
             caplog.at_level(logging.WARNING, logger="ntp-sync"):
            ok = daemon.sync_once(iter(["a.example"]), 30, dry_run=False)
        assert ok is True
        assert any(r.levelno == logging.WARNING and "residual" in r.message
                   for r in caplog.records)

    def test_dry_run_does_not_requery(self):
        with patch.object(daemon, "query_ntp", return_value=0.5) as q, \
             patch.object(daemon, "set_system_time") as setter:
            assert daemon.sync_once(iter(["a.example"]), 30, dry_run=True) is True
        setter.assert_not_called()
        assert q.call_count == 1


class FakeClock:
    """time / monotonic / sleep with scripted extra wall and monotonic motion."""

    def __init__(self, wall_extra=None, mono_extra=None):
        self.mono = 1000.0
        self.skew = 5_000_000.0  # wall = mono + skew
        self.wall_extra = wall_extra or {}   # sleep-call index -> wall seconds added
        self.mono_extra = mono_extra or {}   # sleep-call index -> extra monotonic seconds
        self.sleeps = []

    def monotonic(self):
        return self.mono

    def time(self):
        return self.mono + self.skew

    def sleep(self, s):
        i = len(self.sleeps)
        self.sleeps.append(s)
        self.mono += s + self.mono_extra.get(i, 0.0)
        self.skew += self.wall_extra.get(i, 0.0)


def _run_wait(clock, interval):
    with patch.object(daemon, "time", clock):
        return daemon.wait_for_next_sync(interval, lambda: True)


class TestWaitForNextSync:
    def test_runs_full_interval_when_nothing_happens(self):
        clock = FakeClock()
        assert _run_wait(clock, 22.0) is None
        assert sum(clock.sleeps) == pytest.approx(22.0)
        assert clock.sleeps == [5.0, 5.0, 5.0, 5.0, 2.0]

    def test_small_wall_drift_is_ignored(self):
        clock = FakeClock(wall_extra={1: 1.9})
        assert _run_wait(clock, 20.0) is None

    def test_ends_early_on_wall_jump(self, caplog):
        clock = FakeClock(wall_extra={1: 7200.0})
        with caplog.at_level(logging.INFO, logger="ntp-sync"):
            assert _run_wait(clock, 3600.0) == "jump"
        assert len(clock.sleeps) == 2
        assert any("clock jump detected (wall moved 7200.0s" in r.message
                   for r in caplog.records)

    def test_ends_early_on_backward_wall_jump(self):
        clock = FakeClock(wall_extra={0: -30.0})
        assert _run_wait(clock, 3600.0) == "jump"

    def test_ends_early_on_long_monotonic_chunk(self, caplog):
        # chunk took 812 s on the monotonic clock, wall followed it (wall = mono + skew, so skew unchanged)
        clock = FakeClock(mono_extra={2: 807.0})
        with caplog.at_level(logging.INFO, logger="ntp-sync"):
            assert _run_wait(clock, 3600.0) == "resume"
        assert len(clock.sleeps) == 3
        assert any("resume detected (chunk took 812.0s)" in r.message
                   for r in caplog.records)

    def test_stops_when_not_running(self):
        clock = FakeClock()
        with patch.object(daemon, "time", clock):
            assert daemon.wait_for_next_sync(3600.0, lambda: False) is None
        assert clock.sleeps == []


def _utc(y, mo, d, h, mi, s, frac=0.0):
    """Epoch for a UTC wall-clock time plus a fraction of a second."""
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp() + frac


def _fields_from_set_windows_time(now, offset):
    """Run _set_windows_time against fake DLLs; return (target, SYSTEMTIME fields)."""
    k32, adv = _fake_dlls()
    captured = {}

    def fake_set(ref):
        captured["st"] = ref._obj
        return 1

    k32.SetSystemTime.side_effect = fake_set
    with patch.object(sync, "_load_win_dlls", return_value=(k32, adv)), \
         patch.object(sync.ctypes, "get_last_error", return_value=0), \
         patch("time.time", return_value=now):
        target = sync._set_windows_time(offset)
    return target, _st_fields(captured["st"])


# (id, now epoch, offset, expected (Y, M, D, h, m, s, ms) in UTC)
DATE_EDGE_CASES = [
    # Dead RTC: local boot reading 2026-12-09 00:50:43 (UTC-3) = 03:50:43Z,
    # true time 14:47:12.4 local = 17:47:12.4Z, offset +50189.4 s
    ("dead_rtc_boot", _utc(2026, 12, 9, 3, 50, 43), 50189.4,
     (2026, 12, 9, 17, 47, 12, 400)),
    # Old test_large_negative_offset_88_days: clock 88 days ahead
    ("minus_88_days", _utc(2026, 7, 4, 20, 31, 36), -88 * 24 * 3600.0,
     (2026, 4, 7, 20, 31, 36, 0)),
    ("leap_day_rollover", _utc(2028, 2, 29, 23, 59, 59, 0.999), 0.002,
     (2028, 3, 1, 0, 0, 0, 1)),
    ("new_year_rollover", _utc(2026, 12, 31, 23, 59, 59, 0.5), 1.0,
     (2027, 1, 1, 0, 0, 0, 500)),
    ("ms_fraction_9996_gives_999", _utc(2026, 6, 15, 10, 0, 0, 0.9996), 0.0,
     (2026, 6, 15, 10, 0, 0, 999)),
    ("zero_offset", _utc(2026, 6, 15, 10, 30, 45), 0.0,
     (2026, 6, 15, 10, 30, 45, 0)),
    ("small_plus_15ms", _utc(2026, 6, 15, 10, 30, 45), 0.015,
     (2026, 6, 15, 10, 30, 45, 15)),
]


class TestSystemTimeDateEdges:
    @pytest.mark.parametrize(
        "now,offset,expected",
        [pytest.param(n, o, e, id=i) for i, n, o, e in DATE_EDGE_CASES],
    )
    def test_fields_equal_utc_breakdown(self, now, offset, expected):
        target, fields = _fields_from_set_windows_time(now, offset)
        assert target == pytest.approx(now + offset)
        # every field equals the UTC breakdown of now + offset
        dt = datetime.fromtimestamp(int(target // 1), tz=timezone.utc)
        ms = int((target - (target // 1)) * 1000)
        assert fields == (dt.year, dt.month, dt.day, dt.hour, dt.minute,
                          dt.second, ms)
        # and equal the hand-written expectation
        assert fields == expected

    def test_millisecond_never_1000(self):
        for frac in (0.9996, 0.99999, 0.9999999):
            _, fields = _fields_from_set_windows_time(_utc(2026, 6, 15, 10, 0, 0, frac), 0.0)
            assert fields[-1] <= 999

    @pytest.mark.parametrize(
        "target",
        [
            _utc(2018, 11, 3, 2, 59, 59, 0.25),   # Brazil DST start (2018-11-04 00:00 local)
            _utc(2019, 2, 17, 1, 59, 59, 0.75),   # Brazil DST end (2019-02-17)
            _utc(2026, 3, 8, 6, 59, 59, 0.5),     # US spring forward (02:00 EST = 07:00Z)
            _utc(2026, 3, 8, 7, 0, 1, 0.5),
            _utc(2026, 11, 1, 5, 59, 59, 0.5),    # US fall back (02:00 EDT = 06:00Z)
            _utc(2026, 11, 1, 6, 0, 1, 0.5),
        ],
    )
    def test_independent_of_local_time_zone(self, target):
        got_target, fields = _fields_from_set_windows_time(target - 2.0, 2.0)
        dt = datetime.fromtimestamp(got_target, tz=timezone.utc)
        assert fields[:6] == (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
        assert fields[6] == int((got_target % 1) * 1000)

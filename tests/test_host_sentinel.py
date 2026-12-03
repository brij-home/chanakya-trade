"""
tests/test_host_sentinel.py
───────────────────────────
Unit tests for engine/host_sentinel.py hardware and power sentinel.
"""

from __future__ import annotations

import ctypes
import platform
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from engine.host_sentinel import (
    ES_AWAYMODE_REQUIRED,
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    POWER_REQUEST_EXECUTION_REQUIRED,
    POWER_REQUEST_SYSTEM_REQUIRED,
    HostSentinel,
    host_sentinel,
)

IST = ZoneInfo("Asia/Kolkata")


def test_host_sentinel_singleton():
    s1 = HostSentinel()
    s2 = HostSentinel()
    assert s1 is s2
    assert s1 is host_sentinel


def test_host_sentinel_capabilities():
    caps = host_sentinel.get_capabilities()
    assert caps.logical_cores >= 1
    assert caps.physical_cores >= 1
    assert isinstance(caps.is_windows, bool)
    assert caps.os_name == platform.system()


def test_cpu_affinity_recommendation():
    # Test execution role (should return lower P-core indices)
    exec_cores = host_sentinel.get_recommended_cpu_affinity("EXECUTION")
    assert exec_cores is not None
    assert 0 in exec_cores

    # Test background role (should return higher E-core indices if hybrid)
    bg_cores = host_sentinel.get_recommended_cpu_affinity("BACKGROUND_SCANNER")
    assert bg_cores is not None
    if host_sentinel.logical_cores >= 8:
        # P-cores and E-cores should be disjoint
        assert set(exec_cores).isdisjoint(set(bg_cores))


def test_sleep_prevention_mocked():
    mock_windll = MagicMock()
    mock_windll.kernel32.SetThreadExecutionState.return_value = 1
    with patch.object(ctypes, "windll", mock_windll, create=True):
        with patch.object(host_sentinel, "is_windows", True):
            success = host_sentinel.prevent_sleep(keep_display_on=False)
            assert success is True
            assert host_sentinel.get_capabilities().sleep_prevention_active is True
            mock_windll.kernel32.SetThreadExecutionState.assert_called_once()

            # Test allow sleep
            restore_success = host_sentinel.allow_sleep()
            assert restore_success is True
            assert host_sentinel.get_capabilities().sleep_prevention_active is False


def test_priority_elevation_mocked():
    mock_windll = MagicMock()
    mock_windll.kernel32.GetCurrentProcess.return_value = 1234
    mock_windll.kernel32.SetPriorityClass.return_value = True
    with patch.object(ctypes, "windll", mock_windll, create=True):
        with patch.object(host_sentinel, "is_windows", True):
            elevate_ok = host_sentinel.elevate_process_priority()
            assert elevate_ok is True
            assert host_sentinel.get_capabilities().priority_elevated is True

            restore_ok = host_sentinel.restore_process_priority()
            assert restore_ok is True
            assert host_sentinel.get_capabilities().priority_elevated is False


def test_modern_standby_power_request_and_no_awaymode():
    """Verify prevent_sleep uses PowerCreateRequest/PowerSetRequest and avoids ES_AWAYMODE_REQUIRED."""
    mock_windll = MagicMock()
    mock_windll.kernel32.SetThreadExecutionState.return_value = 1
    mock_windll.kernel32.PowerCreateRequest.return_value = 999
    mock_windll.kernel32.PowerSetRequest.return_value = 1
    mock_windll.kernel32.PowerClearRequest.return_value = 1
    mock_windll.kernel32.CloseHandle.return_value = 1

    with patch.object(ctypes, "windll", mock_windll, create=True):
        with patch.object(host_sentinel, "is_windows", True):
            host_sentinel._sleep_prevention_active = False
            host_sentinel._power_request_handle = None
            host_sentinel._power_request_types = []

            ok = host_sentinel.prevent_sleep(keep_display_on=False)
            assert ok is True

            exec_flags = mock_windll.kernel32.SetThreadExecutionState.call_args[0][0]
            assert exec_flags == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            assert not (exec_flags & ES_AWAYMODE_REQUIRED)

            mock_windll.kernel32.PowerCreateRequest.assert_called_once()
            req_types = [c[0][1] for c in mock_windll.kernel32.PowerSetRequest.call_args_list]
            assert POWER_REQUEST_SYSTEM_REQUIRED in req_types
            assert POWER_REQUEST_EXECUTION_REQUIRED in req_types

            assert host_sentinel.allow_sleep() is True
            mock_windll.kernel32.PowerClearRequest.assert_called()
            mock_windll.kernel32.CloseHandle.assert_called_once_with(999)
            assert host_sentinel._power_request_handle is None


def test_sync_market_hours_sleep_guard():
    """Verify sleep guard activates during live IST market window and releases after close."""
    mock_windll = MagicMock()
    mock_windll.kernel32.SetThreadExecutionState.return_value = 1
    mock_windll.kernel32.PowerCreateRequest.return_value = 777
    mock_windll.kernel32.PowerSetRequest.return_value = 1
    mock_windll.kernel32.GetCurrentProcess.return_value = 1234
    mock_windll.kernel32.SetPriorityClass.return_value = True

    with patch.object(ctypes, "windll", mock_windll, create=True):
        with patch.object(host_sentinel, "is_windows", True):
            host_sentinel._sleep_prevention_active = False
            host_sentinel._priority_elevated = False
            host_sentinel._power_request_handle = None
            host_sentinel._power_request_types = []

            # Active weekday market hours (12:30 IST Tuesday)
            active = host_sentinel.sync_market_hours_sleep_guard(
                now_ist=datetime(2026, 12, 1, 12, 30, tzinfo=IST)
            )
            assert active is True
            assert host_sentinel.get_capabilities().sleep_prevention_active is True
            assert host_sentinel.get_capabilities().priority_elevated is True

            # After market close (16:15 IST Tuesday) -> releases guard
            after_close = host_sentinel.sync_market_hours_sleep_guard(
                now_ist=datetime(2026, 12, 1, 16, 15, tzinfo=IST)
            )
            assert after_close is False
            assert host_sentinel.get_capabilities().sleep_prevention_active is False
            assert host_sentinel.get_capabilities().priority_elevated is False

            # Weekend (Saturday 11:00 IST) -> stays off
            weekend = host_sentinel.sync_market_hours_sleep_guard(
                now_ist=datetime(2026, 12, 5, 11, 0, tzinfo=IST)
            )
            assert weekend is False
            assert host_sentinel.get_capabilities().sleep_prevention_active is False

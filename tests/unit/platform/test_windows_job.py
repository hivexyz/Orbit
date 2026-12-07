import ctypes
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orbit.platform.windows_job import ExtendedLimits, WindowsJob


@pytest.fixture
def api():
    return SimpleNamespace(
        CreateJobObjectW=MagicMock(return_value=101),
        SetInformationJobObject=MagicMock(return_value=1),
        OpenProcess=MagicMock(return_value=202),
        AssignProcessToJobObject=MagicMock(return_value=1),
        CloseHandle=MagicMock(return_value=1),
    )


def test_windows_job_binds_tree_and_closes_handles_once(api):
    job = WindowsJob(api=api)
    handle, info_class, pointer, length = api.SetInformationJobObject.call_args.args
    limits = ctypes.cast(pointer, ctypes.POINTER(ExtendedLimits)).contents
    assert handle == 101 and info_class == 9
    assert limits.basic.flags == 0x00002000
    assert length == ctypes.sizeof(ExtendedLimits)
    assert length == (144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)
    job.assign(999)
    api.OpenProcess.assert_called_once_with(0x0101, False, 999)
    api.AssignProcessToJobObject.assert_called_once_with(101, 202)
    job.close()
    job.close()
    assert [call.args[0] for call in api.CloseHandle.call_args_list] == [202, 101]
    with pytest.raises(OSError, match="关闭"):
        job.assign(999)


@pytest.mark.parametrize(
    "failed_api,expected_handles",
    [
        ("CreateJobObjectW", []),
        ("SetInformationJobObject", [101]),
        ("OpenProcess", [101]),
        ("AssignProcessToJobObject", [202, 101]),
    ],
)
def test_windows_job_failure_releases_owned_handles(api, failed_api, expected_handles):
    getattr(api, failed_api).return_value = 0
    job = None
    try:
        with pytest.raises(OSError):
            job = WindowsJob(api=api)
            job.assign(999)
    finally:
        if job:
            job.close()
    assert [call.args[0] for call in api.CloseHandle.call_args_list] == expected_handles


def test_windows_job_reports_close_failure(api):
    job = WindowsJob(api=api)
    api.CloseHandle.return_value = 0
    with pytest.raises(OSError, match="关闭"):
        job.close()

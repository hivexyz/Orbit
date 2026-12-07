"""Windows Job Object 绑定整个进程树，关闭最后一个句柄时由内核终止成员。"""

import ctypes
import os
from typing import Any


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", ctypes.c_uint32),
        ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t),
        ("active_processes", ctypes.c_uint32),
        ("affinity", ctypes.c_size_t),
        ("priority", ctypes.c_uint32),
        ("scheduling", ctypes.c_uint32),
    ]


class IOCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "read_ops",
            "write_ops",
            "other_ops",
            "read_bytes",
            "write_bytes",
            "other_bytes",
        )
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits),
        ("io", IOCounters),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class WindowsJob:
    def __init__(self, *, api: Any = None) -> None:
        if api is None:
            if os.name != "nt":
                raise OSError("Windows Job Object 只能在 Windows 上使用")
            loader = getattr(ctypes, "WinDLL", None)
            if loader is None:
                raise OSError("当前 Python 环境不支持 Windows 内核接口")
            api = loader("kernel32", use_last_error=True)
        self.api = api
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, ctypes.c_wchar_p], ctypes.c_void_p),
            "SetInformationJobObject": (
                [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32],
                ctypes.c_int,
            ),
            "OpenProcess": ([ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32], ctypes.c_void_p),
            "AssignProcessToJobObject": ([ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
            "CloseHandle": ([ctypes.c_void_p], ctypes.c_int),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(api, name)
            function.argtypes, function.restype = arguments, result
        self._handle = self.api.CreateJobObjectW(None, None)
        if not self._handle:
            raise OSError("Windows 进程树句柄创建失败")
        limits = ExtendedLimits()
        limits.basic.flags = 0x00002000  # 关闭 Job 句柄时由内核终止全部成员。
        if not self.api.SetInformationJobObject(
            self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            self.close()
            raise OSError("Windows 进程树终止策略设置失败")

    def assign(self, pid: int) -> None:
        if self._handle is None:
            raise OSError("Windows 进程树句柄已经关闭")
        process = self.api.OpenProcess(0x0100 | 0x0001, False, pid)  # Job 配额与终止权限。
        if not process:
            raise OSError("Windows 进程无法加入受控进程树")
        try:
            if not self.api.AssignProcessToJobObject(self._handle, process):
                raise OSError("Windows 进程树绑定失败，命令未执行")
        finally:
            self.api.CloseHandle(process)

    def close(self) -> None:
        if self._handle is not None:
            handle, self._handle = self._handle, None
            if not self.api.CloseHandle(handle):
                raise OSError("Windows 进程树句柄关闭失败")

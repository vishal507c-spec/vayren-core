"""Lightweight system memory availability probe (pure read, zero side effects)."""

from __future__ import annotations

import ctypes
import os


def available_memory_ratio() -> float | None:
    """Return available system RAM ratio in [0.0, 1.0], or None if unavailable."""
    if os.name == "nt":
        try:

            class _MemStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemStatusEx()
            stat.dwLength = ctypes.sizeof(_MemStatusEx)
            windll = getattr(ctypes, "windll", None)
            if (
                windll is not None
                and windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
                and stat.ullTotalPhys > 0
            ):
                return float(stat.ullAvailPhys) / float(stat.ullTotalPhys)
        except Exception:  # noqa: BLE001 - best-effort resource probe
            return None
    return None

from contextlib import contextmanager
import ctypes
import os
from threading import Condition


GIB = 1024**3


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("total_pagefile", ctypes.c_uint64), ("available_pagefile", ctypes.c_uint64),
                ("total_virtual", ctypes.c_uint64), ("available_virtual", ctypes.c_uint64),
                ("available_extended", ctypes.c_uint64)]


def available_memory():
    if os.name == "nt":
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available
    if hasattr(os, "sysconf"):
        try:
            return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (ValueError, OSError):
            pass
    return None


def automatic_workers():
    available = available_memory()
    cpu = max(1, (os.cpu_count() or 1) // 4)
    memory = 3 if available is None else max(1, (available - GIB) // GIB)
    return max(1, min(3, cpu, memory))


class ResourceGate:
    def __init__(self):
        self.condition = Condition()
        self.active = 0

    def can_start(self):
        if not self.active:
            return True
        available = available_memory()
        return available is None or available >= (self.active + 1) * GIB

    @contextmanager
    def slot(self):
        with self.condition:
            while not self.can_start():
                self.condition.wait(timeout=2)
            self.active += 1
        try:
            yield
        finally:
            with self.condition:
                self.active -= 1
                self.condition.notify_all()

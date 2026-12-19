"""Windows knobs that keep a real-time audio sender on schedule.

All of them are best effort: if a call fails, streaming still works, just with
a little more timing jitter.
"""

from __future__ import annotations

import asyncio
import ctypes
import sys
import time
from ctypes import wintypes

_ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
_PROCESS_POWER_THROTTLING = 4  # PROCESS_INFORMATION_CLASS
_THROTTLE_EXECUTION_SPEED = 0x1
_THROTTLE_IGNORE_TIMER_RESOLUTION = 0x4


class _PowerThrottlingState(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


class RealtimeHints:
    """Context manager: 1 ms timers, above-normal priority, no power throttling.

    * Windows wakes sleeping threads on a 15.6 ms grid by default. Audio packets
      leave every 8 ms, so the grid is tightened to 1 ms while streaming.
    * Windows 11 throttles processes whose window is in the background
      ("efficiency mode") and may ignore their timer requests. A streamer runs
      in the background by design, so it opts out.
    """

    def __enter__(self) -> "RealtimeHints":
        self._timer = False
        if sys.platform != "win32":
            return self
        try:
            self._timer = ctypes.windll.winmm.timeBeginPeriod(1) == 0
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.SetProcessInformation.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            process = kernel32.GetCurrentProcess()
            kernel32.SetPriorityClass(process, _ABOVE_NORMAL_PRIORITY_CLASS)
            state = _PowerThrottlingState(
                1, _THROTTLE_EXECUTION_SPEED | _THROTTLE_IGNORE_TIMER_RESOLUTION, 0
            )
            kernel32.SetProcessInformation(
                process, _PROCESS_POWER_THROTTLING, ctypes.byref(state), ctypes.sizeof(state)
            )
        except (OSError, AttributeError):
            pass
        return self

    def __exit__(self, *exc) -> None:
        if self._timer:
            ctypes.windll.winmm.timeEndPeriod(1)


if sys.platform == "win32":

    class PreciseEventLoop(asyncio.ProactorEventLoop):
        """Event loop whose timers run on the high-resolution clock.

        Before Python 3.13 the loop clock on Windows advances in 15.6 ms steps,
        so an 8 ms ``asyncio.sleep`` lands anywhere between 0 and 16 ms.
        """

        def __init__(self) -> None:
            super().__init__()
            self._clock_resolution = time.get_clock_info("perf_counter").resolution

        def time(self) -> float:
            return time.perf_counter()

else:  # pragma: no cover - airout targets Windows
    PreciseEventLoop = asyncio.SelectorEventLoop  # type: ignore[misc,assignment]

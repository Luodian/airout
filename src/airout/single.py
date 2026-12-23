"""One airout at a time.

Two of them would fight: over the speaker, which plays for one sender only, and
over the PC's mute, which each puts back to what it found. So whoever streams
claims a named object that Windows drops by itself when the process ends, even
when it is killed - there is no lock file that could be left behind.

A second object says who holds the claim. For a control window it is an event:
setting it asks that window to come to the front, which is what somebody who
starts airout again is after.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from typing import Optional

WINDOW, TERMINAL = "window", "terminal"

_PREFIX = "Local\\airout-"  # "Local": one per signed-in user
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_ASFW_ANY = 0xFFFFFFFF
_CLOSING_S = 8.0  # a window that is shutting down may take this long to let go

if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR,
    ]
    _kernel32.OpenEventW.restype = wintypes.HANDLE
    _kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


class Claim:
    """Held for as long as this process may stream."""

    def __init__(self, mutex, marker) -> None:
        self._mutex = mutex
        self._marker = marker

    def asked_to_show(self) -> bool:
        """True once for every time another start asked for this window."""
        return bool(self._marker) and _kernel32.WaitForSingleObject(self._marker, 0) == 0

    def closing(self) -> None:
        """Shutting down: no longer there to be shown, but not out of the way yet."""
        marker, self._marker = self._marker, None
        if marker:
            _kernel32.CloseHandle(marker)

    def release(self) -> None:
        self.closing()
        mutex, self._mutex = self._mutex, None
        if mutex:
            _kernel32.CloseHandle(mutex)


def _try_claim(kind: str) -> Optional[Claim]:
    mutex = _kernel32.CreateMutexW(None, False, _PREFIX + "running")
    error = ctypes.get_last_error()
    if not mutex:
        # Held by an airout that runs as administrator; any other failure is
        # no reason not to play.
        return None if error == _ERROR_ACCESS_DENIED else Claim(None, None)
    if error == _ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(mutex)
        return None
    return Claim(mutex, _kernel32.CreateEventW(None, False, False, _PREFIX + kind))


def _open_marker(kind: str):
    ctypes.set_last_error(0)
    return _kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, _PREFIX + kind)


def holder() -> Optional[str]:
    """Who is running: a control window or a terminal; None if that cannot be told."""
    for kind in (WINDOW, TERMINAL):
        marker = _open_marker(kind)
        if marker:
            _kernel32.CloseHandle(marker)
            return kind
        if ctypes.get_last_error() == _ERROR_ACCESS_DENIED:
            return kind
    return None


def claim(kind: str, wait: float = _CLOSING_S) -> Optional[Claim]:
    """The right to stream, or None if another airout has it.

    One that is just shutting down is waited for: closing the window and
    starting it again at once should work.
    """
    if sys.platform != "win32":
        return Claim(None, None)
    end = time.perf_counter() + wait
    while True:
        mine = _try_claim(kind)
        if mine is not None:
            return mine
        if holder() is not None or time.perf_counter() >= end:
            return None
        time.sleep(0.1)


def show_window() -> bool:
    """Ask the control window that is running to come to the front."""
    marker = _open_marker(WINDOW)
    if not marker:
        return False
    # Windows lets only the program the user just started take the front. That
    # is this one, so it has to pass the right on.
    ctypes.windll.user32.AllowSetForegroundWindow(wintypes.DWORD(_ASFW_ANY))
    done = bool(_kernel32.SetEvent(marker))
    _kernel32.CloseHandle(marker)
    return done

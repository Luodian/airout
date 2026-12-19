"""Shortcuts to the control window: desktop, Start menu and, if asked, sign-in.

These are ordinary .lnk files. Removing them (``airout shortcut --remove``, or
deleting them by hand) undoes everything this module does.
"""

from __future__ import annotations

import sys
import sysconfig
from pathlib import Path
from typing import List, Tuple

NAME = "airout.lnk"
PLACES = ("Desktop", "Programs", "Startup")
ICON = Path(__file__).with_name("airout.ico")


def _launcher() -> Tuple[str, str]:
    """The program a shortcut should start, and its first arguments."""
    exe = Path(sysconfig.get_path("scripts")) / "airout-gui.exe"
    if exe.exists():
        return str(exe), ""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return str(pythonw if pythonw.exists() else sys.executable), "-m airout.gui"


def _shell():
    import comtypes.client

    # dynamic: the shortcut object it hands back is only reachable by name
    return comtypes.client.CreateObject("WScript.Shell", dynamic=True)


def write(shell, path: Path, target: str, arguments: str) -> None:
    link = shell.CreateShortcut(str(path))
    link.TargetPath = target
    link.Arguments = arguments
    link.WorkingDirectory = str(Path.home())
    link.IconLocation = f"{ICON},0"
    link.Description = "Send this PC's sound to an AirPlay speaker"
    link.Save()


def create(startup: bool = False) -> List[str]:
    """Create the shortcuts; returns a line of report for each."""
    shell = _shell()
    target, arguments = _launcher()
    report = []
    for place in PLACES:
        if place == "Startup" and not startup:
            continue
        path = Path(shell.SpecialFolders(place)) / NAME
        extra = "--engage --minimized" if place == "Startup" else ""
        write(shell, path, target, " ".join(part for part in (arguments, extra) if part))
        report.append(f"created {path}")
    if startup:
        report.append("airout will start when you sign in; 'airout shortcut --remove' undoes it")
    return report


def remove() -> List[str]:
    shell = _shell()
    report = []
    for place in PLACES:
        path = Path(shell.SpecialFolders(place)) / NAME
        if path.exists():
            path.unlink()
            report.append(f"removed {path}")
    return report or ["no shortcuts to remove"]

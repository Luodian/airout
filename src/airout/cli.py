"""Command line interface.

``airout``            the interactive panel, in the terminal
``airout gui``        the control window
``airout shortcut``   desktop and Start-menu shortcuts for the control window
``airout stream``     plain streaming, for scripts and shortcuts
``airout list``       speakers on the network
``airout sources``    local output devices
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from typing import List, Optional

from airout import __version__
from airout.player import (
    DEFAULT_BUFFER_MS,
    DEFAULT_LATENCY_MS,
    DEFAULT_MAX_VOLUME,
    MAX_BUFFER_MS,
    MAX_LATENCY_MS,
    MIN_BUFFER_MS,
    MIN_LATENCY_MS,
    saved_options,
    set_game,
    stream_to,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="airout",
        description="Send Windows system audio to AirPlay speakers such as HomePod. "
        "Run it without a command for the interactive panel.",
    )
    parser.add_argument("--version", action="version", version=f"airout {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    p_gui = sub.add_parser("gui", help="open the control window")
    p_gui.add_argument(
        "--engage", action="store_true", help="start streaming to the last speaker at once"
    )
    p_gui.add_argument("--minimized", action="store_true", help="start minimized")
    p_gui.add_argument(
        "--mute-local",
        action="store_true",
        help="mute this PC's own output while streaming (remembered)",
    )
    p_gui.add_argument(
        "--demo", action="store_true", help="made-up speakers and signal, no network or audio"
    )

    p_short = sub.add_parser(
        "shortcut", help="put the control window on the desktop and in the Start menu"
    )
    p_short.add_argument(
        "--startup",
        action="store_true",
        help="also start it when you sign in to Windows, streaming to the last speaker",
    )
    p_short.add_argument("--remove", action="store_true", help="remove the shortcuts again")

    p_list = sub.add_parser("list", help="find AirPlay speakers on the network")
    p_list.add_argument("--scan-timeout", type=float, default=3.0, metavar="SEC")

    sub.add_parser("sources", help="list local output devices that can be captured")

    p_stream = sub.add_parser(
        "stream",
        help="stream system audio to a speaker",
        description="Stream everything this PC plays to an AirPlay speaker.",
    )
    p_stream.add_argument("speaker", nargs="?", help="speaker name (or part of it) or IP address")
    p_stream.add_argument(
        "--latency",
        type=int,
        metavar="MS",
        help="how far ahead the speaker buffers; lower is snappier, higher survives a "
        f"weaker network (default: the value last tuned, else {DEFAULT_LATENCY_MS})",
    )
    p_stream.add_argument(
        "--buffer",
        type=float,
        metavar="MS",
        help=f"local jitter buffer (default: the value used last, else {DEFAULT_BUFFER_MS})",
    )
    p_stream.add_argument(
        "--game",
        action=argparse.BooleanOptionalAction,
        help="shortest latency, lengthened by itself on dropouts (default: as last set)",
    )
    p_stream.add_argument(
        "--volume",
        type=float,
        metavar="0-100",
        help="keep the speaker at this level instead of following the Windows volume",
    )
    p_stream.add_argument(
        "--max-volume",
        type=float,
        metavar="1-100",
        help="speaker level that Windows volume 100 stands for "
        f"(default: the value used last, else {DEFAULT_MAX_VOLUME})",
    )
    p_stream.add_argument(
        "--mute-local",
        action="store_true",
        help="mute this PC's own output while streaming (restored on exit)",
    )
    p_stream.add_argument(
        "--one-speaker",
        action="store_true",
        help="for a stereo pair: play through one of its speakers only, instead of "
        "left on one and right on the other",
    )
    p_stream.add_argument(
        "--swap",
        action=argparse.BooleanOptionalAction,
        help="for a stereo pair: exchange left and right (default: as last set)",
    )
    p_stream.add_argument(
        "--source", metavar="TEXT", help="capture this output device instead of the default one"
    )
    p_stream.add_argument("--scan-timeout", type=float, default=3.0, metavar="SEC")
    p_stream.add_argument(
        "--duration", type=float, metavar="SEC", help="stop by itself after this long"
    )
    p_stream.add_argument("--quiet", action="store_true", help="no live status line")
    p_stream.add_argument("--debug", action="store_true", help="verbose protocol logging")
    return parser


async def _cmd_list(args) -> int:
    from airout.receivers import discover
    from airout.ui import display_width, pad

    receivers = await discover(args.scan_timeout)
    if not receivers:
        print("No AirPlay speakers found. Is this PC on the same network as them?")
        return 1
    width = max(display_width(rx.name) for rx in receivers)
    for rx in receivers:
        print(f"{pad(rx.name, width)}  {rx.address.ljust(15)}  {rx.kind}")
    return 0


def _cmd_sources(args) -> int:
    from airout.capture import list_sources

    sources = list_sources()
    if not sources:
        print("No output devices found.")
        return 1
    for src in sources:
        mark = "*" if src.is_default else " "
        print(f"{mark} {src.name}  ({src.channels} ch, {src.sample_rate} Hz)")
    print("\n* = default output, used unless --source is given")
    return 0


async def _choose(args):
    from airout.receivers import discover, pick

    receivers = await discover(args.scan_timeout)
    if not receivers:
        raise LookupError("no AirPlay speakers found on this network")
    if args.speaker:
        return pick(receivers, args.speaker)
    usable = [rx for rx in receivers if not rx.needs_pairing]
    if len(usable) == 1:
        return usable[0]
    if not sys.stdin.isatty():
        names = ", ".join(rx.name for rx in receivers)
        raise LookupError(f"several speakers found, name one of: {names}")
    for number, rx in enumerate(receivers, 1):
        print(f"  {number}. {rx.name}  ({rx.kind})")
    answer = input("Stream to which one? ").strip()
    if answer.isdigit() and 1 <= int(answer) <= len(receivers):
        return receivers[int(answer) - 1]
    return pick(receivers, answer)


def _stream_options(args):
    """Options for ``airout stream``: flags first, then what was used last."""
    from airout import config

    options = saved_options()
    options.mute_local = args.mute_local
    if args.one_speaker:
        options.stereo = False
    if args.swap is not None:
        options.swap = args.swap
    if args.game is not None:
        set_game(options, args.game)
    options.source = args.source
    options.duration = args.duration
    checks = (
        ("latency", "latency_ms", MIN_LATENCY_MS, MAX_LATENCY_MS, False),
        ("buffer", "buffer_ms", MIN_BUFFER_MS, MAX_BUFFER_MS, False),
        ("volume", "volume", 0, 100, False),
        ("max_volume", "max_volume", 1, 100, True),
    )
    for flag, field, low, high, remember in checks:
        value = getattr(args, flag)
        if value is None:
            continue
        if not low <= value <= high:
            raise ValueError(f"--{flag.replace('_', '-')} must be between {low} and {high}")
        setattr(options, field, value)
        if remember:
            config.save(**{field: value})
    return options


async def _cmd_stream(args) -> int:
    from airout.ui import LineView, read_commands

    try:
        options = _stream_options(args)
    except ValueError as ex:
        print(ex)
        return 2
    try:
        receiver = await _choose(args)
    except LookupError as ex:
        print(f"error: {ex}")
        return 1
    if receiver.needs_pairing:
        print(f"error: {receiver.name} requires pairing, which airout does not support yet")
        return 1

    view = LineView(quiet=args.quiet)
    try:
        result = await stream_to(receiver, options, view, read_commands)
    finally:
        view.close()
    return 1 if result == "failed" else 0


async def _cmd_panel(args) -> int:
    """Bare ``airout``: choose a speaker, stream, come back to the list on stop."""
    from airout import config
    from airout.receivers import discover
    from airout.ui import PanelView, pick_speaker, read_commands

    options = saved_options()
    preferred = config.load().get("speaker")
    note = ""

    panel = PanelView()
    panel.open()
    try:
        while True:
            receiver = await pick_speaker(panel, discover, preferred, note)
            if receiver is None:
                return 0
            preferred = receiver.name
            result = await stream_to(receiver, options, panel, read_commands)
            if result == "quit":
                return 0
            note = panel.note if result == "failed" else ""
    finally:
        panel.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if args.command is None and not interactive:
        parser.print_help()
        return 0
    if sys.platform != "win32":
        print("airout captures audio through WASAPI and only runs on Windows.")
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    if args.command == "sources":
        return _cmd_sources(args)
    if args.command == "gui":
        from airout.gui import run

        return run(
            engage=args.engage,
            demo=args.demo,
            minimized=args.minimized,
            mute_local=args.mute_local,
        )
    if args.command == "shortcut":
        from airout import shortcuts

        for line in shortcuts.remove() if args.remove else shortcuts.create(args.startup):
            print(line)
        return 0

    debug = getattr(args, "debug", False)
    logging.basicConfig(level=logging.DEBUG if debug else logging.ERROR)

    from airout.winperf import PreciseEventLoop

    command = {None: _cmd_panel, "list": _cmd_list, "stream": _cmd_stream}[args.command]
    claim = None
    if args.command != "list":  # looking for speakers disturbs nobody
        from airout import single

        claim = single.claim(single.TERMINAL)
        if claim is None:
            where = "in another terminal" if single.holder() == single.TERMINAL else "as a window"
            print(f"error: airout is already running {where}; two would fight over the speaker")
            return 1
    try:
        with asyncio.Runner(loop_factory=PreciseEventLoop) as runner:
            return runner.run(command(args))
    except KeyboardInterrupt:
        return 0
    finally:
        if claim is not None:
            claim.release()


if __name__ == "__main__":
    raise SystemExit(main())

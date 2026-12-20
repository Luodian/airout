"""The PC's own default output: read its volume, mute it, put it back.

Loopback capture is taken before the endpoint volume and mute are applied, so
neither changes what is streamed. That leaves the Windows volume free to act
as the remote control for the speaker (see ``cli.VolumeFollower``), and lets
the PC's own output be muted while its sound plays on the AirPlay speaker.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import List, Optional

from airout import config

_thread = threading.local()


@dataclass(frozen=True)
class Output:
    """One of the PC's own output devices, as Windows lists them."""

    id: str
    name: str
    default: bool  # Windows plays here, so this is what gets captured
    muted: bool


def _com() -> None:
    """COM has to be set up once on every thread that uses it."""
    if getattr(_thread, "ready", False):
        return
    _thread.ready = True
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception:
        pass  # already set up on this thread, in another mode


def list_outputs() -> List[Output]:
    """The output devices that are plugged in and enabled, by name."""
    _com()
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    enumerator = AudioUtilities.GetDeviceEnumerator()
    try:
        default = enumerator.GetDefaultAudioEndpoint(0, 1).GetId()
    except Exception:
        default = None  # no output device at all
    found = enumerator.EnumAudioEndpoints(0, 1)  # render devices, active ones
    outputs = []
    for index in range(found.GetCount()):
        device = found.Item(index)
        try:
            ident = device.GetId()
            name = AudioUtilities.CreateDevice(device).FriendlyName or "unnamed device"
            endpoint = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            muted = bool(endpoint.QueryInterface(IAudioEndpointVolume).GetMute())
        except Exception:
            continue  # unplugged between listing and asking
        outputs.append(Output(ident, name, ident == default, muted))
    outputs.sort(key=lambda output: output.name.lower())
    return outputs


def set_default_output(device_id: str) -> None:
    """Make Windows play on this device, like picking it in the taskbar's sound menu.

    Windows has no documented call for this; like every audio switcher, this
    uses the one the sound settings use themselves.
    """
    _com()
    import comtypes

    try:
        from pycaw.api.policyconfig import IPolicyConfig
        from pycaw.constants import CLSID_CPolicyConfigClient
    except ImportError as ex:
        raise RuntimeError("switching the output device needs a newer pycaw (pip install -U pycaw)") from ex

    policy = comtypes.CoCreateInstance(CLSID_CPolicyConfigClient, IPolicyConfig, comtypes.CLSCTX_ALL)
    for role in (0, 1):  # console and multimedia: ordinary playback, not calls
        result = policy.SetDefaultEndpoint(device_id, role)
        if isinstance(result, int) and result != 0:
            raise OSError(f"Windows refused to switch the output device ({result:#x})")


def default_output_id() -> Optional[str]:
    """Identifier of the device Windows currently plays on; None if it cannot be told."""
    try:
        from pycaw.pycaw import AudioUtilities

        # 0 = render, 1 = multimedia: the device ordinary playback goes to
        return AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(0, 1).GetId()
    except Exception:
        return None


def release_stale_mute() -> None:
    """Undo a mute that an earlier run never got to undo.

    A run that is killed, or still open when Windows shuts down, leaves the
    device it had muted silent. The device is noted while the mute is held, so
    that the next run can put it right.
    """
    held = config.load().get("held_mute")
    if not held:
        return
    try:
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        device = AudioUtilities.GetDeviceEnumerator().GetDevice(held)
        interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        interface.QueryInterface(IAudioEndpointVolume).SetMute(0, None)
    except Exception:
        pass  # the device is gone; nothing to undo
    config.save(held_mute=None)


def _default_endpoint_volume():
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    device = AudioUtilities.GetSpeakers()
    volume = getattr(device, "EndpointVolume", None)
    if volume is not None:
        return volume
    interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return interface.QueryInterface(IAudioEndpointVolume)


class LocalOutput:
    """Volume and mute of the default output device.

    A mute applied through :meth:`set_mute` is "held" by airout and undone by
    :meth:`restore`; a mute the user applies in Windows is theirs.
    """

    def __init__(self) -> None:
        self.device_id = default_output_id()  # which device this object speaks for
        self._endpoint = _default_endpoint_volume()
        self._mute_before: Optional[int] = None

    @property
    def volume(self) -> float:
        """Windows master volume, 0-100."""
        return float(self._endpoint.GetMasterVolumeLevelScalar()) * 100.0

    def set_volume(self, level: float) -> None:
        scalar = max(0.0, min(1.0, level / 100.0))
        self._endpoint.SetMasterVolumeLevelScalar(scalar, None)

    @property
    def muted(self) -> bool:
        return bool(self._endpoint.GetMute())

    @property
    def mute_held(self) -> bool:
        """True while a mute applied by airout is in place."""
        return self._mute_before is not None and self.muted

    def set_mute(self, muted: bool) -> None:
        if muted:
            if self._mute_before is None:
                self._mute_before = self._endpoint.GetMute()
                if not self._mute_before and self.device_id:
                    config.save(held_mute=self.device_id)  # see release_stale_mute
            self._endpoint.SetMute(1, None)
        else:
            self._endpoint.SetMute(0, None)
            self._forget()

    def toggle_mute(self) -> bool:
        self.set_mute(not self.muted)
        return self.muted

    def restore(self) -> None:
        if self._mute_before is not None:
            self._endpoint.SetMute(self._mute_before, None)
            self._forget()

    def _forget(self) -> None:
        if self._mute_before is not None and not self._mute_before:
            config.save(held_mute=None)
        self._mute_before = None

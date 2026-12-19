"""The PC's own default output: read its volume, mute it, put it back.

Loopback capture is taken before the endpoint volume and mute are applied, so
neither changes what is streamed. That leaves the Windows volume free to act
as the remote control for the speaker (see ``cli.VolumeFollower``), and lets
the PC's own output be muted while its sound plays on the AirPlay speaker.
"""

from __future__ import annotations

from typing import Optional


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
            self._endpoint.SetMute(1, None)
        else:
            self._endpoint.SetMute(0, None)
            self._mute_before = None

    def toggle_mute(self) -> bool:
        self.set_mute(not self.muted)
        return self.muted

    def restore(self) -> None:
        if self._mute_before is not None:
            self._endpoint.SetMute(self._mute_before, None)
            self._mute_before = None

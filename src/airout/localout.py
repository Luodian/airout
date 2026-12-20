"""The PC's own default output: read its volume, mute it, put it back.

Loopback capture is taken before the endpoint volume and mute are applied, so
neither changes what is streamed. That leaves the Windows volume free to act
as the remote control for the speaker (see ``cli.VolumeFollower``), and lets
the PC's own output be muted while its sound plays on the AirPlay speaker.
"""

from __future__ import annotations

from typing import Optional

from airout import config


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

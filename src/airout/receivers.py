"""Find AirPlay speakers on the local network."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Dict, List

import pyatv
from pyatv.const import PairingRequirement, Protocol


@dataclass
class Receiver:
    """One thing you can stream to: a speaker, or a stereo pair as a whole."""

    name: str
    address: str
    model: str
    conf: object  # pyatv configuration of the device to connect to
    speakers: int = 1
    needs_pairing: bool = False
    aliases: List[str] = field(default_factory=list)
    # Every speaker of a stereo pair, best guess at the leader first. The
    # speakers do not always agree on who leads (see leader_known), so a
    # sender has to be ready to try the next one.
    members: List[object] = field(default_factory=list)
    leader_known: bool = True
    # Half of a stereo pair whose other speaker did not answer the scan.
    partner_missing: bool = False

    @property
    def candidates(self) -> List[object]:
        """Configurations to try connecting to, in order."""
        return list(self.members) or [self.conf]

    @property
    def kind(self) -> str:
        label = self.model
        if self.speakers > 1:
            label += f" stereo pair, {self.speakers} speakers"
        if self.needs_pairing:
            label += " - needs pairing, not supported yet"
        return label


def _model(conf) -> str:
    raw = conf.device_info.raw_model or ""
    if raw.startswith("AudioAccessory"):
        return "HomePod"
    if raw.startswith("AppleTV"):
        return "Apple TV"
    if raw.startswith("AirPort"):
        return "AirPort Express"
    return raw or "AirPlay speaker"


def _airplay_props(conf) -> Dict[str, str]:
    service = conf.get_service(Protocol.AirPlay)
    return dict(service.properties) if service else {}


def _incomplete_pair(confs) -> bool:
    """True if some stereo pair answered with one speaker only, or without its leader."""
    pairs: Dict[str, List[bool]] = {}
    for conf in confs:
        props = _airplay_props(conf)
        tsid = props.get("tsid")
        if tsid:
            pairs.setdefault(tsid, []).append(props.get("igl") == "1")
    return any(len(leads) < 2 or not any(leads) for leads in pairs.values())


async def discover(timeout: float = 3.0) -> List[Receiver]:
    """Scan the network. Stereo pairs are returned once, as their leader."""
    loop = asyncio.get_running_loop()
    found = {conf.identifier: conf for conf in await pyatv.scan(loop, timeout=timeout)}
    # A scan now and then misses a device. If that is one speaker of a stereo
    # pair, the pair would play through the other one alone, so look once more
    # before settling for that.
    if _incomplete_pair(found.values()):
        for conf in await pyatv.scan(loop, timeout=timeout + 2):
            found[conf.identifier] = conf
    confs = list(found.values())

    singles: List[Receiver] = []
    pairs: Dict[str, List] = {}
    for conf in confs:
        raop = conf.get_service(Protocol.RAOP)
        if raop is None:
            continue
        # "tsid" (tight sync id) is shared by the speakers of a stereo pair.
        tsid = _airplay_props(conf).get("tsid")
        if tsid:
            pairs.setdefault(tsid, []).append(conf)
            continue
        singles.append(
            Receiver(
                name=conf.name,
                address=str(conf.address),
                model=_model(conf),
                conf=conf,
                needs_pairing=raop.pairing == PairingRequirement.Mandatory,
            )
        )

    for members in pairs.values():
        # The pair is driven through its leader ("igl" = is group leader).
        # Around the start and end of a stream both speakers can claim to be
        # it for a moment, or neither; then the order is only a guess.
        claimed = [c for c in members if _airplay_props(c).get("igl") == "1"]
        leader = claimed[0] if claimed else members[0]
        props = _airplay_props(leader)
        raop = leader.get_service(Protocol.RAOP)
        singles.append(
            Receiver(
                name=props.get("gpn") or leader.name,
                address=str(leader.address),
                model=_model(leader),
                conf=leader,
                speakers=len(members),
                needs_pairing=raop.pairing == PairingRequirement.Mandatory,
                aliases=[c.name for c in members] + [str(c.address) for c in members],
                members=[leader] + [c for c in members if c is not leader],
                leader_known=len(claimed) == 1,
                partner_missing=len(members) == 1,
            )
        )

    return sorted(singles, key=lambda r: r.name.lower())


def pick(receivers: List[Receiver], query: str) -> Receiver:
    """Resolve what the user typed to one receiver, or raise LookupError."""
    q = query.strip().lower()
    for rx in receivers:
        if q == rx.name.lower() or q == rx.address:
            return rx
    for rx in receivers:
        if q in (alias.lower() for alias in rx.aliases):
            return rx
    partial = [rx for rx in receivers if q in rx.name.lower()]
    if len(partial) == 1:
        return partial[0]
    if partial:
        names = ", ".join(rx.name for rx in partial)
        raise LookupError(f"{query!r} matches more than one speaker: {names}")
    raise LookupError(f"no AirPlay speaker matches {query!r}")

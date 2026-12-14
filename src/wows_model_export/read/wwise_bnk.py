"""Read Wwise sound banks (``.bnk``) as the game ships them.

The game's audio lives in Wwise banks inside the VFS (``banks/<quality>/``):

- ``content_*.bnk`` carry the encoded media: a ``DIDX`` index (media id,
  offset, size) over a ``DATA`` blob. Each media entry is a ``.wem`` file
  (RIFF, Wwise Vorbis in the current client).
- ``logic_*.bnk`` carry the ``HIRC`` object hierarchy: events, actions,
  sounds and the containers between them (random/sequence, switch, layer,
  actor-mixer).
- ``banks/streamed/<id>.wem`` hold the media of streamed sounds.

Names are not stored: every event, switch group and switch value is the
32-bit FNV-1 hash of its lower-cased name (:func:`fnv1_32`), so a caller
names what it wants and this module hashes it.

Only bank version 135 is parsed (the layout of ``NodeBaseParams`` changes
between Wwise releases); :func:`read_bank` raises :class:`BankFormatError`
for any other version.

The resolver walks an event down to its media and returns it as
*layers*: every layer starts when the cue starts, or ``delay_ms`` after
it, and plays one of its *variants*. Switch containers follow the switch
values the caller passes (by group name), else the container's default
switch. A random/sequence container's own play settings are read (its
mode, step or continuous play, loop count, transition and transition
time) and carried on its layer:

- ``pick`` ``random``: one variant at random per play; ``sequence``: the
  layer's ``steps`` (lists of variant indexes) in order, one variant of
  each step.
- ``continuous``: the container keeps playing after the first variant
  (``loop_count`` passes, 0 = until stopped), starting the next one per
  ``transition``: ``trigger_rate`` starts it ``transition_ms`` after the
  previous one started (:attr:`Layer.retrigger_ms`); ``xfade_amp`` /
  ``xfade_power`` cross-fade over ``transition_ms``; ``delay`` waits
  ``transition_ms`` after the previous one ends; ``sample_accurate`` /
  ``none`` start it when the previous one ends.

A continuous sequence with a trigger rate and a finite loop count (the
guns' double cracks) is unrolled exactly: step *k* becomes its own layers
with ``delay_ms`` = *k* x ``transition_ms``. ``approximate`` is set when a
container's play cannot be carried on one layer: a random/sequence
container whose children are themselves layered, or whose children carry
play settings of their own, is flattened layer by layer.

Only the containers' static settings are read: RTPCs, states, buses and
attenuation are not, so a layer the game raises through an RTPC shows only
its static gain (often -80 dB or less).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field, replace
from pathlib import Path

SUPPORTED_BANK_VERSIONS = (135,)

# HIRC object types (bank version 135).
HIRC_SOUND = 2
HIRC_ACTION = 3
HIRC_EVENT = 4
HIRC_RANSEQ = 5
HIRC_SWITCH = 6
HIRC_ACTOR_MIXER = 7
HIRC_LAYER = 9
_NODE_TYPES = (HIRC_SOUND, HIRC_RANSEQ, HIRC_SWITCH, HIRC_ACTOR_MIXER, HIRC_LAYER)

ACTION_PLAY = 0x0403

# Sound plugin ids: the low nibble 2 marks a source plugin, which generates
# audio instead of reading media (Wwise Silence is 0x00650002).
PLUGIN_SILENCE = 0x00650002

# AkPropID (bank version 135) of the two static gains, both in dB and both
# summed down the hierarchy.
PROP_VOLUME = 0x00
PROP_MAKEUP_GAIN = 0x06

# A variant at or below this static gain is muted in the game's own mix.
MUTED_DB = -90.0

# CAkRanSeqCntr (bank version 135): eMode, eTransitionMode and the bits of byBitVector.
RANSEQ_RANDOM = 0
RANSEQ_SEQUENCE = 1
RANSEQ_BIT_USING_WEIGHT = 0x01
RANSEQ_BIT_CONTINUOUS = 0x08
TRANSITION_NAMES = {0: "none", 1: "xfade_amp", 2: "xfade_power", 3: "delay",
                    4: "sample_accurate", 5: "trigger_rate"}
TRANSITION_TRIGGER_RATE = 5

PICK_RANDOM = "random"
PICK_SEQUENCE = "sequence"

# A continuous trigger-rate sequence is unrolled into delayed layers up to this many steps.
MAX_UNROLLED_STEPS = 16

# Sound source stream types.
STREAM_IN_BANK = 0
STREAM_PREFETCH = 1
STREAM_STREAMED = 2


class BankFormatError(ValueError):
    """A bank this reader does not understand (version or structure)."""


def fnv1_32(name: str) -> int:
    """Wwise's id for a name: FNV-1 (multiply, then xor) over the lower-cased bytes."""
    h = 2166136261
    for c in name.lower().encode("utf-8"):
        h = (h * 16777619) & 0xFFFFFFFF
        h ^= c
    return h


def _sections(data: bytes) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    o = 0
    while o + 8 <= len(data):
        tag = data[o:o + 4].decode("latin1")
        n = struct.unpack_from("<I", data, o + 4)[0]
        out.setdefault(tag, (o + 8, n))
        o += 8 + n
    return out


@dataclass
class RanSeqParams:
    """A random/sequence container's own play settings (CAkRanSeqCntr)."""

    mode: int                          # RANSEQ_RANDOM or RANSEQ_SEQUENCE
    continuous: bool                   # plays on after the first child (else one child per play)
    loop_count: int                    # passes through the children when continuous; 0 = until stopped
    transition_mode: int               # TRANSITION_NAMES
    transition_ms: float
    transition_mod_ms: tuple[float, float]  # random offset range added to each transition
    random_mode: int                   # 0 normal, 1 shuffle
    avoid_repeat: int
    using_weight: bool
    playlist: list[tuple[int, int]]    # (child id, weight), in play order

    @property
    def transition(self) -> str:
        return TRANSITION_NAMES.get(self.transition_mode, f"#{self.transition_mode}")


@dataclass
class HircNode:
    type: int
    id: int
    bank: str
    body: bytes
    parent: int | None = None
    source_id: int | None = None
    stream_type: int | None = None
    plugin_id: int | None = None
    gain_db: float = 0.0          # this node's Volume + MakeUpGain props
    action_ids: list[int] = field(default_factory=list)
    action_type: int | None = None
    target: int | None = None
    children: list[int] = field(default_factory=list)
    group_id: int | None = None
    default_switch: int | None = None
    switch_of_child: dict[int, list[int]] | None = None
    ranseq: RanSeqParams | None = None


@dataclass
class Bank:
    name: str
    version: int
    media: dict[int, tuple[int, int]]   # media id -> (absolute offset, size)
    nodes: list[HircNode]
    data: bytes

    def media_bytes(self, media_id: int) -> bytes:
        off, size = self.media[media_id]
        return self.data[off:off + size]


def _skip_fx_params(body: bytes, q: int) -> int:
    # NodeInitialFxParams: bIsOverrideParentFX u8, uNumFx u8,
    # [bitsFXBypass u8, uNumFx * (uFXIndex u8, fxID u32, bIsShareSet u8, bIsRendered u8)]
    n = body[q + 1]
    q += 2
    if n:
        q += 1 + 7 * n
    return q


def _parse_node(t: int, body: bytes, bank: str) -> HircNode:
    nd = HircNode(type=t, id=struct.unpack_from("<I", body, 0)[0], bank=bank, body=body)
    q = 4
    if t == HIRC_SOUND:
        # AkBankSourceData: ulPluginID u32, StreamType u8,
        # AkMediaInformation: sourceID u32, uInMemoryMediaSize u32, uSourceBits u8
        plugin, stream, source, _mem, _bits = struct.unpack_from("<IBIIB", body, 4)
        nd.source_id = source
        nd.stream_type = stream
        nd.plugin_id = plugin
        q = 4 + 14
        if (plugin & 0xF) == 2:  # source plugin: a parameter block follows
            q += 4 + struct.unpack_from("<I", body, q)[0]
    if t in _NODE_TYPES:
        q = _skip_fx_params(body, q)
        # bOverrideAttachmentParams u8, OverrideBusId u32, DirectParentID u32,
        # byBitVector u8, then the AkPropBundle: cProps u8, ids u8[c], values 4 bytes[c]
        nd.parent = struct.unpack_from("<I", body, q + 5)[0]
        q += 10
        c = body[q]
        ids = body[q + 1:q + 1 + c]
        for k, pid in enumerate(ids):
            if pid in (PROP_VOLUME, PROP_MAKEUP_GAIN):
                nd.gain_db += struct.unpack_from("<f", body, q + 1 + c + 4 * k)[0]
    elif t == HIRC_EVENT:
        count = body[4]
        if count & 0x80:
            raise BankFormatError(f"event {nd.id}: action list longer than 127 entries")
        nd.action_ids = list(struct.unpack_from(f"<{count}I", body, 5))
    elif t == HIRC_ACTION:
        nd.action_type, nd.target = struct.unpack_from("<HI", body, 4)
    return nd


def read_bank(path: Path | str) -> Bank:
    """Read one ``.bnk``: its media index and its HIRC objects."""
    path = Path(path)
    data = path.read_bytes()
    secs = _sections(data)
    if "BKHD" not in secs:
        raise BankFormatError(f"{path.name}: no BKHD section")
    version = struct.unpack_from("<I", data, secs["BKHD"][0])[0]
    if version not in SUPPORTED_BANK_VERSIONS:
        raise BankFormatError(
            f"{path.name}: bank version {version} (supported: {SUPPORTED_BANK_VERSIONS})")
    media: dict[int, tuple[int, int]] = {}
    if "DIDX" in secs and "DATA" in secs:
        o, n = secs["DIDX"]
        base = secs["DATA"][0]
        for i in range(n // 12):
            mid, off, size = struct.unpack_from("<III", data, o + 12 * i)
            media[mid] = (base + off, size)
    nodes: list[HircNode] = []
    if "HIRC" in secs:
        o, _n = secs["HIRC"]
        count = struct.unpack_from("<I", data, o)[0]
        p = o + 4
        for _ in range(count):
            t = data[p]
            size = struct.unpack_from("<I", data, p + 1)[0]
            nodes.append(_parse_node(t, data[p + 5:p + 5 + size], path.name))
            p += 5 + size
    return Bank(name=path.name, version=version, media=media, nodes=nodes, data=data)


@dataclass
class Layer:
    """Media that start together with the cue (or ``delay_ms`` after it); one variant plays at a time."""

    variants: list[int]          # media ids
    gains_db: list[float] = field(default_factory=list)  # static gain of each variant
    delay_ms: float = 0.0        # start after the cue's start
    delay_mod_ms: tuple[float, float] = (0.0, 0.0)  # random offset range added to delay_ms
    pick: str = PICK_RANDOM      # PICK_RANDOM, or PICK_SEQUENCE through ``steps``
    steps: list[list[int]] | None = None  # PICK_SEQUENCE: variant indexes per step, in play order
    continuous: bool = False     # plays on after the first variant (else one variant per play)
    transition: str | None = None  # continuous: TRANSITION_NAMES
    transition_ms: float = 0.0
    transition_mod_ms: tuple[float, float] = (0.0, 0.0)
    loop_count: int = 1          # continuous: passes through the variants; 0 = until stopped

    @property
    def retrigger_ms(self) -> float | None:
        """A continuous trigger-rate layer's interval: the next variant starts this long after the last one started."""
        if self.continuous and self.transition == TRANSITION_NAMES[TRANSITION_TRIGGER_RATE]:
            return self.transition_ms
        return None

    def play_key(self) -> tuple:
        return (self.delay_ms, self.delay_mod_ms, self.pick, self.continuous, self.transition,
                self.transition_ms, self.transition_mod_ms, self.loop_count)

    def plain(self) -> bool:
        """No play settings of its own: starts with the cue, one random variant per play."""
        return self.play_key() == Layer(variants=[]).play_key()


@dataclass
class ResolvedCue:
    event: str
    event_id: int
    layers: list[Layer]
    switch_path: list[str]       # "<group>=<value>" per switch container taken
    approximate: bool = False
    muted_variants: int = 0      # variants left out: static gain <= MUTED_DB


@dataclass
class _Part(Layer):
    """A layer while it is resolved: its variants as (media id, gain) pairs."""

    variants: list[int] = field(default_factory=list)
    items: list[tuple[int, float]] = field(default_factory=list)

    def layer(self) -> Layer:
        return Layer(
            variants=[m for m, _ in self.items], gains_db=[round(g, 2) for _, g in self.items],
            delay_ms=self.delay_ms, delay_mod_ms=self.delay_mod_ms, pick=self.pick,
            steps=self.steps, continuous=self.continuous, transition=self.transition,
            transition_ms=self.transition_ms, transition_mod_ms=self.transition_mod_ms,
            loop_count=self.loop_count)


def _play_order(nd: HircNode) -> list[int]:
    """A random/sequence container's children in its playlist's order (a sequence plays them so)."""
    if nd.ranseq is None or not nd.ranseq.playlist:
        return nd.children
    kids = set(nd.children)
    order = [i for i, _w in nd.ranseq.playlist if i in kids]
    return order + [c for c in nd.children if c not in set(order)]


def _merge(parts: list[list[_Part]], pick: str) -> list[_Part]:
    """Children of a random/sequence container merged layer by layer: layer *k* of every child
    becomes one layer. The same media at the same gain is kept once; at another gain it is kept
    again. For PICK_SEQUENCE each child is one step (its variant indexes, in play order)."""
    width = max(len(p) for p in parts)
    merged = [_Part(pick=pick) for _ in range(width)]
    for k in range(width):
        index: dict[tuple[int, float], int] = {}
        steps: list[list[int]] = []
        for p in parts:
            if k >= len(p):
                continue
            step: list[int] = []
            for item in p[k].items:
                j = index.get(item)
                if j is None:
                    j = index[item] = len(merged[k].items)
                    merged[k].items.append(item)
                step.append(j)
            if p[k].steps:  # the child's own steps, re-indexed
                steps += [[step[j] for j in st] for st in p[k].steps]
            else:
                steps.append(step)
        if pick == PICK_SEQUENCE:
            merged[k].steps = steps
    return merged


class Hierarchy:
    """The HIRC objects of a set of banks, with children and switch maps."""

    def __init__(self, banks: list[Bank]):
        self.banks = {b.name: b for b in banks}
        self.nodes: dict[int, HircNode] = {}
        self.media_bank: dict[int, str] = {}
        for b in banks:
            for nd in b.nodes:
                self.nodes.setdefault(nd.id, nd)
            for mid in b.media:
                self.media_bank.setdefault(mid, b.name)
        kids: dict[int, list[int]] = {}
        for nd in self.nodes.values():
            if nd.parent and nd.parent in self.nodes:
                kids.setdefault(nd.parent, []).append(nd.id)
        for pid, ch in kids.items():
            ch.sort()
            parent = self.nodes[pid]
            parent.children = ch
            if parent.type == HIRC_SWITCH:
                self._read_switch(parent)
            elif parent.type == HIRC_RANSEQ:
                self._read_ranseq(parent)

    @staticmethod
    def _read_switch(nd: HircNode) -> None:
        # eGroupType u8, ulGroupID u32, ulDefaultSwitch u32, bIsContinuousValidation u8,
        # Children (u32 count + ids), ulNumSwitchGroups u32, packages (switch id, count, node ids)
        ch = nd.children
        pat = struct.pack("<I", len(ch)) + struct.pack(f"<{len(ch)}I", *ch)
        k = nd.body.find(pat)
        if k < 10:
            return
        nd.group_id = struct.unpack_from("<I", nd.body, k - 9)[0]
        nd.default_switch = struct.unpack_from("<I", nd.body, k - 5)[0]
        q = k + len(pat)
        groups = struct.unpack_from("<I", nd.body, q)[0]
        q += 4
        sw: dict[int, list[int]] = {}
        for _ in range(groups):
            sid, n = struct.unpack_from("<II", nd.body, q)
            q += 8
            for j in range(n):
                sw.setdefault(struct.unpack_from("<I", nd.body, q + 4 * j)[0], []).append(sid)
            q += 4 * n
        nd.switch_of_child = sw

    @staticmethod
    def _read_ranseq(nd: HircNode) -> None:
        # After NodeBaseParams: sLoopCount u16, sLoopModMin u16, sLoopModMax u16, fTransitionTime f32,
        # fTransitionTimeModMin f32, fTransitionTimeModMax f32, wAvoidRepeatCount u16, eTransitionMode u8,
        # eRandomMode u8, eMode u8, byBitVector u8, Children (u32 count + ids),
        # CAkPlayList (u16 count, (ulPlayID u32, weight s32) per item).
        ch = nd.children
        pat = struct.pack("<I", len(ch)) + struct.pack(f"<{len(ch)}I", *ch)
        k = nd.body.find(pat)
        if k < 24:
            return
        b = nd.body
        loop = struct.unpack_from("<H", b, k - 24)[0]
        t, tmin, tmax = struct.unpack_from("<fff", b, k - 18)
        avoid = struct.unpack_from("<H", b, k - 6)[0]
        q = k + len(pat)
        playlist: list[tuple[int, int]] = []
        if q + 2 <= len(b):
            n = struct.unpack_from("<H", b, q)[0]
            if q + 2 + 8 * n <= len(b):
                playlist = [struct.unpack_from("<Ii", b, q + 2 + 8 * i) for i in range(n)]
        nd.ranseq = RanSeqParams(
            mode=b[k - 2], continuous=bool(b[k - 1] & RANSEQ_BIT_CONTINUOUS), loop_count=loop,
            transition_mode=b[k - 4], transition_ms=round(t, 3),
            transition_mod_ms=(round(tmin, 3), round(tmax, 3)), random_mode=b[k - 3],
            avoid_repeat=avoid, using_weight=bool(b[k - 1] & RANSEQ_BIT_USING_WEIGHT),
            playlist=playlist,
        )

    def events(self) -> list[HircNode]:
        return [n for n in self.nodes.values() if n.type == HIRC_EVENT]

    def resolve(self, event: str | int, switches: dict[str, str] | None = None,
                names: dict[int, str] | None = None) -> ResolvedCue:
        """Resolve an event (name or id) to its layers of media ids."""
        eid = event if isinstance(event, int) else fnv1_32(event)
        ev = self.nodes.get(eid)
        if ev is None or ev.type != HIRC_EVENT:
            raise KeyError(f"event {event!r} ({eid}) is not in the loaded banks")
        want = {fnv1_32(g): fnv1_32(v) for g, v in (switches or {}).items()}
        names = names or {}
        path: list[str] = []
        state = {"approx": False, "muted": 0}

        def label(i: int) -> str:
            return names.get(i, f"#{i}")

        def walk(i: int, depth: int) -> list[_Part]:
            nd = self.nodes.get(i)
            if nd is None or depth > 24:
                return []
            if nd.type == HIRC_SOUND:
                if nd.plugin_id is not None and (nd.plugin_id & 0xF) == 2:
                    return []  # a generated source (0x650002 = Silence): no media
                if nd.source_id is None:
                    return []
                gain = self.chain_gain_db(nd.id)
                if gain <= MUTED_DB:
                    state["muted"] += 1
                    return []
                return [_Part(items=[(nd.source_id, gain)])]
            if nd.type in (HIRC_LAYER, HIRC_ACTOR_MIXER):
                out: list[_Part] = []
                for c in nd.children:
                    out += walk(c, depth + 1)
                return out
            if nd.type == HIRC_RANSEQ:
                return self._ranseq(nd, [walk(c, depth + 1) for c in _play_order(nd)], state)
            if nd.type == HIRC_SWITCH:
                sw = nd.switch_of_child or {}
                value = want.get(nd.group_id) if nd.group_id is not None else None
                pick = [c for c in nd.children if value is not None and value in sw.get(c, [])]
                if not pick and nd.default_switch:
                    value = nd.default_switch
                    pick = [c for c in nd.children if value in sw.get(c, [])]
                if not pick:
                    return []
                path.append(f"{label(nd.group_id or 0)}={label(value or 0)}")
                return walk(pick[0], depth + 1)
            return []

        parts: list[_Part] = []
        for aid in ev.action_ids:
            act = self.nodes.get(aid)
            if act is None or act.type != HIRC_ACTION or act.action_type != ACTION_PLAY:
                continue
            parts += walk(act.target, 0)
        return ResolvedCue(
            event=event if isinstance(event, str) else f"#{eid}",
            event_id=eid,
            layers=[p.layer() for p in parts if p.items],
            switch_path=path,
            approximate=state["approx"],
            muted_variants=state["muted"],
        )

    @staticmethod
    def _ranseq(nd: HircNode, kids: list[list[_Part]], state: dict) -> list[_Part]:
        """A random/sequence container's children (each a list of layers, in play order) as layers."""
        parts = [p for p in kids if p]
        if not parts:
            return []
        rs = nd.ranseq
        if rs is None:  # header not read (a child in another bank): every child a random pick
            state["approx"] = True
            return _merge(parts, PICK_RANDOM)
        steps = len(parts) * rs.loop_count
        if (rs.mode == RANSEQ_SEQUENCE and rs.continuous and rs.transition_mode == TRANSITION_TRIGGER_RATE
                and 0 < steps <= MAX_UNROLLED_STEPS):
            # Each step starts transition_ms after the one before: unrolled into delayed layers (exact).
            out: list[_Part] = []
            k = 0
            for _ in range(rs.loop_count):
                for p in parts:
                    for lay in p:
                        out.append(replace(
                            lay, delay_ms=round(lay.delay_ms + k * rs.transition_ms, 3),
                            delay_mod_ms=(round(lay.delay_mod_ms[0] + k * rs.transition_mod_ms[0], 3),
                                          round(lay.delay_mod_ms[1] + k * rs.transition_mod_ms[1], 3))))
                    k += 1
            return out
        pick = PICK_SEQUENCE if rs.mode == RANSEQ_SEQUENCE else PICK_RANDOM
        merged = _merge(parts, pick)
        own = [lay for p in parts for lay in p]
        if any(len(p) > 1 for p in parts):
            state["approx"] = True  # layered children: flattened layer by layer
        if rs.continuous:
            if not all(lay.plain() for lay in own):
                state["approx"] = True  # children's own play settings give way to the container's
            for lay in merged:
                lay.continuous = True
                lay.transition = rs.transition
                lay.transition_ms = rs.transition_ms
                lay.transition_mod_ms = rs.transition_mod_ms
                lay.loop_count = rs.loop_count
        elif not all(lay.plain() for lay in own):
            first = own[0]
            if len({lay.play_key() for lay in own}) == 1 and first.pick == PICK_RANDOM:
                # A step container over children that share one play setting keeps it (a pick of loops).
                for lay in merged:
                    lay.delay_ms, lay.delay_mod_ms = first.delay_ms, first.delay_mod_ms
                    lay.continuous, lay.transition = first.continuous, first.transition
                    lay.transition_ms, lay.transition_mod_ms = first.transition_ms, first.transition_mod_ms
                    lay.loop_count = first.loop_count
            else:
                state["approx"] = True
        return merged

    def chain_gain_db(self, node_id: int) -> float:
        """Volume + MakeUpGain summed from a node up through all its parents."""
        total = 0.0
        seen: set[int] = set()
        nd = self.nodes.get(node_id)
        while nd is not None and nd.id not in seen:
            seen.add(nd.id)
            total += nd.gain_db
            nd = self.nodes.get(nd.parent) if nd.parent else None
        return total

    def media(self, media_id: int) -> bytes | None:
        """The in-bank bytes of a media id, or None when it is not in a loaded bank."""
        bank = self.media_bank.get(media_id)
        return self.banks[bank].media_bytes(media_id) if bank else None

    def sound_stream_type(self, media_id: int) -> int | None:
        for nd in self.nodes.values():
            if nd.type == HIRC_SOUND and nd.source_id == media_id:
                return nd.stream_type
        return None


__all__ = [
    "ACTION_PLAY",
    "PICK_RANDOM",
    "PICK_SEQUENCE",
    "RanSeqParams",
    "TRANSITION_NAMES",
    "Bank",
    "BankFormatError",
    "Hierarchy",
    "HircNode",
    "Layer",
    "MUTED_DB",
    "ResolvedCue",
    "SUPPORTED_BANK_VERSIONS",
    "fnv1_32",
    "read_bank",
]

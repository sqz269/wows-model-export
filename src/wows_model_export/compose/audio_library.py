"""Build an audio set from the game's Wwise banks.

``build_audio_set`` reads a *set spec* (a JSON file, or the packaged
default ``battle_core``), pulls the named banks out of the VFS through the
toolkit, resolves every cue's event to layers of media
(:mod:`wows_model_export.read.wwise_bnk`), decodes each media file to a
16-bit PCM ``.wav`` with an external decoder (``vgmstream-cli``), measures
it, and writes::

    <workspace>/libraries/audio/<set>/
        manifest.json          the cues, their layers and variants, levels
        clips/<media id>.wav   one file per media id, shared by cues

Set spec (``wows-audio-set-spec/v1``)::

    {
      "schema": "wows-audio-set-spec/v1",
      "set": "battle_core",
      "quality": "Ultra",                  # banks/<quality>/
      "banks": ["logic_plane_all", "content_plane_all", ...],
      "cues": [
        {"key": "plane_engine/fighter",
         "event": "Play_Engine_Plane_FIGHTER",
         "switches": {"IsPlayer": "FALSE", "Plane_Movement": "FLYING"},
         "loop": true,
         "note": "..."}
      ]
    }

``event`` and the switch group/value names are hashed (FNV-1), so they
must be the game's own names. Each variant carries its decoded levels
(``peak_dbfs``, ``rms_dbfs``) and the game's static gain for it
(``gain_db``: Volume + MakeUpGain down the hierarchy); variants the game
mutes (``gain_db`` <= -90) are left out. A cue whose event is missing, or resolves
to no media, is reported and left out; the build still writes the rest.

Each layer carries how the game plays it (:class:`~wows_model_export.read.wwise_bnk.Layer`):
``delay_ms`` (+ ``delay_mod_ms``, a random offset range) after the cue's start;
``pick`` ``random`` or ``sequence`` (then ``steps``: variant indexes per step,
in play order, and the same flat as ``steps_flat`` + ``step_lengths``); ``play`` ``step`` (one variant per play) or ``continuous``
(then ``transition``, ``transition_ms``, ``transition_mod_ms``, ``loop_count``
with 0 = until stopped, and ``retrigger_ms`` for a trigger rate). A layer
whose loudest static gain is at or below ``RTPC_LIKELY_DB`` is marked
``likely_rtpc_driven``: the game raises it through an RTPC this reader does
not read, so its static gain says nothing about how loud it plays.

Each layer also carries what it hears from the game's own parameters
(:meth:`~wows_model_export.read.wwise_bnk.Hierarchy.sound_shape`): ``distance``
(the attenuation and the ``Distance`` RTPCs on volume: a cue's near and far
layers), ``distance_delay`` (``Distance`` on the initial delay),
``speed_pitch`` (``Squadron_Speed`` on pitch: the plane engines),
``engine_rpm`` / ``engine_rpm_pitch`` (``Engine_RPM`` on volume and pitch: the
ship engines and wakes, over -3000 full astern .. 3000 full ahead),
``sound_loop`` (the sound loops on its own) and ``crossfade`` (a layer
container's cross-fade on a game parameter no consumer drives yet, such as the
sinking cues' ``DEATH_TIME``: until one does, every cross-faded layer plays at
once); the manifest's ``shape`` says how. A sound held by a layer of a layer
container (the L battleship engine's RPM bands, the torpedo launch's near and
far layers) hears that layer's RTPCs and cross-fade too.

``clips`` maps each media id to the bytes it was decoded from (size and
SHA-1): a later build decodes a clip again when its source changed, so a
game update that keeps a media id but changes the sound is not missed.

The decoder is ``--decoder``, else ``WOWS_VGMSTREAM_CLI``, else
``vgmstream-cli`` on PATH.
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import operator
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from ..config import PipelineConfig
from ..errors import ConfigError
from ..read.wwise_bnk import (
    STREAM_PREFETCH,
    STREAM_STREAMED,
    BankFormatError,
    Hierarchy,
    Layer,
    fnv1_32,
    game_param_name,
    read_bank,
)
from ..toolkit import build as _build
from ..toolkit import vfs

SPEC_SCHEMA = "wows-audio-set-spec/v1"
MANIFEST_SCHEMA = "wows-audio-set/v1"
DEFAULT_SPEC = "battle_core"

# A layer this quiet at its static gain is brought up by an RTPC on a parameter the reader does not fold.
RTPC_LIKELY_DB = -60.0


@dataclass
class AudioSetResult:
    set_name: str
    set_dir: Path
    manifest_path: Path
    cues_written: int
    cues_failed: list[str]
    clips_decoded: int
    clips_reused: int
    clip_bytes: int
    warnings: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0


def load_spec(spec: str | Path | None) -> dict:
    """A spec from a path, or a packaged spec by name (default ``battle_core``)."""
    if spec is None:
        spec = DEFAULT_SPEC
    p = Path(spec)
    if p.suffix.lower() == ".json" and p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
    else:
        name = f"{spec}.json"
        res = resources.files("wows_model_export.compose").joinpath("audio_sets", name)
        if not res.is_file():
            raise ConfigError(f"audio set spec {spec!r}: no such file or packaged spec")
        data = json.loads(res.read_text(encoding="utf-8"))
    if data.get("schema") != SPEC_SCHEMA:
        raise ConfigError(f"audio set spec: schema {data.get('schema')!r}, expected {SPEC_SCHEMA!r}")
    for k in ("set", "banks", "cues"):
        if k not in data:
            raise ConfigError(f"audio set spec: missing {k!r}")
    keys = [c["key"] for c in data["cues"]]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        raise ConfigError(f"audio set spec: duplicate cue keys {dup}")
    return data


def find_decoder(decoder: str | Path | None = None) -> Path:
    for cand in (decoder, os.environ.get("WOWS_VGMSTREAM_CLI"),
                 shutil.which("vgmstream-cli"), shutil.which("vgmstream-cli.exe")):
        if cand and Path(cand).is_file():
            return Path(cand)
    raise ConfigError(
        "no audio decoder: pass --decoder, set WOWS_VGMSTREAM_CLI, or put vgmstream-cli "
        "on PATH (https://github.com/vgmstream/vgmstream/releases)")


def _bank_cache(cfg: PipelineConfig) -> Path:
    cache = cfg.cache_dir or (Path(cfg.workspace) / ".cache")
    build = _build.current_build(cfg)
    return Path(cache) / "audio_banks" / str(build or "unknown")


def _extract(paths: list[str], out_dir: Path, cfg: PipelineConfig) -> None:
    missing = [p for p in paths if not (out_dir / p.lstrip("/")).is_file()]
    if missing:
        vfs.extract(missing, out_dir, config=cfg, record_deps=False)


_COMMON_SWITCH_NAMES = ("TRUE", "FALSE", "ON", "Off", "Default", "None")


def _switch_names(cue: dict) -> dict[int, str]:
    """Names for a cue's switch path: the groups and values it asks for, plus the
    usual values of a default switch."""
    names = {fnv1_32(n): n for n in _COMMON_SWITCH_NAMES}
    for g, v in (cue.get("switches") or {}).items():
        names[fnv1_32(g)] = g
        names[fnv1_32(v)] = v
    return names


def _measure(wav_path: Path) -> dict:
    with wave.open(str(wav_path), "rb") as w:
        ch, rate, width, frames = w.getnchannels(), w.getframerate(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(frames)
    out = {"channels": ch, "rate": rate, "seconds": round(frames / rate, 4) if rate else 0.0}
    if width != 2 or not raw:
        return out
    a = array.array("h")
    a.frombytes(raw)
    if sys.byteorder != "little":
        a.byteswap()
    peak = max(max(a), -min(a)) if len(a) else 0
    rms = math.sqrt(sum(map(operator.mul, a, a)) / len(a)) if len(a) else 0.0
    out["peak_dbfs"] = round(20 * math.log10(peak / 32768.0), 2) if peak else -120.0
    out["rms_dbfs"] = round(20 * math.log10(rms / 32768.0), 2) if rms > 0 else -120.0
    return out


def _layer_entry(layer: Layer, levels: dict[int, dict], h: Hierarchy | None = None) -> dict | None:
    """One manifest layer: its decodable variants, how the game plays it and what it hears from the game's
    parameters (``h``: the distance, delay and speed curves, the sound's own loop; None when no variant decoded)."""
    keep = [k for k, m in enumerate(layer.variants) if m in levels]
    if not keep:
        return None
    variants = [{"media_id": layer.variants[k], "file": f"clips/{layer.variants[k]}.wav",
                 "gain_db": layer.gains_db[k], **levels[layer.variants[k]]} for k in keep]
    entry: dict = {"delay_ms": layer.delay_ms}
    if any(layer.delay_mod_ms):
        entry["delay_mod_ms"] = list(layer.delay_mod_ms)
    entry["pick"] = layer.pick
    if layer.steps is not None:
        new_index = {old: new for new, old in enumerate(keep)}
        steps = [[new_index[j] for j in st if j in new_index] for st in layer.steps]
        entry["steps"] = [st for st in steps if st]
        # The same steps flat (a consumer whose JSON reader takes no nested lists): the variant indexes in step order,
        # and each step's count of them.
        entry["steps_flat"] = [j for st in entry["steps"] for j in st]
        entry["step_lengths"] = [len(st) for st in entry["steps"]]
    entry["play"] = "continuous" if layer.continuous else "step"
    if layer.continuous:
        entry["transition"] = layer.transition
        entry["transition_ms"] = layer.transition_ms
        if any(layer.transition_mod_ms):
            entry["transition_mod_ms"] = list(layer.transition_mod_ms)
        entry["loop_count"] = layer.loop_count
        if layer.retrigger_ms is not None:
            entry["retrigger_ms"] = layer.retrigger_ms
    if max(v["gain_db"] for v in variants) <= RTPC_LIKELY_DB:
        entry["likely_rtpc_driven"] = True
    if h is not None and layer.sound_nodes:
        nodes = [layer.sound_nodes[k] for k in keep if k < len(layer.sound_nodes) and layer.sound_nodes[k]]
        shapes = [h.sound_shape(n) for n in nodes]
        if shapes:
            shape = shapes[0]
            if shape.distance_db:
                entry["distance"] = {"bw": [x for x, _ in shape.distance_db],
                                     "db": [y for _, y in shape.distance_db]}
            if shape.distance_delay_s and any(abs(y) > 1e-3 for _, y in shape.distance_delay_s):
                entry["distance_delay"] = {"bw": [x for x, _ in shape.distance_delay_s],
                                           "s": [y for _, y in shape.distance_delay_s]}
            if shape.speed_pitch_cents:
                entry["speed_pitch"] = {"knots": [x for x, _ in shape.speed_pitch_cents],
                                        "cents": [y for _, y in shape.speed_pitch_cents]}
            if shape.rpm_db:
                entry["engine_rpm"] = {"rpm": [x for x, _ in shape.rpm_db], "db": [y for _, y in shape.rpm_db]}
            if shape.rpm_pitch_cents and any(abs(y) > 1e-3 for _, y in shape.rpm_pitch_cents):
                entry["engine_rpm_pitch"] = {"rpm": [x for x, _ in shape.rpm_pitch_cents],
                                             "cents": [y for _, y in shape.rpm_pitch_cents]}
            if shape.loop:
                entry["sound_loop"] = True
            if shape.crossfades:
                entry["crossfade"] = [{"param": game_param_name(param), "param_id": param,
                                       "x": [x for x, _ in pts], "db": [y for _, y in pts]}
                                      for param, pts in shape.crossfades if pts]
            if any(s != shape for s in shapes[1:]):
                entry["shape_varies"] = True
    entry["variants"] = variants
    return entry


def build_audio_set(
    *,
    spec: str | Path | None = None,
    workspace: Path | None = None,
    config: PipelineConfig | None = None,
    decoder: str | Path | None = None,
    rebuild: bool = False,
    log=print,
) -> AudioSetResult:
    t0 = time.monotonic()
    cfg = config or PipelineConfig.load()
    ws = Path(workspace or cfg.workspace)
    data = load_spec(spec)
    dec = find_decoder(decoder)
    quality = data.get("quality", "Ultra")
    set_dir = ws / "libraries" / "audio" / data["set"]
    clips_dir = set_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []

    cache = _bank_cache(cfg)
    bank_paths = [f"/banks/{quality}/{b}.bnk" for b in data["banks"]]
    log(f"audio: banks {len(bank_paths)} -> {cache}")
    _extract(bank_paths, cache, cfg)
    banks = []
    for p in bank_paths:
        f = cache / p.lstrip("/")
        if not f.is_file():
            raise ConfigError(f"audio: bank {p} is not in the VFS of build {_build.current_build(cfg)}")
        try:
            banks.append(read_bank(f))
        except BankFormatError as e:
            raise ConfigError(f"audio: {e}") from e
    h = Hierarchy(banks)

    resolved = []
    failed: list[str] = []
    for cue in data["cues"]:
        try:
            r = h.resolve(cue["event"], cue.get("switches"), names=_switch_names(cue))
        except KeyError as e:
            failed.append(cue["key"])
            warnings.append(f"{cue['key']}: {e}")
            continue
        if not r.layers:
            failed.append(cue["key"])
            warnings.append(f"{cue['key']}: {cue['event']} resolves to no media")
            continue
        resolved.append((cue, r))

    # Media: in a loaded bank (stream type 0), else the streamed folder.
    media_ids = sorted({m for _, r in resolved for layer in r.layers for m in layer.variants})
    streamed = [m for m in media_ids
                if h.media(m) is None or h.sound_stream_type(m) in (STREAM_PREFETCH, STREAM_STREAMED)]
    if streamed:
        _extract([f"/banks/streamed/{m}.wem" for m in streamed], cache, cfg)

    # A clip is reused only when the bytes it was decoded from are the same (the last manifest's
    # "clips"): the clips folder is not per build, the bank cache is.
    manifest_path = set_dir / "manifest.json"
    before: dict[str, dict] = {}
    if manifest_path.is_file():
        try:
            before = json.loads(manifest_path.read_text(encoding="utf-8")).get("clips") or {}
        except (OSError, ValueError):
            before = {}
    decoded = reused = 0
    levels: dict[int, dict] = {}
    sources: dict[str, dict] = {}
    missing: set[int] = set()
    with tempfile.TemporaryDirectory(prefix="wows_audio_") as tmp:
        for m in media_ids:
            wav = clips_dir / f"{m}.wav"
            src = cache / "banks" / "streamed" / f"{m}.wem"
            if m in streamed and src.is_file():
                blob = src.read_bytes()
            else:
                blob = h.media(m)
                if blob is None:
                    missing.add(m)
                    continue
                src = Path(tmp) / f"{m}.wem"
                src.write_bytes(blob)
            origin = {"source_bytes": len(blob), "source_sha1": hashlib.sha1(blob).hexdigest()}
            if wav.is_file() and not rebuild and before.get(str(m)) == origin:
                reused += 1
            else:
                proc = subprocess.run([str(dec), "-o", str(wav), str(src)],
                                      capture_output=True, text=True)
                if proc.returncode != 0 or not wav.is_file():
                    missing.add(m)
                    warnings.append(f"media {m}: decoder failed: {proc.stderr.strip()[:200]}")
                    continue
                decoded += 1
            levels[m] = _measure(wav)
            sources[str(m)] = origin
    if missing:
        warnings.append(f"{len(missing)} media id(s) not found or not decoded: "
                        f"{sorted(missing)[:12]}{' ...' if len(missing) > 12 else ''}")

    cues_out = []
    for cue, r in resolved:
        layers = []
        for layer in r.layers:
            entry = _layer_entry(layer, levels, h)
            if entry is not None:
                layers.append(entry)
        if not layers:
            failed.append(cue["key"])
            warnings.append(f"{cue['key']}: no decodable media")
            continue
        cues_out.append({
            "key": cue["key"],
            "event": cue["event"],
            "event_id": r.event_id,
            "switches": cue.get("switches", {}),
            "switch_path": r.switch_path,
            "approximate": r.approximate,
            "muted_variants": r.muted_variants,
            "loop": bool(cue.get("loop", False)),
            "note": cue.get("note", ""),
            "layers": layers,
        })

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "set": data["set"],
        "source": {
            "game_build": _build.current_build(cfg),
            "quality": quality,
            "banks": data["banks"],
            "bank_version": banks[0].version if banks else None,
            "decoder": dec.name,
        },
        "format": {"container": "wav", "sample_format": "pcm_s16le"},
        "levels": ("peak_dbfs / rms_dbfs: the decoded file; gain_db: the game's static "
                   "Volume + MakeUpGain summed from the sound up its hierarchy (no buses or "
                   "states); variants at or below MUTED_DB are left out; a layer "
                   f"whose loudest gain_db is at or below {RTPC_LIKELY_DB:g} is likely_rtpc_driven"),
        "shape": ("per layer, from its first variant's sound and that sound's parents: distance "
                  "{bw, db}: the nearest attenuation's dry volume plus the game's Distance RTPCs on "
                  "volume and make-up gain (the level the layer plays at that distance in BW, on top "
                  "of gain_db; past the last point the last value holds); distance_delay {bw, s}: "
                  "Distance RTPCs on the initial delay (the layer starts that much later); "
                  "speed_pitch {knots, cents}: Squadron_Speed RTPCs on pitch; engine_rpm {rpm, db} and "
                  "engine_rpm_pitch {rpm, cents}: Engine_RPM RTPCs on volume and make-up gain, and on "
                  "pitch (the engine RPM: -3000 full astern .. 3000 full ahead); sound_loop: the sound "
                  "loops on its own; crossfade [{param, param_id, x, db}]: a layer container's "
                  "cross-fade on a game parameter no consumer drives (DEATH_TIME: seconds since the "
                  "ship died), the layer's level over it; a sound under a layer of a layer container "
                  "hears that layer's RTPCs, and its cross-fade on Distance or Engine_RPM is folded "
                  "into distance or engine_rpm; shape_varies: the layer's variants do not share one shape (the "
                  "first one's is given); linear between points"),
        "layers": ("every layer starts delay_ms (+ a random offset in delay_mod_ms) after the cue "
                   "starts; pick random: one variant at random, sequence: the steps in order (one "
                   "variant of each; steps, and flat as steps_flat + step_lengths); play step: one variant per play, continuous: the next variant "
                   "follows per transition (trigger_rate: retrigger_ms after the last one started; "
                   "xfade_amp/xfade_power: cross-faded over transition_ms; delay: transition_ms "
                   "after it ended; none/sample_accurate: when it ends), loop_count passes "
                   "(0 = until the cue stops)"),
        "cues": cues_out,
        "failed": failed,
        "clips": {k: sources[k] for k in sorted(sources, key=int)},
    }
    # Clips no cue names any more (a spec or game change) are removed.
    keep = {v["media_id"] for c in cues_out for layer in c["layers"] for v in layer["variants"]}
    pruned = 0
    for wav in clips_dir.glob("*.wav"):
        if wav.stem.isdigit() and int(wav.stem) not in keep:
            wav.unlink()
            pruned += 1
    if pruned:
        log(f"audio: removed {pruned} clip(s) no cue uses")

    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    clip_bytes = sum(p.stat().st_size for p in clips_dir.glob("*.wav"))
    return AudioSetResult(
        set_name=data["set"], set_dir=set_dir, manifest_path=manifest_path,
        cues_written=len(cues_out), cues_failed=failed, clips_decoded=decoded,
        clips_reused=reused, clip_bytes=clip_bytes, warnings=warnings,
        elapsed_s=time.monotonic() - t0,
    )


__all__ = ["AudioSetResult", "build_audio_set", "find_decoder", "load_spec",
           "MANIFEST_SCHEMA", "RTPC_LIKELY_DB", "SPEC_SCHEMA", "DEFAULT_SPEC"]

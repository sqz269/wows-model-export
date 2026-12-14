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

The decoder is ``--decoder``, else ``WOWS_VGMSTREAM_CLI``, else
``vgmstream-cli`` on PATH.
"""

from __future__ import annotations

import array
import json
import math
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
    fnv1_32,
    read_bank,
)
from ..toolkit import build as _build
from ..toolkit import vfs

SPEC_SCHEMA = "wows-audio-set-spec/v1"
MANIFEST_SCHEMA = "wows-audio-set/v1"
DEFAULT_SPEC = "battle_core"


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
    rms = math.sqrt(math.sumprod(a, a) / len(a)) if len(a) else 0.0
    out["peak_dbfs"] = round(20 * math.log10(peak / 32768.0), 2) if peak else -120.0
    out["rms_dbfs"] = round(20 * math.log10(rms / 32768.0), 2) if rms > 0 else -120.0
    return out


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

    decoded = reused = 0
    levels: dict[int, dict] = {}
    missing: set[int] = set()
    with tempfile.TemporaryDirectory(prefix="wows_audio_") as tmp:
        for m in media_ids:
            wav = clips_dir / f"{m}.wav"
            if wav.is_file() and not rebuild:
                reused += 1
            else:
                src = cache / "banks" / "streamed" / f"{m}.wem"
                if m not in streamed or not src.is_file():
                    blob = h.media(m)
                    if blob is None:
                        missing.add(m)
                        continue
                    src = Path(tmp) / f"{m}.wem"
                    src.write_bytes(blob)
                proc = subprocess.run([str(dec), "-o", str(wav), str(src)],
                                      capture_output=True, text=True)
                if proc.returncode != 0 or not wav.is_file():
                    missing.add(m)
                    warnings.append(f"media {m}: decoder failed: {proc.stderr.strip()[:200]}")
                    continue
                decoded += 1
            levels[m] = _measure(wav)
    if missing:
        warnings.append(f"{len(missing)} media id(s) not found or not decoded: "
                        f"{sorted(missing)[:12]}{' ...' if len(missing) > 12 else ''}")

    cues_out = []
    for cue, r in resolved:
        layers = []
        for layer in r.layers:
            variants = [{"media_id": m, "file": f"clips/{m}.wav", "gain_db": g, **levels[m]}
                        for m, g in zip(layer.variants, layer.gains_db, strict=True) if m in levels]
            if variants:
                layers.append({"variants": variants})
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
                   "Volume + MakeUpGain summed from the sound up its hierarchy (no buses, "
                   "RTPCs or attenuation); variants at or below MUTED_DB are left out"),
        "cues": cues_out,
        "failed": failed,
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

    manifest_path = set_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    clip_bytes = sum(p.stat().st_size for p in clips_dir.glob("*.wav"))
    return AudioSetResult(
        set_name=data["set"], set_dir=set_dir, manifest_path=manifest_path,
        cues_written=len(cues_out), cues_failed=failed, clips_decoded=decoded,
        clips_reused=reused, clip_bytes=clip_bytes, warnings=warnings,
        elapsed_s=time.monotonic() - t0,
    )


__all__ = ["AudioSetResult", "build_audio_set", "find_decoder", "load_spec",
           "MANIFEST_SCHEMA", "SPEC_SCHEMA", "DEFAULT_SPEC"]

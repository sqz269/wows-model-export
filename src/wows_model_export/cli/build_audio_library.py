"""CLI wrapper for :func:`wows_model_export.compose.audio_library.build_audio_set`.

Build an audio set from the game's Wwise banks. Argv shape::

    wows-build-audio-library [--spec NAME_OR_JSON] [--decoder PATH]
        [--rebuild] [--dry-run] [--list-events BANK ...]
        [common flags ...]

``--spec`` names a packaged set (default ``battle_core``) or a spec JSON
file (see :mod:`wows_model_export.compose.audio_library`). The set lands
in ``<workspace>/libraries/audio/<set>/`` (``manifest.json`` +
``clips/<media id>.wav``); ``wows-publish --domains audio`` copies it to a
consumer target.

``--dry-run`` resolves every cue and prints its layers (variant count, ``@<delay>ms`` for a
delayed layer, ``~<transition>`` for a continuous one) and media counts
without decoding. ``--list-events`` prints the events of the named logic
banks with the cue keys that use them (ids for events no spec names).
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from ..compose.audio_library import _bank_cache, _extract, _switch_names, build_audio_set, load_spec
from ..errors import ConfigError, ToolkitError
from ..read.wwise_bnk import Hierarchy, fnv1_32, read_bank
from ._args import (
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    EXIT_STEP_ERROR,
    EXIT_UNEXPECTED,
    add_common_args,
    resolve_config,
)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="wows-build-audio-library",
        description="Build an audio set (libraries/audio/<set>) from the game's Wwise banks.",
    )
    ap.add_argument("--spec", default=None,
                    help="Packaged set name (default battle_core) or a spec JSON path.")
    ap.add_argument("--decoder", type=Path, default=None,
                    help="vgmstream-cli path (else WOWS_VGMSTREAM_CLI, else PATH).")
    ap.add_argument("--rebuild", action="store_true", help="Decode every clip again.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Resolve the cues and print them; decode nothing.")
    ap.add_argument("--list-events", nargs="*", metavar="BANK", default=None,
                    help="Print the events of these logic banks (default: the spec's).")
    add_common_args(ap)
    return ap


def _load_hierarchy(spec: dict, cfg) -> Hierarchy:
    quality = spec.get("quality", "Ultra")
    cache = _bank_cache(cfg)
    paths = [f"/banks/{quality}/{b}.bnk" for b in spec["banks"]]
    _extract(paths, cache, cfg)
    return Hierarchy([read_bank(cache / p.lstrip("/")) for p in paths])


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        cfg = resolve_config(args)
        spec = load_spec(args.spec)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    try:
        if args.dry_run or args.list_events is not None:
            if args.list_events:
                spec = {**spec, "banks": list(dict.fromkeys([*spec["banks"], *args.list_events]))}
            h = _load_hierarchy(spec, cfg)
            if args.list_events is not None:
                banks = args.list_events or [b for b in spec["banks"] if b.startswith("logic_")]
                used: dict[int, list[str]] = {}
                for c in spec["cues"]:
                    used.setdefault(fnv1_32(c["event"]), []).append(c["key"])
                for ev in sorted(h.events(), key=lambda n: (n.bank, n.id)):
                    if ev.bank.removesuffix(".bnk") in banks:
                        print(f"{ev.bank}\t{ev.id}\t{','.join(used.get(ev.id, []))}")
                return EXIT_OK
            total = set()
            bad = 0
            for c in spec["cues"]:
                try:
                    r = h.resolve(c["event"], c.get("switches"), names=_switch_names(c))
                except KeyError as e:
                    print(f"{c['key']}: MISSING {e}")
                    bad += 1
                    continue
                media = {m for layer in r.layers for m in layer.variants}
                total |= media
                shape = "+".join(
                    f"{len(layer.variants)}"
                    + (f"@{layer.delay_ms:g}ms" if layer.delay_ms else "")
                    + (f"~{layer.transition}" if layer.continuous else "")
                    for layer in r.layers)
                flag = " approx" if r.approximate else ""
                print(f"{c['key']}: layers {shape or 'none'} media {len(media)}{flag}  "
                      f"[{'; '.join(r.switch_path)}]")
                bad += 0 if r.layers else 1
            print(f"{len(spec['cues'])} cue(s), {bad} without media, {len(total)} media id(s)")
            return EXIT_OK if not bad else EXIT_STEP_ERROR

        result = build_audio_set(spec=args.spec, config=cfg, decoder=args.decoder,
                                 rebuild=args.rebuild,
                                 log=(lambda *_a, **_k: None) if args.quiet else print)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except ToolkitError as e:
        print(f"toolkit error: {e}", file=sys.stderr)
        return EXIT_STEP_ERROR
    except Exception:
        traceback.print_exc()
        return EXIT_UNEXPECTED

    for w in result.warnings:
        print(f"  warn: {w}", file=sys.stderr)
    print(f"{result.manifest_path}: {result.cues_written} cue(s), {len(result.cues_failed)} failed, "
          f"clips decoded={result.clips_decoded} reused={result.clips_reused} "
          f"{result.clip_bytes / 1e6:.1f} MB, {result.elapsed_s:.1f} s", file=sys.stderr)
    return EXIT_OK if not result.cues_failed else EXIT_STEP_ERROR


if __name__ == "__main__":
    sys.exit(main())

"""Public types for the pipeline API.

This module is the *contract* between the pipeline and its consumers.
Two kinds of types live here:

1. **Process types** — `StepEvent`, the result dataclasses each composer
   returns, the `OnEvent` callback alias. These describe how callers
   interact with running operations.

2. **Stats types** — small structured payloads emitted as parts of
   composer results (e.g. `AttachmentResolveStats`, `PublishCounts`).
   Kept here rather than buried inside layer modules so consumers can
   import them from one place.

Schema types (the shape of sidecar / library / attached-accessories
JSON on disk) are intentionally **not** in this module. They belong with
the readers that parse them — `wows_model_export.read.sidecar` etc. —
so the schema and the parser evolve together.

All result types are `frozen=True` so consumers can rely on stable
identity, and unknown extras get rejected at construction time rather
than silently absorbed. Path fields are real `Path` objects, never
`str`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

# Re-export PipelineConfig so consumers have one canonical import path:
# `from wows_model_export.types import PipelineConfig`.
from .config import PipelineConfig

# ---------------------------------------------------------------------------
# Step events
# ---------------------------------------------------------------------------

StepState = Literal["started", "progress", "completed", "failed", "skipped"]


@dataclass(frozen=True)
class StepEvent:
    """One progress notification from a composer.

    Composers emit events at step boundaries (`started` / `completed` /
    `failed` / `skipped`) and optionally during long-running steps
    (`progress`). A no-op `on_event=None` skips emission entirely.

    Fields:
        step        Canonical step name (e.g. ``"export_hull"``,
                    ``"scaffold"``, ``"build_accessory_library"``).
                    Stable across versions — consumers can branch on it.
        state       One of `started` / `progress` / `completed` /
                    `failed` / `skipped`. `failed` always precedes the
                    composer raising `StepError`.
        detail      Free-text human summary. Don't parse this; use
                    ``data`` for structured payload.
        elapsed_ms  Wall time since the composer started, in ms.
        step_ms     Wall time since *this step* started; `None` for
                    `started` events (no prior reference).
        data        Optional structured payload — counts, warnings,
                    interim file paths. Step-specific; documented per
                    composer.
    """

    step:        str
    state:       StepState
    detail:      str = ""
    elapsed_ms:  float = 0.0
    step_ms:     float | None = None
    data:        dict | None = None


# Callback signature for composers. Sync only — async consumers wrap by
# pushing events through a queue; see `migration/PIPELINE_API.md`
# §"Why callbacks, not async generators".
OnEvent = Callable[[StepEvent], None]


# ---------------------------------------------------------------------------
# Toolkit results (Layer 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolkitResult:
    """Outcome of one `wows_model_export.toolkit.*` subprocess call.

    `output_paths` contains every file the toolkit wrote on this call —
    a single GLB for `export_ship`, the (glb, dds-dir) tuple for
    `export_model --raw-dds-dir`, etc. `stderr` is captured even on
    success (the toolkit prints diagnostics there); consumers can
    surface or discard it. `stdout` is captured for the same reason —
    some subcommands (`swizzle-dir`) print their summary line to
    stdout, and callers that parse it need to scan both streams.

    `data` is an optional structured payload for subcommands that emit
    parseable summary information beyond a file write — `swizzle_dir`
    fills it with `{"processed": N, "siblings_written": M}` for
    example. Most subcommands leave it `None`.
    """

    output_paths: tuple[Path, ...]
    stderr:       str
    elapsed_ms:   float
    data:         dict | None = None
    stdout:       str = ""


# ---------------------------------------------------------------------------
# Composer results (Layer 4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScaffoldResult:
    """Outcome of `compose.scaffold_ship`.

    See `tools/ship/scaffold_ship.py::scaffold` for the operation each
    field corresponds to. Optional paths are `None` when the
    corresponding step was skipped (`--skip-export`, `--skip-armor`, …).
    """

    ship_id:                 str
    workspace_dir:           Path
    hull_glb:                Path | None
    placements_json:         Path | None
    skel_ext_json:           Path | None
    material_mappings_json:  Path | None
    armor_json:              Path | None
    ammo_json:               Path | None
    sidecar_path:            Path | None
    textures_dds_dir:        Path | None
    variant_routed:          bool = False
    variant_permoflage:      str | None = None
    warnings:                tuple[str, ...] = ()
    step_timings_ms:         dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class IngestResult:
    """Outcome of `compose.ingest_ship` — the top-level per-ship op.

    Wraps a `ScaffoldResult` (the sidecar + GLB write) plus the followup
    passes (skel_ext resolve, accessory-library refresh, optional
    publish). `library_refreshed` is `True` when the post-ingest
    accessory-library rebuild ran.
    """

    ship_id:                  str
    label:                    str
    workspace_dir:            Path
    scaffold:                 ScaffoldResult
    accessories_json_path:    Path | None
    library_refreshed:        bool = False
    published_to:             Path | None = None
    warnings:                 tuple[str, ...] = ()
    step_timings_ms:          dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AttachmentResolveStats:
    """Per-asset diagnostics from `resolve.attached_accessories`.

    Mirrors the existing `ResolveStats` in
    `tools/ship/asset_attachments_resolve.py` so the lift is a
    straight rename. Documented here so the type is part of the public
    surface, not a layer-2 internal.
    """

    candidates_total:                  int = 0
    candidates_in_kept_records:        int = 0
    unresolved_p0_hashes:              int = 0
    filtered_skinned:                  int = 0
    attachments_live:                  int = 0
    attachments_dead:                  int = 0
    distinct_assets:                   int = 0
    convention_b_external_y_conjugate: int = 0
    convention_b_host_space_children:  int = 0


@dataclass(frozen=True)
class AccessoryLibraryResult:
    """Outcome of `compose.build_accessory_library`.

    `assets_built` is the count of unique `asset_id`s that got a fresh
    GLB + DDS mip chain in this run. `attachment_stats` maps `asset_id`
    → `AttachmentResolveStats` for every asset whose
    `<asset>.attached_accessories.json` was (re)written.
    """

    library_root:        Path
    assets_built:        int
    assets_audited:      int
    warnings:            tuple[str, ...] = ()
    attachment_stats:    dict[str, AttachmentResolveStats] = field(default_factory=dict)
    step_timings_ms:     dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class NormalizeStats:
    """Per-pass counters from `resolve.rig_normalize_bones.normalize`.

    Returned alongside the rewritten BIN payload. ``joints`` is the
    total joint count discovered across every skin; ``joints_normalised``
    is how many had a non-identity rest rotation collapsed to identity;
    ``non_joints_propagated`` is how many non-joint helper nodes
    absorbed the rotation difference into their own local transform.
    ``skins_updated`` is the number of skins whose inverseBindMatrices
    accessor was rewritten.
    """

    joints:                  int = 0
    joints_normalised:       int = 0
    non_joints_propagated:   int = 0
    skins_updated:           int = 0


@dataclass(frozen=True)
class TurretRigResult:
    """Outcome of `compose.turret_autorig.autorig_asset`.

    `rig_pivots_path` is the on-disk JSON the downstream rigger
    consumes. `rig_kind` distinguishes a full turret rig (yaw + elev +
    per-barrel rollback + muzzles) from an AA mount (muzzle hardpoints
    only — yaw/elev are parent-driven) or a minimal asset that lacks
    any of the standard rig bones. `auto_flipped` flags the geometric
    validator having post-applied a Ry(180°) correction when the
    library mesh confirmed it.
    """

    asset_id:        str
    rig_pivots_path: Path
    rig_kind:        Literal["turret", "aa_mount", "minimal"]
    barrel_count:    int = 0
    shared_elev:     bool = True
    auto_flipped:    bool = False
    warnings:        tuple[str, ...] = ()


@dataclass(frozen=True)
class SkinPackResult:
    """Outcome of `compose.ingest_skin_pack`.

    A skin pack is either a loose-mod folder (per-asset DDS overrides
    living in `res_mods/`) or a VFS-variant slice (e.g. an Azur Lane
    permoflage's textures). The result tells the caller which sidecar
    got the new `skins[]` entry and whether the loose-mod path triggered
    a swizzle pass.
    """

    ship_id:        str
    sidecar_path:   Path
    skin_id:        str
    source:         Literal["loose_mod", "vfs_variant"]
    swizzled:       bool = False
    warnings:       tuple[str, ...] = ()


@dataclass(frozen=True)
class PublishCounts:
    """Per-domain counts for one `compose.publish` run."""

    copied:   int = 0
    skipped:  int = 0  # up-to-date by mtime+size
    deleted:  int = 0


@dataclass(frozen=True)
class PublishResult:
    """Outcome of `compose.publish`.

    Generic publisher — `target_dir` is the consumer-side destination
    (configurable). The per-domain counts let the caller assert e.g.
    "exactly one ship refreshed, library untouched."
    """

    target_dir:   Path
    ships:        PublishCounts = PublishCounts()
    library:      PublishCounts = PublishCounts()
    projectiles:  PublishCounts = PublishCounts()
    aircraft:     PublishCounts = PublishCounts()
    audio:        PublishCounts = PublishCounts()
    decals:       PublishCounts = PublishCounts()
    environment:  PublishCounts = PublishCounts()
    maps:         PublishCounts = PublishCounts()
    shared_textures: PublishCounts = PublishCounts()
    warnings:     tuple[str, ...] = ()


@dataclass(frozen=True)
class SnapshotResult:
    """Outcome of `compose.snapshot` (was `tools/extract/snapshot.py`).

    Materialises the picker payload the webview's Extract page reads.
    `vehicles_count` and `permoflages_count` mirror the size of the two
    arrays inside the JSON; useful as a smoke check.
    """

    output_path:         Path
    vehicles_count:      int
    permoflages_count:   int
    cache_refreshed:     bool = False


@dataclass(frozen=True)
class ProjectileLibraryResult:
    """Outcome of `compose.build_projectile_library`.

    The fleet-wide projectile builder walks every ``typeinfo.type ==
    "Projectile"`` entry in the VFS manifest and emits a per-projectile
    GLB + DDS mip chain under ``library_root``. ``projectiles_built`` is
    the count of GLBs freshly written this run; ``projectiles_audited``
    is the total number of unique projectile asset_ids discovered (built
    or skipped because already on disk).
    """

    library_root:        Path
    projectiles_built:   int
    projectiles_audited: int
    warnings:            tuple[str, ...] = ()
    step_timings_ms:     dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AircraftLibraryResult:
    """Outcome of `compose.build_aircraft_library`.

    ``aircraft_built`` counts the airframes exported this run;
    ``aircraft_indexed`` the entries of the written index (this run's and
    earlier ones on disk); ``aircraft_available`` the aircraft model
    folders with a geometry in the VFS.
    """

    library_root:        Path
    aircraft_built:      int
    aircraft_indexed:    int
    aircraft_available:  int
    warnings:            tuple[str, ...] = ()
    step_timings_ms:     dict[str, float] = field(default_factory=dict)
    stats_entries:       int | None = None


@dataclass(frozen=True)
class AircraftStatsResult:
    """Outcome of `compose.aircraft_stats.build_aircraft_stats`.

    ``airframes`` counts the library airframes in the written
    ``stats.json``; ``entries`` the GameParams aircraft entries (stats
    blocks) over them.
    """

    stats_path:          Path
    airframes:           int
    entries:             int
    warnings:            tuple[str, ...] = ()
    step_timings_ms:     dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class DecalLibraryResult:
    """Outcome of `compose.build_decal_library`.

    Mirrors the WG ``dyndecals/`` directory into the curated subset
    under ``library_root`` with a ``manifest.json`` describing the
    prototype layout (SHOT / GROUND / FIRE / HEAT classification, U-flip,
    technique, influence). ``decals_copied`` counts files whose mtime +
    size changed; ``decals_skipped`` counts files already up to date.
    """

    library_root:    Path
    decals_copied:   int
    decals_skipped:  int
    manifest_path:   Path
    warnings:        tuple[str, ...] = ()
    step_timings_ms: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AmmoProfilesResult:
    """Outcome of `compose.build_ammo_profiles`.

    Emits ``<library_root>/ammo_profiles.json`` — one entry per
    Projectile entity with its species, ammo type, asset_id link, and
    visual + effects blocks pulled from GameParams. ``profiles_count``
    matches the ``profile_count`` field inside the JSON, useful as a
    smoke check.
    """

    output_path:     Path
    profiles_count:  int
    warnings:        tuple[str, ...] = ()
    step_timings_ms: dict[str, float] = field(default_factory=dict)


__all__ = [
    # Process types
    "StepEvent",
    "StepState",
    "OnEvent",
    # Results
    "ToolkitResult",
    "ScaffoldResult",
    "IngestResult",
    "AttachmentResolveStats",
    "AccessoryLibraryResult",
    "NormalizeStats",
    "TurretRigResult",
    "SkinPackResult",
    "PublishCounts",
    "PublishResult",
    "SnapshotResult",
    "ProjectileLibraryResult",
    "AircraftLibraryResult",
    "AircraftStatsResult",
    "DecalLibraryResult",
    "AmmoProfilesResult",
    # Config (re-exported from .config)
    "PipelineConfig",
]

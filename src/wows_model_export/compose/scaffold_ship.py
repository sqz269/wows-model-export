"""Compose `scaffold_ship` — one-shot ship working-directory scaffolder.

Lifted from ``tools/ship/scaffold_ship.py`` on the I:-side warships repo.
This is the Layer 4 orchestrator that bundles the RUNBOOK §1 steps into a
single callable:

  1. ``wowsunpack export-ship`` -> ``<Ship>_hull.glb`` +
     ``<Ship>_placements.json`` + ``<Ship>_skel_ext.json`` +
     ``<Ship>_material_mappings.json`` + raw DDS textures.  Accessory
     meshes are excluded; the shared accessory library carries those.
  2. ``wowsunpack armor`` -> ``<Ship>_armor.json``.
  3. ``wowsunpack ammo``  -> ``<Ship>_ballistics.json``.
  4. Build ``<Ship>.meta.json`` sidecar.  Idempotent — existing sidecars
     are merged so hand-authored fields survive a re-run.

Mesh-swap permoflage routing: after the base export, the Vehicle's
``nativePermoflage`` is checked for a full hull mesh swap (ARP Takao,
Azur Lane, Sabaton, ...).  When detected, a second ``export-ship`` pass
runs against the variant model_dir to overwrite the hull GLB +
skel_ext + textures; the placements JSON (HP_ mounts from the base
Vehicle's GameParams) is preserved.  The per-mount accessory swap from
``Exterior.peculiarityModels`` / ``Exterior.nodesConfig`` is applied
right before the sidecar write.

Refactor notes vs the I:-side ``scaffold(ship, *, out_root=, ...)``:

* ``out_root`` -> ``workspace``; defaults to ``config.workspace``.
* ``game_dir`` + ``wowsunpack_path`` -> resolved via :class:`PipelineConfig`.
* Return type: typed :class:`ScaffoldResult` instead of a free-form dict.
* Progress callback: ``on_event=OnEvent`` emits :class:`StepEvent` at
  step boundaries (``resolve_identity``, ``export_hull``,
  ``export_armor``, ``export_ammo``, ``gameparams_autofill``,
  ``materials_skins``, ``geometry_hitbox``, ``emit_sidecar``).
* Errors: each step's exception is wrapped in
  :class:`StepError(step=...)` via ``raise ... from e``.
* Non-fatal failures inside the GameParams / camo / permoflage passes
  are appended to the result's ``warnings`` tuple via the local
  :func:`_warn` helper. ``StepEvent`` notifications are emitted at
  step boundaries (``started`` / ``completed`` / ``failed``).

Native-permoflage auto-ingest routes through
:mod:`wows_model_export.compose.skin_pack` — the skin-pack composer is
called directly when the Vehicle's ``nativePermoflage`` declares a
non-default ``peculiarity`` (Arpeggio / Azur Lane / Sabaton /
Kobayashi).

Emissive-DDS synthesis (ARP / Azur Lane / Sabaton crossover skins)
routes through :mod:`wows_model_export.resolve.synth_emission` — called
inside the ``export_hull`` step on a best-effort basis. Failures
degrade to warnings; the sidecar's stem classifier picks up any
``*_emissive.dd?`` / ``*_emissive.dds`` files that landed.
"""
from __future__ import annotations

import concurrent.futures
import json
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import build_deps as _build_deps
from .. import shared_textures as _shared_textures
from ..config import PipelineConfig
from ..errors import StepError, ToolkitError
from ..read import gameparams as _gp_read
from ..read import localization as _localization
from ..resolve import camo as wg_camo
from ..resolve import exterior_unify as _exterior_unify
from ..resolve import gameparams_autofill as _gp_autofill
from ..resolve import sidecar
from ..resolve import synth_emission as _synth_emission
from ..toolkit import ammo_json as _toolkit_ammo_json
from ..toolkit import armor_json as _toolkit_armor_json
from ..toolkit import build as _toolkit_build
from ..toolkit import export_ship as _toolkit_export_ship
from ..toolkit import ingest_ship_bundle as _toolkit_ingest_ship_bundle
from ..toolkit import ingest_ship_supported as _toolkit_ingest_ship_supported
from ..toolkit import vfs as toolkit_vfs
from ..toolkit.gameparams import ensure_dump as _ensure_gameparams_dump
from ..types import OnEvent, ScaffoldResult
from . import exterior_hull_hp as _exterior_hull_hp
from . import skel_ext_resolve as _skel_ext_resolve
from ._step_runner import StepRunner

# ---------------------------------------------------------------------------
# Module-local caches + constants (lifted verbatim)
# ---------------------------------------------------------------------------

# The camouflages.xml DB is parsed once per extracted file and shared
# across scaffold calls (wg_camo.load_db_cached keys it by the file, so
# each game build gets its own; XML parse is ~1s, the lookup read-only).

# Cached accessory-library index.json per library root, keyed on the
# resolved absolute path string. The index lists every built asset and
# (when applicable) the relative path to that asset's
# ``<asset>.attached_accessories.json``. Loaded once per scaffold to
# back the variant-swap bespoke-children extension below; both caches
# are cleared when :func:`scaffold_ship` starts.
_ACCESSORY_INDEX_BY_ROOT: dict[str, dict[str, Any]] = {}

# Cached (library_root → asset_id → set of attached-child asset_ids)
# pulled from ``<asset>.attached_accessories.json``. Populated lazily
# by :func:`_attached_child_ids_for_asset`.
_ATTACHED_CHILDREN_BY_ASSET: dict[tuple[str, str], frozenset[str]] = {}


def _accessory_index_for_root(library_root: Path) -> dict[str, Any]:
    """Return the parsed ``index.json`` for an accessory library root,
    cached per resolved root path. Empty dict on missing or malformed.
    """
    key = str(library_root.resolve())
    cached = _ACCESSORY_INDEX_BY_ROOT.get(key)
    if cached is not None:
        return cached
    path = library_root / "index.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    _ACCESSORY_INDEX_BY_ROOT[key] = raw
    return raw


def _attached_child_ids_for_asset(
    library_root: Path,
    asset_id: str,
) -> frozenset[str]:
    """Return the set of child ``asset_id``s referenced by an asset's
    ``<asset>.attached_accessories.json`` (live + dead union).

    Empty set when the library index has no entry, no attached file is
    listed, the file is missing on disk, or the JSON is malformed. The
    asset itself is excluded — only its children are returned.
    """
    root_key = str(library_root.resolve())
    cache_key = (root_key, asset_id)
    cached = _ATTACHED_CHILDREN_BY_ASSET.get(cache_key)
    if cached is not None:
        return cached

    index = _accessory_index_for_root(library_root)
    assets = index.get("assets") if isinstance(index, dict) else None
    entry = assets.get(asset_id) if isinstance(assets, dict) else None
    rel = entry.get("attached_accessories") if isinstance(entry, dict) else None
    if not isinstance(rel, str) or not rel:
        _ATTACHED_CHILDREN_BY_ASSET[cache_key] = frozenset()
        return frozenset()

    doc_path = library_root / rel
    try:
        doc = json.loads(doc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _ATTACHED_CHILDREN_BY_ASSET[cache_key] = frozenset()
        return frozenset()

    out: set[str] = set()
    for section in ("attachments_live", "attachments_dead"):
        items = doc.get(section) if isinstance(doc, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            aid = item.get("asset_id")
            if isinstance(aid, str) and aid and aid != asset_id:
                out.add(aid)
    frozen = frozenset(out)
    _ATTACHED_CHILDREN_BY_ASSET[cache_key] = frozen
    return frozen


def _bespoke_attached_children_for_swap(
    library_root: Path,
    base_asset_id: str,
    variant_asset_id: str,
) -> set[str]:
    """Return the bespoke variant-only attached children for a swap pair.

    ``variant.attachments - base.attachments`` over the union of live +
    dead children. These are the variant-themed assets bundled inside
    the variant's ``.skel_ext`` that the base parent does not carry —
    e.g. ``AM6068_Cartridges_Hoshino`` shows up under
    ``AGM3019_16in50_Mk7_Hoshino`` but not under the base
    ``AGM034_16in50_Mk7`` it replaces.

    Returns an empty set when either parent's attached doc is missing
    or empty (defensive — a fresh library may not yet carry the variant
    on first ingest; the base counterpart is always built first).
    """
    if not base_asset_id or not variant_asset_id:
        return set()
    if base_asset_id == variant_asset_id:
        return set()
    base = _attached_child_ids_for_asset(library_root, base_asset_id)
    variant = _attached_child_ids_for_asset(library_root, variant_asset_id)
    if not variant:
        return set()
    return set(variant) - set(base)


# ---------------------------------------------------------------------------
# Additive exteriors[] emit (ship-exterior unification Step 0)
# ---------------------------------------------------------------------------


def _collect_exteriors_block(
    doc: dict[str, Any],
    *,
    vehicle_id: str,
    library_root: Path,
    exteriors_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    """Build the additive ``exteriors[]`` block for a BASE ship's sidecar.

    Returns ``(block, model_dirs, model_vfs_dirs)`` where ``model_dirs``
    maps ``exterior_id -> variant hull model_dir`` (ORIGINAL case — the
    record's ``wg_asset_id`` is the lowercased form) and ``model_vfs_dirs``
    maps ``exterior_id -> full VFS directory path`` (taxonomy-correct even
    for ``events/``-scoped variants), both feeding the optional HullDelta
    export pass.

    When ``exteriors_dir`` holds a ``<exterior_id>_hp_transforms.json``
    re-anchor map (written by the HullDelta export pass), the base
    placements are re-anchored onto the variant hull's HP nodes before
    the swap diff — moved/parked mounts (WG's hide-by-parking mechanism;
    see ``compose/exterior_hull_hp.py``) then emit as ordinary
    transform-only ``mounts[]`` records.

    Thin wiring over :func:`exterior_unify.collect_exteriors_for_vehicle`
    (ship-exterior unification Step 0 — see ``resolve/exterior_unify.py``):
    enumerates the Vehicle's ``permoflages[]``, resolves each mesh-swap
    Exterior's per-mount delta with the SAME resolvers the legacy
    ``__<Variant>`` folder path uses (``resolve_variant_accessory_swaps`` +
    ``apply_variant_asset_swaps``, so the Ry(180°) bone conjugation and the
    per-HP ``misc_filter`` override land identically), and records the result
    as indexable per-exterior ``mounts[]`` on the base doc.

    The Ry(180°) leg needs the variant mount GLBs in the shared accessory
    library; on a first ingest (library built after scaffold) the matrices
    land un-flipped and the post-library ``refresh_ship_sidecar`` pass —
    which re-enters this function — heals them, exactly like the legacy
    variant-folder flow.

    Legacy-parity extension: each record's ``variant_swapped_asset_ids`` is
    widened with the bespoke attached children of every swapped parent (the
    same set-diff that feeds ``ship.variant_swapped_asset_ids`` on a variant
    folder) so per-exterior camo opt-out semantics match the legacy ship
    block.
    """
    base_sections: dict[str, list[dict[str, Any]]] = {
        sec: [p for p in (doc.get(sec) or []) if isinstance(p, dict)]
        for sec in sidecar.PLACEMENT_SECTIONS
    }
    base_aid_by_hp: dict[str, str] = {}
    for items in base_sections.values():
        for p in items:
            hp, aid = p.get("hp_name"), p.get("asset_id")
            if isinstance(hp, str) and isinstance(aid, str):
                base_aid_by_hp[hp] = aid

    def _apply_swaps(base: dict, swaps: dict) -> dict:
        swapped, _n, _unused = sidecar.apply_variant_asset_swaps(
            dict(base), swaps,
            library_root=library_root,
            base_aid_by_hp=base_aid_by_hp,
        )
        return swapped

    skins = [s for s in (doc.get("skins") or []) if isinstance(s, dict)]

    def _camo_scheme_for(ext_id: str) -> str | None:
        for s in skins:
            if s.get("exterior_id") == ext_id:
                scheme = s.get("scheme_key") or s.get("skin_id")
                return scheme if isinstance(scheme, str) else None
        return None

    model_dirs: dict[str, str] = {}
    model_vfs_dirs: dict[str, str] = {}

    def _resolve_model_dir(vid: str, *, permoflage_id: str) -> str | None:
        model_dir, _ext = _gp_autofill.resolve_variant_model_dir(
            vid, permoflage_id=permoflage_id,
        )
        if isinstance(model_dir, str) and model_dir:
            model_dirs[permoflage_id] = model_dir
            vfs_dir, _ext2 = _gp_autofill.resolve_variant_model_vfs_dir(
                vid, permoflage_id=permoflage_id,
            )
            if isinstance(vfs_dir, str) and vfs_dir:
                model_vfs_dirs[permoflage_id] = vfs_dir
        return model_dir

    def _hp_transforms_for(ext_id: str) -> dict[str, Any] | None:
        """Load a previously harvested per-HP re-anchor map, if any."""
        if exteriors_dir is None:
            return None
        f = exteriors_dir / f"{ext_id}_hp_transforms.json"
        if not f.is_file():
            return None
        try:
            with f.open("r", encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None
        ht = d.get("hp_transforms") if isinstance(d, dict) else None
        return ht if isinstance(ht, dict) and ht else None

    from ..resolve.exterior_effects import resolve_exterior_effects
    _effect_ship = _gp_read.get_ship(vehicle_id) or {}
    _hull_key = (doc.get("variants") or {}).get("active_hull")
    if not _hull_key:
        _hull_key = _gp_autofill.resolve_components(_effect_ship).get("__active_hull_id__")

    def _effects_for(ext_id: str) -> dict[str, Any] | None:
        candidates = None
        if exteriors_dir is not None:
            if ext_id in model_dirs:
                candidates = exteriors_dir / f"{ext_id}_effect_points.json"
            else:
                candidates = next(exteriors_dir.parent.glob("*_skel_ext.json"), None)
        return resolve_exterior_effects(
            (doc.get("effects") or {}).get("attachments") or [],
            _gp_read.get_exterior(ext_id) or {}, _hull_key or "",
            exterior_id=ext_id, variant_hull=ext_id in model_dirs,
            skel_ext_json=candidates,
            base_by_hull=effects_by_hull_rows(doc),
        )

    block = _exterior_unify.collect_exteriors_for_vehicle(
        vehicle_id,
        base_sections,
        get_ship=_gp_read.get_ship,
        resolve_swaps=_gp_autofill.resolve_variant_accessory_swaps,
        apply_swaps=_apply_swaps,
        get_exterior=_gp_read.get_exterior,
        camo_scheme_for=_camo_scheme_for,
        resolve_model_dir=_resolve_model_dir,
        hp_transforms_for=_hp_transforms_for,
        effects_for=_effects_for,
    )

    for rec in block:
        extras: set[str] = set()
        for m in rec.get("mounts") or []:
            b, v = m.get("base_asset_id"), m.get("asset_id")
            if isinstance(b, str) and isinstance(v, str) and b != v:
                extras |= _bespoke_attached_children_for_swap(library_root, b, v)
        if extras:
            rec["variant_swapped_asset_ids"] = sorted(
                set(rec.get("variant_swapped_asset_ids") or []) | extras
            )
    return block, model_dirs, model_vfs_dirs


def _export_exterior_hulls(
    block: list[dict[str, Any]],
    model_dirs: dict[str, str],
    *,
    model_vfs_dirs: dict[str, str] | None = None,
    base_doc: dict[str, Any] | None = None,
    vehicle_id: str | None = None,
    gm3d_dir: Path,
    textures_dir: Path,
    textures_dds_dir: Path,
    cfg: PipelineConfig,
    warnings: list[str],
) -> tuple[int, int]:
    """HullDelta export pass: for every hull-swap exterior, export the
    variant hull GLB-only into ``models/exteriors/<exterior_id>_hull.glb``
    and stamp the record's ``hull`` field.

    - GLB export is idempotent (skip-on-existence) — re-runs only rebuild
      the cheap ``materials`` manifest, mirroring the merge-preserving
      philosophy elsewhere in the scaffold.
    - Raw DDS lands in the SHARED ``textures_dds/`` (variant stems like
      ``ASC080_*`` coexist with the base ``ASC017_*``), so the emitted
      ``materials`` texture paths resolve against ``models/`` exactly like
      the top-level ``materials[]`` — one texture base dir per ship for
      every consumer.
    - The variant's material mappings go to a SIBLING file under
      ``exteriors/`` — never overwriting the base ship's mappings (the
      legacy variant-folder flow overwrote because it replaced the hull;
      HullDelta keeps both).
    - **HP re-anchor harvest** (``<exterior_id>_hp_transforms.json``,
      skip-on-existence, independent of the GLB skip): WG variant hulls
      keep the full base HP roster but MOVE the nodes — parking unused
      decoratives inside the hull is the engine's accessory-hiding
      mechanism. The harvest dumps the variant hull parts' node trees,
      self-calibrates against the BASE hull (recovering the toolkit's
      per-asset Ry180 frame corrections without re-deriving them), and
      persists only meaningfully-moved HPs. ``_collect_exteriors_block``
      reads the file on every emit, so the re-anchored ``mounts[]``
      survive flag-less refreshes.
    - **Decoratives harvest** (``<exterior_id>_decoratives.json``,
      skip-on-existence): hull skel_ext decoratives (voice tubes,
      binoculars, searchlights — the ``source == "skel_ext_hash"``
      placements) belong to the LOADED hull model, so a hull swap
      replaces the whole layer. The variant's own candidates resolve
      through the same ``resolve_decorative_placements`` pipeline
      (``keep_record_offsets=("0x0",)`` = the variant model's base
      block); the record's ``hull.decoratives`` references the doc and
      consumers swap the layer wholesale. Candidates (~35 MB/hull) are
      resolved from a temp dir and never persisted; when the hull GLB
      already exists a JSON-only throwaway export harvests them.

    Returns ``(fresh_glb_exports, fresh_hp_harvests)``. Failures degrade
    to a warning per exterior; the record's ``hull`` stays absent
    (consumers keep treating it as a not-yet-extracted hull swap).
    """
    exported = 0
    harvested = 0
    deco_harvested = 0
    ext_dir = gm3d_dir / "exteriors"
    # Cross-nation phantom filter input for the decoratives resolve —
    # the variant hull belongs to the same ship/nation as the base.
    base_ship_nation = ((base_doc or {}).get("ship") or {}).get("nation") or None

    # Base-hull context for the HP re-anchor harvest, resolved lazily ONCE
    # (one dump-bones sweep of the base hull serves every exterior).
    base_harvest_cache: list[dict[str, Any] | None] = []
    base_tf_map: dict[str, list[float]] = {}
    if base_doc:
        for _sec in sidecar.PLACEMENT_SECTIONS:
            for _p in base_doc.get(_sec) or []:
                if not isinstance(_p, dict):
                    continue
                _hp = _p.get("hp_name")
                _m = (_p.get("transform") or {}).get("matrix")
                if isinstance(_hp, str) and isinstance(_m, list) and len(_m) == 16:
                    base_tf_map.setdefault(_hp, _m)

    def _base_hull_harvest() -> dict[str, Any] | None:
        if base_harvest_cache:
            return base_harvest_cache[0]
        result: dict[str, Any] | None = None
        try:
            hull_name = ((base_doc or {}).get("variants") or {}).get("active_hull")
            ship_gp = _gp_read.get_ship(vehicle_id) if vehicle_id else None
            model_path = None
            for _hk in ([hull_name] if isinstance(hull_name, str) else []) + ["A_Hull"]:
                entry = (ship_gp or {}).get(_hk)
                if isinstance(entry, dict) and isinstance(entry.get("model"), str):
                    model_path = entry["model"]
                    break
            if model_path:
                vfs_dir = model_path.replace("\\", "/").rsplit("/", 1)[0]
                result = _exterior_hull_hp.harvest_hull_hp_transforms(
                    vfs_dir, config=cfg,
                )
        except Exception as e:
            _warn(warnings, f"base hull HP harvest failed ({e}); re-anchor skipped")
        base_harvest_cache.append(result)
        return result

    for rec in block:
        ext_id = rec.get("exterior_id")
        model_dir = model_dirs.get(ext_id or "")
        if not ext_id or not model_dir:
            continue
        glb_path = ext_dir / f"{ext_id}_hull.glb"
        mappings_path = ext_dir / f"{ext_id}_material_mappings.json"
        deco_path = ext_dir / f"{ext_id}_decoratives.json"
        need_deco = not deco_path.is_file()
        effect_points_path = ext_dir / f"{ext_id}_effect_points.json"
        need_effect_points = not effect_points_path.is_file()
        # Temp homes for the export's side JSONs (the skel_ext candidates
        # file is ~35 MB per hull — resolve immediately, never persist).
        _tmp_dir: Path | None = None
        pl_tmp: Path | None = None
        cand_tmp: Path | None = None
        if need_deco or need_effect_points:
            _tmp_dir = Path(tempfile.mkdtemp(prefix=f"extdeco_{ext_id}_"))
            pl_tmp = _tmp_dir / f"{ext_id}_placements.json"
            cand_tmp = _tmp_dir / f"{ext_id}_skel_ext.json"
        try:
            if not glb_path.is_file():
                ext_dir.mkdir(parents=True, exist_ok=True)
                _toolkit_export_ship(
                    model_dir, glb_path,
                    accessories="exclude",
                    all_render_sets=True,
                    placements_json=pl_tmp,
                    skel_ext_candidates_json=cand_tmp,
                    material_mappings_json=mappings_path,
                    no_textures=True,
                    raw_dds_dir=textures_dds_dir,
                    config=cfg,
                    adopt_shared=False,
                )
                exported += 1
            elif need_deco or need_effect_points:
                # Hull GLB already on disk (skip-on-existence) but the
                # decoratives doc is missing — run a JSON-only harvest
                # export to a throwaway GLB, mirroring the per-hull
                # placements harvester.
                _toolkit_export_ship(
                    model_dir, _tmp_dir / "_discard.glb",
                    accessories="exclude",
                    placements_json=pl_tmp,
                    skel_ext_candidates_json=cand_tmp,
                    no_textures=True,
                    config=cfg,
                )
            # Emissive synthesis for the VARIANT hull — parity with the
            # base-ship `_variant_and_emissive` path. A themed hull using
            # WG's `ship_emissive_material.fx` (e.g. ASB077_Iowa_AzurLane —
            # emissive shader 0x00060xxx / sibling `*_emissive.mfm`) needs
            # its `*_emissive` DDS synthesized from `diffuse * mg.B` so the
            # stem classifier in `materials_from_glb` routes it into
            # `texture_sets[<scheme>]["emissive"]`. Keyed on the VARIANT
            # mappings (Path-B shader-id detection) plus the on-disk
            # `*_emissive.mfm` siblings (Path A). No-op for non-emissive
            # hulls. Runs even on the GLB skip-on-existence path — the raw
            # `_a`/`_mg` DDS already exist, only the cheap materials manifest
            # is rebuilt — and is itself idempotent (skip-on-existence DDS).
            try:
                _synth_emission.synthesize_emissive_textures(
                    textures_dds_dir,
                    config=cfg,
                    label=ext_id,
                    material_mappings_json=(
                        mappings_path if mappings_path.is_file() else None
                    ),
                )
            except Exception as e:
                _warn(
                    warnings,
                    f"exterior hull emissive synth skipped for {ext_id} ({e})",
                )
            _adopt_textures(textures_dds_dir, cfg)

            mats = sidecar.materials_from_glb(
                glb_path,
                textures_dir=textures_dir if textures_dir.is_dir() else None,
                textures_dds_dir=textures_dds_dir if textures_dds_dir.is_dir() else None,
                material_mappings_json=mappings_path,
                legacy_name_fallback=not mappings_path.is_file(),
            )
            rec["hull"] = {
                "hull_glb": f"models/exteriors/{ext_id}_hull.glb",
                "material_mappings": (
                    f"models/exteriors/{ext_id}_material_mappings.json"
                    if mappings_path.is_file() else None
                ),
                "materials": mats,
            }
        except Exception as e:
            _warn(warnings, f"exterior hull export failed for {ext_id} ({e}); hull left null")

        # Variant-hull skel_ext decoratives (REPLACEMENT layer): the engine
        # reads hull decoratives (voice tubes, binoculars, searchlights …)
        # from the LOADED hull model's `.skel_ext` files, so a hull swap
        # replaces the whole layer — themed hulls usually carry few or
        # none (greebles baked into the mesh). Resolve the variant's own
        # candidates through the SAME pipeline the base ship used
        # (`keep_record_offsets=("0x0",)` = the variant model's base
        # block) and persist the doc for consumers.
        if need_deco and cand_tmp is not None and cand_tmp.is_file():
            try:
                _skel_ext_resolve.resolve_decorative_placements(
                    pl_tmp,
                    candidates_json=cand_tmp,
                    output_json=deco_path,
                    hull_glb=glb_path if glb_path.is_file() else None,
                    ship_nation=base_ship_nation,
                    config=cfg,
                )
                deco_harvested += 1
            except Exception as e:
                _warn(
                    warnings,
                    f"exterior decoratives resolve failed for {ext_id} ({e}); "
                    f"base decoratives kept",
                )
        if cand_tmp is not None and cand_tmp.is_file():
            try:
                candidate_doc = json.loads(cand_tmp.read_text(encoding="utf-8"))
                effect_points = {"candidates": [
                    {k: c[k] for k in ("segment", "p0_hash", "record_offset", "transform") if k in c}
                    for c in candidate_doc.get("candidates", [])
                    if str(c.get("segment", "")).endswith("_ep")]}
                effect_points_path.write_text(json.dumps(effect_points), encoding="utf-8")
                if "effects" in rec:
                    _gp_autofill.resolve_hull_effect_positions(
                        rec["effects"]["attachments"], effect_points_path,
                    )
            except (OSError, ValueError) as e:
                _warn(warnings, f"exterior effect points failed for {ext_id} ({e})")
        if _tmp_dir is not None:
            shutil.rmtree(_tmp_dir, ignore_errors=True)
        if deco_path.is_file() and isinstance(rec.get("hull"), dict):
            rec["hull"]["decoratives"] = (
                f"models/exteriors/{ext_id}_decoratives.json"
            )

        # HP re-anchor harvest — independent of the GLB skip so existing
        # HullDelta exports gain the map on their next refresh.
        hp_path = ext_dir / f"{ext_id}_hp_transforms.json"
        vfs_dir = (model_vfs_dirs or {}).get(ext_id)
        if hp_path.is_file() or not vfs_dir or not base_tf_map:
            continue
        try:
            base_h = _base_hull_harvest()
            if base_h is None:
                continue
            variant_h = _exterior_hull_hp.harvest_hull_hp_transforms(
                vfs_dir, config=cfg,
            )
            moved = _exterior_hull_hp.corrected_variant_hp_transforms(
                base_tf_map, base_h, variant_h,
            )
            ext_dir.mkdir(parents=True, exist_ok=True)
            with hp_path.open("w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schema": 1,
                        "model_dir": model_dir,
                        "vfs_dir": vfs_dir,
                        "hp_transforms": moved,
                    },
                    fh, indent=2, ensure_ascii=False,
                )
            harvested += 1
        except Exception as e:
            _warn(
                warnings,
                f"exterior HP-transform harvest failed for {ext_id} ({e}); "
                f"base-anchored mounts kept",
            )
    if deco_harvested:
        print(
            f"[scaffold_ship] resolved {deco_harvested} exterior decoratives "
            f"doc(s) -> {ext_dir}",
            file=sys.stderr,
        )
    return exported, harvested


# ---------------------------------------------------------------------------
# Engine-side camo opt-out: material-id _9 suffix detector
# ---------------------------------------------------------------------------

# WG runtime gates per-mesh camo binding via a static material-name →
# part_index lookup table at exe ``0x140071a20`` (verified 2026-05-16 via
# Ghidra; see ``reference/topics/camo/camo_part_index_table.md``). The 4
# lookup groups (Hull-family / Gun-family / Misc-family / Plane-family)
# enumerate names like ``Hull``, ``DeckHouse``, ``Bulge``, ``Gun``,
# ``Gun1``, ``Director``, ``Misc``, ``Misc1``, ``Misc_skinned``, etc.
# ``Misc9`` / ``Gun9`` / ``Catapult9_skinned`` / ``Misc_9`` are **NOT**
# in any table; meshes carrying those material identifiers never enter
# the camo dispatch list and render with their natural diffuse.
#
# Empirically the ``9`` digit marks themed / skin-exclusive decorative
# geometry (Hoshino bow whale, Azur Lane secondaries, Ayane turret
# barrels, snowman ornaments, …). 220 materials across the live corpus
# match the pattern.
#
# The 8 RE-confirmed skip tokens — every name shape that is BOTH absent
# from the part_index groups AND occurs in shipped material IDs — are:
#   Misc, Gun, Catapult, Director, Plane, Hull, DeckHouse, Bulge
#
# note: dropped Float (no engine binding — Float materials are
# placement-side only, never carry a bindable material in any of the 4
# part_index groups) and Wire (engine slot 9 = paint, not skip — Wire9
# IS in the Misc-family part_index table, where slot 9 is a wire-overlay
# paint binding rather than a skip marker; the earlier regex was
# conflating these). Audit pass 2026-05-17.
#
# Mirror the engine rule by collecting placement ``asset_id``s whose
# library entry carries at least one ``_9``-suffix material. Emitted as
# ``ship.camo_skip_asset_ids`` and unioned with
# ``variant_swapped_asset_ids`` in the consumer's ``variantOptOut`` gate.
_CAMO_SKIP_RE = re.compile(
    r"_(Misc|Gun|Catapult|Director|Plane|Hull|DeckHouse|Bulge)"
    r"_?9(Dead)?(_skinned)?$",
)


def _material_id_is_camo_skip(material_id: str) -> bool:
    """True if ``material_id`` matches WG's ``_9``-suffix no-camo marker."""
    return bool(_CAMO_SKIP_RE.search(material_id))


def _camo_skip_asset_ids_from_doc(
    library_root: Path,
    doc: dict[str, Any],
) -> set[str]:
    """Return placement ``asset_id``s whose library material set carries
    at least one ``_9``-suffix material identifier (engine's "skip camo"
    marker; see module-level note).

    Conservative rule: ANY ``_9`` material on the asset → full opt-out.
    Mixed-material assets where some renderers are ``_9`` and others
    aren't (~4/1020 in the live corpus, e.g. JGS3019 Ayane gun's
    ``Gun_skinned`` + ``Gun9_skinned``) get the whole asset opted out;
    proper per-renderer suppression would require plumbing material-id
    through to the consumer entry-level, which we haven't done yet.
    """
    index = _accessory_index_for_root(library_root)
    assets = index.get("assets") if isinstance(index, dict) else None
    if not isinstance(assets, dict):
        return set()

    # Seed with every asset_id appearing in a top-level placement.
    seen_aids: set[str] = set()
    for section in sidecar.PLACEMENT_SECTIONS:
        for entry in doc.get(section) or []:
            if not isinstance(entry, dict):
                continue
            for key in ("asset_id", "dead_asset_id"):
                aid = entry.get(key)
                if isinstance(aid, str) and aid:
                    seen_aids.add(aid)

    # Also walk attached children — themed accessories like
    # AM6068_Cartridges_Hoshino are bundled under parent turrets and
    # never appear as top-level placements. The swap-children-diff path
    # (variant_swapped_asset_ids) catches them WHEN their parent is a
    # swap target; this walker catches them for the vanilla-parent case
    # too (e.g. a `_9` decoration attached to an unswapped mount).
    for aid in list(seen_aids):
        seen_aids |= _attached_child_ids_for_asset(library_root, aid)

    skip: set[str] = set()
    for aid in seen_aids:
        info = assets.get(aid)
        if not isinstance(info, dict):
            continue
        mats = info.get("materials")
        if not isinstance(mats, list):
            continue
        for m in mats:
            if not isinstance(m, dict):
                continue
            mid = m.get("material_id")
            if isinstance(mid, str) and _material_id_is_camo_skip(mid):
                skip.add(aid)
                break
    return skip


_COLOR_SCHEME_PREFIX = "colorScheme"

_PER_HULL_DIRNAME = "per_hull"

#: The sidecar blocks the GameParams autofill passes write whole (each absorb
#: replaces its section): the scaffold's merge with the existing sidecar must
#: not union their hull- or module-keyed entries with the old ones.
_AUTOFILL_REPLACED_SECTIONS = ("modules", "air_defense", "effects", "death")

#: The sections the GameParams autofill passes work out, with those a ship may
#: not have (``air_ops``, ``effects``, ...).
_AUTOFILL_SECTIONS = (
    "ship", "variants", "hulls", *sidecar.PLACEMENT_SECTIONS, "camera", "air_ops", *_AUTOFILL_REPLACED_SECTIONS,
)


def _warn(warnings: list[str] | None, msg: str) -> None:
    """Surface a non-fatal failure.

    When ``warnings`` is provided, append the message so it lands on
    :attr:`ScaffoldResult.warnings` (visible to library callers + the
    StepRunner consumers). When ``None`` -- direct calls into the
    private helpers -- fall back to stderr so the dev still sees the
    message at the terminal.
    """
    if warnings is not None:
        warnings.append(msg)
    else:
        print(f"[scaffold_ship] {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Permoflage discovery + camo skin emission (lifted)
# ---------------------------------------------------------------------------


def _build_palette_resolver(
    config: PipelineConfig | None,
    *,
    ship_name_hint: str | None = None,
    warnings: list[str] | None = None,
) -> Callable[[str, list[str]], tuple[str | None, list, dict]] | None:
    """Build a closure resolving ``(scheme_key, mask_paths)`` to
    ``(camo_name, rolls, categories)`` for the sidecar emit.

    Returns ``None`` on camo-DB extraction failure — sidecar emission
    then falls back to mask-only skins.
    """
    try:
        db = wg_camo.load_db_cached(config)
    except Exception as e:
        _warn(warnings, f"wg_camo unavailable: {e}")
        return None

    def resolver(scheme_key: str, mask_paths: list[str]):
        entry, palettes = wg_camo.palette_for_mask_paths(
            db, mask_paths, ship_name_hint=ship_name_hint,
        )
        if entry is None or not palettes:
            return None, [], {}
        rolls: list[tuple[str, list[tuple[float, float, float, float]]]] = []
        for cs in palettes:
            rolls.append((_strip_color_scheme_prefix(cs.name), list(cs.colors)))
        try:
            wg_camo.ensure_camo_masks_for_entries([entry], config=config)
            mip_index = wg_camo.list_extracted_mips()
            categories = wg_camo.categories_for_entry(entry, mip_index)
        except Exception as e:
            _warn(warnings, f"wg_camo categories: {e}")
            categories = {}
        return entry.name, rolls, categories

    return resolver


def _humanize_camo_name(
    name: str,
    *,
    drop_prefixes: tuple[str, ...] = ("mat_", "camo_"),
) -> str:
    """Convert a WG camo entry name into a human-readable label."""
    if not name:
        return name
    for pfx in drop_prefixes:
        if name.startswith(pfx):
            name = name[len(pfx):]
            break
    return name.replace("_", " ")


def _strip_color_scheme_prefix(roll_name: str) -> str:
    """Drop the ``colorScheme`` prefix WG uses on entry names."""
    if roll_name.startswith(_COLOR_SCHEME_PREFIX):
        return roll_name[len(_COLOR_SCHEME_PREFIX):]
    return roll_name


def _merged_path_a_b_categories(
    entry: wg_camo.CamoEntry,
    masks_mip_index: dict[str, list[str]],
    mat_mip_index: dict[str, list[str]],
) -> dict[str, dict]:
    """Build category records by walking Path B (``entry.mgn_textures``)
    then Path A (``entry.textures``), with Path B winning per category.

    Mirrors the engine's per-part selector at ``+0x188 + part*0xc0`` in
    ``makeCamoMaterial``: when both ``<X>`` and ``<X_mgn>`` exist, the
    engine picks Path B. Pure-Path-B parts (e.g. ``<Director_mgn>``
    with no matching ``<Director>``) come from the mgn walk; pure-Path-A
    parts come from the textures walk; hybrid parts get Path B fields
    attached via :func:`categories_for_entry`'s ``mat_extracted_mips``
    mechanism (so ``setdefault`` here only resolves the pure-Path-A
    additions — hybrid parts have already landed via the Path B pass).

    The Path A walk includes ``Hull``/``DeckHouse``/``Bulge`` so WG-authored
    extraction can bind hull masks from exact ``camouflages.xml`` paths
    instead of discovering ``materials[*].texture_sets[scheme]`` by filename.
    Legacy sidecars that still carry per-stem schemes continue to work through
    the consumer's Step-2 fallback, but this producer path no longer needs it.
    """
    categories = wg_camo.path_b_categories_for_entry(
        entry, mat_mip_index, include_hull=True,
    )
    path_a_cats = wg_camo.categories_for_entry(
        entry, masks_mip_index,
        include_hull=True,
        mat_extracted_mips=mat_mip_index,
    )
    for cat, record in path_a_cats.items():
        categories.setdefault(cat, record)
    return categories


def _resolve_skin_display_base(
    exterior_id: str,
    camo_name: str,
    *,
    warnings: list[str] | None = None,
) -> str:
    """Pick the best human-readable display name for a permoflage skin."""
    try:
        loc = wg_camo.display_name_for_exterior(exterior_id, humanize_fallback=False)
        if loc:
            return loc
    except Exception as exc:
        _warn(warnings, f"display-name lookup failed: {exc}")
    return _humanize_camo_name(camo_name) or camo_name


def _emit_permoflage_skins(
    candidates: list[tuple[str, str, str, wg_camo.CamoEntry]],
    *,
    db: wg_camo.CamouflageDb,
    config: PipelineConfig | None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Common emission backend shared by the per-ship and universal walkers.

    Two top-level skin shapes:

    - ``kind="mat_albedo"`` — untinted ``mat_*`` entries with no palette
      (or no hull). Carries ``mat_textures`` only, no ``categories``.
    - ``kind="palette"`` (default) — anything with a palette + hull/tile.
      Per color roll: emits ``categories`` (per-part Path A masks with
      Path B fields attached where present) plus optional ``mat_textures``
      for hybrid mat_palette entries.

    The engine selects Path A vs Path B per-part (selector at
    ``+0x188 + part*0xc0`` in ``makeCamoMaterial``). Within the palette
    branch, three sub-shapes pick different category builders:

    - ``is_mat`` (mat_palette hybrid): Path A masks excl. mat_camo entries
      + ``mat_textures_from_palette_entry`` for the Path B atlases.
    - ``has_tile`` (tile broadcast): one ``<Tile>`` mask broadcasts to
      many categories via ``tile_categories_for_entry``.
    - else (hull_palette): per-part Path A + Path B union via
      :func:`_merged_path_a_b_categories`.

    Malformed entries (no recognized topology tags) are surfaced via
    stderr and skipped — empirically dead after the May 2026
    ``is_mat``-escape fix, but kept defensively.
    """
    untinted_mat: list[tuple[str, str, str, wg_camo.CamoEntry]] = []
    mat_palette: list[tuple[str, str, str, wg_camo.CamoEntry]] = []
    tile_broadcast: list[tuple[str, str, str, wg_camo.CamoEntry]] = []
    hull_palette: list[tuple[str, str, str, wg_camo.CamoEntry]] = []

    for exterior_id, camo_name, peculiarity, entry in candidates:
        is_mat = entry.name.startswith("mat_")
        has_palette = bool(entry.color_schemes)
        keys = set(entry.textures)
        has_hull = bool(keys & {"Hull", "DeckHouse", "Bulge"})
        has_tile = "Tile" in keys
        bucket: list | None
        if is_mat and (not has_palette or not has_hull):
            # mat_* with accessory-only tags OR mat_* + hull but no
            # palette → kind="mat_albedo" emit (no categories, just
            # mat_textures). ~39 mat_Azur_* entries authored for
            # not-yet-released ships land here via the accessory-only
            # case.
            bucket = untinted_mat
        elif is_mat and has_palette and has_hull:
            bucket = mat_palette
        elif has_palette and has_tile:
            bucket = tile_broadcast
        elif has_palette and has_hull:
            bucket = hull_palette
        else:
            print(
                f"[scaffold_ship] camo entry {entry.name} has no "
                f"recognized topology tags; skipping",
                file=sys.stderr,
            )
            continue
        bucket.append((exterior_id, camo_name, peculiarity, entry))

    skins: list[dict] = []

    # ── Untinted mat_albedo (no palette) ─────────────────────────────
    if untinted_mat:
        try:
            wg_camo.ensure_mat_camo_textures(
                [e for _, _, _, e in untinted_mat], config=config,
            )
        except Exception as e:
            _warn(warnings, f"mat_albedo extract failed ({e})")
        mat_mip_index = wg_camo.list_extracted_mips(wg_camo._mat_dir(config))
        for exterior_id, camo_name, peculiarity, entry in untinted_mat:
            mat_textures = wg_camo.mat_textures_for_entry(entry, mat_mip_index)
            if not mat_textures:
                continue
            display = _resolve_skin_display_base(
                exterior_id, camo_name, warnings=warnings,
            )
            skins.append(sidecar.make_skin(
                skin_id=camo_name,
                display_name=display,
                scheme_key=camo_name,
                camo_pattern=camo_name,
                kind="mat_albedo",
                exterior_id=exterior_id,
                peculiarity=peculiarity or None,
                mat_textures=mat_textures,
            ))

    # ── Batched palette-branch extracts ──────────────────────────────
    # Three sub-shapes share extract phases but call different
    # category builders during emit. Run extracts up front so the mip
    # indices below are populated once.
    if mat_palette:
        try:
            wg_camo.ensure_camo_masks_for_entries(
                [e for _, _, _, e in mat_palette],
                include_hull=True,
                skip_mat_camo=True,
                config=config,
            )
        except Exception as e:
            _warn(warnings, f"mat_palette mask extract failed ({e})")
        try:
            wg_camo.ensure_mat_camo_textures(
                [e for _, _, _, e in mat_palette],
                only_mat_camo=True,
                config=config,
            )
        except Exception as e:
            _warn(warnings, f"mat_palette atlas extract failed ({e})")

    if tile_broadcast:
        try:
            wg_camo.ensure_camo_masks_for_entries(
                [e for _, _, _, e in tile_broadcast],
                include_hull=True,
                config=config,
            )
        except Exception as e:
            _warn(warnings, f"tile_broadcast mask extract failed ({e})")
        tile_with_mgn = [
            e for _, _, _, e in tile_broadcast
            if e.mgn_textures or e.anim_maps
        ]
        if tile_with_mgn:
            try:
                wg_camo.ensure_mat_camo_textures(tile_with_mgn, config=config)
            except Exception as e:
                _warn(warnings, f"tile_broadcast mgn extract failed ({e})")

    if hull_palette:
        try:
            wg_camo.ensure_mat_camo_textures(
                [e for _, _, _, e in hull_palette],
                config=config,
            )
        except Exception as e:
            _warn(warnings, f"hull_palette mgn extract failed ({e})")
        try:
            wg_camo.ensure_camo_masks_for_entries(
                [e for _, _, _, e in hull_palette],
                include_hull=True,
                config=config,
            )
        except Exception as e:
            _warn(warnings, f"hull_palette accessory-mask extract failed ({e})")

    if mat_palette or tile_broadcast or hull_palette:
        masks_mip_index = wg_camo.list_extracted_mips(wg_camo._masks_dir(config))
        mat_mip_index = wg_camo.list_extracted_mips(wg_camo._mat_dir(config))
    else:
        masks_mip_index = {}
        mat_mip_index = {}

    # ── Tinted mat_palette emit (mask + palette + mat_camo atlas) ────
    for exterior_id, camo_name, peculiarity, entry in mat_palette:
        categories = wg_camo.categories_for_entry(
            entry, masks_mip_index,
            include_hull=True, skip_mat_camo=True,
            mat_extracted_mips=mat_mip_index,
        )
        mat_textures = wg_camo.mat_textures_from_palette_entry(
            entry, mat_mip_index,
        )
        if not categories and not mat_textures:
            continue
        skins.extend(_emit_palette_skins(
            entry, categories, db,
            exterior_id=exterior_id,
            camo_name=camo_name,
            peculiarity=peculiarity,
            display_base=_resolve_skin_display_base(
                exterior_id, camo_name, warnings=warnings,
            ),
            mat_textures=mat_textures or None,
        ))

    # ── Tile broadcast emit ──────────────────────────────────────────
    # `include_hull=True` because plain camo_*_tile entries have NO
    # per-stem hull cascade — the toolkit only bakes per-stem variant
    # textures for `mat_camo_schemes` (mat_* style camos), not for
    # plain tile camos. Without this, the hull falls through to
    # `entry.maskTextureByScheme` which is empty for the tile-camo
    # scheme key → `camoEnable = 0` → hull renders unpainted while
    # accessories show the tile pattern. The docstring on
    # `tile_categories_for_entry` warns of double-tinting from
    # include_hull=True, but that only applies to variant-routed
    # bespoke crossovers (Iowa_AzurLane etc.) — those bespokes live in
    # `texture_sets["main"]`, not in the tile scheme, so no overlap.
    for exterior_id, camo_name, peculiarity, entry in tile_broadcast:
        categories = wg_camo.tile_categories_for_entry(
            entry, masks_mip_index,
            include_hull=True,
            mat_extracted_mips=mat_mip_index,
        )
        if not categories:
            continue
        skins.extend(_emit_palette_skins(
            entry, categories, db,
            exterior_id=exterior_id,
            camo_name=camo_name,
            peculiarity=peculiarity,
            display_base=_resolve_skin_display_base(
                exterior_id, camo_name, warnings=warnings,
            ),
        ))

    # ── hull_palette emit (per-part Path A + Path B merge) ───────────
    # Hybrid Phase A + Path B entries. Pure Path A hull_palette entries
    # also reach here. `_merged_path_a_b_categories` now includes hull-side
    # categories too, so official WG skins are fully driven by
    # camouflages.xml rather than per-stem DDS filename discovery.
    for exterior_id, camo_name, peculiarity, entry in hull_palette:
        categories = _merged_path_a_b_categories(
            entry, masks_mip_index, mat_mip_index,
        )
        if not categories:
            continue
        skins.extend(_emit_palette_skins(
            entry, categories, db,
            exterior_id=exterior_id,
            camo_name=camo_name,
            peculiarity=peculiarity,
            display_base=_resolve_skin_display_base(
                exterior_id, camo_name, warnings=warnings,
            ),
        ))

    return skins


def _emit_palette_skins(
    entry: wg_camo.CamoEntry,
    categories: dict[str, dict],
    db: wg_camo.CamouflageDb,
    *,
    exterior_id: str,
    camo_name: str,
    peculiarity: str,
    display_base: str,
    mat_textures: dict[str, dict] | None = None,
) -> list[dict]:
    """Emit one skin per color roll for a mask+palette entry."""
    palettes = db.resolve_palettes(entry)
    if not palettes:
        return []
    multi_roll = len(palettes) > 1
    out: list[dict] = []
    for cs in palettes:
        roll_id = _strip_color_scheme_prefix(cs.name)
        if multi_roll:
            skin_id = f"{camo_name}__{roll_id}"
            display = f"{display_base} ({roll_id})"
        else:
            skin_id = camo_name
            display = display_base
        out.append(sidecar.make_skin(
            skin_id=skin_id,
            display_name=display,
            scheme_key=camo_name,
            camo_pattern=camo_name,
            color_roll=roll_id if multi_roll else None,
            exterior_id=exterior_id,
            peculiarity=peculiarity or None,
            color_scheme={
                "name":   roll_id,
                "colors": [list(c) for c in cs.colors],
            },
            categories=categories or None,
            mat_textures=mat_textures,
        ))
    return out


def _resolve_full_ship_id(
    ship_id: str,
    *,
    config: PipelineConfig | None,
    log_label: str,
    warnings: list[str] | None = None,
) -> str | None:
    """Resolve a sidecar wg_ship_id prefix to the full GameParams entity key."""
    try:
        _ensure_gameparams_dump(config=config)
    except Exception as e:
        _warn(warnings, f"{log_label} skip: gameparams.json unavailable ({e})")
        return None
    if "_" in ship_id:
        return ship_id
    resolved = _gp_read.resolve_ship_id(ship_id)
    if resolved is None:
        _warn(warnings, f"{log_label} skip: ship_id {ship_id!r} not in cache")
    return resolved


def _ensure_camo_db(
    config: PipelineConfig | None,
    *,
    log_label: str,
    warnings: list[str] | None = None,
) -> wg_camo.CamouflageDb | None:
    """The camouflages.xml DB of ``config``'s build (parsed once per file)."""
    try:
        return wg_camo.load_db_cached(config)
    except Exception as e:
        _warn(warnings, f"{log_label} skip: wg_camo unavailable ({e})")
        return None


def _discover_permoflage_skins(
    ship_id: str,
    *,
    config: PipelineConfig | None,
    ship_name_hint: str | None = None,
    known_camo_patterns: set[str] | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Discover non-Phase-A permoflages applicable to ``ship_id``."""
    db = _ensure_camo_db(config, log_label="permoflages", warnings=warnings)
    if db is None:
        return []
    full_ship_id = _resolve_full_ship_id(
        ship_id, config=config, log_label="permoflages", warnings=warnings,
    )
    if full_ship_id is None:
        return []
    try:
        permos = wg_camo.read_vehicle_permoflages(full_ship_id)
    except Exception as e:
        _warn(warnings, f"permoflages skip: read failed ({e})")
        return []
    # Hull-linked Exteriors (``<Hull>.linkedCamouflage``) are skins of the
    # ship too: selecting that hull shows them. They are usually absent from
    # ``permoflages``, so append each one not already listed.
    try:
        linked = wg_camo.read_hull_linked_camouflages(full_ship_id)
    except Exception as e:
        _warn(warnings, f"hull-linked camouflages skip: read failed ({e})")
        linked = {}
    if linked:
        flat = _gp_read.load_full()
        listed = {pid for pid, _, _ in permos}
        for exterior_id in dict.fromkeys(linked.values()):
            if exterior_id in listed:
                continue
            ext = flat.get(exterior_id)
            if not isinstance(ext, dict):
                _warn(warnings, f"hull-linked exterior {exterior_id!r} not in GameParams")
                continue
            permos.append((
                exterior_id,
                ext.get("camouflage", "") or "",
                ext.get("peculiarity", "") or "",
            ))
            listed.add(exterior_id)
    if not permos:
        return []

    known: set[str] = set(known_camo_patterns or ())
    candidates: list[tuple[str, str, str, wg_camo.CamoEntry]] = []
    for exterior_id, camo_name, peculiarity in permos:
        if not camo_name or camo_name in known:
            continue
        entry = db.find_entry_by_name(camo_name, ship_index=full_ship_id)
        if entry is None:
            continue
        if entry.name in known:
            continue
        candidates.append((exterior_id, camo_name, peculiarity, entry))
        known.add(entry.name)
    if not candidates:
        return []

    return _emit_permoflage_skins(
        candidates, db=db, config=config, warnings=warnings,
    )


def _stamp_hull_linked_skins(
    doc: dict,
    ship_id: str,
    *,
    config: PipelineConfig | None,
    warnings: list[str] | None = None,
) -> dict:
    """Record each hull's linked skin on its ``hulls.<H>`` record.

    ``hulls.<H>.linked_exterior_id`` is the hull component's
    ``linkedCamouflage`` Exterior; ``hulls.<H>.linked_skin`` the
    ``skins[].skin_id`` emitted for it (absent when the Exterior produced no
    skin, e.g. no ``camouflages.xml`` block). Consumers apply ``linked_skin``
    by default when that hull is selected. Hulls without a linked Exterior
    are left untouched.
    """
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or not hulls:
        return doc
    full_ship_id = _resolve_full_ship_id(
        ship_id, config=config, log_label="hull-linked skins", warnings=warnings,
    )
    if full_ship_id is None:
        return doc
    try:
        linked = wg_camo.read_hull_linked_camouflages(full_ship_id)
    except Exception as e:
        _warn(warnings, f"hull-linked skins skip: read failed ({e})")
        return doc
    if not linked:
        return doc
    skin_by_exterior: dict[str, str] = {}
    for s in doc.get("skins") or []:
        if not isinstance(s, dict):
            continue
        ext, sid = s.get("exterior_id"), s.get("skin_id")
        if isinstance(ext, str) and isinstance(sid, str):
            skin_by_exterior.setdefault(ext, sid)
    new_hulls = dict(hulls)
    for hull_name, entry in hulls.items():
        exterior_id = linked.get(hull_name)
        if not exterior_id or not isinstance(entry, dict):
            continue
        rec = dict(entry)
        rec["linked_exterior_id"] = exterior_id
        skin_id = skin_by_exterior.get(exterior_id)
        if skin_id:
            rec["linked_skin"] = skin_id
        else:
            rec.pop("linked_skin", None)
            _warn(
                warnings,
                f"hull {hull_name}: linked exterior {exterior_id!r} produced no skin",
            )
        new_hulls[hull_name] = rec
    out = dict(doc)
    out["hulls"] = new_hulls
    return out


def _discover_universal_skins(
    ship_id: str,
    *,
    config: PipelineConfig | None,
    ship_name_hint: str | None = None,
    known_camo_patterns: set[str] | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """Discover universal (``PCEC*``) camos and return them as Skin entries."""
    db = _ensure_camo_db(config, log_label="universal-PCEC", warnings=warnings)
    if db is None:
        return []
    full_ship_id = _resolve_full_ship_id(
        ship_id, config=config, log_label="universal-PCEC", warnings=warnings,
    )
    if full_ship_id is None:
        return []
    try:
        pcec = wg_camo.read_universal_exteriors()
    except Exception as e:
        _warn(warnings, f"universal-PCEC skip: read failed ({e})")
        return []
    if not pcec:
        return []

    known: set[str] = set(known_camo_patterns or ())
    candidates: list[tuple[str, str, str, wg_camo.CamoEntry]] = []
    for exterior_id, camo_name, peculiarity in pcec:
        if not camo_name or camo_name in known:
            continue
        entry = db.find_entry_by_name(camo_name, ship_index=full_ship_id)
        if entry is None:
            continue
        if entry.name in known:
            continue
        candidates.append((exterior_id, camo_name, peculiarity, entry))
        known.add(entry.name)
    if not candidates:
        return []

    return _emit_permoflage_skins(
        candidates, db=db, config=config, warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Per-hull placements + ship-id override (lifted)
# ---------------------------------------------------------------------------


def _enumerate_hull_names(ship_dict: dict) -> list[tuple[str, str]]:
    """Return ``[(hull_name, module_id), ...]`` from ``ShipUpgradeInfo``."""
    sui = ship_dict.get("ShipUpgradeInfo") or {}
    if not isinstance(sui, dict):
        return []
    hull_entries: dict[str, dict] = {
        k: v for k, v in sui.items()
        if isinstance(v, dict) and v.get("ucType") == "_Hull"
    }
    if not hull_entries:
        return []
    ordered_module_ids: list[str] = []
    seen: set[str] = set()
    cursor = next(
        (mid for mid, m in hull_entries.items() if m.get("prev") == ""), None,
    )
    while cursor and cursor not in seen:
        ordered_module_ids.append(cursor)
        seen.add(cursor)
        nxt = next(
            (mid for mid, m in hull_entries.items() if m.get("prev") == cursor),
            None,
        )
        cursor = nxt
    for mid in hull_entries:
        if mid not in seen:
            ordered_module_ids.append(mid)

    out: list[tuple[str, str]] = []
    for mid in ordered_module_ids:
        comps = hull_entries[mid].get("components") or {}
        hull_list = comps.get("hull") if isinstance(comps, dict) else []
        if isinstance(hull_list, list) and hull_list:
            out.append((hull_list[0], mid))
    return out


def _hull_component_model(ship_dict: dict, hull_name: str) -> str:
    """Return the ``model`` path of the hull component ``hull_name`` ("" if none)."""
    comp = ship_dict.get(hull_name)
    model = comp.get("model") if isinstance(comp, dict) else None
    return model if isinstance(model, str) else ""


def _mesh_hull_name(pairs: list[tuple[str, str]]) -> str:
    """Return the hull whose mesh the toolkit loads: the lowest upgrade id's."""
    return min(pairs, key=lambda p: p[1])[0]


def _find_hull_ship(name: str) -> dict:
    """Return the GameParams Vehicle that the ship name ``name`` denotes.

    ``name`` is read as a GameParams id or param index (``PJSC005``),
    else as the model directory of the one Vehicle whose mesh hull (the
    lowest upgrade id's, the model the toolkit loads) lives there. Raises
    :class:`ValueError` when no Vehicle matches (a display name, an unknown
    value) or when several share the model directory: the caller then names
    the ship with ``--gameparams-ship-id``.
    """
    ship_dict = _gp_read.get_ship(name)
    if isinstance(ship_dict, dict):
        return ship_dict
    matches: list[tuple[str, dict]] = []
    for key, v in _gp_read.load_full().items():
        if not isinstance(v, dict) or (v.get("typeinfo") or {}).get("type") != "Ship":
            continue
        pairs = _enumerate_hull_names(v)
        if not pairs:
            continue
        parts = _hull_component_model(v, _mesh_hull_name(pairs)).replace("\\", "/").split("/")
        if len(parts) >= 2 and parts[-2] == name:
            matches.append((key, v))
    if len(matches) == 1:
        return matches[0][1]
    if not matches:
        raise ValueError(
            f"ship {name!r} is neither a GameParams ship id nor the model "
            f"directory of one; name the ship with --gameparams-ship-id"
        )
    listing = ", ".join(key for key, _ in matches)
    raise ValueError(
        f"{len(matches)} Vehicles use the model directory {name!r} ({listing}); "
        f"name the ship with --gameparams-ship-id"
    )


def _resolve_hull_upgrade(
    hull: str,
    gameparams_ship_id: str | None,
    toolkit_name: str,
    *,
    config: PipelineConfig | None,
    warnings: list[str] | None = None,
) -> tuple[str, str]:
    """Return ``(upgrade_id, param_index)``: the exact ``_Hull`` upgrade id
    that ``hull`` names and the param index of the ship it belongs to.

    ``hull`` is an upgrade id (``PJUH432_Furutaka_1930``) or a hull
    component name (``B_Hull``). The ship is ``gameparams_ship_id`` when
    given, else the toolkit name ``toolkit_name`` (:func:`_find_hull_ship`).
    The toolkit's ``--hull`` matches a bare value as a substring of the
    upgrade ids (``B`` matches ``PJUH706_Fubuki_1942``) and places no
    mounts at all when nothing matches, so only the exact id of a ship
    found in GameParams is passed on. Everything else raises
    :class:`ValueError`: GameParams unavailable, a ship that cannot be
    found, or a value that names none of its hulls.

    The toolkit always loads the mesh of the hull with the lowest upgrade
    id. A selected hull on another model (Pensacola's ``B_Hull``) would
    get its mounts placed on that mesh; this is reported as a warning.
    """
    _ensure_gameparams_dump(config=config)
    if gameparams_ship_id:
        ship_dict = _gp_read.get_ship(gameparams_ship_id)
        if not isinstance(ship_dict, dict):
            raise ValueError(
                f"--gameparams-ship-id {gameparams_ship_id!r} is not a ship in GameParams"
            )
    else:
        ship_dict = _find_hull_ship(toolkit_name)
    param_index = str(ship_dict.get("index") or "")
    if not param_index:
        raise ValueError(
            f"ship {gameparams_ship_id or toolkit_name!r} has no param index in GameParams"
        )
    pairs = _enumerate_hull_names(ship_dict)
    for hull_name, module_id in pairs:
        if hull not in (module_id, hull_name):
            continue
        mesh_hull = _mesh_hull_name(pairs)
        model = _hull_component_model(ship_dict, hull_name)
        mesh_model = _hull_component_model(ship_dict, mesh_hull)
        if model != mesh_model:
            _warn(
                warnings,
                f"hull {module_id} ({hull_name}) uses {model or 'no model'}, "
                f"but the toolkit loads the mesh of {mesh_hull} "
                f"({mesh_model or 'no model'}); its mounts are placed on that mesh",
            )
        return module_id, param_index
    choices = ", ".join(f"{mid} ({name})" for name, mid in pairs) or "none"
    raise ValueError(f"hull {hull!r} is not a hull of {param_index}; its hulls: {choices}")


def _check_hull_export_vehicle(
    placements_json: Path, hull_upgrade: str, param_index: str,
) -> None:
    """Fail when the export placed mounts from another Vehicle than the
    one ``hull_upgrade`` belongs to.

    The toolkit binds the Vehicle its placements name as
    ``ship.param_index``; an upgrade id that is not one of that Vehicle's
    hulls selects no mounts, and the export then carries none. Raises
    :class:`StepError` (step ``export_hull``) on a mismatch or when the
    placements cannot be read.
    """
    try:
        with open(placements_json, "rb") as f:
            doc = json.loads(f.read().decode("utf-8"))
        bound = str(((doc.get("ship") or {}).get("param_index")) or "")
    except Exception as e:
        raise StepError(
            step="export_hull",
            underlying=e,
            detail=f"hull {hull_upgrade}: placements unreadable, export not checked",
        ) from e
    if bound != param_index:
        raise StepError(
            step="export_hull",
            underlying=ValueError(
                f"the export bound Vehicle {bound or '(none)'!r}, but hull "
                f"{hull_upgrade} belongs to {param_index}"
            ),
            detail=(
                f"hull {hull_upgrade}: mounts placed from {bound or 'no Vehicle'}; "
                f"pass --toolkit-ship {param_index} --gameparams-ship-id {param_index}"
            ),
        )


def _load_placements_with_id_override(
    placements_path: Path,
    gameparams_ship_id: str | None,
    config: PipelineConfig | None,
) -> dict[str, Any] | None:
    """Read placements + override ``placements.ship`` for a different Vehicle.

    Returns the parsed-and-corrected dict, or ``None`` when no override
    is needed.
    """
    if not gameparams_ship_id:
        return None
    try:
        with open(placements_path, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    pl_ship = doc.get("ship") or {}
    if not isinstance(pl_ship, dict):
        return None
    pl_param_index = pl_ship.get("param_index")
    try:
        _ensure_gameparams_dump(config=config)
    except Exception:
        return None
    try:
        target = _gp_read.get_ship(gameparams_ship_id)
    except Exception:
        return None
    if not isinstance(target, dict):
        return None
    target_index = target.get("index")
    if not target_index:
        return None
    if pl_param_index and target_index == pl_param_index:
        return None  # toolkit already picked the right Vehicle

    ti = target.get("typeinfo") or {}
    new_tier = target.get("level")
    new_nation = ti.get("nation") or pl_ship.get("nation") or ""
    new_species = ti.get("species") or pl_ship.get("species") or ""

    new_display_name: str | None = None
    try:
        db = _localization.load()
        candidate = db.get(f"IDS_{target_index.upper()}")
        if candidate:
            new_display_name = candidate
    except Exception:
        pass
    if not new_display_name:
        full_name = target.get("name") or ""
        if "_" in full_name:
            new_display_name = full_name.split("_", 1)[1]
        else:
            new_display_name = full_name or pl_ship.get("display_name", "")

    new_ship = dict(pl_ship)
    new_ship["param_index"] = target_index
    new_ship["tier"] = new_tier
    new_ship["nation"] = new_nation
    new_ship["species"] = new_species
    new_ship["display_name"] = new_display_name
    doc["ship"] = new_ship
    return doc


# Key the per-hull export writes into each ``per_hull/<hull>.placements.json``:
# the exact ``_Hull`` upgrade id the snapshot was exported for. A snapshot
# is reused only while its stamp and its ``ship.param_index`` name the
# hull and ship being scaffolded.
_PER_HULL_STAMP_KEY = "hull_upgrade"


def _per_hull_snapshot_current(path: Path, module_id: str, param_index: str) -> bool:
    """True when ``path`` is a per-hull snapshot exported for ``module_id``
    of the ship ``param_index`` (its stamp and bound Vehicle match).

    Snapshots without a stamp predate it. Some were exported with a bare
    hull letter, which the toolkit matched as a substring of the wrong
    upgrade id, so their mounts can repeat another hull's; they are not
    trusted and get exported again.
    """
    try:
        with open(path, "rb") as f:
            doc = json.loads(f.read().decode("utf-8"))
    except Exception:
        return False
    if not isinstance(doc, dict):
        return False
    bound = str(((doc.get("ship") or {}).get("param_index")) or "")
    return doc.get(_PER_HULL_STAMP_KEY) == module_id and bound == param_index


def _export_per_hull_placements(
    *,
    toolkit_name: str,
    gm3d_dir: Path,
    gameparams_ship_id: str | None,
    doc_wg_ship_id: str | None,
    config: PipelineConfig | None,
    warnings: list[str] | None = None,
) -> dict[str, Path]:
    """Run ``wowsunpack export-ship --hull <upgrade id>`` for every hull tier.

    Each snapshot lands in ``per_hull/<hull>.placements.json`` stamped with
    the upgrade id it was exported for (``_PER_HULL_STAMP_KEY``). A snapshot
    already on disk is reused only when its stamp and bound Vehicle match
    (:func:`_per_hull_snapshot_current`); any other is exported again. The
    toolkit is given the ship's param index, so it binds the Vehicle the
    upgrade ids belong to even when several Vehicles share the model
    directory ``toolkit_name`` names; an export that still binds another
    Vehicle is dropped with a warning.
    """
    try:
        _ensure_gameparams_dump(config=config)
    except Exception:
        return {}

    ship_id = gameparams_ship_id or doc_wg_ship_id
    if not ship_id:
        return {}
    try:
        ship_dict = _gp_read.get_ship(ship_id)
    except Exception:
        return {}
    if not isinstance(ship_dict, dict):
        return {}

    hulls = _enumerate_hull_names(ship_dict)
    if len(hulls) <= 1:
        return {}
    param_index = str(ship_dict.get("index") or "")

    out_dir = gm3d_dir / _PER_HULL_DIRNAME
    out_dir.mkdir(parents=True, exist_ok=True)

    import tempfile
    out: dict[str, Path] = {}
    for hull_name, module_id in hulls:
        placements_path = out_dir / f"{hull_name}.placements.json"
        if not module_id:
            continue
        if _per_hull_snapshot_current(placements_path, module_id, param_index):
            out[hull_name] = placements_path
            continue
        # Select the hull by its exact upgrade id. The toolkit matches a
        # bare letter as a case-insensitive substring of the upgrade ids
        # before it tries the "<letter>_" hull prefix, so "B" picks
        # "PJUH706_Fubuki_1942" (the "b" in "Fubuki") and the B snapshot
        # silently repeats the A hull's mounts.
        with tempfile.NamedTemporaryFile(suffix=".glb", delete=False) as tmp_glb:
            tmp_glb_path = Path(tmp_glb.name)
        try:
            _toolkit_export_ship(
                param_index or toolkit_name, tmp_glb_path,
                hull=module_id,
                accessories="exclude",
                placements_json=placements_path,
                no_textures=True,
                config=config,
            )
        finally:
            try:
                tmp_glb_path.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            with open(placements_path, "rb") as f:
                snap = json.loads(f.read().decode("utf-8"))
        except Exception as e:
            _warn(warnings, f"per-hull snapshot {hull_name} ({module_id}) unreadable ({e}); dropped")
            placements_path.unlink(missing_ok=True)
            continue
        bound = str(((snap.get("ship") or {}).get("param_index")) or "")
        if param_index and bound != param_index:
            _warn(
                warnings,
                f"per-hull snapshot {hull_name} ({module_id}) bound Vehicle "
                f"{bound or '(none)'}, not {param_index}; dropped",
            )
            placements_path.unlink(missing_ok=True)
            continue
        snap[_PER_HULL_STAMP_KEY] = module_id
        with open(placements_path, "wb") as f:
            f.write(json.dumps(snap, indent=2, ensure_ascii=False).encode("utf-8"))
        out[hull_name] = placements_path
    return out


def _collect_per_hull_placements(gm3d_dir: Path) -> dict[str, Path]:
    """Discover per-hull placements files from disk."""
    out_dir = gm3d_dir / _PER_HULL_DIRNAME
    out: dict[str, Path] = {}
    if not out_dir.is_dir():
        return out
    for f in sorted(out_dir.glob("*.placements.json")):
        hull_name = f.name[: -len(".placements.json")]
        if hull_name:
            out[hull_name] = f
    return out


def _placements_hull(
    placements_json: Path | None,
    per_hull_files: dict[str, Path],
    *,
    preferred: str | None,
) -> str | None:
    """Return the hull whose per-hull placements carry exactly the mounts of
    the export's own placements file (the source of the render doc).

    Mounts compare as ``(section, hp_name, asset_id)`` sets. Unlike
    :func:`_detect_rendered_hull`'s best-overlap score, a hull whose mounts
    are a superset (Kagero's ``B_Hull`` adds AA guns to ``A_Hull``'s) does
    not match. Hulls with identical mounts (``A_Hull`` / ``A_Hull_TIER2``)
    resolve to ``preferred`` when it is one of them, else to the first hull
    name in sort order. Falls back to ``preferred`` when nothing matches
    exactly or a file is unreadable.
    """
    def keyset(path: Path) -> set[tuple[str, str, str]]:
        with open(path, "rb") as f:
            d = json.loads(f.read().decode("utf-8"))
        return {
            (sec, e.get("hp_name"), e.get("asset_id"))
            for sec in ("turrets", "secondaries", "antiair", "torpedoes", "accessories")
            for e in (d.get(sec) or [])
            if isinstance(e, dict)
        }

    if placements_json is None or not Path(placements_json).is_file():
        return preferred
    try:
        target = keyset(Path(placements_json))
        exact = [h for h, p in per_hull_files.items()
                 if Path(p).is_file() and keyset(Path(p)) == target]
    except Exception:
        return preferred
    if not exact:
        return preferred
    if preferred in exact:
        return preferred
    return sorted(exact)[0]


def _detect_rendered_hull(doc: dict[str, Any], active_hull: str | None) -> str | None:
    """Return the hull whose per-hull mount set best matches the rendered
    top-level placements.

    The toolkit's default ``export-ship`` (and mesh-swap variant routing)
    can render a hull tier other than the gameplay-active one — typically
    the *stock* hull, whose secondary / AA loadout differs from the upgraded
    hull. Stamping upgraded-hull arcs onto a stock-rendered model leaves the
    mismatched mounts wrong (empty, or aliased to a gun that isn't in the
    GLB). Matching by ``(section, hp_name, asset_id)`` recovers the hull
    actually in the GLB so gameplay + the top-level alias can follow it.

    Returns ``active_hull`` (no override) when it already matches at least
    as well as any other hull — the normal case, so non-variant ships and
    ships rendered at their active hull are unaffected. Returns ``None``
    when there's no ``hulls`` block to compare against.

    Must be called BEFORE :func:`sidecar.alias_active_hull_to_top_level`,
    while the top-level arrays still hold the toolkit's rendered placements.
    """
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or len(hulls) < 2:
        return None

    def keyset(container: dict[str, Any]) -> set[tuple[str, str, str]]:
        out: set[tuple[str, str, str]] = set()
        for sec in ("turrets", "secondaries", "antiair", "torpedoes"):
            for e in container.get(sec) or []:
                if not isinstance(e, dict):
                    continue
                hp, aid = e.get("hp_name"), e.get("asset_id")
                if isinstance(hp, str) and isinstance(aid, str):
                    out.add((sec, hp, aid))
        return out

    top = keyset(doc)
    if not top:
        return None
    scores = {
        name: len(top & keyset(he))
        for name, he in hulls.items()
        if isinstance(he, dict)
    }
    if not scores:
        return None
    best = max(scores, key=lambda k: scores[k])
    active_score = scores.get(active_hull, -1) if active_hull else -1
    if best != active_hull and scores[best] > active_score:
        return best
    return active_hull


# ---------------------------------------------------------------------------
# GameParams autofill passes (lifted)
# ---------------------------------------------------------------------------


def _absorb_gameparams_passes(
    doc: dict,
    *,
    ship: str,
    config: PipelineConfig | None,
    toolkit_armor_data: dict | None,
    gameparams_ship_id: str | None = None,
    gm3d_dir: Path | None = None,
    active_placements_json: Path | None = None,
    warnings: list[str] | None = None,
    derived: set[str] | None = None,
) -> dict:
    """Run the GameParams-driven autofill passes (schema v3.1).

    ``derived`` collects the sections the passes worked out, those they found
    the ship not to have included; one whose pass failed stays out."""
    derived = set() if derived is None else derived
    ship_id = gameparams_ship_id or (doc.get("ship") or {}).get("wg_ship_id")
    if not ship_id:
        return doc

    try:
        _ensure_gameparams_dump(config=config)
    except Exception as e:
        _warn(warnings, f"gameparams autofill skipped — cache unavailable ({e})")
        return doc

    try:
        full_id = _gp_read.resolve_ship_id(ship_id)
        ship_dict = _gp_read.get_ship(ship_id)
    except Exception as e:
        _warn(warnings, f"gameparams autofill skipped — load failed ({e})")
        return doc
    if ship_dict is None:
        _warn(warnings, f"gameparams autofill: ship {ship_id!r} not in cache")
        return doc

    components = _gp_autofill.resolve_components(ship_dict, hull_choice="upgraded")
    derived.update(_AUTOFILL_SECTIONS)

    # Pass 1: ship metadata + movement (maneuverability) stats from the
    # gameplay-active hull/engine (before any rendered-hull reassignment below).
    try:
        movement = _gp_autofill.ship_movement_extras(components)
        hull_size_m = _gp_autofill.ship_hull_size_extras(components)
        doc = sidecar.absorb_gameparams_ship(
            doc, ship_dict, full_ship_id=full_id, movement=movement,
            hull_size_m=hull_size_m,
        )
    except Exception as e:
        derived.difference_update(("ship",))
        _warn(warnings, f"gameparams ship-extras failed ({e})")

    # Pass 2: variants summary
    try:
        summary = _gp_autofill.variants_summary(ship_dict)
        if summary:
            doc = sidecar.absorb_gameparams_variants(doc, ship_dict, summary=summary)
    except Exception as e:
        derived.difference_update(("variants",))
        _warn(warnings, f"gameparams variants failed ({e})")

    # Pass 2b: per-hull placement snapshots (schema v3.2)
    try:
        per_hull_files: dict = {}
        if gm3d_dir is not None:
            per_hull_files = dict(_collect_per_hull_placements(gm3d_dir))
        # Only this ship's hulls: a folder scaffolded earlier for another
        # Vehicle that shares the model (Baltimore's PASC017 and PASC108)
        # can still hold that Vehicle's snapshots.
        ship_hulls = {name for name, _mid in _enumerate_hull_names(ship_dict)}
        if ship_hulls:
            per_hull_files = {
                h: p for h, p in per_hull_files.items() if h in ship_hulls
            }
        active_hull = (doc.get("variants") or {}).get("active_hull")
        if (active_hull and active_placements_json is not None
                and Path(active_placements_json).is_file()
                and active_hull not in per_hull_files):
            per_hull_files[active_hull] = Path(active_placements_json)
        if per_hull_files:
            doc = sidecar.absorb_per_hull_placements(
                doc, per_hull_files, ship_dict=ship_dict,
            )
            # The toolkit may render a hull tier other than the gameplay-
            # active one (mesh-swap variants render the stock hull, whose
            # secondary / AA guns differ from the upgraded hull). Detect the
            # hull actually in the GLB and resolve weapon arcs + alias the
            # top-level from it, so per-mount fields and asset_ids match the
            # rendered meshes instead of an unequipped hull tier.
            rendered_hull = _detect_rendered_hull(doc, active_hull)
            if rendered_hull and rendered_hull != active_hull:
                stock_hull = (doc.get("variants") or {}).get("stock_hull")
                hull_choice = (
                    "stock" if rendered_hull == stock_hull else rendered_hull
                )
                components = _gp_autofill.resolve_components(
                    ship_dict, hull_choice=hull_choice,
                )
                doc = sidecar.alias_active_hull_to_top_level(
                    doc, hull_name=rendered_hull,
                )
                _warn(
                    warnings,
                    f"rendered hull {rendered_hull!r} != gameplay-active "
                    f"{active_hull!r}; resolving weapon arcs + top-level mounts "
                    f"from the rendered hull",
                )
            else:
                doc = sidecar.alias_active_hull_to_top_level(doc)
            # Record the hull whose mounts the export's placements (and so
            # the render doc built from them) carry, so a consumer showing a
            # hull's linked skin knows the hull on screen.
            shown_hull = _placements_hull(
                active_placements_json, per_hull_files,
                preferred=rendered_hull or active_hull,
            )
            if (shown_hull and isinstance(doc.get("variants"), dict)
                    and shown_hull in (doc.get("hulls") or {})):
                doc = {
                    **doc,
                    "variants": {**doc["variants"], "rendered_hull": shown_hull},
                }
    except Exception as e:
        derived.difference_update(("variants", "hulls"))
        _warn(warnings, f"per-hull mount index failed ({e})")

    # Pass 3: per-placement gameplay autofill
    try:
        doc = mounts_pass(doc, ship_dict, components=components)
    except Exception as e:
        derived.difference_update(sidecar.PLACEMENT_SECTIONS)
        _warn(warnings, f"gameparams mount autofill failed ({e})")

    # Pass 3b: the same per-placement fields on every hulls.<H> snapshot,
    # each from its own hull's components (hull_components), so a consumer
    # that equips another hull reads its arcs and miscFilter there.
    try:
        doc = hull_mounts_pass(doc, ship_dict)
    except Exception as e:
        derived.difference_update(("hulls",))
        _warn(warnings, f"gameparams per-hull mount autofill failed ({e})")

    # Pass 3c: each hull's in-game name (global.mo), for a consumer's hull picker.
    try:
        doc = hull_names_pass(doc, ship_dict, db=_hull_name_db(config))
    except Exception as e:
        derived.difference_update(("hulls",))
        _warn(warnings, f"hull display names failed ({e})")

    # Pass 3d: the wreck model of every hull's mounts (dead_asset_id on every
    # hulls.<H> entry, by the top level's VFS rule), so a consumer that shows
    # another hull finds the wreck of a mount only that hull places.
    try:
        doc = hull_wrecks_pass(
            doc, ship_dict, manifest_path=toolkit_vfs.default_manifest_path(config),
        )
    except Exception as e:
        derived.difference_update(("hulls",))
        _warn(warnings, f"hull wreck models failed ({e})")

    # Pass 4: per-mount armor + barbettes
    try:
        doc = mount_armor_pass(doc, ship_dict, components=components)
        hull = components.get("hull") or {}
        if toolkit_armor_data and isinstance(toolkit_armor_data, dict):
            gp_armor = (hull.get("armor") if isinstance(hull, dict) else None) or {}
            # ``armor_diffs`` is the cross-validate report (not the
            # outer-scope ``warnings`` accumulator — kept distinct for
            # clarity).
            armor_diffs = _gp_autofill.cross_validate_armor(
                toolkit_armor_data.get("materials_table", {}),
                gp_armor,
            )
            for line in armor_diffs[:5]:
                _warn(warnings, f"armor cross-validate: {line}")
    except Exception as e:
        derived.discard("armor")  # the export's part alone is not the whole section
        _warn(warnings, f"gameparams armor failed ({e})")

    # Pass 5: per-cube hitbox classification
    try:
        classification = _gp_autofill.classify_splash_boxes(ship_dict, components)
        if classification.get("boxes") or classification.get("hit_locations"):
            doc = sidecar.absorb_gameparams_hitbox(
                doc,
                boxes=classification.get("boxes"),
                hit_locations=classification.get("hit_locations"),
            )
    except Exception as e:
        _warn(warnings, f"gameparams hitbox failed ({e})")

    # Pass 6: per-torpedo PAPT* enrichment
    try:
        doc = torpedo_profiles_pass(doc, ship_dict)
    except Exception as e:
        _warn(warnings, f"gameparams torpedo profiles failed ({e})")

    # Pass 6b: per-ship camera trajectory ellipses (the GameParams ``Cameras``
    # component → ``doc.camera``, schema wg_cameras_v1). Drives the consumer's
    # WG-faithful 3rd-person / observe / binocular orbit
    # (reference/engine/wg_battle_camera.md). Pure pass-through; best-effort.
    try:
        cameras = ship_dict.get("Cameras") if isinstance(ship_dict, dict) else None
        if isinstance(cameras, dict):
            doc = sidecar.absorb_gameparams_camera(doc, cameras)
    except Exception as e:
        derived.difference_update(("camera",))
        _warn(warnings, f"gameparams camera failed ({e})")

    # Pass 7: particle effect attachments (schema v4 — record decode +
    # texture extraction moved to the shared library/particles artefact).
    # Per-ship sidecar carries only ``effects.attachments``; the matching
    # Effect records live in ``library/particles/records.json`` keyed by
    # ``particle_path``. First scaffold on a fresh workspace builds the
    # library (one decode pass over assets.bin + one texture extract);
    # subsequent scaffolds reuse the cached artefact via mtime check.
    # Best-effort: a missing assets.bin degrades to a warning, never
    # blocks the rest of the sidecar build.
    try:
        attachments = _gp_autofill.collect_all_particle_attachments(
            ship_dict, components,
        )
        if attachments:
            # Resolve hull EP_* effect-point world positions from the
            # toolkit-emitted `{ship}_skel_ext.json` (the `_ep` segment
            # records are keyed by Murmur3(EP_node_name)). Best-effort:
            # ships without `_ep` data keep name-only attachments.
            try:
                sx_json = (
                    (gm3d_dir / f"{ship}_skel_ext.json") if gm3d_dir else None
                )
                ep_stats = _gp_autofill.resolve_hull_effect_positions(
                    attachments, sx_json,
                )
                if ep_stats["hull"]:
                    print(
                        f"  effects: hull EP_ positions "
                        f"{ep_stats['resolved']}/{ep_stats['hull']} resolved",
                    )
            except Exception as e:
                _warn(warnings, f"gameparams effects: EP_ positions failed ({e})")
            try:
                from . import library_particles as _lib_particles
                lib_status = _lib_particles.ensure_built(config=config)
                if lib_status["status"] == "built":
                    print(
                        f"  effects: library built — "
                        f"{lib_status['paths_decoded']} records, "
                        f"{lib_status['textures_extracted']} textures",
                    )
                    if lib_status.get("textures_missing"):
                        _warn(
                            warnings,
                            f"effects textures: "
                            f"{lib_status['textures_missing']} unresolvable",
                        )
            except Exception as e:
                _warn(warnings, f"gameparams effects: library build failed ({e})")
            # Weapon-bound rows per hull, for the mounts and ammo each hull
            # places; the top level carries the rendered hull's (pass 3).
            by_hull = effects_by_hull(doc, ship_dict)
            shown_rows = _rendered_weapon_effects(doc, ship_dict, by_hull)
            if shown_rows is not None:
                attachments = _gp_autofill.replace_weapon_effect_rows(
                    attachments, shown_rows,
                )
            doc = sidecar.absorb_gameparams_effects(
                doc, attachments=attachments, by_hull=by_hull,
            )
    except Exception as e:
        derived.difference_update(("effects",))
        _warn(warnings, f"gameparams effects failed ({e})")

    # Pass 8: death presentation (the death sequence's particles, the sinking effects and
    # their depth windows, the sink rows). Best-effort.
    try:
        from ..resolve import death_presentation as _death
        cfg = config or PipelineConfig.load()
        block = _death.collect_death_block(
            components.get("hull") or {},
            cache_root=_death.sequence_cache_root(cfg),
            config=cfg,
        )
        doc = sidecar.absorb_death_presentation(doc, block)
    except Exception as e:
        derived.difference_update(("death",))
        _warn(warnings, f"gameparams death presentation failed ({e})")

    # Pass 9: air operations (launchpad, deck spots, take-off and landing
    # runs, catapults) from the rendered hull's airArmament and the export's
    # air_ops_nodes. Ships that launch no planes, and exports made before the
    # toolkit wrote air_ops_nodes, get no block (a water launchpad without
    # catapults needs no nodes and always gets one). Best-effort.
    try:
        from ..resolve import air_ops as _air_ops
        nodes = None
        if active_placements_json is not None and Path(active_placements_json).is_file():
            with open(active_placements_json, "rb") as f:
                nodes = json.loads(f.read().decode("utf-8")).get("air_ops_nodes")
        air_warnings: list[str] = []
        block = _air_ops.collect_air_ops_block(
            components.get("airArmament"),
            nodes,
            hull_component=components.get("__active_hull_id__"),
            warnings=air_warnings,
        )
        doc = sidecar.absorb_air_ops(doc, block)
        if air_warnings and not block:
            derived.discard("air_ops")  # the ship has air arms, their nodes could not be read
        for line in air_warnings:
            _warn(warnings, line)
    except Exception as e:
        derived.difference_update(("air_ops",))
        _warn(warnings, f"gameparams air ops failed ({e})")

    # Pass 10: air defence (the AA auras: range band, ring, continuous
    # damage, hit chance, flak) of the rendered hull and of every hull.
    # Every ship gets a block; one without AA has no auras. Best-effort.
    try:
        doc = air_defense_pass(doc, ship_dict)
    except Exception as e:
        derived.difference_update(("air_defense",))
        _warn(warnings, f"gameparams air defense failed ({e})")

    # Pass 11: upgrade modules (every module with the numbers it changes on
    # each hull it fits; per hull the fitted one). Reads the hull snapshots
    # the passes above filled. Best-effort.
    try:
        doc = modules_pass(doc, ship_dict, db=_hull_name_db(config), config=config)
    except Exception as e:
        derived.difference_update(("modules",))
        _warn(warnings, f"gameparams modules failed ({e})")

    return doc


def _exact_mount_hull(doc: dict[str, Any], preferred: str | None) -> str | None:
    """The hull of ``doc.hulls`` whose mounts equal the top-level mounts.

    Mounts compare as ``(section, hp_name, asset_id)`` sets over the weapon
    sections (the top-level ``accessories`` also carry decoratives merged in
    after the per-hull snapshots), so unlike :func:`_detect_rendered_hull`'s
    best overlap a hull whose mounts are a superset of the rendered ones does
    not match. Ties resolve to ``preferred`` when it is one of them, else to
    the first name in sort order; ``None`` when no hull matches.
    """
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or not hulls:
        return None

    def keyset(container: dict[str, Any]) -> set[tuple[str, str, str]]:
        return {
            (sec, e.get("hp_name"), e.get("asset_id"))
            for sec in ("turrets", "secondaries", "antiair", "torpedoes")
            for e in (container.get(sec) or [])
            if isinstance(e, dict)
        }

    target = keyset(doc)
    exact = [name for name, he in hulls.items() if isinstance(he, dict) and keyset(he) == target]
    if not exact:
        return None
    if preferred in exact:
        return preferred
    return sorted(exact)[0]


def rendered_hull_name(doc: dict[str, Any]) -> str | None:
    """The hull the export renders.

    ``variants.rendered_hull`` (the hull whose mounts the export's placements
    carry). A sidecar written before that field existed falls back to the hull
    in its ``hulls`` block whose mounts equal the top-level ones exactly (the
    rule ``rendered_hull`` is set by, :func:`_placements_hull`), then to
    :func:`_detect_rendered_hull`'s best overlap, then to the active hull.
    """
    variants = doc.get("variants") or {}
    active = variants.get("active_hull")
    return (
        variants.get("rendered_hull")
        or _exact_mount_hull(doc, active)
        or _detect_rendered_hull(doc, active)
        or active
    )


def hull_components(doc: dict[str, Any], ship_dict: dict[str, Any], hull: str | None) -> dict[str, Any]:
    """Resolve the GameParams components of ``hull`` as the mount pass does.

    The active hull resolves ``upgraded`` and the stock hull ``stock`` (every
    module ucType at its chain end or root), any other hull by its name (the
    ``_Hull``-derived slots follow it, the other modules stay upgraded).
    """
    variants = doc.get("variants") or {}
    choice = "upgraded"
    if hull and hull != variants.get("active_hull"):
        choice = "stock" if hull == variants.get("stock_hull") else hull
    return _gp_autofill.resolve_components(ship_dict, hull_choice=choice)


def effects_by_hull_rows(doc: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """``doc.effects.by_hull`` as hull -> rows (empty when absent)."""
    by_hull = (doc.get("effects") or {}).get("by_hull") or {}
    return {
        name: entry.get("attachments") or []
        for name, entry in by_hull.items()
        if isinstance(entry, dict)
    }


def _placements(container: dict[str, Any]) -> list[dict[str, Any]]:
    """The placement entries of a sidecar or ``hulls.<H>`` snapshot, in
    :data:`sidecar.PLACEMENT_SECTIONS` order."""
    return [
        item
        for section in sidecar.PLACEMENT_SECTIONS
        for item in container.get(section) or []
        if isinstance(item, dict)
    ]


def hull_weapon_effects(
    doc: dict[str, Any], ship_dict: dict[str, Any], hull: str,
    container: dict[str, Any],
) -> list[dict[str, Any]]:
    """The weapon-bound effect rows of ``hull`` for the mounts ``container``
    places (``hulls.<hull>``, or the top level for its rendered hull).

    The components are the hull's (:func:`hull_components`), with each placed
    mount taken from the component the placement fields come from (the slot
    component that holds the placed model, pass 3/3b) and its ammo from the
    placement's ``ammo_ids``
    (:func:`gameparams_autofill.collect_placed_weapon_effects`). So gun rows
    carry the muzzle intensity of the mount on screen and the munition rows
    cover exactly the ammo the placements fire.
    """
    return _gp_autofill.collect_placed_weapon_effects(
        ship_dict, hull_components(doc, ship_dict, hull), _placements(container),
    )


def effects_by_hull(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Every ``hulls`` entry's weapon-bound effect rows (mount rows of guns and
    event weapons, then the munition rows of their ammo), each for the mounts
    that hull places (:func:`hull_weapon_effects`). The rendered hull's are the
    top level's: a consumer that shows it fires what the top level places, also
    where that names another fitted torpedo than the snapshot. Empty when the
    sidecar has fewer than two hulls: the top-level rows then cover the only
    hull."""
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or len(hulls) < 2:
        return {}
    shown = rendered_hull_name(doc)
    return {
        name: hull_weapon_effects(doc, ship_dict, name, doc if name == shown else entry)
        for name, entry in hulls.items()
        if isinstance(entry, dict)
    }


def _rendered_weapon_effects(
    doc: dict[str, Any], ship_dict: dict[str, Any],
    by_hull: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]] | None:
    """The rendered hull's weapon-bound rows (``by_hull`` entry, else built
    from the top-level placements for a single-hull sidecar); ``None`` when the
    sidecar names no hull, so the caller keeps the rows it collected."""
    shown = rendered_hull_name(doc)
    if not isinstance(shown, str) or shown not in (doc.get("hulls") or {}):
        return None
    if shown in by_hull:
        return by_hull[shown]
    return hull_weapon_effects(doc, ship_dict, shown, doc)


def effects_pass(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, Any]:
    """Re-derive the weapon-bound effect rows of an existing sidecar.

    ``effects.by_hull`` for every hull, the top-level weapon rows from the
    rendered hull (:func:`rendered_hull_name`), ``effects.laser_beam``; the
    hull, ``aa_aura`` and map rows stay as they are (their EP positions came
    from the export's skel_ext). Every exterior that carries an ``effects``
    payload gets the same weapon rows with its weapon-path substitutions
    applied (:func:`..resolve.exterior_effects.substitute_weapon_rows`), its
    own rows otherwise kept.
    """
    from ..resolve.exterior_effects import exterior_weapon_effects

    effects = doc.get("effects")
    if not isinstance(effects, dict) or not effects.get("attachments"):
        return doc
    by_hull = effects_by_hull(doc, ship_dict)
    attachments = effects["attachments"]
    shown_rows = _rendered_weapon_effects(doc, ship_dict, by_hull)
    if shown_rows is not None:
        attachments = _gp_autofill.replace_weapon_effect_rows(attachments, shown_rows)
    new = sidecar.absorb_gameparams_effects(doc, attachments=attachments, by_hull=by_hull)
    exteriors = new.get("exteriors")
    if isinstance(exteriors, list):
        records = []
        for rec in exteriors:
            payload = rec.get("effects") if isinstance(rec, dict) else None
            if not isinstance(payload, dict) or not isinstance(payload.get("attachments"), list):
                records.append(rec)
                continue
            exterior = _gp_read.get_exterior(rec.get("exterior_id") or "") or {}
            records.append({**rec, "effects": exterior_weapon_effects(
                payload, exterior, attachments, by_hull,
            )})
        new = {**new, "exteriors": records}
    return new


def _shown_components(
    doc: dict[str, Any], ship_dict: dict[str, Any], components: dict[str, Any] | None,
) -> dict[str, Any]:
    """The components of the hull whose mounts the export placed
    (:func:`mounts_pass` says how ``components`` comes in)."""
    shown = (doc.get("variants") or {}).get("rendered_hull")
    if isinstance(shown, str) and shown in (doc.get("hulls") or {}):
        return hull_components(doc, ship_dict, shown)
    if components is not None:
        return components
    return hull_components(doc, ship_dict, rendered_hull_name(doc))


def mount_armor_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any],
    *,
    components: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write ``armor.mount_armor`` and ``armor.barbettes`` (scaffold pass 4).

    A hardpoint's armour is that of the mount placed there: a ship whose
    modules put another gun on the same hardpoint (Mogami's 155 mm and 203 mm
    turrets) gets the plates of the gun on screen, not of the upgraded
    module's. The hull is the one :func:`mounts_pass` reads.
    """
    shown = _shown_components(doc, ship_dict, components)
    placed = _gp_autofill.placed_components(ship_dict, shown, _placements(doc))
    mount_armor = _gp_autofill.collect_mount_armor(placed)
    barbettes = _gp_autofill.collect_barbettes(shown.get("hull") or {})
    if not mount_armor and not barbettes:
        return doc
    return sidecar.absorb_gameparams_armor(doc, mount_armor=mount_armor, barbettes=barbettes)


def mounts_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any],
    *,
    components: dict[str, Any] | None = None,
    keep_fields: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Stamp the per-placement GameParams fields on the top-level placements
    (scaffold pass 3).

    The fields follow the hull whose mounts the export placed
    (``variants.rendered_hull``, an exact mount match), as
    ``hulls.<rendered_hull>`` does in :func:`hull_mounts_pass`. The
    best-overlap detection resolves a tie to the active hull (Kagero's B_Hull
    holds all of A_Hull's mounts plus AA guns), which would stamp the upgraded
    modules' numbers on the stock hull's mounts. A sidecar that names no
    rendered hull among its ``hulls`` uses ``components`` (the scaffold's
    resolve), else :func:`hull_components` of :func:`rendered_hull_name`.
    Each placement gets :func:`gameparams_autofill.autofill_for_placement`:
    ``misc_filter``, arcs, reload, barrels, ``ammo_ids``, ``hit_location``, ...
    except the fields named in ``keep_fields``, which keep their values.
    """
    mount_components = _shown_components(doc, ship_dict, components)
    autofill_by_hp: dict[str, dict] = {}
    for section in sidecar.PLACEMENT_SECTIONS:
        for entry in doc.get(section) or []:
            if not isinstance(entry, dict):
                continue
            hp = entry.get("hp_name")
            if not isinstance(hp, str) or hp in autofill_by_hp:
                continue
            fields = _gp_autofill.autofill_for_placement(
                ship_dict, mount_components, hp, entry.get("asset_id"),
            )
            for name in keep_fields:
                fields.pop(name, None)
            if fields:
                autofill_by_hp[hp] = fields
    if not autofill_by_hp:
        return doc
    return sidecar.absorb_gameparams_mounts(doc, autofill_by_hp)


def _keep_autofilled_ammo(doc: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """``doc`` without the ``ammo_ids`` of the placements ``existing`` already
    names ammo for, so that merging it over ``existing`` keeps theirs.

    For a scaffold that skips the autofill (every ingest ends with one, to fold
    the decoratives in). The export names a placement's ammo from the hull
    module's first listed component, :func:`mounts_pass` from the component the
    placement's reload and arcs come from. Merged last, the export's put the
    stock torpedo back into upgraded tubes (Cachalot, U-69) at the end of each
    ingest. It is the one field both write with different values.
    """
    named = {
        (section, item.get("instance_id"))
        for section in sidecar.PLACEMENT_SECTIONS
        for item in existing.get(section) or []
        if isinstance(item, dict) and item.get("ammo_ids")
    }
    out = dict(doc)
    for section in sidecar.PLACEMENT_SECTIONS:
        if isinstance(doc.get(section), list):
            out[section] = [
                {k: v for k, v in item.items() if k != "ammo_ids"}
                if isinstance(item, dict) and (section, item.get("instance_id")) in named
                else item
                for item in doc[section]
            ]
    return out


def mounts_refresh_pass(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, Any]:
    """:func:`mounts_pass` over a sidecar already in the workspace (the
    refresh pass ``mounts``). A mesh-swap variant folder (its ship block lists
    ``variant_swapped_asset_ids``) keeps its placements' ``misc_filter``: the
    scaffold's variant swap writes the variant's own after pass 3 (Azur
    Hindenburg's AzurLane gun deck, Azur Massachusetts' renamed attachments),
    and pass 3 alone would put the base ship's back. Each section keeps its
    order (the merge lists the stamped entries first, which on Baltimore_1944
    would move 27 accessories and change nothing else)."""
    variant = bool((doc.get("ship") or {}).get("variant_swapped_asset_ids"))
    new = mounts_pass(doc, ship_dict, keep_fields=("misc_filter",) if variant else ())
    if new is doc:
        return doc
    out = dict(new)
    for section in sidecar.PLACEMENT_SECTIONS:
        old_items, new_items = doc.get(section), new.get(section)
        if not isinstance(old_items, list) or not isinstance(new_items, list):
            continue
        rank = {
            item.get("instance_id"): i for i, item in enumerate(old_items)
            if isinstance(item, dict) and isinstance(item.get("instance_id"), str)
        }
        out[section] = sorted(
            new_items,
            key=lambda item: rank.get(item.get("instance_id") if isinstance(item, dict) else None, len(rank)),
        )
    return out


def hull_mounts_pass(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, Any]:
    """Stamp the per-placement GameParams fields on every ``hulls.<H>`` snapshot.

    Each hull's placements get :func:`gameparams_autofill.autofill_for_placement`
    from that hull's components (:func:`hull_components`, as the top-level mount
    pass resolves the rendered hull; the component of a slot that holds the
    placed asset when the hull lists several): ``misc_filter``, the arcs
    (``yaw_range_deg``, ``elev_range_deg``, dead zones), reload, barrels,
    ``ammo_ids``, ``display_name``, ``hit_location``, ... So ``hulls.<rendered hull>``
    carries the same fields as the top-level placements, and every other hull
    its own.
    """
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or not hulls:
        return doc
    autofill_by_hull: dict[str, dict[str, dict[str, Any]]] = {}
    for hull_name, entry in hulls.items():
        if not isinstance(entry, dict):
            continue
        components = hull_components(doc, ship_dict, hull_name)
        by_hp: dict[str, dict[str, Any]] = {}
        for section in sidecar.PLACEMENT_SECTIONS:
            for item in entry.get(section) or []:
                hp = item.get("hp_name") if isinstance(item, dict) else None
                if not isinstance(hp, str) or hp in by_hp:
                    continue
                fields = _gp_autofill.autofill_for_placement(
                    ship_dict, components, hp, item.get("asset_id"),
                )
                if fields:
                    by_hp[hp] = fields
        if by_hp:
            autofill_by_hull[hull_name] = by_hp
    return sidecar.absorb_gameparams_hull_mounts(doc, autofill_by_hull)


def hull_wrecks_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any] | None = None,
    *,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Name the wreck model (``dead_asset_id``) of every mount on every
    ``hulls.<H>`` snapshot (:func:`sidecar.absorb_hull_wrecks`), by the VFS rule
    the top-level placements follow: ``<asset_id>_dead`` when the game's file
    system holds that geometry, else ``null``. Without it only the rendered
    hull's mounts (the top level) named a wreck, so a consumer that shows
    another hull had none for the mounts only that hull places. ``ship_dict``
    is unused (the refresh passes' signature). ``manifest_path`` defaults to
    the environment's build's VFS manifest; the callers that hold a config (the
    scaffold, :func:`.refresh_sidecar_passes.refresh_sidecar`) pass their
    build's. A missing manifest leaves ``doc`` as it is and says so on stderr.
    """
    del ship_dict
    path = manifest_path if manifest_path is not None else toolkit_vfs.default_manifest_path()
    if not Path(path).is_file():
        print(f"hull_wrecks_pass: no VFS manifest at {path}; the hulls are left as they are", file=sys.stderr)
        return doc
    return sidecar.absorb_hull_wrecks(doc, _skel_ext_resolve.vfs_dead_stems(path))


def hull_stats_pass(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, Any]:
    """Re-derive ``hulls.<H>.stats`` for every hull from its GameParams hull
    component (:func:`sidecar.extract_hull_stats`, the block the per-hull
    absorb writes): health, rudder time, top speed, turning radius, the
    detection ranges, the fire row and the hit-zone HPs. A consumer that shows
    another hull reads that hull's numbers here (``ship.movement`` and
    ``ballistics.ranges`` carry one hull's). A hull the ship entity does not
    name keeps its block.
    """
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or not hulls or not isinstance(ship_dict, dict):
        return doc
    new_hulls = dict(hulls)
    changed = False
    for hull_name, entry in hulls.items():
        if not isinstance(entry, dict):
            continue
        stats = sidecar.extract_hull_stats(ship_dict, hull_name)
        if not stats or stats == entry.get("stats"):
            continue
        rec = dict(entry)
        rec["stats"] = stats
        new_hulls[hull_name] = rec
        changed = True
    if not changed:
        return doc
    out = dict(doc)
    out["hulls"] = new_hulls
    return out


_HULL_NAME_DB: list[Any] = []


def _hull_name_db(config: PipelineConfig | None = None) -> Any | None:
    """The game's localization catalogue (``global.mo``), loaded once; None
    when the game directory is not configured or the catalogue is missing."""
    if _HULL_NAME_DB:
        return _HULL_NAME_DB[0]
    try:
        cfg = config or PipelineConfig.load()
        db = _localization.load(game_dir=cfg.require_game_dir())
    except Exception:
        return None
    _HULL_NAME_DB.append(db)
    return db


def hull_names_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any] | None = None,
    *,
    db: Any | None = None,
) -> dict[str, Any]:
    """Stamp ``hulls.<H>.display_name``: the name the game gives the hull
    module, ``IDS_<MODULE_ID>`` in ``global.mo`` (``PJUH621_Mogami_1935`` ->
    "Mogami (A)", ``PXUH803_HULL_C`` -> "Prowler-H1", ``PXUH050_...`` ->
    "Hull PSH-1"). A consumer that lets the user pick a hull lists it by this
    name. A hull whose module has no entry keeps no ``display_name`` (any old
    one is dropped). ``ship_dict`` is unused (the refresh passes' shape).
    """
    hulls = doc.get("hulls")
    if not isinstance(hulls, dict) or not hulls:
        return doc
    db = db if db is not None else _hull_name_db()
    if db is None:
        return doc
    new_hulls = dict(hulls)
    changed = False
    for hull_name, entry in hulls.items():
        if not isinstance(entry, dict):
            continue
        module_id = entry.get("module_id")
        name = db.get(f"IDS_{module_id.upper()}") if isinstance(module_id, str) and module_id else None
        name = name.strip() if isinstance(name, str) else None
        if (name or None) == entry.get("display_name"):
            continue
        rec = dict(entry)
        if name:
            rec["display_name"] = name
        else:
            rec.pop("display_name", None)
        new_hulls[hull_name] = rec
        changed = True
    if not changed:
        return doc
    out = dict(doc)
    out["hulls"] = new_hulls
    return out


def rendered_hull_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any] | None = None,
    *,
    ship_dir: Path,
) -> dict[str, Any]:
    """Stamp ``variants.rendered_hull`` as the scaffold does (pass 2b): the
    hull whose per-hull placements file (``models/per_hull/<H>.placements.json``)
    carries exactly the mounts of the export's own placements file
    (``models/<ship>_placements.json``, the source of the render doc), by
    :func:`_placements_hull`, preferring the hull the top-level mounts match
    best (:func:`_detect_rendered_hull`) and else the active hull. Only the
    sidecar's own hulls count: a folder scaffolded earlier for another Vehicle
    can hold that Vehicle's snapshots. For a sidecar scaffolded before the
    field existed (2026-11-10). When no per-hull file matches exactly, the
    pass writes the preferred hull (the best top-level overlap, else the
    active hull), as pass 2b does; it writes nothing when the sidecar has
    fewer than two hulls, no placements file or no per-hull file, or when the
    answer is a hull the sidecar has no entry for. A sidecar that already
    names a hull keeps it. ``ship_dict`` is unused (the refresh passes' shape).
    """
    variants = doc.get("variants")
    hulls = doc.get("hulls")
    if not isinstance(variants, dict) or not isinstance(hulls, dict) or len(hulls) < 2:
        return doc
    if variants.get("rendered_hull") in hulls:
        return doc
    ship_dir = Path(ship_dir)
    gm3d_dir = ship_dir / sidecar.MODELS_SUBDIR
    placements_json = gm3d_dir / f"{ship_dir.name}_placements.json"
    if not placements_json.is_file():
        return doc
    per_hull_files = {
        h: f for h, f in _collect_per_hull_placements(gm3d_dir).items() if h in hulls
    }
    active_hull = variants.get("active_hull")
    if (active_hull and active_hull in hulls and active_hull not in per_hull_files):
        per_hull_files[active_hull] = placements_json
    if not per_hull_files:
        return doc
    preferred = _detect_rendered_hull(doc, active_hull) or active_hull
    shown = _placements_hull(placements_json, per_hull_files, preferred=preferred)
    if not shown or shown not in hulls:
        return doc
    return {**doc, "variants": {**variants, "rendered_hull": shown}}


def ship_class_pass(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, Any]:
    """Re-derive ``ship.class`` from the main battery's caliber
    (:func:`gameparams_autofill.class_from_caliber`, the rule the scaffold
    applies when no class override is given). Only the class changes; the
    ``ship_key`` names every cruiser class ``Cruiser``. A ship whose species
    the rule does not know keeps its class.
    """
    ship = doc.get("ship")
    if not isinstance(ship, dict) or not isinstance(ship_dict, dict):
        return doc
    species = ((ship_dict.get("typeinfo") or {}).get("species") or "").strip() or None
    cls = _gp_autofill.class_from_caliber(
        species, _gp_autofill.resolve_components(ship_dict),
    )
    if not cls or cls == ship.get("class"):
        return doc
    return {**doc, "ship": {**ship, "class": cls}}


def torpedo_profiles_pass(doc: dict[str, Any], ship_dict: dict[str, Any] | None = None) -> dict[str, Any]:
    """Enrich every ``doc.ballistics.torpedoes`` entry from its PAPT* GameParams
    entry (:func:`gameparams_autofill.torpedo_profile_extras`: speed, depth,
    fuze, the hit's flat damage term, ...). ``ship_dict`` is unused (the
    torpedoes are looked up by ammo id); it keeps the refresh passes' shape.
    """
    ballistics_section = doc.get("ballistics") or {}
    torps = ballistics_section.get("torpedoes") if isinstance(ballistics_section, dict) else None
    if not isinstance(torps, dict) or not torps:
        return doc
    extras_by_id: dict[str, dict] = {}
    for ammo_id in torps:
        extras = _gp_autofill.torpedo_profile_extras(ammo_id)
        if extras:
            extras_by_id[ammo_id] = extras
    if not extras_by_id:
        return doc
    return sidecar.absorb_gameparams_torpedoes(doc, extras_by_id)


def air_defense_pass(doc: dict[str, Any], ship_dict: dict[str, Any]) -> dict[str, Any]:
    """Write ``doc.air_defense`` from the ship's GameParams entry.

    The top level holds the auras of the hull the export renders
    (:func:`rendered_hull_name`), ``by_hull`` every hull's; each hull resolves
    through :func:`hull_components`, so ``by_hull[<rendered hull>]`` equals the
    top level.
    """
    from ..resolve import air_defense as _air_defense
    block = _air_defense.collect_air_defense_block(
        ship_dict,
        hull_components(doc, ship_dict, rendered_hull_name(doc)),
        resolve_hull=lambda name: hull_components(doc, ship_dict, name),
    )
    return sidecar.absorb_air_defense(doc, block)


class AirOpsNodesUnavailable(RuntimeError):
    """A ship's launch nodes could not be read, or belong to other placements
    than the sidecar's; the message says which."""


#: How far a mount may stand from its twin in another export of the same hull
#: (matrix elements; the translation is in metres).
_SAME_PLACEMENT_TOL = 1e-3


def _placement_differences(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """What differs between two placements documents' mounts: hardpoint,
    model, instance id or transform, by meaning (the toolkit's output order
    is not stable). Empty when they place the same mounts."""
    def index(doc: dict[str, Any]) -> dict[tuple[Any, ...], list[float]]:
        return {
            (sec, e.get("hp_name"), e.get("asset_id"), e.get("instance_id")):
                [float(v) for v in (e.get("transform") or {}).get("matrix") or []]
            for sec in sidecar.PLACEMENT_SECTIONS
            for e in (doc.get(sec) or [])
            if isinstance(e, dict)
        }

    ia, ib = index(a), index(b)
    out = [f"only in one export: {k}" for k in sorted(set(ia) ^ set(ib), key=str)]
    for k in sorted(set(ia) & set(ib), key=str):
        ma, mb = ia[k], ib[k]
        if len(ma) != len(mb) or any(
            abs(x - y) > _SAME_PLACEMENT_TOL for x, y in zip(ma, mb, strict=False)
        ):
            out.append(f"moved: {k}")
    return out


def _export_air_ops_nodes(
    placements: dict[str, Any], ship_dir: Path, *, config: PipelineConfig | None,
) -> dict[str, Any] | None:
    """The ``air_ops_nodes`` a fresh export of the folder's ship and hull
    writes. Every file goes to a temporary directory; the folder is only read."""
    import tempfile

    ship = str((placements.get("ship") or {}).get("param_index") or "")
    if not ship:
        raise AirOpsNodesUnavailable("the placements file names no param_index")
    hull = None
    deps = ship_dir / "build_deps.json"
    if deps.is_file():
        try:
            hull = (json.loads(deps.read_text(encoding="utf-8")).get("reexport") or {}).get("hull")
        except (OSError, ValueError, AttributeError) as e:
            raise AirOpsNodesUnavailable(f"build_deps.json unreadable ({e})") from e
    with tempfile.TemporaryDirectory(prefix="air_ops_nodes_") as tmp:
        out = Path(tmp) / "placements.json"
        try:
            _toolkit_export_ship(
                ship, Path(tmp) / "discard.glb",
                hull=hull or None,
                accessories="exclude",
                placements_json=out,
                no_textures=True,
                config=config,
            )
            fresh = json.loads(out.read_text(encoding="utf-8"))
        except (ToolkitError, OSError, ValueError) as e:
            raise AirOpsNodesUnavailable(f"placement export failed ({e})") from e
    bound = str((fresh.get("ship") or {}).get("param_index") or "")
    if bound != ship:
        raise AirOpsNodesUnavailable(f"the export bound {bound or '(none)'}, not {ship}")
    diffs = _placement_differences(placements, fresh)
    if diffs:
        raise AirOpsNodesUnavailable(
            f"a fresh export places other mounts ({len(diffs)} differences, first: {diffs[0]}); "
            "re-ingest the ship"
        )
    return fresh.get("air_ops_nodes")


def air_ops_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any],
    *,
    ship_dir: Path,
    config: PipelineConfig | None = None,
) -> dict[str, Any]:
    """Write ``doc.air_ops`` as the scaffold's pass 9 does: the rendered
    hull's ``airArmament`` joined to the export's launch nodes.

    The nodes come from the ship folder's own placements file; one written
    before the toolkit emitted ``air_ops_nodes`` is exported again into a
    temporary directory (:func:`_export_air_ops_nodes`), and only the nodes
    are taken, after checking that both exports place the same mounts. A ship
    that launches no planes keeps its document. Raises
    :class:`AirOpsNodesUnavailable` when the nodes cannot be had.
    """
    from ..resolve import air_ops as _air_ops

    components = hull_components(doc, ship_dict, rendered_hull_name(doc))
    air_armament = components.get("airArmament")
    if _air_ops.launchpad_type(air_armament) is None:
        return doc
    ship_dir = Path(ship_dir)
    path = ship_dir / sidecar.MODELS_SUBDIR / f"{ship_dir.name}_placements.json"
    try:
        placements = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise AirOpsNodesUnavailable(f"placements file unreadable ({e})") from e
    nodes = placements.get("air_ops_nodes")
    if not isinstance(nodes, dict):
        nodes = _export_air_ops_nodes(placements, ship_dir, config=config)
    problems: list[str] = []
    block = _air_ops.collect_air_ops_block(
        air_armament, nodes,
        hull_component=components.get("__active_hull_id__"),
        warnings=problems,
    )
    if problems:
        raise AirOpsNodesUnavailable("; ".join(problems))
    return sidecar.absorb_air_ops(doc, block)


def modules_pass(
    doc: dict[str, Any],
    ship_dict: dict[str, Any],
    *,
    db: Any | None = None,
    config: PipelineConfig | None = None,
) -> dict[str, Any]:
    """Write ``doc.modules``: every upgrade module of the ship with the
    numbers it changes on each hull it fits, and per hull the modules of each
    slot it fits and the one the rest of the sidecar describes
    (:func:`..resolve.upgrade_modules.collect_modules_block`; METADATA_SPEC
    §11.6). Each hull resolves its components as the mount passes do
    (:func:`hull_components`); module names come from the game's
    ``global.mo`` (``IDS_<MODULE_ID>``: "203 mm/50 3rd Year Type No.2 in a
    Model E3/E turret", "Type8 mod. 2", "Propulsion: 27,000 hp"), left out
    when the catalogue is unavailable.

    A gun or torpedo module's hardpoints that the hull places no mount at
    (Icarus' top torpedo module: ``HP_BGT_1`` / ``HP_BGT_3``), or another
    model whose ``Rotate_Y_BlendBone`` turns differently (Mogami's 203 mm
    twins, Clemson's shielded twin 4-inch), get the transform the export
    writes for the module's model there, read from the hull model's node tree
    (:class:`.module_hardpoints.HardpointResolver`, the toolkit's
    ``dump-bones`` over the VFS manifest of ``config``). Only a module whose
    models differ from the placed ones reads the game files (their bones; the
    hull's nodes only where they turn differently). A hardpoint no hull visual
    holds (a compound one) keeps no transform. When such a record cannot be
    read at all (no VFS manifest, or an empty one; no visual of the hull model
    in it; a toolkit call that fails), the pass raises
    :class:`ModuleHardpointsUnreadable` naming each one and ``doc`` keeps its
    ``modules`` section: a record written without its transform would fall
    back to the placement's, which turns a differing model the wrong way.
    """
    from ..resolve import upgrade_modules as _upgrade_modules
    from . import module_hardpoints as _module_hardpoints

    db = db if db is not None else _hull_name_db()

    def name_of(module_id: str) -> str | None:
        if db is None:
            return None
        name = db.get(f"IDS_{module_id.upper()}")
        if not isinstance(name, str):
            return None
        return name.strip() or None

    # [HardpointResolver, why the manifest is empty ("" when it is not)], made once.
    resolver: list[Any] = []
    problems: list[str] = []

    def placement(
        hull_component: str, hp_name: str, model_path: str, placed_model_path: str | None,
    ) -> dict[str, Any] | None:
        where = f"{hull_component} {hp_name} ({model_path})"
        try:
            if not resolver:
                from ..toolkit import vfs as _vfs
                from .accessory_library import _load_manifest_paths

                manifest = Path(_vfs.default_manifest_path(config))
                # An empty manifest still lets two mount models' bones be compared;
                # only a hull's nodes need it (the resolver raises then).
                paths = _load_manifest_paths(manifest) if manifest.is_file() else set()
                resolver.extend([
                    _module_hardpoints.HardpointResolver(ship_dict, manifest_paths=paths, config=config),
                    "" if paths else f" (no VFS manifest paths at {manifest})",
                ])
            return resolver[0](hull_component, hp_name, model_path, placed_model_path)
        except Exception as e:  # noqa: BLE001 - reported below; the section is kept
            problems.append(f"{where}: {e}{resolver[1] if len(resolver) > 1 else ''}")
            return None

    block = _upgrade_modules.collect_modules_block(
        ship_dict, doc,
        hull_components=lambda name: hull_components(doc, ship_dict, name),
        display_name=name_of,
        hardpoint_placement=placement,
    )
    if problems:
        raise ModuleHardpointsUnreadable(problems)
    return sidecar.absorb_modules(doc, block)


class ModuleHardpointsUnreadable(RuntimeError):
    """:func:`modules_pass` could not read the transform of one or more module
    records that need their own; the doc's ``modules`` section is kept.
    ``problems`` lists each one."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        shown = "; ".join(self.problems[:4])
        more = f"; and {len(self.problems) - 4} more" if len(self.problems) > 4 else ""
        super().__init__(
            f"{len(self.problems)} module hardpoint(s) unreadable, the modules section is kept: {shown}{more}"
        )


# ---------------------------------------------------------------------------
# Top-level composer
# ---------------------------------------------------------------------------


def _ship_session_roots(
    ship: str,
    *_args: object,
    workspace: Path | None = None,
    config: PipelineConfig | None = None,
    **_kwargs: object,
) -> tuple[Path, list[Path]]:
    """Export session of a scaffold: it claims ``ships/<ship>``, so no other
    export's texture adoption moves a copy the sidecar being composed still
    names (see :func:`shared_textures.export_session`)."""
    ws = Path(workspace or (config or PipelineConfig.load()).workspace)
    return ws, [ws / "ships" / ship]


@_shared_textures.with_export_session(_ship_session_roots)
def scaffold_ship(
    ship: str,
    *,
    workspace: Path | None = None,
    config: PipelineConfig | None = None,
    class_override: str | None = None,
    ship_key_suffix: str | None = None,
    toolkit_ship: str | None = None,
    gameparams_ship_id: str | None = None,
    skip_export: bool = False,
    skip_armor: bool = False,
    skip_ammo: bool = False,
    skip_sidecar: bool = False,
    skip_native_skin: bool = False,
    skip_gameparams_autofill: bool = False,
    skip_materials_skins: bool = False,
    skip_geometry_hitbox: bool = False,
    variant_permoflage: str | None = "auto",
    export_exterior_hulls: bool = False,
    hull: str | None = None,
    on_event: OnEvent | None = None,
    cancel: threading.Event | None = None,
) -> ScaffoldResult:
    """Scaffold a fresh ship directory: hull GLB + sidecar + side files.

    ``ship`` is the filesystem label; it drives folder names, file prefixes,
    and the sidecar's ``ship_key`` derivation.  ``toolkit_ship`` overrides
    what gets passed to ``wowsunpack``; defaults to ``ship``.

    ``workspace`` defaults to ``config.workspace`` (which itself defaults
    to ``cwd``).  Per-ship working dir is ``<workspace>/ships/<ship>``.

    ``variant_permoflage`` controls mesh-swap permoflage routing:
        * ``"auto"`` (default): after the toolkit's name resolution gives
          us a ``param_index``, look up ``Vehicle.nativePermoflage``.  If
          it has a full hull mesh swap, run a second ``export-ship``
          pass against the variant model_dir.
        * ``<exterior_id>``: explicitly route to that Exterior's variant.
        * ``"none"`` / empty string: disable variant routing.

    ``export_exterior_hulls`` (HullDelta, ship-exterior unification): when
    True, every hull-swap exterior in the emitted ``exteriors[]`` gets its
    variant hull exported GLB-only into ``models/exteriors/<exterior_id>_hull.glb``
    (idempotent skip-on-existence; raw DDS lands in the shared
    ``textures_dds/``) and its record's ``hull`` stamped with
    ``{hull_glb, material_mappings, materials}``. The pass also harvests a
    per-exterior ``<exterior_id>_hp_transforms.json`` re-anchor map (the
    variant hull's moved/parked HP nodes — WG's accessory-hiding mechanism)
    which folds moved mounts into the record as transform-only ``mounts[]``
    entries on every subsequent emit. Default False — one extra toolkit
    subprocess per hull-swap exterior is too heavy for routine refresh
    passes; previously-exported hull data survives merges either way.

    ``hull`` selects the hull upgrade the export renders: an upgrade id
    (``PJUH432_Furutaka_1930``) or a hull component name (``B_Hull``),
    resolved to the exact upgrade id of a ship found in GameParams before
    any toolkit call (:func:`_resolve_hull_upgrade`). The ship is
    ``gameparams_ship_id``, else the toolkit name read as a GameParams id,
    a param index, or a model directory only one Vehicle uses; anything
    else (a display name, a shared model directory, a value that names
    none of its hulls) fails the step. The armor and ammo calls bind to
    that ship, and an export whose placements name another Vehicle fails
    (:func:`_check_hull_export_vehicle`). The toolkit's mount placements
    and the ammo ``ranges`` follow the hull; the armor table and the hull
    mesh stay the lowest upgrade id's, so the option suits hulls that
    share one model. The sidecar's top-level mounts then follow it through
    the rendered-hull detection (:func:`_detect_rendered_hull`). ``None``
    (default) renders the toolkit's default, the lowest upgrade id
    (normally the stock hull). Unused when the export, armor and ammo
    steps are all skipped.

    ``on_event`` is an optional callback invoked at each step boundary
    with a :class:`StepEvent`.  Canonical step names:
    ``resolve_identity`` / ``export_hull`` / ``export_armor`` /
    ``export_ammo`` / ``gameparams_autofill`` / ``materials_skins`` /
    ``geometry_hitbox`` / ``emit_sidecar``.

    ``cancel`` is an optional :class:`threading.Event` for cooperative
    cancellation; when set, the next step boundary raises
    :class:`wows_model_export.errors.CancelledError`.  The parallel
    export block (hull + armor + ammo) checks the flag too — but a
    long-running wowsunpack subprocess won't be torn down mid-call;
    cancel takes effect at the next subprocess boundary.
    """
    cfg = config or PipelineConfig.load()
    if workspace is None:
        workspace = cfg.workspace
    workspace = Path(workspace)

    # Read the accessory library afresh for every scaffold. An ingest
    # scaffolds, builds the library, then refreshes the sidecar in one
    # process; entries cached by the first pass would hide the attached
    # children of variant assets the library build has just added.
    _ACCESSORY_INDEX_BY_ROOT.clear()
    _ATTACHED_CHILDREN_BY_ASSET.clear()

    toolkit_name = toolkit_ship or ship
    # Explicit GameParams vehicle id for the toolkit's armor/ammo/mount
    # resolution. Several params can share one model directory (a current
    # ship + a legacy re-release re-skin, e.g. Baltimore's PASC108 vs the
    # older PASC017); the toolkit's name/model-dir lookup first-matches and
    # can grab the wrong (incomplete) armor table. When we know the intended
    # param (the autofill id), pass it through so armor + ammo bind to it.
    # None → toolkit keeps its model-dir first-match (fine for unambiguous
    # ships).
    vehicle_id = gameparams_ship_id
    if variant_permoflage in ("none", ""):
        variant_permoflage = None

    timer = StepRunner(on_event, cancel=cancel)
    warnings: list[str] = []

    # ── Step: resolve_identity ─────────────────────────────────────────
    timer.start("resolve_identity", detail=ship)
    try:
        ship_dir = (workspace / "ships" / ship).resolve()
        gm3d_dir = ship_dir / sidecar.MODELS_SUBDIR
        gm3d_dir.mkdir(parents=True, exist_ok=True)

        hull_glb = gm3d_dir / f"{ship}_hull.glb"
        placements_json = gm3d_dir / f"{ship}_placements.json"
        skel_ext_candidates_json = gm3d_dir / f"{ship}_skel_ext.json"
        material_mappings_json = gm3d_dir / f"{ship}_material_mappings.json"
        armor_json_path = ship_dir / f"{ship}_armor.json"
        ballistics_json = ship_dir / f"{ship}_ballistics.json"
        sidecar_path = sidecar.sidecar_path_for(ship_dir, ship)
        textures_dir = gm3d_dir / "textures"
        textures_dds_dir = gm3d_dir / "textures_dds"
    except Exception as e:
        timer.emit("resolve_identity", "failed")
        raise StepError(
            step="resolve_identity",
            underlying=e,
            detail=f"failed to set up paths under {workspace!r}",
        ) from e
    # The hull upgrade the export renders (None = the toolkit's default) and
    # the param index of the ship it belongs to. Resolved before any toolkit
    # call; armor + ammo bind to that ship, and the export is checked to.
    hull_upgrade: str | None = None
    hull_param_index: str | None = None
    if hull and not (skip_export and skip_armor and skip_ammo):
        try:
            hull_upgrade, hull_param_index = _resolve_hull_upgrade(
                hull, gameparams_ship_id, toolkit_name,
                config=cfg, warnings=warnings,
            )
        except Exception as e:
            timer.emit("resolve_identity", "failed")
            raise StepError(
                step="resolve_identity",
                underlying=e,
                detail=f"hull {hull!r} not resolved",
            ) from e
        if vehicle_id is None:
            vehicle_id = hull_param_index
    timer.complete(detail=f"hull {hull_upgrade}" if hull_upgrade else "")

    variant_routed: bool = False
    variant_exterior_id: str | None = None

    # ── Parallel block: export_hull + (export_armor → export_ammo) ───
    # All three wowsunpack subprocesses are independent, but each Rust
    # process loads its own ~200 MB GameParams copy on startup. To keep
    # peak memory bounded we cap parallelism at 2: hull runs in one
    # worker, armor + ammo run sequentially in a second worker. Since
    # armor + ammo (~12s + 12s) together still fit inside hull's ~64s
    # window, the wall-clock is the same as a full 3-way fan-out
    # (max(64, 12+12) = 64s) but peak wowsunpack processes drops from
    # 3 to 2.
    #
    # Each task emits its own start/complete/fail StepEvents under a
    # lock so on_event listeners see one full line per event, and
    # records its own timing into ``timer.step_timings_ms``. We bypass
    # StepRunner's single-active-step state machine because two
    # concurrent tasks can't share it.
    #
    # Variant-permoflage routing and emissive synthesis ride inside the
    # hull task because they read the placements JSON + textures dir
    # that the initial subprocess produces; only the initial subprocess
    # actually overlaps with armor/ammo.
    _emit_lock = threading.Lock()

    def _emit_locked(step: str, state: str, **kw: Any) -> None:
        with _emit_lock:
            timer.emit(step, state, **kw)

    def _record_timing(step: str, ms: float) -> None:
        with _emit_lock:
            timer.step_timings_ms[step] = ms

    def _variant_and_emissive(out: dict[str, Any]) -> None:
        """Post base-export work shared by the hull + bundle tasks.

        (1) Mesh-swap permoflage routing — a 2nd GLB-only ``export-ship``
        for the resolved variant model_dir, re-stamping the placements
        JSON. (2) Emissive DDS synthesis. Both read the placements JSON +
        raw-DDS dir the base export produced, so they run AFTER it (in the
        same worker), never overlapping armor/ammo.
        """
        # Mesh-swap permoflage routing.
        if variant_permoflage is not None:
            try:
                with open(placements_json, "rb") as f:
                    _pl_doc = json.loads(f.read().decode("utf-8"))
                param_index = ((_pl_doc.get("ship") or {}).get("param_index"))
            except Exception:
                param_index = None

            base_vehicle_id = gameparams_ship_id or param_index
            variant_dir, exterior_id = (None, None)
            if base_vehicle_id:
                variant_dir, exterior_id = (
                    _gp_autofill.resolve_variant_model_dir(
                        base_vehicle_id,
                        permoflage_id=(
                            variant_permoflage
                            if variant_permoflage != "auto" else None
                        ),
                    )
                )
            elif variant_permoflage is not None and variant_permoflage != "auto":
                out["task_warnings"].append(
                    f"--variant-permoflage={variant_permoflage!r} requested "
                    f"but no GameParams Vehicle ID resolvable; base ship used"
                )

            if variant_dir:
                _toolkit_export_ship(
                    variant_dir, hull_glb,
                    accessories="exclude",
                    all_render_sets=True,
                    placements_json=None,
                    skel_ext_candidates_json=skel_ext_candidates_json,
                    material_mappings_json=material_mappings_json,
                    no_textures=True,
                    raw_dds_dir=textures_dds_dir,
                    config=cfg,
                    adopt_shared=False,
                )
                _pl_doc.setdefault("ship", {})["model_dir"] = variant_dir
                _pl_doc["ship"]["variant_permoflage"] = exterior_id
                with open(placements_json, "wb") as f:
                    f.write(
                        json.dumps(_pl_doc, indent=2, ensure_ascii=False)
                        .encode("utf-8")
                    )
                out["variant_routed"] = True
                out["variant_exterior_id"] = exterior_id

        # Emissive synthesis — discovers ``*_emissive.mfm`` files in the
        # VFS, then synthesizes per-stem emissive DDS files next to the
        # diffuse so the sidecar's stem classifier can route them into
        # ``texture_sets[<scheme>]["emissive"]``. Best-effort: synth
        # failures don't abort the scaffold, just surface as warnings.
        # No-op for non-emissive ships (no ``*_emissive.mfm`` matches).
        try:
            synth_paths = _synth_emission.synthesize_emissive_textures(
                textures_dds_dir,
                config=cfg,
                label=ship,
                material_mappings_json=material_mappings_json,
            )
            if synth_paths:
                _emit_locked(
                    "export_hull", "progress",
                    detail=f"synthesised {len(synth_paths)} emissive DDS file(s)",
                    data={"emissive_files": [str(p) for p in synth_paths]},
                )
        except Exception as e:
            out["task_warnings"].append(
                f"emissive synthesis skipped ({type(e).__name__}: {e})"
            )
        # Every writer of textures_dds/ has run: route its shared texture
        # sets through the workspace's store (the sidecar resolves them
        # through the folder's redirect records).
        _adopt_textures(textures_dds_dir, cfg)

    def _hull_task() -> dict[str, Any]:
        out: dict[str, Any] = {
            "variant_routed":       False,
            "variant_exterior_id":  None,
            "task_warnings":        [],
        }
        detail = f"{toolkit_name} -> {hull_glb.name}"
        _emit_locked("export_hull", "started", detail=detail)
        t0 = time.perf_counter()
        try:
            _toolkit_export_ship(
                toolkit_name, hull_glb,
                hull=hull_upgrade,
                accessories="exclude",
                all_render_sets=True,
                placements_json=placements_json,
                skel_ext_candidates_json=skel_ext_candidates_json,
                material_mappings_json=material_mappings_json,
                no_textures=True,
                raw_dds_dir=textures_dds_dir,
                config=cfg,
                adopt_shared=False,
            )
            if hull_upgrade and hull_param_index:
                _check_hull_export_vehicle(
                    placements_json, hull_upgrade, hull_param_index,
                )
            _variant_and_emissive(out)
        except StepError:
            step_ms = (time.perf_counter() - t0) * 1000.0
            _record_timing("export_hull", step_ms)
            _emit_locked("export_hull", "failed", step_ms=step_ms)
            raise
        except Exception as e:
            step_ms = (time.perf_counter() - t0) * 1000.0
            _record_timing("export_hull", step_ms)
            _emit_locked("export_hull", "failed", step_ms=step_ms)
            raise StepError(
                step="export_hull",
                underlying=e,
                detail=f"export-ship {toolkit_name!r} failed",
            ) from e
        step_ms = (time.perf_counter() - t0) * 1000.0
        _record_timing("export_hull", step_ms)
        _emit_locked("export_hull", "completed", detail=detail, step_ms=step_ms)
        return out

    def _armor_task() -> None:
        detail = str(armor_json_path.name)
        _emit_locked("export_armor", "started", detail=detail)
        t0 = time.perf_counter()
        try:
            _toolkit_armor_json(
                toolkit_name, armor_json_path, config=cfg, vehicle=vehicle_id,
                hull=hull_upgrade,
            )
        except Exception as e:
            step_ms = (time.perf_counter() - t0) * 1000.0
            _record_timing("export_armor", step_ms)
            _emit_locked("export_armor", "failed", step_ms=step_ms)
            raise StepError(
                step="export_armor",
                underlying=e,
                detail=f"armor {toolkit_name!r} failed",
            ) from e
        step_ms = (time.perf_counter() - t0) * 1000.0
        _record_timing("export_armor", step_ms)
        _emit_locked("export_armor", "completed", detail=detail, step_ms=step_ms)

    def _ammo_task() -> None:
        detail = str(ballistics_json.name)
        _emit_locked("export_ammo", "started", detail=detail)
        t0 = time.perf_counter()
        try:
            _toolkit_ammo_json(
                toolkit_name, ballistics_json, config=cfg, vehicle=vehicle_id,
                hull=hull_upgrade,
            )
        except Exception as e:
            step_ms = (time.perf_counter() - t0) * 1000.0
            _record_timing("export_ammo", step_ms)
            _emit_locked("export_ammo", "failed", step_ms=step_ms)
            raise StepError(
                step="export_ammo",
                underlying=e,
                detail=f"ammo {toolkit_name!r} failed",
            ) from e
        step_ms = (time.perf_counter() - t0) * 1000.0
        _record_timing("export_ammo", step_ms)
        _emit_locked("export_ammo", "completed", detail=detail, step_ms=step_ms)

    # Emit skip events for any disabled step.
    if skip_export:
        timer.skip("export_hull")
        # Pre-flight check for skip_export + variant_permoflage mismatch.
        if (variant_permoflage is not None
                and variant_permoflage != "auto"
                and placements_json.is_file()):
            try:
                with open(placements_json, "rb") as f:
                    _pl_check = json.loads(f.read().decode("utf-8"))
                stamped = (_pl_check.get("ship") or {}).get("variant_permoflage")
            except Exception:
                stamped = None
            if stamped and stamped != variant_permoflage:
                raise StepError(
                    step="export_hull",
                    underlying=ValueError(
                        f"--skip-export: --variant-permoflage={variant_permoflage!r} "
                        f"disagrees with stamped {stamped!r} in {placements_json.name}"
                    ),
                    detail="variant_permoflage mismatch on skip-export path",
                )
    if skip_armor:
        timer.skip("export_armor")
    if skip_ammo:
        timer.skip("export_ammo")

    # Bundle armor + ammo into one worker so the parallel block uses
    # at most 2 concurrent wowsunpack processes. Order matches the
    # original sequential chain (armor before ammo) — if armor raises,
    # ammo is skipped, same as the pre-parallel behavior.
    def _aux_task() -> None:
        if not skip_armor:
            _armor_task()
        if not skip_ammo:
            _ammo_task()

    def _bundle_task() -> dict[str, Any]:
        """Full-pass fast path: ONE ``ingest-ship`` process emits the GLB +
        placements + skel_ext + material-mappings + raw DDS + armor JSON +
        ammo JSON from a single VFS + GameParams parse, replacing the
        hull‖(armor+ammo) trio (each of which re-parsed assets.bin +
        GameParams.data independently). armor/ammo JSON are byte-identical
        to the standalone subcommands; the GLB comes from the identical
        export-ship code path. Variant routing + emissive synth run after,
        exactly as in _hull_task.
        """
        out: dict[str, Any] = {
            "variant_routed":       False,
            "variant_exterior_id":  None,
            "task_warnings":        [],
        }
        detail = f"{toolkit_name} -> {hull_glb.name} (+armor+ammo, one parse)"
        _emit_locked("export_hull", "started", detail=detail)
        _emit_locked("export_armor", "started", detail=str(armor_json_path.name))
        _emit_locked("export_ammo", "started", detail=str(ballistics_json.name))
        t0 = time.perf_counter()
        try:
            _toolkit_ingest_ship_bundle(
                toolkit_name, hull_glb,
                hull=hull_upgrade,
                accessories="exclude",
                all_render_sets=True,
                placements_json=placements_json,
                skel_ext_candidates_json=skel_ext_candidates_json,
                material_mappings_json=material_mappings_json,
                no_textures=True,
                raw_dds_dir=textures_dds_dir,
                armor_json=armor_json_path,
                ammo_json=ballistics_json,
                ammo_hull=hull_upgrade,
                vehicle=vehicle_id,
                config=cfg,
                adopt_shared=False,
            )
            if hull_upgrade and hull_param_index:
                _check_hull_export_vehicle(
                    placements_json, hull_upgrade, hull_param_index,
                )
            _variant_and_emissive(out)
        except Exception as e:
            step_ms = (time.perf_counter() - t0) * 1000.0
            _record_timing("export_hull", step_ms)
            _emit_locked("export_hull", "failed", step_ms=step_ms)
            _emit_locked("export_armor", "failed")
            _emit_locked("export_ammo", "failed")
            if isinstance(e, StepError):
                raise
            raise StepError(
                step="export_hull",
                underlying=e,
                detail=f"ingest-ship {toolkit_name!r} failed",
            ) from e
        step_ms = (time.perf_counter() - t0) * 1000.0
        _record_timing("export_hull", step_ms)
        _emit_locked("export_hull", "completed", detail=detail, step_ms=step_ms)
        # armor + ammo were produced inside the same process; surface them
        # as completed (timing folded into export_hull) so the step set is
        # unchanged for progress consumers that track all three.
        _record_timing("export_armor", 0.0)
        _record_timing("export_ammo", 0.0)
        _emit_locked("export_armor", "completed",
                     detail="(folded into ingest-ship)", step_ms=0.0)
        _emit_locked("export_ammo", "completed",
                     detail="(folded into ingest-ship)", step_ms=0.0)
        return out

    # Gather + run live tasks. Priority list determines which error
    # surfaces first when both tasks fail in the same parallel batch
    # (hull > aux, matching the original sequential order). The aux
    # task already carries the right inner step name (export_armor or
    # export_ammo) on its raised StepError.
    #
    # Fast path: when the full trio is wanted (the common initial ingest
    # pass) AND the toolkit binary has the `ingest-ship` subcommand, fuse
    # export+armor+ammo into ONE process. Any skip combination (e.g. the
    # skip-everything _refresh_sidecar pass, or a CLI --skip-ammo), or an
    # older wowsunpack without the subcommand, falls back to the separate
    # hull‖aux path (ingest-ship can't express a skip — it always
    # re-exports the GLB — and an old binary has no ingest-ship at all).
    use_bundle = (
        (not skip_export) and (not skip_armor) and (not skip_ammo)
        and _toolkit_ingest_ship_supported(cfg)
    )
    tasks: list[tuple[str, Callable[[], Any]]] = []
    if use_bundle:
        tasks.append(("export_hull", _bundle_task))
    else:
        if not skip_export:
            tasks.append(("export_hull", _hull_task))
        if not skip_armor or not skip_ammo:
            tasks.append(("export_aux", _aux_task))

    hull_result: dict[str, Any] | None = None
    if tasks:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(tasks),
            thread_name_prefix="scaffold-toolkit",
        ) as ex:
            # bind(): the toolkit calls in each task must see the
            # caller's build-deps recording (thread pools don't copy
            # context on their own).
            futures: dict[str, concurrent.futures.Future[Any]] = {
                name: ex.submit(_build_deps.bind(fn)) for name, fn in tasks
            }
            concurrent.futures.wait(futures.values())

        for name, _fn in tasks:
            exc = futures[name].exception()
            if exc is not None:
                # Tasks wrap their own exceptions in StepError; surface
                # the first one in priority order so the most-
                # significant failure wins.
                raise exc
            if name == "export_hull":
                hull_result = futures[name].result()

    if hull_result is not None:
        warnings.extend(hull_result["task_warnings"])
        variant_routed = hull_result["variant_routed"]
        variant_exterior_id = hull_result["variant_exterior_id"]

    # ── Sidecar pipeline ──────────────────────────────────────────────
    if skip_sidecar:
        return ScaffoldResult(
            ship_id=ship,
            workspace_dir=ship_dir,
            hull_glb=hull_glb if hull_glb.is_file() else None,
            placements_json=placements_json if placements_json.is_file() else None,
            skel_ext_json=(
                skel_ext_candidates_json if skel_ext_candidates_json.is_file() else None
            ),
            material_mappings_json=(
                material_mappings_json if material_mappings_json.is_file() else None
            ),
            armor_json=armor_json_path if armor_json_path.is_file() else None,
            ammo_json=ballistics_json if ballistics_json.is_file() else None,
            sidecar_path=sidecar_path if sidecar_path.is_file() else None,
            textures_dds_dir=textures_dds_dir if textures_dds_dir.is_dir() else None,
            variant_routed=variant_routed,
            variant_permoflage=variant_exterior_id,
            warnings=tuple(warnings),
            step_timings_ms=dict(timer.step_timings_ms),
        )

    if not placements_json.is_file():
        raise StepError(
            step="emit_sidecar",
            underlying=FileNotFoundError(
                f"placements JSON missing: {placements_json} (rerun without skip_export)"
            ),
            detail="placements JSON missing",
        )

    # Single placements_json load shared by every downstream consumer in
    # this function (per-hull export, ship-id override, variant swap,
    # variant-routed retroactive flag, _fold_variant_overlay_into_default).
    try:
        with open(placements_json, "rb") as _f:
            pl_doc = json.loads(_f.read().decode("utf-8"))
        if not isinstance(pl_doc, dict):
            pl_doc = {}
    except Exception:
        pl_doc = {}
    pl_ship_block = pl_doc.get("ship") if isinstance(pl_doc.get("ship"), dict) else {}

    # Per-hull placements export. The snapshots feed the GameParams
    # autofill's hulls block, so the export runs whenever that pass does
    # (also under --skip-export, so legacy ships scaffolded before v3.2
    # land on v3.2) and not on a refresh that keeps the existing hulls
    # block (skip_gameparams_autofill with a sidecar on disk).
    toolkit_param_index = pl_ship_block.get("param_index")
    if not (skip_gameparams_autofill and sidecar_path.is_file()):
        try:
            _export_per_hull_placements(
                toolkit_name=toolkit_name,
                gm3d_dir=gm3d_dir,
                gameparams_ship_id=gameparams_ship_id,
                doc_wg_ship_id=toolkit_param_index,
                config=cfg,
                warnings=warnings,
            )
        except Exception as e:
            warnings.append(
                f"per-hull placements export failed ({e}); "
                f"sidecar's hulls block will only carry the active hull"
            )

    # Warn if the merged accessories.json is stale.
    #
    # KNOWN ISSUE (open since 2026-11-28, not fixed): a re-ingest into a
    # folder that another Vehicle's export wrote before reads that Vehicle's
    # <ship>_accessories.json here, and the ingest's first sidecar refresh
    # reads it too. Repro: wows-ingest-ship PJSA108_Shokaku --label
    # Zuikaku_1944 --toolkit-ship PJSA108 --gameparams-ship-id PJSA108_Shokaku
    # --hull PJUH754_Shokaku_1941 over the Zuikaku_1944 folder that
    # PJSA012_Zuikaku_1944 had exported: 20 of the sidecar's 36 AA mounts came
    # out without their GameParams fields. A second ingest with the same
    # command, after the first rewrote the file, writes every field, which
    # hides the fault; until it is fixed, ingest twice after a Vehicle change
    # and check that every mount carries its fields. The same pair corrects
    # d1cd7f8's message: "every other section equals the first ingest's" held
    # for PJSA518_Kaga only; Zuikaku_1944's antiair, air_ops, hitbox and
    # exteriors also differed from its first ingest's.
    accessories_json = gm3d_dir / f"{ship}_accessories.json"
    if accessories_json.is_file() and placements_json.is_file():
        if accessories_json.stat().st_mtime < placements_json.stat().st_mtime:
            warnings.append(
                f"{accessories_json.name} is older than {placements_json.name}; "
                f"re-run skel_ext_resolve to refresh"
            )

    sidecar_source: Path | dict[str, Any] = (
        accessories_json if accessories_json.is_file() else placements_json
    )

    # Caliber-based class derivation.
    auto_derived_class: str | None = None
    if not class_override:
        try:
            auto_derived_class = _gp_autofill.derive_class_from_placements(sidecar_source)
        except Exception:
            pass

    # Auto-derive ship-id override for mesh-swap variants.
    if gameparams_ship_id is None:
        _variant_perm_for_id = pl_ship_block.get("variant_permoflage")
        if isinstance(_variant_perm_for_id, str) and _variant_perm_for_id:
            try:
                _ensure_gameparams_dump(config=cfg)
                derived = _gp_autofill.find_vehicle_by_native_permoflage(
                    _variant_perm_for_id,
                )
            except Exception:
                derived = None
            if derived:
                _pl_existing_index = pl_ship_block.get("param_index")
                if derived != _pl_existing_index and not (
                    isinstance(_pl_existing_index, str)
                    and derived.startswith(_pl_existing_index + "_")
                ):
                    gameparams_ship_id = derived

    placements_dict = _load_placements_with_id_override(
        sidecar_source if isinstance(sidecar_source, Path) else placements_json,
        gameparams_ship_id,
        cfg,
    )
    if placements_dict is not None:
        sidecar_source = placements_dict
        if not class_override:
            try:
                auto_derived_class = _gp_autofill.derive_class_from_placements(
                    placements_dict,
                )
            except Exception:
                pass

    doc = sidecar.new_document_from_placements(
        sidecar_source,
        class_override=class_override,
        auto_derived_class=auto_derived_class,
        ship_key_suffix=ship_key_suffix,
    )

    armor_data: dict[str, Any] | None = None
    # NOTE: this read is load-bearing even on a _refresh_sidecar pass
    # (skip_armor=True). new_document_from_placements stubs an EMPTY armor
    # block (source_glb=None, hidden_zones=[]) which then wins in the
    # final merge; re-reading armor.json here is what repopulates the real
    # source_glb + hidden_zones. (Empirically verified 2026-05-29: gating
    # this on `not skip_armor` dropped armor.hidden_zones + source_glb from
    # the refreshed sidecar.) Do NOT gate it on skip_armor.
    if armor_json_path.is_file():
        armor_data = json.loads(armor_json_path.read_text(encoding="utf-8"))
        doc = sidecar.merge_preserving(doc, {
            "armor": sidecar.make_armor(
                source_glb=hull_glb.name,
                materials_table=armor_data.get("materials_table", {}),
                zones=armor_data.get("zones", {}),
                hidden_zones=armor_data.get("hidden_zones", []),
            ),
        })

    # Skip-flag safety: any of skip_*_after_sidecar is only safe when an
    # existing sidecar is on disk to carry the corresponding section.
    if (skip_gameparams_autofill or skip_materials_skins or skip_geometry_hitbox) \
            and not sidecar_path.is_file():
        warnings.append(
            f"skip_gameparams_autofill / skip_materials_skins / skip_geometry_hitbox "
            f"requested but no existing sidecar at {sidecar_path.name}; "
            f"falling back to full regeneration"
        )
        skip_gameparams_autofill = False
        skip_materials_skins = False
        skip_geometry_hitbox = False

    # The sections this run works out in full, for their stamps (sidecar.write).
    derived_sections: set[str] = set()
    if armor_data is not None and not skip_armor:
        derived_sections.add("armor")

    # Ballistics absorb.
    if ballistics_json.is_file() and not skip_ammo:
        doc = sidecar.absorb_ballistics_json(doc, ballistics_json)
        derived_sections.add("ballistics")

    # ── Step: geometry_hitbox ─────────────────────────────────────────
    if hull_glb.is_file() and not skip_geometry_hitbox:
        timer.start("geometry_hitbox", detail=hull_glb.name)
        try:
            geom, hitbox = sidecar.geometry_and_hitbox_from_hull_glb(hull_glb)
            doc = sidecar.merge_preserving(doc, {"geometry": geom})
            doc["hitbox"] = hitbox
            derived_sections.update(("geometry", "hitbox"))
        except Exception as e:
            timer.emit("geometry_hitbox", "failed")
            raise StepError(
                step="geometry_hitbox",
                underlying=e,
                detail="GLB walker failed",
            ) from e
        timer.complete()
    else:
        timer.skip("geometry_hitbox")

    # ── Step: gameparams_autofill ─────────────────────────────────────
    if not skip_gameparams_autofill:
        timer.start("gameparams_autofill")
        try:
            doc = _absorb_gameparams_passes(
                doc,
                ship=ship,
                config=cfg,
                toolkit_armor_data=armor_data,
                gameparams_ship_id=gameparams_ship_id,
                gm3d_dir=gm3d_dir,
                active_placements_json=placements_json,
                warnings=warnings,
                derived=derived_sections,
            )
        except Exception as e:
            timer.emit("gameparams_autofill", "failed")
            raise StepError(
                step="gameparams_autofill",
                underlying=e,
                detail="autofill passes failed",
            ) from e
        timer.complete()
    else:
        timer.skip("gameparams_autofill")

    # ── Step: materials_skins ─────────────────────────────────────────
    if hull_glb.is_file() and not skip_materials_skins:
        timer.start("materials_skins")
        try:
            concrete_wg_extract = material_mappings_json.is_file()
            mats = sidecar.materials_from_glb(
                hull_glb,
                textures_dir=textures_dir if textures_dir.is_dir() else None,
                textures_dds_dir=textures_dds_dir if textures_dds_dir.is_dir() else None,
                material_mappings_json=material_mappings_json,
                legacy_name_fallback=not concrete_wg_extract,
            )
            if mats:
                doc["materials"] = mats
                if concrete_wg_extract:
                    # Official WG extraction has authoritative skin membership
                    # and texture paths in GameParams + camouflages.xml. Do
                    # not infer skins from per-material DDS filename schemes.
                    doc["skins"] = [sidecar.make_default_skin()]
                else:
                    palette_resolver = _build_palette_resolver(
                        cfg, ship_name_hint=ship, warnings=warnings,
                    )
                    name_resolver: Callable[[str], str | None] | None
                    try:
                        def name_resolver(pat: str) -> str | None:
                            return wg_camo.display_name_for_camo_entry(pat)
                    except Exception as exc:
                        _warn(warnings, f"wg_localization unavailable: {exc}")
                        name_resolver = None
                    doc["skins"] = sidecar.discover_skins_from_materials(
                        mats,
                        palette_resolver=palette_resolver,
                        name_resolver=name_resolver,
                    )
                ship_id_for_perm = (
                    gameparams_ship_id
                    or (doc.get("ship") or {}).get("wg_ship_id")
                )
                if ship_id_for_perm:
                    known_patterns: set[str] = {
                        s.get("camo_pattern") for s in doc["skins"]
                        if s.get("camo_pattern")
                    }
                    permo_skins = _discover_permoflage_skins(
                        ship_id_for_perm,
                        config=cfg,
                        ship_name_hint=ship,
                        known_camo_patterns=known_patterns,
                        warnings=warnings,
                    )
                    if permo_skins:
                        doc["skins"].extend(permo_skins)
                        known_patterns.update(
                            s.get("camo_pattern") for s in permo_skins
                            if s.get("camo_pattern")
                        )

                    universal_skins = _discover_universal_skins(
                        ship_id_for_perm,
                        config=cfg,
                        ship_name_hint=ship,
                        known_camo_patterns=known_patterns,
                        warnings=warnings,
                    )
                    if universal_skins:
                        doc["skins"].extend(universal_skins)

                    doc = _stamp_hull_linked_skins(
                        doc, ship_id_for_perm, config=cfg, warnings=warnings,
                    )
            derived_sections.update(("materials", "skins"))
        except Exception as e:
            timer.emit("materials_skins", "failed")
            raise StepError(
                step="materials_skins",
                underlying=e,
                detail="materials/skins discovery failed",
            ) from e
        timer.complete()
    else:
        timer.skip("materials_skins")

    # ── Preserve hand-authored edits on re-runs ───────────────────────
    if sidecar_path.is_file():
        try:
            existing = sidecar.read(sidecar_path)
            if not skip_materials_skins:
                existing["materials"] = []
                existing.pop("skins", None)
            existing.pop("texture_sets", None)
            if not skip_geometry_hitbox:
                existing.pop("hitbox", None)
            if not skip_ammo:
                existing.pop("ballistics", None)
            if armor_data is not None and not skip_armor:
                # A material the new export no longer has must not stay behind.
                # The mount armour and the barbettes are the autofill's, not
                # the export's: a run that skips it keeps them.
                old_armor = existing.pop("armor", None)
                if skip_gameparams_autofill and isinstance(old_armor, dict):
                    existing["armor"] = {
                        k: old_armor[k] for k in ("mount_armor", "barbettes") if k in old_armor
                    }
            if not skip_gameparams_autofill:
                existing.pop("variants", None)
                existing.pop("hulls", None)
                # Replace-by-section: a run that writes no air_ops block (the
                # rendered hull launches no planes) must not keep the old one,
                # and a new block must not merge with the old one's keys.
                existing.pop("air_ops", None)
                # The other blocks the autofill passes write whole (their
                # absorbs replace by section) are keyed by hull or module:
                # merged into the old ones, a hull or module the ship no
                # longer has would stay (a re-ingest from another Vehicle on
                # the same model kept the old entry's three hulls' air
                # defence and effects rows and its modules beside the new
                # entry's). A block this run wrote replaces the old one; one
                # it did not write (a best-effort pass that failed) is kept,
                # unless the Vehicle changed (below).
                for sec in _AUTOFILL_REPLACED_SECTIONS:
                    if sec in doc:
                        existing.pop(sec, None)
            new_inst_ids: dict[str, set[str]] = {
                sec: {
                    p.get("instance_id")
                    for p in (doc.get(sec) or [])
                    if isinstance(p, dict)
                }
                for sec in sidecar.PLACEMENT_SECTIONS
            }
            for sec in sidecar.PLACEMENT_SECTIONS:
                ex_items = existing.get(sec)
                if not isinstance(ex_items, list):
                    continue
                kept: list = []
                for p in ex_items:
                    if (
                        isinstance(p, dict)
                        and p.get("instance_id") in new_inst_ids[sec]
                    ):
                        kept.append(p)
                existing[sec] = kept
            if not skip_gameparams_autofill:
                ex_armor = existing.get("armor")
                if isinstance(ex_armor, dict):
                    ex_armor.pop("mount_armor", None)
                    ex_armor.pop("barbettes", None)

            old_ship_id = (existing.get("ship") or {}).get("wg_ship_id")
            new_ship_id = (doc.get("ship") or {}).get("wg_ship_id")
            if old_ship_id and new_ship_id and old_ship_id != new_ship_id:
                warnings.append(
                    f"Vehicle changed in this scaffold ({old_ship_id} -> "
                    f"{new_ship_id}); dropping prior placement arrays to "
                    f"prevent merge-stacking"
                )
                for sec in sidecar.PLACEMENT_SECTIONS:
                    existing.pop(sec, None)
                # The old Vehicle's hull- and module-keyed blocks and its
                # exteriors (whose effects rows are per hull) describe
                # another ship entry: none of them survives, written by this
                # run or not.
                for sec in (*_AUTOFILL_REPLACED_SECTIONS, "exteriors"):
                    existing.pop(sec, None)

            if skip_gameparams_autofill:
                # After the drop above: another Vehicle's placements are gone
                # by now, and the export's ammo is the only one there is.
                doc = _keep_autofilled_ammo(doc, existing)

            if skip_geometry_hitbox:
                # The geometry_hitbox step did not run, so doc still holds
                # new_document's stubs: an all-zero geometry block and a
                # hitbox with source_glb None / region_count 0. Merged last,
                # those values would overwrite the measured ones the existing
                # sidecar carries (every sidecar refresh used to zero them).
                # Drop them so the existing values survive; the hitbox's
                # dict parts (regions / boxes / hit_locations) merge as before.
                doc = dict(doc)
                if isinstance(existing.get("geometry"), dict):
                    doc.pop("geometry", None)
                ex_hitbox = existing.get("hitbox")
                if isinstance(ex_hitbox, dict) and isinstance(doc.get("hitbox"), dict):
                    doc["hitbox"] = {
                        k: v for k, v in doc["hitbox"].items()
                        if k not in ("source_glb", "region_count") or k not in ex_hitbox
                    }

            doc = sidecar.merge_preserving(existing, doc)
        except sidecar.SidecarSchemaError as e:
            warnings.append(f"existing sidecar not reusable ({e}); overwriting")

    # ── Per-mount accessory swap for mesh-swap permoflages ────────────
    variant_perm_for_swap = pl_ship_block.get("variant_permoflage")
    if not isinstance(variant_perm_for_swap, str):
        variant_perm_for_swap = None
    base_vehicle_for_swap = (
        gameparams_ship_id
        or (doc.get("ship") or {}).get("wg_ship_id")
    )
    if variant_perm_for_swap and base_vehicle_for_swap:
        try:
            swaps = _gp_autofill.resolve_variant_accessory_swaps(
                base_vehicle_for_swap,
                permoflage_id=variant_perm_for_swap,
            )
        except Exception as e:
            warnings.append(
                f"variant accessory-swap resolution failed ({e}); "
                f"base asset_ids retained"
            )
            swaps = {}
        has_swaps = any(
            (swaps or {}).get(k)
            for k in (
                "by_asset_id",
                "by_hp_name",
                "dead_by_hp_name",
                "misc_filter_by_hp",
            )
        )
        if has_swaps:
            # Library root: under workspace/libraries/accessories.
            _accessory_lib_root = workspace / "libraries" / "accessories"
            # Build the BASE vehicle's ``hp_name → asset_id`` map from the
            # raw placements_json (pre-swap aids). Feeds the by_hp_name
            # heal fallback in apply_variant_asset_swaps so a re-scaffold
            # against an already-swapped accessories.json can still
            # recover the source aid and land the Ry(180°) correction
            # for Azur/ARP nodesConfig-only variants (whose swap table
            # has empty by_asset_id). Without this map, ships like
            # Baltimore_Azur silently render their turrets 180° off on
            # re-scaffold.
            _base_aid_by_hp: dict[str, str] = {}
            for _section in sidecar.PLACEMENT_SECTIONS:
                for _entry in pl_doc.get(_section) or []:
                    if not isinstance(_entry, dict):
                        continue
                    _hp = _entry.get("hp_name")
                    _aid = _entry.get("asset_id")
                    if isinstance(_hp, str) and isinstance(_aid, str):
                        _base_aid_by_hp[_hp] = _aid
            doc, n_swapped, unused_keys = sidecar.apply_variant_asset_swaps(
                doc, swaps,
                library_root=_accessory_lib_root,
                base_aid_by_hp=_base_aid_by_hp,
            )
            variant_asset_set: set[str] = set()
            for _swap_key in ("by_asset_id", "by_hp_name", "dead_by_hp_name"):
                for vv in (swaps.get(_swap_key) or {}).values():
                    if vv:
                        variant_asset_set.add(vv)
            # Extend the opt-out set with bespoke attached children of
            # each variant-swapped parent. These are the variant-themed
            # decorative assets (AM6068_Cartridges_Hoshino,
            # AM6072_Rangefinder_Hoshino, Azur AM920_Rangefinder, etc.)
            # bundled inside the variant turret's `.skel_ext`. Without
            # this extension, _fold_variant_overlay_into_default lands
            # the variant's `mat_textures` onto the default skin and
            # consumers paint them over with the generic atlas, masking
            # the bespoke albedo. Identification by set-diff against the
            # base parent's attached children — robust against the
            # generic accessories (boats, ladders, ammo boxes) that the
            # variant SHOULD still inherit the camo wash on.
            for base_aid, variant_aid in (swaps.get("by_asset_id") or {}).items():
                if not isinstance(base_aid, str) or not isinstance(variant_aid, str):
                    continue
                variant_asset_set |= _bespoke_attached_children_for_swap(
                    _accessory_lib_root, base_aid, variant_aid,
                )
            for hp_name, variant_aid in (swaps.get("by_hp_name") or {}).items():
                if not isinstance(variant_aid, str):
                    continue
                base_aid = _base_aid_by_hp.get(hp_name) if isinstance(hp_name, str) else None
                if not isinstance(base_aid, str):
                    continue
                variant_asset_set |= _bespoke_attached_children_for_swap(
                    _accessory_lib_root, base_aid, variant_aid,
                )
            variant_asset_list = sorted(variant_asset_set)
            doc.setdefault("ship", {})["variant_swapped_asset_ids"] = variant_asset_list

            if unused_keys:
                warnings.append(
                    f"{len(unused_keys)} swap key(s) didn't match any placement"
                )

            # Also rewrite the merged accessories.json on disk.
            try:
                acc_path = gm3d_dir / f"{ship}_accessories.json"
                if acc_path.is_file():
                    with open(acc_path, "rb") as _af:
                        acc_doc = json.loads(_af.read().decode("utf-8"))
                    swapped_acc, n_acc_swapped, _unused_acc = (
                        sidecar.apply_variant_asset_swaps(
                            acc_doc, swaps,
                            library_root=_accessory_lib_root,
                            base_aid_by_hp=_base_aid_by_hp,
                        )
                    )
                    if n_acc_swapped:
                        with open(acc_path, "wb") as _af:
                            _af.write(
                                json.dumps(swapped_acc, indent=2, ensure_ascii=False)
                                .encode("utf-8")
                            )
            except Exception as e:
                warnings.append(
                    f"variant swap on accessories.json failed ({e}); "
                    f"webview may render base asset_ids"
                )

    # Fold variant overlay into default skin.
    _fold_variant_overlay_into_default(doc, placements_doc=pl_doc)

    # Strip phantom `misc_filter_mode` fields.
    for _section in sidecar.PLACEMENT_SECTIONS:
        for _entry in doc.get(_section) or []:
            if isinstance(_entry, dict):
                _entry.pop("misc_filter_mode", None)

    # Stamp engine-side camo opt-out set. Runs unconditionally so even
    # non-variant ships (no variant_swapped_asset_ids) record their
    # ``_9``-suffix themed accessories — those still ride along when a
    # camo / tile permoflage tries to paint the misc/gun category.
    try:
        _camo_skip = _camo_skip_asset_ids_from_doc(
            workspace / "libraries" / "accessories",
            doc,
        )
        doc.setdefault("ship", {})["camo_skip_asset_ids"] = sorted(_camo_skip)
    except Exception as e:
        warnings.append(f"camo_skip_asset_ids scan failed ({e})")

    # ── Additive exteriors[] emit (ship-exterior unification Step 0) ──
    # One record per mesh-swap permoflage in the BASE Vehicle's
    # permoflages[], diffed against this vanilla composition. Skipped on
    # variant-routed scaffolds (explicit ``__<Variant>`` folders AND
    # native-routed ships like ARP_Takao) — their placements are already
    # swapped, so the diff base would be wrong; legacy variant folders
    # keep working unchanged until cutover. Additive at schema_version 3;
    # merged by exterior_id so a degenerate re-run (GameParams hiccup)
    # can never clobber a previously richer block. Guarded: any failure
    # degrades to a warning, never breaks the emit.
    if base_vehicle_for_swap and not variant_perm_for_swap:
        try:
            _exteriors_dir = gm3d_dir / "exteriors"
            _ext_block, _ext_model_dirs, _ext_vfs_dirs = _collect_exteriors_block(
                doc,
                vehicle_id=base_vehicle_for_swap,
                library_root=workspace / "libraries" / "accessories",
                exteriors_dir=_exteriors_dir,
            )
            if export_exterior_hulls and _ext_model_dirs:
                _n_hulls, _n_harvests = _export_exterior_hulls(
                    _ext_block, _ext_model_dirs,
                    model_vfs_dirs=_ext_vfs_dirs,
                    base_doc=doc,
                    vehicle_id=base_vehicle_for_swap,
                    gm3d_dir=gm3d_dir,
                    textures_dir=textures_dir,
                    textures_dds_dir=textures_dds_dir,
                    cfg=cfg,
                    warnings=warnings,
                )
                if _n_hulls:
                    print(
                        f"[scaffold_ship] exported {_n_hulls} exterior hull GLB(s) "
                        f"-> {gm3d_dir / 'exteriors'}",
                        file=sys.stderr,
                    )
                if _n_harvests:
                    # Fresh hp_transforms maps landed AFTER this run's
                    # collect pass — re-collect so the re-anchored
                    # transform-only mounts emit THIS run (not one run
                    # behind). The hull stamps live on the first block's
                    # records; carry them over by exterior_id.
                    print(
                        f"[scaffold_ship] harvested {_n_harvests} exterior HP "
                        f"re-anchor map(s); re-collecting exteriors[]",
                        file=sys.stderr,
                    )
                    _hull_by_ext = {
                        r.get("exterior_id"): r.get("hull")
                        for r in _ext_block
                        if r.get("hull") is not None
                    }
                    _ext_block, _ext_model_dirs, _ext_vfs_dirs = (
                        _collect_exteriors_block(
                            doc,
                            vehicle_id=base_vehicle_for_swap,
                            library_root=workspace / "libraries" / "accessories",
                            exteriors_dir=_exteriors_dir,
                        )
                    )
                    for _rec in _ext_block:
                        _h = _hull_by_ext.get(_rec.get("exterior_id"))
                        if _h is not None:
                            _rec["hull"] = _h
            # A record without a resolved HullDelta must not carry an
            # explicit ``hull: null`` into the merge — merge_preserving
            # treats explicit None as "clear", which would erase hull data
            # stamped by a previous export_exterior_hulls run.
            for _rec in _ext_block:
                if _rec.get("hull") is None:
                    _rec.pop("hull", None)
            doc = sidecar.merge_preserving(doc, {"exteriors": _ext_block})
            derived_sections.add("exteriors")
            # Effect payloads are complete replacements, unlike additive
            # exterior geometry metadata. Do not retain removed attachments.
            _effects_by_ext = {r["exterior_id"]: r.get("effects") for r in _ext_block}
            for _rec in doc.get("exteriors") or []:
                _eid = _rec.get("exterior_id")
                if _eid in _effects_by_ext:
                    if _effects_by_ext[_eid] is None:
                        _rec.pop("effects", None)
                    else:
                        _rec["effects"] = _effects_by_ext[_eid]
        except Exception as e:
            warnings.append(f"exteriors[] emit failed ({e}); prior value kept")

    # Variant-routed scaffolds skip the exteriors[] recompute above (their
    # placements are already swapped, so the mount-diff base would be
    # wrong). But material-level data on each exterior's hull — e.g.
    # `emission_anim` for ship_emissive_material.fx hulls — would then stay
    # stale across re-ingests, since the prior exteriors[] is merge-
    # preserved verbatim. Refresh JUST the hull.materials of existing
    # exteriors[] from their GLB + material_mappings: a pure re-resolve
    # (no mount/placement derivation), safe for variant-routed ships and a
    # no-op for non-variant ones (the full block already rebuilt them).
    if variant_perm_for_swap:
        try:
            from .refresh_exterior_effects import apply_loaded_exterior_effects
            _loaded_hull = (doc.get("variants") or {}).get("active_hull")
            _loaded_exterior = _gp_read.get_exterior(variant_perm_for_swap)
            if _loaded_exterior and _loaded_hull:
                doc = apply_loaded_exterior_effects(
                    doc, _loaded_exterior, variant_perm_for_swap, _loaded_hull, gm3d_dir,
                )
        except Exception as e:
            warnings.append(f"loaded exterior effects refresh failed ({e}); prior value kept")
        _ext_refresh_dir = gm3d_dir / "exteriors"
        for _rec in (doc.get("exteriors") or []):
            _ext_id = _rec.get("exterior_id")
            _hull = _rec.get("hull")
            if not _ext_id or not isinstance(_hull, dict):
                continue
            _glb = _ext_refresh_dir / f"{_ext_id}_hull.glb"
            if not _glb.is_file():
                continue
            _mm = _ext_refresh_dir / f"{_ext_id}_material_mappings.json"
            try:
                _hull["materials"] = sidecar.materials_from_glb(
                    _glb,
                    textures_dir=textures_dir if textures_dir.is_dir() else None,
                    textures_dds_dir=textures_dds_dir if textures_dds_dir.is_dir() else None,
                    material_mappings_json=_mm,
                    legacy_name_fallback=not _mm.is_file(),
                )
            except Exception as e:
                warnings.append(
                    f"exterior {_ext_id} hull.materials refresh skipped ({e})"
                )

    # ── Step: emit_sidecar ────────────────────────────────────────────
    timer.start("emit_sidecar", detail=sidecar_path.name)
    try:
        # `materials` were resolved before the exterior hulls' texture
        # adoption, which can move copies of this folder they name to the
        # shared store; repoint those (no-op otherwise).
        _shared_textures.repair_refs(doc, gm3d_dir)
        sidecar.write(doc, sidecar_path, derived=derived_sections, source_build=_toolkit_build.build_read(cfg))
    except Exception as e:
        timer.emit("emit_sidecar", "failed")
        raise StepError(
            step="emit_sidecar",
            underlying=e,
            detail=f"sidecar write to {sidecar_path} failed",
        ) from e
    timer.complete()

    # ── Native-permoflage auto-ingest ─────────────────────────────────
    # Compute variant_routed across both fresh-export and skip-export passes.
    if not variant_routed:
        _stamped = pl_ship_block.get("variant_permoflage")
        if isinstance(_stamped, str) and _stamped:
            variant_routed = True
            if variant_exterior_id is None:
                variant_exterior_id = _stamped
    if not skip_native_skin and not variant_routed:
        # Auto-ingest the Vehicle's ``nativePermoflage`` when peculiarity
        # is non-default (Arpeggio / Azur Lane / Sabaton / Kobayashi /
        # haunted / decorative). The toolkit's export-ship above sees
        # the base ship's A_Hull, so without this step the sidecar's
        # ``main`` scheme renders the wrong paint.
        #
        # Idempotent: skin_pack.ingest_skin_pack replaces a prior auto-
        # skin in place if re-run. Best-effort: any failure surfaces as
        # a warning and the scaffold continues with the bare-hull main
        # scheme intact.
        try:
            ship_id_native = (
                gameparams_ship_id
                or (doc.get("ship") or {}).get("wg_ship_id")
            )
            if ship_id_native:
                ship_dict_native = _gp_read.get_ship(ship_id_native)
                if ship_dict_native is not None:
                    native = ship_dict_native.get("nativePermoflage")
                    peculiarity = (
                        ship_dict_native.get("peculiarity") or "default"
                    )
                    if (
                        isinstance(native, str)
                        and native
                        and peculiarity != "default"
                    ):
                        from . import skin_pack as _skin_pack
                        try:
                            _skin_pack.ingest_skin_pack(
                                native,
                                ship_id=ship,
                                workspace=workspace,
                                config=cfg,
                                source_kind="vfs_variant",
                                on_event=on_event,
                            )
                        except Exception as exc:
                            warnings.append(
                                f"native-permoflage {native!r} ingest "
                                f"failed ({type(exc).__name__}: {exc}); "
                                f"sidecar carries the bare-hull main "
                                f"scheme. Retry via "
                                f"compose.skin_pack.ingest_skin_pack."
                            )
        except Exception:
            # Quiet — native-permoflage detection itself is best-effort.
            pass

    # Camo-coverage warning.
    camo_warn = _check_camo_coverage_gap(textures_dds_dir, doc)
    if camo_warn:
        warnings.append(camo_warn)

    # Vehicle-collision warning.
    coll_warn = _check_vehicle_collision(doc, config=cfg)
    if coll_warn:
        warnings.append(coll_warn)

    # PBR-coverage warning.
    untextured = _check_untextured_pbr_materials(doc)
    if untextured:
        detail = "; ".join(
            f"{r['material_id']} (intent={r['shader_intent']}, bound={r['bound']})"
            for r in untextured
        )
        warnings.append(
            f"{len(untextured)} material(s) render untextured "
            f"(opaque_pbr/cutout w/o baseColor in texture_sets[\"main\"]): "
            f"{detail}"
        )

    return ScaffoldResult(
        ship_id=ship,
        workspace_dir=ship_dir,
        hull_glb=hull_glb if hull_glb.is_file() else None,
        placements_json=placements_json if placements_json.is_file() else None,
        skel_ext_json=(
            skel_ext_candidates_json if skel_ext_candidates_json.is_file() else None
        ),
        material_mappings_json=(
            material_mappings_json if material_mappings_json.is_file() else None
        ),
        armor_json=armor_json_path if armor_json_path.is_file() else None,
        ammo_json=ballistics_json if ballistics_json.is_file() else None,
        sidecar_path=sidecar_path if sidecar_path.is_file() else None,
        textures_dds_dir=textures_dds_dir if textures_dds_dir.is_dir() else None,
        variant_routed=variant_routed,
        variant_permoflage=variant_exterior_id,
        warnings=tuple(warnings),
        step_timings_ms=dict(timer.step_timings_ms),
    )


# ---------------------------------------------------------------------------
# Variant-overlay fold (lifted)
# ---------------------------------------------------------------------------


def _fold_variant_overlay_into_default(
    doc: dict,
    *,
    placements_doc: dict[str, Any],
) -> None:
    """Copy the active variant permoflage's overlay onto the default skin."""
    skins = doc.get("skins")
    if not isinstance(skins, list) or not skins:
        return
    default = next((s for s in skins if s.get("skin_id") == "default"), None)
    if default is None:
        return
    if default.get("categories") or default.get("mat_textures"):
        return

    pl_ship = placements_doc.get("ship") if isinstance(placements_doc.get("ship"), dict) else {}
    variant_id = pl_ship.get("variant_permoflage")
    if not isinstance(variant_id, str) or not variant_id:
        return

    match = next((s for s in skins if s.get("exterior_id") == variant_id), None)
    if match is None:
        return

    cats = match.get("categories")
    mat = match.get("mat_textures")
    palette = match.get("color_scheme")
    if not cats and not mat:
        return

    if cats:
        default["categories"] = cats
    if mat:
        default["mat_textures"] = mat
    if palette:
        default["color_scheme"] = palette
    default["overlay_source"] = match.get("skin_id")


# ---------------------------------------------------------------------------
# Coverage / sanity checks (lifted; return warning strings rather than print)
# ---------------------------------------------------------------------------


def _adopt_textures(textures_dds_dir: Path, cfg: PipelineConfig) -> None:
    """Route the shared texture sets of a ship's raw-DDS folder through the
    workspace's shared texture store (never raises)."""
    ws = getattr(cfg, "workspace", None)
    if ws is not None:
        _shared_textures.adopt_dirs([textures_dds_dir], workspace=Path(ws))


def _check_camo_coverage_gap(textures_dds_dir: Path, doc: dict) -> str | None:
    """Return a warning string when camo DDS files extracted but no camo skin."""
    if not textures_dds_dir.is_dir():
        return None
    # Names moved to the shared texture store (redirect records) count.
    camo_files = sorted(
        name for name in _shared_textures.dir_names(textures_dds_dir)
        if ((name.endswith(".dd0") or name.endswith(".dds"))
            and "_camo_" in name.lower())
    )
    if not camo_files:
        return None
    skins = doc.get("skins") or []
    has_camo_skin = any(
        (s.get("skin_id") or "").startswith("camo_") for s in skins
    )
    if has_camo_skin:
        return None
    sample = ", ".join(camo_files[:5]) + ("..." if len(camo_files) > 5 else "")
    return (
        f"{len(camo_files)} _camo_* DDS file(s) in {textures_dds_dir.name}/ "
        f"but no camo skin in sidecar; likely a GameParams/camouflages.xml "
        f"resolver gap or a legacy DDS-only extract. "
        f"Files: {sample}"
    )


def _check_untextured_pbr_materials(doc: dict) -> list[dict]:
    """Return any opaque_pbr/cutout material missing baseColor."""
    out: list[dict] = []
    for mat in doc.get("materials", []):
        intent = mat.get("shader_intent")
        if intent not in ("opaque_pbr", "cutout"):
            continue
        main = (mat.get("texture_sets") or {}).get("main") or {}
        bound = sorted(main.keys())
        if "baseColor" in bound:
            continue
        out.append({
            "material_id": mat.get("material_id"),
            "shader_intent": intent,
            "bound": bound,
        })
    return out


def _check_vehicle_collision(doc: dict, *, config: PipelineConfig | None) -> str | None:
    """Warn if multiple Vehicles reference the same model_dir.

    Walks the (cached) GameParams dump via the streaming key reader to
    avoid the flat-load cost.  Returns a multi-line warning string when
    a tier collision is detected; ``None`` otherwise.
    """
    pipeline = doc.get("pipeline") or {}
    model_dir = pipeline.get("hull_glb_model_dir") or pipeline.get("model_dir")
    if not model_dir:
        wg_id = (doc.get("ship") or {}).get("wg_asset_id") or ""
        model_dir_lower = wg_id
    else:
        model_dir_lower = model_dir.lower()
    if not model_dir_lower:
        return None

    try:
        flat = _gp_read.load_full()
    except Exception:
        return None
    if not isinstance(flat, dict) or not flat:
        return None

    matching: list[dict] = []
    for _top_key, v in flat.items():
        if not isinstance(v, dict):
            continue
        ti = v.get("typeinfo") or {}
        if ti.get("type") != "Ship":
            continue
        m = _model_dir_from_vehicle(v) or ""
        if m.lower() != model_dir_lower:
            continue
        matching.append({
            "param_index": str(v.get("index") or ""),
            "tier": v.get("level"),
            "permoflages": len(v.get("permoflages") or []),
            "is_premium": bool(v.get("isPremium", False)),
            "is_in_test": bool(v.get("isInTest", False)),
        })

    if len(matching) <= 1:
        return None
    tiers = {e["tier"] for e in matching if e["tier"] is not None}
    if len(tiers) <= 1:
        return None
    matching.sort(key=lambda e: (e["tier"] or 0, e["param_index"]))
    listing = "; ".join(
        f"{e['param_index']} tier {e['tier']}"
        for e in matching
    )
    return (
        f"{len(matching)} Vehicle GameParams share this model_dir at "
        f"different tiers ({sorted(tiers)}): {listing}. "
        f"Re-run with toolkit_ship=<param_index> to choose explicitly."
    )


def _model_dir_from_vehicle(v: dict[str, Any]) -> str | None:
    """Extract the hull model_dir from a Vehicle GameParam record."""
    components = _gp_autofill.resolve_components(v, hull_choice="upgraded")
    hull = components.get("hull") if isinstance(components, dict) else None
    if not isinstance(hull, dict):
        return None
    mp = hull.get("model")
    if not isinstance(mp, str):
        return None
    parts = mp.replace("\\", "/").split("/")
    if len(parts) >= 2 and parts[-1].endswith(".model"):
        return parts[-2]
    return None


__all__ = ["scaffold_ship"]

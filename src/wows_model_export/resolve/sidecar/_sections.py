"""Section stamps: what each section of a ship sidecar holds, when it was
written and from which game build.

A sidecar is not one export. Refresh passes rewrite single sections of a file
that is otherwise months old, and a consumer's targeted publish moves single
sections between files. ``schema_version`` cannot show that, so the document
carries ``sections``::

    "sections": {
      "armor": {"level": 2, "written_at": "2026-12-27T11:02:09Z", "source_build": 13699633},
      "hulls": {"level": 1}
    }

* ``level`` is what the section holds, by :data:`SECTION_LEVELS`. It is read
  from the section itself on every write, never claimed: a section reaches a
  level only when its content shows it and every level below. A consumer names
  the least level it needs.
* ``written_at`` / ``source_build`` are the last write that worked the section
  out, or changed it. Absent on a section that was written before stamps.
* A stamp without its section: the producer looked, and the ship has none (no
  ``air_ops`` on a ship without planes). No stamp and no section: nobody
  looked, or the export is older than the section.

To add data to a section consumers must be able to ask for, append a
:class:`Level` with a test for it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ._constants import PLACEMENT_SECTIONS
from ._helpers import _now_iso

SECTIONS_KEY = "sections"


@dataclass(frozen=True)
class Level:
    """One step of a section's content. ``holds(section)`` tests for it."""

    what: str
    holds: Callable[[Any], bool] = lambda section: True


def _armor_has_layers(armor: Any) -> bool:
    """Every material of several plates gives each plate's thickness. One
    whose sum is a single plate's (the others 0 mm) reads the same without."""
    table = (armor or {}).get("materials_table") or {}
    return all(
        m.get("layer_thickness_mm") or sum(1 for t in m.get("layers") or [] if t) < 2
        for m in table.values() if isinstance(m, dict)
    )


def _hulls_have_own_stats(hulls: Any) -> bool:
    return all(
        (h.get("stats") or {}).get("max_speed_kn") is not None
        for h in (hulls or {}).values() if isinstance(h, dict)
    )


_BASE = Level("as written on 2026-12-27")

#: Section name -> its levels, the first is level 1.
SECTION_LEVELS: dict[str, tuple[Level, ...]] = {
    **{name: (_BASE,) for name in (
        "ship", "variants", "geometry", "hitbox", *PLACEMENT_SECTIONS, "ballistics", "materials", "skins",
        "exteriors", "effects", "death", "air_ops", "air_defense", "modules", "camera", "animation",
    )},
    "armor": (
        Level("one thickness per material, the sum of its plates"),
        Level("each plate's own thickness (layer_thickness_mm), 2026-11-07", _armor_has_layers),
    ),
    "hulls": (
        Level("each hull's mounts and hit points"),
        Level("each hull's own speed, turning radius and detection ranges in stats, 2026-11-26", _hulls_have_own_stats),
    ),
}


def section_level(name: str, section: Any) -> int:
    """The level the content of section ``name`` shows."""
    level = 0
    for step in SECTION_LEVELS[name]:
        if not step.holds(section):
            break
        level += 1
    return level


def _without_source(section: Any) -> Any:
    if isinstance(section, dict):
        return {k: v for k, v in section.items() if k != "source"}
    return section


def stamp_sections(
    doc: Mapping[str, Any],
    before: Mapping[str, Any] | None,
    *,
    derived: Iterable[str] = (),
    source_build: int | None = None,
) -> dict[str, dict[str, Any]]:
    """The ``sections`` block of ``doc``, about to replace ``before`` on disk.

    ``derived`` names the sections this writer worked out in full, also those
    it found the ship not to have. They, and every section that differs from
    ``before``, get this write's time and build; the others keep their stamp.
    """
    old = (before or {}).get(SECTIONS_KEY) or {}
    derived = set(derived)
    unknown = derived - set(SECTION_LEVELS)
    if unknown:
        raise ValueError(f"unknown section(s) {sorted(unknown)}; known: {sorted(SECTION_LEVELS)}")
    fresh: dict[str, Any] = {"written_at": _now_iso()}
    if source_build is not None:
        fresh["source_build"] = int(source_build)
    out: dict[str, dict[str, Any]] = {}
    for name in SECTION_LEVELS:
        if name not in doc and name not in derived and name not in old:
            continue
        changed = before is None or _without_source(doc.get(name)) != _without_source(before.get(name))
        if changed and name not in doc and name not in derived:
            continue  # dropped by a writer that did not work it out: nobody can say the ship has none
        if name in derived or changed:
            when = fresh
        else:
            when = {k: v for k, v in (old.get(name) or {}).items() if k != "level"}
        out[name] = {"level": section_level(name, doc.get(name)), **when}
    return out


def carry_stamps(
    after: Mapping[str, Any],
    before: Mapping[str, Any],
    source: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """The ``sections`` block of ``after``: ``before`` with sections taken from
    ``source``, for a publish of single sections. A section equal to the
    source's takes its stamp; another (taken in part, or not taken) keeps its
    own time and build, with the level its content shows."""
    mine = before.get(SECTIONS_KEY) or {}
    theirs = source.get(SECTIONS_KEY) or {}
    out: dict[str, dict[str, Any]] = {}
    for name in SECTION_LEVELS:
        stamp = (theirs if after.get(name) == source.get(name) else mine).get(name)
        if name in after:
            out[name] = {**(stamp or {}), "level": section_level(name, after[name])}
        elif stamp:
            out[name] = dict(stamp)
    return out


__all__ = ["SECTIONS_KEY", "SECTION_LEVELS", "Level", "carry_stamps", "section_level", "stamp_sections"]

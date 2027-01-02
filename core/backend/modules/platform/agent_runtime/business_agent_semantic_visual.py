"""Party alias fold for the manual image reader."""

from __future__ import annotations

from typing import Any

from .compiler_policy import compiler_policy


async def party_alias_canonical_map_for_visual(
    db: Any,
) -> dict[str, int] | None:
    """Load the confirmed party alias fold for visual identity comparison.

    The map is an accuracy refinement over plain string comparison; a Profile
    without the master-data module keeps the previous string behavior instead
    of failing the visual stage.
    """

    try:
        loader = compiler_policy().context_data.load_party_alias_canonical_map
    except ValueError:
        return None
    if loader is None:
        return None
    try:
        return await loader(db)
    except Exception:
        # Accuracy refinement only: a loader that cannot run against this
        # session (mocked session in tests, transient failure) keeps every
        # caller's own string behavior instead of failing the stage.
        return None

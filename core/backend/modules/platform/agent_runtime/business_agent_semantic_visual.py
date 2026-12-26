"""Manual image reader configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .compiler_policy import compiler_policy
from .business_agent_semantic_inference import SemanticModelConfig


@dataclass(frozen=True)
class SemanticVisualModelConfig:
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str
    image_detail: str
    timeout_seconds: int
    transport_max_attempts: int = 1
    provider: str = "cliproxy"
    region_tools_enabled: bool = True
    fallback_provider: str | None = None
    fallback_base_url: str | None = None
    fallback_api_key: str | None = None
    fallback_model: str | None = None


def semantic_visual_model_config(model_config: SemanticModelConfig) -> SemanticVisualModelConfig:
    """Translate the semantic runtime config into the visual verifier contract."""

    return SemanticVisualModelConfig(
        base_url=(model_config.visual_base_url or model_config.base_url),
        api_key=(model_config.visual_api_key or model_config.api_key),
        model=model_config.visual_model,
        provider=model_config.visual_provider,
        region_tools_enabled=model_config.visual_region_tools_enabled,
        fallback_provider=model_config.visual_fallback_provider,
        fallback_base_url=model_config.visual_fallback_base_url,
        fallback_api_key=model_config.visual_fallback_api_key,
        fallback_model=model_config.visual_fallback_model,
        reasoning_effort=model_config.reasoning_effort,
        image_detail=model_config.image_detail,
        timeout_seconds=model_config.timeout_seconds,
        transport_max_attempts=model_config.transport_max_attempts,
    )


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

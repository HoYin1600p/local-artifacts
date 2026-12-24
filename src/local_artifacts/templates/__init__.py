"""Built-in reusable HTML artifact templates for ``local-artifacts``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from pydantic import BaseModel

from local_artifacts.templates.review_gallery import (
    GalleryAction,
    GalleryBadge,
    GalleryFilterGroup,
    GalleryFilterOption,
    GalleryImage,
    GalleryItem,
    GalleryMetric,
    GalleryPageLink,
    GalleryStat,
    ReviewGallerySpec,
    SpriteCrop,
    default_review_actions,
    render_review_gallery,
    required_media_aliases,
    sample_review_gallery_spec,
)

__all__ = [
    "GalleryAction",
    "GalleryBadge",
    "GalleryFilterGroup",
    "GalleryFilterOption",
    "GalleryImage",
    "GalleryItem",
    "GalleryMetric",
    "GalleryPageLink",
    "GalleryStat",
    "ReviewGallerySpec",
    "SpriteCrop",
    "TemplateInfo",
    "default_review_actions",
    "get_sample_data",
    "get_template_info",
    "get_template_required_media_aliases",
    "get_template_schema",
    "list_templates",
    "render_review_gallery",
    "render_template",
    "required_media_aliases",
]


@dataclass(frozen=True)
class TemplateInfo:
    """Metadata describing a built-in artifact template."""

    name: str
    title: str
    description: str
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _TemplateEntry:
    info: TemplateInfo
    model_cls: type[BaseModel]
    renderer: Callable[[Any], str]
    sample_factory: Callable[[], dict[str, Any]]
    alias_extractor: Callable[[Any], list[str]]


_REGISTRY: dict[str, _TemplateEntry] = {
    "review-gallery": _TemplateEntry(
        info=TemplateInfo(
            name="review-gallery",
            title="Mobile Review Gallery",
            description=(
                "Mobile-first multi-view image review gallery with dense thumbnail grid, "
                "search + customizable filter rows, inspector modal with notes & 1-tap review actions, "
                "slim sticky submit bar, sprite-sheet or direct media support, and an edge-to-edge "
                "100vw x 100dvh tap/pinch zoom + 1-finger pan lightbox."
            ),
            schema_version=1,
        ),
        model_cls=ReviewGallerySpec,
        renderer=render_review_gallery,
        sample_factory=sample_review_gallery_spec,
        alias_extractor=required_media_aliases,
    ),
}


def _resolve_entry(name: str) -> _TemplateEntry:
    key = (name or "").strip().lower()
    entry = _REGISTRY.get(key)
    if entry is None:
        available = ", ".join(sorted(_REGISTRY))
        raise ValueError(f"Unknown template {name!r}. Available templates: {available}")
    return entry


def list_templates() -> list[TemplateInfo]:
    """Return metadata for all built-in templates in sorted order."""
    return [_REGISTRY[k].info for k in sorted(_REGISTRY)]


def get_template_info(name: str) -> TemplateInfo:
    """Return metadata for a single built-in template."""
    return _resolve_entry(name).info


def get_template_schema(name: str) -> dict[str, Any]:
    """Return the JSON Schema dictionary for ``name``."""
    return _resolve_entry(name).model_cls.model_json_schema()


def get_sample_data(name: str) -> dict[str, Any]:
    """Return a valid self-contained sample data dictionary for ``name``."""
    return _resolve_entry(name).sample_factory()


def render_template(name: str, data: Mapping[str, Any] | BaseModel) -> str:
    """Render built-in template ``name`` from a validated JSON mapping or Pydantic model."""
    return _resolve_entry(name).renderer(data)


def get_template_required_media_aliases(name: str, data: Mapping[str, Any] | BaseModel) -> list[str]:
    """Return sorted ``media:<alias>`` attachment names required by ``name`` for ``data``."""
    return _resolve_entry(name).alias_extractor(data)

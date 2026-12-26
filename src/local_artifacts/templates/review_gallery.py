"""Pydantic spec models and deterministic renderer for the ``review-gallery`` template."""

from __future__ import annotations

import html
import re
from collections import Counter
from collections.abc import Mapping
from functools import lru_cache
from importlib import resources
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from local_artifacts.core.security import ARTIFACT_ID_RE, escape_script_json

_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_ASPECT_RE = re.compile(r"^\s*[0-9]+(?:\.[0-9]+)?(?:\s*/\s*[0-9]+(?:\.[0-9]+)?)?\s*$")
_SAFE_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)
_SAFE_MEDIA_PATH_RE = re.compile(
    r"^/media/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/med_[0-9a-f]{16,64}(?:\.(?:png|jpg|jpeg|webp|gif))?$"
)
_SAFE_MEDIA_ID_RE = re.compile(
    r"^med_[0-9a-f]{16,64}(?:\.(?:png|jpg|jpeg|webp|gif))?$"
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MEDIA_PREFIX_RE = re.compile(r"media:", re.IGNORECASE)

_FORBIDDEN_JS_KEYS = frozenset({"__proto__", "constructor", "prototype"})
_RESERVED_DECISION_KEYS = frozenset({"item_id", "decision", "views", "note", "review_revision"})

_TITLE_MARKER = "<!--LA_RG_TITLE-->"
_REFS_MARKER = "<!--LA_RG_REFS-->"
_DATA_MARKER = "<!--LA_RG_DATA-->"

StatusTone = Literal["ok", "warn", "bad", "neutral"]
BadgeTone = Literal["neutral", "ok", "warn", "bad", "accent"]
ActionTone = Literal["success", "primary", "warning", "accent", "danger", "neutral"]


def _require_non_empty(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty or whitespace-only.")
    return cleaned


def _reject_forbidden_js_key(value: str, field_name: str) -> str:
    if value in _FORBIDDEN_JS_KEYS:
        raise ValueError(f"{field_name} must not use reserved JS prototype property {value!r}.")
    return value


def _check_nested_meta_keys(obj: Any, path: str = "submit_meta") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k in _FORBIDDEN_JS_KEYS:
                raise ValueError(f"{path} contains reserved JS prototype key {k!r}.")
            _check_nested_meta_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_nested_meta_keys(item, f"{path}[{idx}]")


def _validate_safe_image_src(value: str | None) -> str | None:
    if value is None:
        return None
    if _CONTROL_CHAR_RE.search(value):
        raise ValueError("Image src must not contain control characters.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Image src must not be empty.")
    low = cleaned.lower()
    if low.startswith("media:"):
        alias = cleaned[6:]
        if not _SAFE_ALIAS_RE.fullmatch(alias):
            raise ValueError(f"Invalid media alias in image src: {cleaned!r}")
        return f"media:{alias}"
    if ("?" in cleaned or "#" in cleaned) and (cleaned.startswith("/media/") or low.startswith("med_")):
        raise ValueError(
            "Persisted query/fragment parameters (such as '?mt=') are not allowed in image src; "
            "use canonical tokenless '/media/<artifact_id>/<media_id>' or 'media:<alias>'."
        )
    if _SAFE_MEDIA_PATH_RE.fullmatch(cleaned) or _SAFE_MEDIA_ID_RE.fullmatch(cleaned):
        return cleaned
    if _SAFE_DATA_IMAGE_RE.fullmatch(cleaned):
        return cleaned
    if low.startswith(("https://", "http://")):
        raise ValueError(
            f"External image URL {cleaned!r} is blocked by the sandbox CSP; attach local images with "
            "'--media alias=path' and reference 'media:<alias>' instead."
        )
    raise ValueError(
        f"Unsupported or unsafe image src {cleaned!r}. Use 'media:<alias>', "
        "'/media/<artifact_id>/<media_id>', 'med_<id>', or raster "
        "'data:image/(png|jpeg|webp|gif);base64,...'."
    )


def _validate_safe_link_url(value: str) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise ValueError("Page link URL must not contain control characters.")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Page link URL must not contain whitespace: {cleaned!r}")
    if ARTIFACT_ID_RE.fullmatch(cleaned):
        return f"/a/{cleaned}"
    low = cleaned.lower()
    if low.startswith(("https://", "http://")):
        parsed = urlsplit(cleaned)
        if not parsed.netloc:
            raise ValueError(f"Page link URL is missing host: {cleaned!r}")
        return cleaned
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    raise ValueError(
        f"Unsupported page link URL {cleaned!r}; must be http(s), a same-origin path, or an artifact ID (art_<hex>)."
    )


def _parse_aspect_ratio_value(value: str) -> float | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _SAFE_ASPECT_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid aspect_ratio {value!r}; expected ASCII numbers such as '2 / 3', '3 / 4', '16 / 9', or '1.0'."
        )
    parts = [p.strip() for p in cleaned.split("/")]
    nums = [float(p) for p in parts]
    if nums[0] <= 0:
        raise ValueError(f"aspect_ratio numerator must be > 0: {value!r}")
    if len(nums) == 2:
        if nums[1] <= 0:
            raise ValueError(f"aspect_ratio denominator must be > 0: {value!r}")
        ratio = nums[0] / nums[1]
    else:
        ratio = nums[0]
    if ratio <= 0.05 or ratio >= 20.0:
        raise ValueError(f"aspect_ratio out of bounds (0.05..20): {value!r}")
    return ratio


class SpriteCrop(BaseModel):
    """Tile coordinates inside a contact-sheet attachment referenced via ``alias`` or canonical ``src``."""

    model_config = ConfigDict(extra="forbid")

    alias: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Media attachment alias without 'media:' prefix (exclusive with 'src').",
    )
    src: str | None = Field(
        default=None,
        description="Existing canonical sheet media path ('/media/<aid>/<med_id>' or 'med_<id>') for reuse on update.",
    )
    col: int = Field(..., ge=0, description="Zero-based column index inside the sprite grid.")
    row: int = Field(..., ge=0, description="Zero-based row index inside the sprite grid.")
    cols: int = Field(..., ge=1, le=64, description="Total number of columns in the sprite sheet.")
    rows: int = Field(..., ge=1, le=64, description="Total number of rows in the sprite sheet.")

    @field_validator("alias")
    @classmethod
    def _check_alias(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not _SAFE_ALIAS_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid sprite sheet alias {v!r}; allowed [A-Za-z0-9._-].")
        return cleaned

    @field_validator("src")
    @classmethod
    def _check_src(cls, v: str | None) -> str | None:
        return _validate_safe_image_src(v)

    @model_validator(mode="after")
    def _check_bounds_and_source(self) -> SpriteCrop:
        if self.alias is None and self.src is None:
            raise ValueError("SpriteCrop must provide either 'alias' or 'src'.")
        if self.alias is not None and self.src is not None:
            raise ValueError("SpriteCrop must provide only one of 'alias' or 'src', not both.")
        if self.col >= self.cols:
            raise ValueError(f"Sprite crop col ({self.col}) must be < cols ({self.cols}).")
        if self.row >= self.rows:
            raise ValueError(f"Sprite crop row ({self.row}) must be < rows ({self.rows}).")
        return self


class GalleryImage(BaseModel):
    """Image tile rendered either from a direct media ref/data URI OR a sprite-sheet crop (mutually exclusive)."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", max_length=120)
    view_key: str = Field(default="", max_length=64)
    caption: str = Field(default="", max_length=240)
    dims: str = Field(default="", max_length=40)
    aspect_ratio: str = Field(default="", max_length=32, description="Optional ASCII ratio such as '2 / 3' or '3 / 4'.")
    src: str | None = Field(
        default=None,
        description="Direct image source ('media:<alias>', '/media/<aid>/<med_id>', 'med_<id>', or raster data URI).",
    )
    crop: SpriteCrop | None = Field(default=None, description="Sprite-sheet crop coordinates (exclusive with 'src').")

    @field_validator("src")
    @classmethod
    def _check_src(cls, v: str | None) -> str | None:
        return _validate_safe_image_src(v)

    @field_validator("view_key")
    @classmethod
    def _check_view_key(cls, v: str) -> str:
        cleaned = v.strip()
        if cleaned:
            _reject_forbidden_js_key(cleaned, "view_key")
        return cleaned

    @field_validator("aspect_ratio")
    @classmethod
    def _check_ar(cls, v: str) -> str:
        _parse_aspect_ratio_value(v)
        return v.strip()

    @model_validator(mode="after")
    def _check_source_exclusive(self) -> GalleryImage:
        if self.src is None and self.crop is None:
            raise ValueError("GalleryImage must provide either 'src' or 'crop'.")
        if self.src is not None and self.crop is not None:
            raise ValueError("GalleryImage must provide only one of 'src' or 'crop', not both.")
        return self


class GalleryBadge(BaseModel):
    """Metadata pill displayed in the modal header."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., min_length=1, max_length=80)
    tone: BadgeTone = "neutral"

    @field_validator("text")
    @classmethod
    def _check_text(cls, v: str) -> str:
        return _require_non_empty(v, "badge text")


class GalleryMetric(BaseModel):
    """Key-value metric shown in the modal summary bar."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(..., min_length=1, max_length=64)
    value: str = Field(..., max_length=120)

    @field_validator("label")
    @classmethod
    def _check_label(cls, v: str) -> str:
        return _require_non_empty(v, "metric label")


class GalleryStat(BaseModel):
    """Top-level counter chip displayed above the filter bar."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(..., min_length=1, max_length=64)
    value: str | int

    @field_validator("label")
    @classmethod
    def _check_label(cls, v: str) -> str:
        return _require_non_empty(v, "stat label")


class GalleryPageLink(BaseModel):
    """Optional multi-artifact pagination pill (1-tap cross-artifact navigation with standalone copy fallback)."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(..., min_length=1, max_length=80)
    url: str = ""
    active: bool = False

    @field_validator("label")
    @classmethod
    def _check_label(cls, v: str) -> str:
        return _require_non_empty(v, "page link label")

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        return _validate_safe_link_url(v)


class GalleryFilterOption(BaseModel):
    """Selectable chip within a filter row."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(..., min_length=1, max_length=80)
    label: str = Field(..., min_length=1, max_length=80)
    count: int | None = Field(default=None, ge=0)

    @field_validator("value", "label")
    @classmethod
    def _check_non_empty(cls, v: str) -> str:
        return _require_non_empty(v, "filter option")


class GalleryFilterGroup(BaseModel):
    """Filter row keyed to ``item.filters[key]``."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=64)
    label: str = Field(default="", max_length=64)
    all_label: str = Field(default="All", max_length=64)
    options: list[GalleryFilterOption] = Field(default_factory=list)

    @field_validator("key")
    @classmethod
    def _check_key(cls, v: str) -> str:
        cleaned = _require_non_empty(v, "filter_group key")
        return _reject_forbidden_js_key(cleaned, "filter_group key")


class GalleryAction(BaseModel):
    """1-tap review action button rendered inside the detail modal."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64)
    label: str = Field(..., min_length=1, max_length=64)
    tone: ActionTone = "primary"
    requires_views: bool = False
    pick_badge: str = Field(default="", max_length=16)
    disabled_when_statuses: list[str] = Field(default_factory=list)
    disabled_label: str = Field(default="", max_length=64)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        cleaned = _require_non_empty(v, "action id")
        return _reject_forbidden_js_key(cleaned, "action id")

    @field_validator("label")
    @classmethod
    def _check_label(cls, v: str) -> str:
        return _require_non_empty(v, "action label")


def default_review_actions() -> list[GalleryAction]:
    """Sensible default review action buttons for multi-view inspection galleries."""
    return [
        GalleryAction(
            id="APPROVED",
            label="Approve",
            tone="success",
            pick_badge="OK",
            disabled_when_statuses=["VERIFIED", "APPROVED"],
            disabled_label="Already Approved",
        ),
        GalleryAction(
            id="REDO_VIEW",
            label="Redo Selected View(s)",
            tone="primary",
            requires_views=True,
            pick_badge="VIEW",
        ),
        GalleryAction(
            id="REDO_ALL",
            label="Redo All",
            tone="warning",
            pick_badge="REDO",
        ),
        GalleryAction(
            id="REJECTED",
            label="Skip / Hide",
            tone="danger",
            pick_badge="SKIP",
        ),
    ]


class GalleryItem(BaseModel):
    """Single card + detail inspector entry in a review gallery."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=128)
    display_id: str = Field(default="", max_length=32)
    title: str = Field(..., min_length=1, max_length=240)
    status: str = Field(default="", max_length=40)
    status_tone: StatusTone = "neutral"
    status_badge: str = Field(default="", max_length=24)
    corner_badge: str = Field(default="", max_length=24)
    sub_badge: str = Field(default="", max_length=24)
    subtitle_left: str = Field(default="", max_length=80)
    subtitle_right: str = Field(default="", max_length=80)
    thumbnail: GalleryImage
    views: list[GalleryImage] = Field(default_factory=list)
    reference: GalleryImage | None = None
    reference_label: str = Field(default="Reference (tap to zoom)", max_length=120)
    pills: list[GalleryBadge] = Field(default_factory=list)
    metrics: list[GalleryMetric] = Field(default_factory=list)
    summary: str = Field(default="", max_length=2000)
    filters: dict[str, str | list[str]] = Field(default_factory=dict)
    search_text: str = Field(default="", max_length=1000)
    hidden: bool = False
    disabled_actions: list[str] = Field(default_factory=list)
    actions: list[GalleryAction] | None = Field(
        default=None,
        description="Per-item action override. Omit (null) to inherit spec.actions; pass [] to disable actions for this item.",
    )
    review_revision: str = Field(
        default="",
        max_length=128,
        description="Optional stable revision token; changing it invalidates previously saved decisions for this item.",
    )
    submit_meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        cleaned = _require_non_empty(v, "item id")
        return _reject_forbidden_js_key(cleaned, "item id")

    @field_validator("title")
    @classmethod
    def _check_title(cls, v: str) -> str:
        return _require_non_empty(v, "item title")

    @field_validator("filters")
    @classmethod
    def _check_filters(cls, v: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        for key in v:
            _reject_forbidden_js_key(key, "item.filters key")
        return v

    @field_validator("submit_meta")
    @classmethod
    def _check_submit_meta(cls, v: dict[str, Any]) -> dict[str, Any]:
        for key in v:
            if key in _RESERVED_DECISION_KEYS:
                raise ValueError(f"submit_meta must not collide with reserved decision field {key!r}.")
        _check_nested_meta_keys(v, "submit_meta")
        return v

    @model_validator(mode="after")
    def _check_item_uniqueness(self) -> GalleryItem:
        seen_views: set[str] = set()
        effective_views = self.views if self.views else [self.thumbnail]
        for idx, vw in enumerate(effective_views):
            vk = vw.view_key or vw.label.strip() or f"view_{idx + 1}"
            _reject_forbidden_js_key(vk, "resolved view key")
            if vk in seen_views:
                raise ValueError(f"Duplicate resolved view key {vk!r} in item {self.id!r}.")
            seen_views.add(vk)

        if self.actions is not None:
            seen_acts: set[str] = set()
            for act in self.actions:
                if act.id in seen_acts:
                    raise ValueError(f"Duplicate per-item action id {act.id!r} in item {self.id!r}.")
                seen_acts.add(act.id)
        return self


class ReviewGallerySpec(BaseModel):
    """Top-level configuration payload for rendering the ``review-gallery`` template."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="Review Gallery", min_length=1, max_length=160)
    subtitle: str = Field(
        default="Tap any item to inspect views, zoom edge-to-edge, and queue review decisions",
        max_length=240,
    )
    submit_action: str = Field(default="gallery_review_submit", min_length=1, max_length=64)
    submit_button_label: str = Field(default="Submit Decisions", min_length=1, max_length=48)
    clear_button_label: str = Field(default="Clear All", min_length=1, max_length=48)
    search_placeholder: str = Field(default="Search ID, title, tag, status (-exclude)...", max_length=120)
    views_heading: str = Field(default="Views (tap any image to zoom / pan / swipe)", max_length=120)
    notes_label: str = Field(default="Comments / Specific Changes:", max_length=160)
    notes_placeholder: str = Field(
        default="Describe specific changes or feedback...",
        max_length=240,
    )
    notes_max_length: int = Field(default=600, ge=1, le=4000)
    enable_notes: bool = True
    enable_review: bool = True
    enable_hidden_filter: bool = True
    hidden_filter_label: str = Field(default="Hidden / Skipped", max_length=48)
    show_picks_filter: bool = True
    mobile_columns: int = Field(default=3, ge=1, le=4)
    empty_message: str = Field(default="No items match the current filters.", max_length=200)
    state_key: str = Field(default="decisions", min_length=1, max_length=64)
    stats: list[GalleryStat] = Field(default_factory=list)
    page_links: list[GalleryPageLink] = Field(default_factory=list)
    page_hint: str = Field(default="", max_length=160)
    filter_groups: list[GalleryFilterGroup] = Field(default_factory=list)
    actions: list[GalleryAction] = Field(default_factory=default_review_actions)
    sheets: list[str] = Field(default_factory=list)
    items: list[GalleryItem] = Field(default_factory=list)

    @field_validator("title", "submit_action", "submit_button_label", "clear_button_label")
    @classmethod
    def _check_non_empty_labels(cls, v: str) -> str:
        return _require_non_empty(v, "field")

    @field_validator("state_key")
    @classmethod
    def _check_state_key(cls, v: str) -> str:
        cleaned = _require_non_empty(v, "state_key")
        return _reject_forbidden_js_key(cleaned, "state_key")

    @field_validator("sheets")
    @classmethod
    def _check_sheets(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for alias in v:
            cleaned = alias.strip()
            if not _SAFE_ALIAS_RE.fullmatch(cleaned):
                raise ValueError(f"Invalid sheet alias {alias!r}; allowed [A-Za-z0-9._-].")
            out.append(cleaned)
        return out

    @model_validator(mode="after")
    def _check_collection_uniqueness(self) -> ReviewGallerySpec:
        seen_ids: set[str] = set()
        for item in self.items:
            if item.id in seen_ids:
                raise ValueError(f"Duplicate gallery item id: {item.id!r}")
            seen_ids.add(item.id)

        seen_groups: set[str] = set()
        for grp in self.filter_groups:
            if grp.key in seen_groups:
                raise ValueError(f"Duplicate filter_group key: {grp.key!r}")
            seen_groups.add(grp.key)

        seen_acts: set[str] = set()
        for act in self.actions:
            if act.id in seen_acts:
                raise ValueError(f"Duplicate action id: {act.id!r}")
            seen_acts.add(act.id)
        return self


@lru_cache(maxsize=2)
def _load_review_gallery_html() -> str:
    return (
        resources.files("local_artifacts.resources.templates")
        .joinpath("review_gallery.html")
        .read_text(encoding="utf-8")
    )


def _collect_media_refs(spec: ReviewGallerySpec) -> list[tuple[str, str]]:
    """Collect unique ``(immutable_ref_key, replaceable_img_src)`` pairs for hidden ``<img>`` elements.

    ``immutable_ref_key`` deliberately never starts with ``media:`` so
    ``substitute_media_placeholders()`` rewrites ONLY the ``src`` attribute and
    leaves ``data-ref-key`` intact for JS lookup.
    """
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add_ref(ref_key: str, src: str) -> None:
        if ref_key not in seen:
            seen.add(ref_key)
            ordered.append((ref_key, src))

    for alias in spec.sheets:
        add_ref(f"alias:{alias}", f"media:{alias}")

    def scan_image(img: GalleryImage | None) -> None:
        if img is None:
            return
        if img.crop is not None:
            if img.crop.alias is not None:
                add_ref(f"alias:{img.crop.alias}", f"media:{img.crop.alias}")
            elif img.crop.src is not None:
                if img.crop.src.startswith("media:"):
                    alias = img.crop.src[6:]
                    add_ref(f"alias:{alias}", f"media:{alias}")
                elif img.crop.src.startswith("/media/"):
                    add_ref(f"path:{img.crop.src}", img.crop.src)
        elif img.src is not None:
            if img.src.startswith("media:"):
                alias = img.src[6:]
                add_ref(f"alias:{alias}", f"media:{alias}")
            elif img.src.startswith("/media/"):
                add_ref(f"path:{img.src}", img.src)

    for item in spec.items:
        scan_image(item.thumbnail)
        for vw in item.views:
            scan_image(vw)
        scan_image(item.reference)

    return ordered


def _serialize_image_for_js(img: GalleryImage) -> dict[str, Any]:
    out = img.model_dump(mode="json")
    ar_num = _parse_aspect_ratio_value(img.aspect_ratio)
    if ar_num is not None:
        out["aspect_value"] = round(ar_num, 6)
    if img.crop is not None and img.crop.src is not None and img.crop.src.startswith("media:"):
        out["crop"]["alias"] = img.crop.src[6:]
        out["crop"]["src"] = None
    if img.src is not None and img.src.startswith("media:"):
        out["media_alias"] = img.src[6:]
        out["src"] = None
    return out


def _build_search_haystack(item: GalleryItem) -> str:
    parts: list[str] = [item.id, item.display_id, item.title, item.status, item.subtitle_left, item.subtitle_right]
    parts.extend(p.text for p in item.pills)
    for val in item.filters.values():
        if isinstance(val, list):
            parts.extend(str(v) for v in val)
        else:
            parts.append(str(val))
    if item.search_text:
        parts.append(item.search_text)
    return " ".join(p for p in parts if p).lower()


def _resolve_filter_groups(spec: ReviewGallerySpec) -> list[dict[str, Any]]:
    all_items = list(spec.items)
    resolved: list[dict[str, Any]] = []
    for grp in spec.filter_groups:
        active_counts: Counter[str] = Counter()
        all_values: set[str] = set()
        for it in all_items:
            raw = it.filters.get(grp.key)
            if isinstance(raw, list):
                distinct = {str(entry) for entry in raw if str(entry)}
            elif raw is not None and str(raw):
                distinct = {str(raw)}
            else:
                distinct = set()
            all_values.update(distinct)
            if not it.hidden:
                for val in distinct:
                    active_counts[val] += 1

        opts: list[dict[str, Any]] = []
        if grp.options:
            for opt in grp.options:
                cnt = opt.count if opt.count is not None else active_counts.get(opt.value, 0)
                opts.append(
                    {
                        "value": opt.value,
                        "label": opt.label,
                        "count": cnt,
                        "explicit_count": opt.count is not None,
                    }
                )
        else:
            for val in sorted(all_values):
                opts.append(
                    {
                        "value": val,
                        "label": val,
                        "count": active_counts.get(val, 0),
                        "explicit_count": False,
                    }
                )
        resolved.append(
            {
                "key": grp.key,
                "label": grp.label,
                "all_label": grp.all_label,
                "options": opts,
            }
        )
    return resolved


def _escape_json_for_template(payload: dict[str, Any]) -> str:
    """Serialize script-safe JSON and shield ``media:`` literals from HTML placeholder substitution."""
    raw = escape_script_json(payload)
    # In JSON strings, `media\u003a` parses identically to `media:` while remaining immune to
    # `substitute_media_placeholders()`, which should only rewrite `<img src="media:...">`.
    return _MEDIA_PREFIX_RE.sub(lambda m: m.group(0)[:-1] + "\\u003a", raw)


def required_media_aliases(spec: ReviewGallerySpec | Mapping[str, Any]) -> list[str]:
    """Return sorted media attachment aliases required by a validated ``review-gallery`` spec."""
    model = spec if isinstance(spec, ReviewGallerySpec) else ReviewGallerySpec.model_validate(spec)
    return sorted({k[6:] for k, _ in _collect_media_refs(model) if k.startswith("alias:")})


def render_review_gallery(spec: ReviewGallerySpec | Mapping[str, Any]) -> str:
    """Render a validated :class:`ReviewGallerySpec` into standalone sandbox-ready HTML."""
    model = spec if isinstance(spec, ReviewGallerySpec) else ReviewGallerySpec.model_validate(spec)
    template_html = _load_review_gallery_html()

    refs = _collect_media_refs(model)
    ref_tags = "\n".join(
        f'<img class="rg-hidden-ref" data-ref-key="{html.escape(k, quote=True)}" '
        f'src="{html.escape(src, quote=True)}" alt="" loading="lazy" data-no-lightbox>'
        for k, src in refs
    )

    payload = model.model_dump(mode="json")
    payload["filter_groups"] = _resolve_filter_groups(model)
    for idx, item in enumerate(model.items):
        item_dict = payload["items"][idx]
        item_dict["thumbnail"] = _serialize_image_for_js(item.thumbnail)
        item_dict["views"] = [_serialize_image_for_js(vw) for vw in item.views]
        if item.reference is not None:
            item_dict["reference"] = _serialize_image_for_js(item.reference)
        item_dict["_search_haystack"] = _build_search_haystack(item)

    safe_title = html.escape(model.title, quote=False)
    safe_json = _escape_json_for_template(payload)

    if _TITLE_MARKER not in template_html or _REFS_MARKER not in template_html or _DATA_MARKER not in template_html:
        raise RuntimeError("Packaged review_gallery.html is missing required structural markers.")

    return (
        template_html.replace(_TITLE_MARKER, safe_title, 1)
        .replace(_REFS_MARKER, ref_tags, 1)
        .replace(_DATA_MARKER, safe_json, 1)
    )


# Accurate 4x4 two-tone PNG swatches for offline --sample demos (top-left corner highlights orientation)
_SAMPLE_BLUE_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAYAAACp8Z5+AAAAGklEQVR42mOYfPTvfxBWTX4NxgwYAjAGTgEA34sqqXHDfVsAAAAASUVORK5CYII="
)
_SAMPLE_GREEN_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAYAAACp8Z5+AAAAGklEQVR42mNoe7/mPwiLLfYCYwYMARgDpwAAKfskmUF5XWAAAAAASUVORK5CYII="
)
_SAMPLE_AMBER_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAYAAACp8Z5+AAAAGklEQVR42mP4+8D9PwjfLGcDYwYMARgDpwAAp1coiWeeSOwAAAAASUVORK5CYII="
)


def sample_review_gallery_spec() -> dict[str, Any]:
    """Return a valid self-contained sample spec for testing or quick preview."""
    return {
        "title": "Sample Multi-View Review Gallery",
        "subtitle": "Tap any card to inspect views, expand edge-to-edge, zoom/pan, and queue decisions",
        "stats": [
            {"label": "Items", "value": 2},
            {"label": "Approved", "value": 1},
            {"label": "Needs Review", "value": 1},
        ],
        "filter_groups": [
            {
                "key": "status",
                "label": "Status",
                "all_label": "All Statuses",
                "options": [
                    {"value": "APPROVED", "label": "Approved"},
                    {"value": "REVIEW", "label": "Needs Review"},
                ],
            },
            {
                "key": "category",
                "label": "Category",
                "all_label": "All Categories",
            },
        ],
        "items": [
            {
                "id": "item-001",
                "display_id": "#0001",
                "title": "Studio Product Pack — Cobalt Jacket",
                "status": "APPROVED",
                "status_tone": "ok",
                "corner_badge": "2v",
                "subtitle_left": "Apparel",
                "subtitle_right": "96% match",
                "thumbnail": {"src": _SAMPLE_BLUE_PNG, "aspect_ratio": "3 / 4"},
                "views": [
                    {"label": "Front", "view_key": "front", "dims": "1024x1536", "src": _SAMPLE_BLUE_PNG, "aspect_ratio": "2 / 3"},
                    {"label": "Back", "view_key": "back", "dims": "1024x1536", "src": _SAMPLE_GREEN_PNG, "aspect_ratio": "2 / 3"},
                ],
                "reference": {"label": "Original Reference", "src": _SAMPLE_BLUE_PNG, "aspect_ratio": "3 / 4"},
                "pills": [{"text": "Apparel"}, {"text": "Studio"}],
                "metrics": [{"label": "Source Match", "value": "96%"}, {"label": "Consistency", "value": "98%"}],
                "filters": {"status": "APPROVED", "category": "Apparel"},
                "summary": "Verified multi-angle pack ready for downstream use.",
                "submit_meta": {"revision": 1},
            },
            {
                "id": "item-002",
                "display_id": "#0002",
                "title": "Concept Render — Field Lantern",
                "status": "REVIEW",
                "status_tone": "warn",
                "corner_badge": "2v",
                "subtitle_left": "Props",
                "subtitle_right": "89% match",
                "thumbnail": {"src": _SAMPLE_AMBER_PNG, "aspect_ratio": "3 / 4"},
                "views": [
                    {"label": "Front", "view_key": "front", "dims": "1024x1536", "src": _SAMPLE_AMBER_PNG, "aspect_ratio": "2 / 3"},
                    {"label": "Side", "view_key": "side", "dims": "1024x1536", "src": _SAMPLE_GREEN_PNG, "aspect_ratio": "2 / 3"},
                ],
                "pills": [{"text": "Props"}, {"text": "Draft"}],
                "metrics": [{"label": "Source Match", "value": "89%"}],
                "filters": {"status": "REVIEW", "category": "Props"},
                "summary": "Check handle alignment on the side view before approving.",
                "submit_meta": {"revision": 2},
            },
        ],
    }

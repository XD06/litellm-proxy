#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import time
import threading
import re
from functools import lru_cache
from typing import Any, Dict, Optional, Tuple

_aa = None
_aa_import_tried = False
_aa_import_lock = threading.Lock()


def _get_aa():
    """Resolve the AA module lazily on first use.

    Keeping this import out of module scope cuts ~0.4s off process startup:
    the aa package pulls asyncio + httpx, which nothing on the request path
    needs until a missing price actually has to be resolved. Returns None
    when the AA package is unavailable.
    """
    global _aa, _aa_import_tried
    if _aa is not None or _aa_import_tried:
        return _aa
    with _aa_import_lock:
        if not _aa_import_tried:
            try:
                from artificial_analysis_api import aa as _aa_mod

                _aa = _aa_mod
            except Exception:
                _aa = None
            _aa_import_tried = True
    return _aa


_aa_index_lock = threading.Lock()
_aa_index_owner: Optional[int] = None
_aa_index_loaded = False
_aa_index_last_attempt = 0.0


def _ensure_aa_index_loaded() -> None:
    """Try local index loading once, then back off when the file is absent."""
    global _aa_index_owner, _aa_index_loaded, _aa_index_last_attempt
    aa = _get_aa()
    index = getattr(aa, "_index", None) if aa is not None else None
    if index is None:
        return
    owner = id(index)
    now = time.monotonic()
    with _aa_index_lock:
        if _aa_index_owner != owner:
            _aa_index_owner = owner
            _aa_index_loaded = False
            _aa_index_last_attempt = 0.0
        if _aa_index_loaded or (
            _aa_index_last_attempt > 0 and now - _aa_index_last_attempt < 60.0
        ):
            return
        _aa_index_last_attempt = now
        try:
            _aa_index_loaded = bool(index.load_local()) or bool(getattr(index, "size", 0))
        except Exception:
            _aa_index_loaded = False


_INPUT_RATE_KEYS = (
    "input_per_million",
    "input_cost_per_million",
    "input_usd_per_million",
    "prompt_per_million",
    "prompt_cost_per_million",
    "prompt_usd_per_million",
)
_CACHE_READ_RATE_KEYS = (
    "cache_read_per_million",
    "cached_input_per_million",
    "cache_hit_per_million",
    "cache_read_input_per_million",
)
_CACHE_WRITE_RATE_KEYS = (
    "cache_write_per_million",
    "cache_creation_per_million",
    "cache_creation_input_per_million",
)
_OUTPUT_RATE_KEYS = (
    "output_per_million",
    "output_cost_per_million",
    "output_usd_per_million",
    "completion_per_million",
    "completion_cost_per_million",
    "completion_usd_per_million",
)


_USAGE_KEYS = (
    "input_tokens",
    "uncached_input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
)
_USAGE_KEY_SET = frozenset(_USAGE_KEYS)
_DETAIL_USAGE_KEYS = (
    "output_tokens_details",
    "completion_tokens_details",
    "input_tokens_details",
    "prompt_tokens_details",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_SPLIT_MODEL_RE = re.compile(r"[/\\\s]+")
_NORM_MODEL_RE = re.compile(r"[^a-z0-9]+")


def empty_usage() -> Dict[str, int]:
    return {
        "input_tokens": 0,
        "uncached_input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }


def safe_int(value: Any, default: int = 0) -> int:
    if type(value) is int:
        return value if value >= 0 else 0
    try:
        return max(0, int(value))
    except Exception:
        return default


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return max(0.0, float(value))
    except Exception:
        return default


def first_number(source: Dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        if key in source and source.get(key) is not None:
            return safe_int(source.get(key))
    return 0


def first_rate(source: Dict[str, Any], keys: tuple[str, ...]) -> float:
    return _first_rate_with_presence(source, keys)[0]


def _first_rate_with_presence(source: Dict[str, Any], keys: tuple[str, ...]) -> Tuple[float, bool]:
    for key in keys:
        if key in source and source.get(key) is not None:
            return safe_float(source.get(key)), True
    return 0.0, False


def _details_number(source: Dict[str, Any], detail_keys: tuple[str, ...], value_keys: tuple[str, ...]) -> int:
    for detail_key in detail_keys:
        details = source.get(detail_key)
        if isinstance(details, dict):
            value = first_number(details, value_keys)
            if value or any(key in details for key in value_keys):
                return value
    return 0


def normalize_usage(value: Any) -> Dict[str, int]:
    if not isinstance(value, dict):
        return empty_usage()
    source = value.get("usage") if isinstance(value.get("usage"), dict) else value
    if not isinstance(source, dict):
        return empty_usage()

    output_tokens = first_number(source, ("output_tokens", "completion_tokens"))
    reasoning_tokens = first_number(source, ("reasoning_tokens",)) or _details_number(
        source,
        ("output_tokens_details", "completion_tokens_details"),
        ("reasoning_tokens",),
    )
    cached_input_tokens = first_number(
        source,
        ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens"),
    ) or _details_number(
        source,
        ("input_tokens_details", "prompt_tokens_details"),
        ("cached_tokens", "cache_read_tokens"),
    )
    cache_write_tokens = first_number(
        source,
        (
            "cache_write_tokens",
            "cache_creation_input_tokens",
            "cache_creation_tokens",
            "cached_input_creation_tokens",
        ),
    ) or _details_number(
        source,
        ("input_tokens_details", "prompt_tokens_details"),
        ("cache_write_tokens", "cache_creation_tokens"),
    )

    raw_input_tokens = first_number(source, ("input_tokens", "prompt_tokens"))
    explicit_uncached = "uncached_input_tokens" in source and source.get("uncached_input_tokens") is not None
    anthropic_cache_shape = any(
        key in source
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens")
    )
    if explicit_uncached:
        uncached_input_tokens = safe_int(source.get("uncached_input_tokens"))
        input_tokens = max(
            raw_input_tokens,
            uncached_input_tokens + cached_input_tokens + cache_write_tokens,
        )
    elif anthropic_cache_shape:
        uncached_input_tokens = raw_input_tokens
        input_tokens = raw_input_tokens + cached_input_tokens + cache_write_tokens
    else:
        input_tokens = raw_input_tokens
        uncached_input_tokens = max(0, input_tokens - cached_input_tokens - cache_write_tokens)

    return {
        "input_tokens": input_tokens,
        "uncached_input_tokens": uncached_input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": min(reasoning_tokens, output_tokens) if output_tokens else reasoning_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def has_normalized_usage(normalized: Any) -> bool:
    if not isinstance(normalized, dict):
        return False
    return (
        int(normalized.get("input_tokens") or 0) > 0
        or int(normalized.get("output_tokens") or 0) > 0
        or int(normalized.get("total_tokens") or 0) > 0
    )


def has_usage(usage: Any) -> bool:
    normalized = normalize_usage(usage)
    return (
        normalized["input_tokens"] > 0
        or normalized["output_tokens"] > 0
        or normalized["total_tokens"] > 0
    )


def add_usage_totals(target: Dict[str, Any], usage: Any, *, cost_usd: Any = 0.0) -> None:
    normalized = normalize_usage(usage)
    for key in _USAGE_KEYS:
        target[key] = safe_int(target.get(key)) + normalized[key]
    target["cost_usd"] = round(safe_float(target.get("cost_usd")) + safe_float(cost_usd), 10)


def usage_with_cost(usage: Any, *, cost_usd: Any = 0.0) -> Dict[str, Any]:
    out: Dict[str, Any] = normalize_usage(usage)
    out["cost_usd"] = round(safe_float(cost_usd), 10)
    return out


def _pricing_for_model(pricing: Dict[str, Any], provider_model: str) -> Dict[str, Any]:
    models = pricing.get("models") or pricing.get("model_prices") or pricing.get("model_pricing") or {}
    if isinstance(models, dict):
        model_price = models.get(provider_model) or models.get(str(provider_model or "").lower())
        if not isinstance(model_price, dict):
            query = str(provider_model or "").strip().lower()
            model_price = next(
                (
                    value
                    for key, value in models.items()
                    if str(key or "").strip().lower() == query and isinstance(value, dict)
                ),
                None,
            )
        if isinstance(model_price, dict):
            merged = dict(pricing)
            merged.update(model_price)
            return merged
    return pricing


@lru_cache(maxsize=512)
def _model_lookup_keys_str(text: str) -> tuple[str, ...]:
    if not text:
        return ()
    last = _SPLIT_MODEL_RE.split(text)[-1]
    keys = [text, last]
    for item in (text, last):
        normalized = _NORM_MODEL_RE.sub("-", item).strip("-")
        if normalized:
            keys.append(normalized)
    return tuple(dict.fromkeys(key for key in keys if key))


def _model_lookup_keys(value: Any) -> tuple[str, ...]:
    """Return stable exact/normalized keys for a provider model identifier."""
    text = str(value or "").strip().lower()
    if not text:
        return ()
    return _model_lookup_keys_str(text)


def _cached_model_slug(aa: Any, provider_model: str) -> Optional[str]:
    """Resolve a model directly from cached summaries when the index is stale."""
    cache = getattr(aa, "_cache", None)
    if cache is None:
        return None
    query_keys = set(_model_lookup_keys(provider_model))
    if not query_keys:
        return None
    try:
        slugs = cache.list_slugs() if hasattr(cache, "list_slugs") else []
    except Exception:
        slugs = []
    for slug in slugs or []:
        if query_keys.intersection(_model_lookup_keys(slug)):
            try:
                summary = cache.get(slug)
            except Exception:
                summary = None
            if isinstance(summary, dict):
                return str(slug)
    return None


def _snapshot_from_rates(
    *,
    input_rate: float,
    cache_read_rate: float,
    cache_write_rate: float,
    output_rate: float,
    source: str,
    resolved_model: str,
    complete: bool,
    resolved_at: Optional[int] = None,
) -> Dict[str, Any]:
    return {
        "input_per_million": safe_float(input_rate),
        "cache_read_per_million": safe_float(cache_read_rate),
        "cache_write_per_million": safe_float(cache_write_rate),
        "output_per_million": safe_float(output_rate),
        "source": str(source or ""),
        "resolved_model": str(resolved_model or ""),
        "resolved_at": int(resolved_at or time.time()),
        "complete": bool(complete),
    }


def _manual_override_snapshot(cfg: Dict[str, Any], provider_model: str) -> Optional[Dict[str, Any]]:
    """Model-level manual price override from models.pricing_overrides.

    Highest pricing priority: manual override > provider config > AA cache.
    Keys are matched leniently (lowercase, vendor-prefix and path stripped)
    so a canonical name in the UI also covers provider-specific variants.
    """
    overrides = ((cfg or {}).get("models") or {}).get("pricing_overrides")
    if not isinstance(overrides, dict) or not overrides:
        return None
    lookup_keys = _model_lookup_keys(provider_model)
    if not lookup_keys:
        return None
    lowered = {
        str(key).strip().lower(): value
        for key, value in overrides.items()
        if isinstance(value, dict)
    }
    entry = next((lowered[key] for key in lookup_keys if key in lowered), None)
    if not isinstance(entry, dict):
        return None

    def rate(*names: str):
        for name in names:
            value = entry.get(name)
            if isinstance(value, (int, float)) and value >= 0:
                return float(value), True
        return 0.0, False

    input_rate, has_input = rate("input", "input_per_million")
    output_rate, has_output = rate("output", "output_per_million")
    cache_read_rate, has_cache_read = rate("cache_read", "cache_read_per_million", "cache_hit")
    cache_write_rate, has_cache_write = rate("cache_write", "cache_write_per_million")
    if not (has_input or has_output or has_cache_read or has_cache_write):
        return None
    if not has_cache_read:
        cache_read_rate = input_rate
    if not has_cache_write:
        cache_write_rate = input_rate
    return _snapshot_from_rates(
        input_rate=input_rate,
        cache_read_rate=cache_read_rate,
        cache_write_rate=cache_write_rate,
        output_rate=output_rate,
        source="manual_override",
        resolved_model=provider_model,
        complete=has_input and has_output,
    )


_VARIANT_EFFORT_SUFFIX_RE = re.compile(r"(?:^|[-_.])(minimal|low|medium|high|xhigh|extra[-_]?high)$", re.IGNORECASE)


def _variant_base_names(provider_model: str) -> list:
    """Strip effort/routing suffixes from a model id, most specific first.

    Aggregators expose per-effort variants of one base model (``grok-3-mini:high``,
    ``deepseek-v4-flash-0731:flex``, ``gemini-3.8-flash-high``). AA lists the
    base model only, so an unmatched variant can still inherit the base price —
    recorded as an incomplete ("estimated") snapshot, never "priced".
    Deliberately excludes plan suffixes like "-free"/"-pro" that change pricing.
    """
    text = str(provider_model or "").strip()
    if not text:
        return []
    bases: list = []
    colon_base = text.split(":", 1)[0].strip()
    if colon_base and colon_base != text:
        bases.append(colon_base)
    segment = colon_base.rsplit("/", 1)[-1]
    match = _VARIANT_EFFORT_SUFFIX_RE.search(segment)
    if match and match.start(1) >= 4:
        stripped = colon_base[: match.start(1)].rstrip("-.").strip()
        if stripped and stripped not in bases:
            bases.append(stripped)
    return bases


def _aa_exact_pricing(aa: Any, name: str, *, allow_lenient_cache: bool = True):
    """Exact-resolve ``name`` against the AA index and return (slug, pricing).

    ``pricing`` is None unless the resolved slug has a cached summary. The
    lenient cached-slug fallback (basename intersection) only applies to the
    original provider_model — never to derived variant bases, which must stay
    strictly exact to avoid compounding wrong-model guesses.
    """
    slug = aa._index.resolve(name)
    cached = aa._cache.get(slug) if slug else None
    if not isinstance(cached, dict) and allow_lenient_cache:
        # The summary cache is durable and can be populated before the model
        # index is refreshed. Do not turn a valid cached price into a pending
        # lookup just because the index is temporarily stale.
        cached_slug = _cached_model_slug(aa, name)
        if cached_slug:
            slug = cached_slug
            cached = aa._cache.get(slug)
    pricing = cached.get("pricing") if isinstance(cached, dict) else None
    if not isinstance(pricing, dict):
        return slug, None
    return slug, pricing


def resolve_price_snapshot(
    cfg: Dict[str, Any],
    provider: str,
    provider_model: str,
    *,
    allow_aa_cache: bool = True,
) -> Optional[Dict[str, Any]]:
    manual = _manual_override_snapshot(cfg, provider_model)
    if manual is not None:
        return manual
    providers = (cfg or {}).get("providers") or {}
    pcfg = providers.get(provider) if isinstance(providers, dict) else {}
    if isinstance(pcfg, dict):
        pricing = pcfg.get("pricing") or pcfg.get("cost") or {}
        if isinstance(pricing, dict) and pricing:
            pricing = _pricing_for_model(pricing, provider_model)
            input_rate, has_input = _first_rate_with_presence(pricing, _INPUT_RATE_KEYS)
            output_rate, has_output = _first_rate_with_presence(pricing, _OUTPUT_RATE_KEYS)
            cache_read_rate, has_cache_read = _first_rate_with_presence(pricing, _CACHE_READ_RATE_KEYS)
            cache_write_rate, has_cache_write = _first_rate_with_presence(pricing, _CACHE_WRITE_RATE_KEYS)
            if has_input or has_output or has_cache_read or has_cache_write:
                if not has_cache_read:
                    cache_read_rate = input_rate
                if not has_cache_write:
                    cache_write_rate = input_rate
                return _snapshot_from_rates(
                    input_rate=input_rate,
                    cache_read_rate=cache_read_rate,
                    cache_write_rate=cache_write_rate,
                    output_rate=output_rate,
                    source="provider_config",
                    resolved_model=provider_model,
                    complete=has_input and has_output and has_cache_read and has_cache_write,
                )

    aa = _get_aa()
    if not allow_aa_cache or aa is None:
        return None
    try:
        _ensure_aa_index_loaded()
        slug, pricing = _aa_exact_pricing(aa, provider_model)
        variant_of_base = False
        if pricing is None:
            for base in _variant_base_names(provider_model):
                slug, pricing = _aa_exact_pricing(aa, base, allow_lenient_cache=False)
                if pricing is not None:
                    variant_of_base = True
                    break
        if pricing is None:
            return None
        input_rate, has_input = _first_rate_with_presence(pricing, ("input",))
        output_rate, has_output = _first_rate_with_presence(pricing, ("output",))
        cache_read_rate, has_cache_read = _first_rate_with_presence(pricing, ("cache_hit",))
        if not (has_input or has_output or has_cache_read):
            return None
        if not has_cache_read:
            cache_read_rate = input_rate
        return _snapshot_from_rates(
            input_rate=input_rate,
            cache_read_rate=cache_read_rate,
            cache_write_rate=input_rate,
            output_rate=output_rate,
            source="aa_variant" if variant_of_base else "aa_cache",
            resolved_model=slug or provider_model,
            complete=(has_input and has_output and has_cache_read) and not variant_of_base,
        )
    except Exception:
        return None


def _calculate_cost_usd_normalized(normalized: Dict[str, int], pricing_snapshot: Optional[Dict[str, Any]]) -> float:
    if not has_normalized_usage(normalized) or not isinstance(pricing_snapshot, dict):
        return 0.0
    return round(
        normalized["uncached_input_tokens"]
        * safe_float(pricing_snapshot.get("input_per_million"))
        / 1_000_000.0
        + normalized["cached_input_tokens"]
        * safe_float(pricing_snapshot.get("cache_read_per_million"))
        / 1_000_000.0
        + normalized["cache_write_tokens"]
        * safe_float(pricing_snapshot.get("cache_write_per_million"))
        / 1_000_000.0
        + normalized["output_tokens"]
        * safe_float(pricing_snapshot.get("output_per_million"))
        / 1_000_000.0,
        10,
    )


def calculate_cost_usd(usage: Any, pricing_snapshot: Optional[Dict[str, Any]]) -> float:
    return _calculate_cost_usd_normalized(normalize_usage(usage), pricing_snapshot)


def price_usage(
    cfg: Dict[str, Any],
    provider: str,
    provider_model: str,
    usage: Any,
    *,
    resolve_missing: bool = True,
) -> Dict[str, Any]:
    normalized = normalize_usage(usage)
    snapshot = resolve_price_snapshot(cfg, provider, provider_model)
    if snapshot is None:
        return {
            "cost_usd": 0.0,
            "cost_status": "pending" if resolve_missing else "unpriced",
            "pricing_source": "",
            "pricing_snapshot": None,
        }
    return {
        "cost_usd": _calculate_cost_usd_normalized(normalized, snapshot),
        "cost_status": "priced" if snapshot.get("complete") else "estimated",
        "pricing_source": str(snapshot.get("source") or ""),
        "pricing_snapshot": snapshot,
    }


def estimate_cost_usd(cfg: Dict[str, Any], provider: str, provider_model: str, usage: Any) -> float:
    return safe_float(price_usage(cfg, provider, provider_model, usage).get("cost_usd"))

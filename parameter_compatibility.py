#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from conversion_core.compatibility import analyze_request as analyze_agent_request


OUTPUT_TOKEN_FIELDS = (
    "max_output_tokens",
    "max_completion_tokens",
    "max_tokens",
    "max_token",
)

_NATIVE_FIELD = {
    "chat_completions": "max_tokens",
    "responses": "max_output_tokens",
    "anthropic_messages": "max_tokens",
    # Display-only for adaptation traces: the Google codec writes the nested
    # generationConfig field directly, apply_output_token_limit skips this
    # target (see format_adapters.prepare_request_conversion).
    "google_generate": "generationConfig.maxOutputTokens",
}


class ParameterCompatibilityError(ValueError):
    """Raised when common parameter aliases are invalid or contradictory."""

    def __init__(self, message: str, *, code: str = "invalid_output_token_limit", field: str = ""):
        super().__init__(message)
        self.code = code
        self.field = field


@dataclass(frozen=True)
class FormatCompatibilityPlan:
    target_format: str
    allowed: bool
    transformations: tuple[Dict[str, Any], ...] = ()
    dropped_hints: tuple[Dict[str, Any], ...] = ()
    blockers: tuple[str, ...] = ()
    fidelity: str = "lossless"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "target_format": self.target_format,
            "allowed": self.allowed,
            "transformations": [dict(item) for item in self.transformations],
            "dropped_hints": [dict(item) for item in self.dropped_hints],
            "blockers": list(self.blockers),
            "fidelity": self.fidelity,
        }


@dataclass(frozen=True)
class OutputTokenLimit:
    value: Optional[int] = None
    source_field: Optional[str] = None
    aliases: tuple[str, ...] = ()

    @property
    def present(self) -> bool:
        return self.value is not None


@dataclass(frozen=True)
class StopSequences:
    value: Optional[tuple[str, ...]] = None
    source_field: Optional[str] = None
    aliases: tuple[str, ...] = ()

    @property
    def present(self) -> bool:
        return self.value is not None


def _positive_integer(field: str, value: Any) -> int:
    # bool is an int subclass and must be rejected explicitly.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ParameterCompatibilityError(f"{field} must be a positive integer")
    return value


def extract_output_token_limit(request: Dict[str, Any], *, client_format: str) -> OutputTokenLimit:
    present = []
    for field in OUTPUT_TOKEN_FIELDS:
        if field in request and request[field] is not None:
            present.append((field, _positive_integer(field, request[field])))

    if not present:
        return OutputTokenLimit()

    values = {value for _, value in present}
    if len(values) != 1:
        details = ", ".join(f"{field}={value}" for field, value in present)
        raise ParameterCompatibilityError(f"conflicting output token limits: {details}")

    preference = {
        "chat_completions": ("max_completion_tokens", "max_tokens", "max_output_tokens", "max_token"),
        "responses": ("max_output_tokens", "max_completion_tokens", "max_tokens", "max_token"),
        "anthropic_messages": ("max_tokens", "max_output_tokens", "max_completion_tokens", "max_token"),
    }.get(client_format, OUTPUT_TOKEN_FIELDS)
    by_name = dict(present)
    source = next((field for field in preference if field in by_name), present[0][0])
    return OutputTokenLimit(value=present[0][1], source_field=source, aliases=tuple(field for field, _ in present))


def output_token_field_for_target(target_format: str, configured_field: Optional[str] = None) -> str:
    configured = str(configured_field or "auto").strip()
    allowed = {"auto", "max_tokens", "max_completion_tokens", "max_output_tokens"}
    if configured not in allowed:
        raise ParameterCompatibilityError(f"invalid output_token_field: {configured}")
    if configured != "auto":
        return configured
    try:
        return _NATIVE_FIELD[target_format]
    except KeyError as exc:
        raise ParameterCompatibilityError(f"unsupported target format: {target_format}") from exc


def extract_stop_sequences(request: Dict[str, Any], *, client_format: str) -> StopSequences:
    present = []
    for field in ("stop", "stop_sequences"):
        if field not in request or request[field] is None:
            continue
        raw = request[field]
        if isinstance(raw, str): values = (raw,)
        elif isinstance(raw, list) and all(isinstance(item, str) for item in raw): values = tuple(raw)
        else: raise ParameterCompatibilityError(f"{field} must be a string or an array of strings")
        if any(not item for item in values): raise ParameterCompatibilityError(f"{field} cannot contain empty strings")
        present.append((field, values))
    if not present: return StopSequences()
    if len({values for _, values in present}) != 1:
        details = ", ".join(f"{field}={list(values)!r}" for field, values in present)
        raise ParameterCompatibilityError(f"conflicting stop sequences: {details}")
    preferred = "stop_sequences" if client_format == "anthropic_messages" else "stop"
    by_name = dict(present)
    source = preferred if preferred in by_name else present[0][0]
    return StopSequences(present[0][1], source, tuple(field for field, _ in present))


def apply_stop_sequences(payload: Dict[str, Any], stop: StopSequences, *, target_format: str) -> Dict[str, Any]:
    out = dict(payload)
    out.pop("stop", None); out.pop("stop_sequences", None)
    if not stop.present: return out
    field = "stop_sequences" if target_format == "anthropic_messages" else "stop"
    values = list(stop.value or ())
    out[field] = values[0] if field == "stop" and len(values) == 1 else values
    return out


_NATIVE_ONLY_FIELDS = {
    "chat_completions": {"response_format", "logprobs", "top_logprobs", "reasoning_effort", "modalities", "audio", "prediction"},
    "responses": {"previous_response_id", "store", "include", "truncation", "background", "prompt", "prompt_cache_key", "reasoning", "text", "parallel_tool_calls"},
    "anthropic_messages": {"thinking", "cache_control", "container", "mcp_servers", "context_management", "output_config", "service_tier"},
}


def native_only_request_parameters(request: Dict[str, Any], *, client_format: str) -> tuple[str, ...]:
    return tuple(sorted(key for key in _NATIVE_ONLY_FIELDS.get(client_format, set()) if key in request))


def incompatible_request_parameters(
    request: Dict[str, Any],
    *,
    client_format: str,
    target_format: str,
) -> tuple[str, ...]:
    """Return request fields whose semantics cannot be preserved for one target."""
    if target_format == client_format:
        return ()

    blockers = set()
    for key in _NATIVE_ONLY_FIELDS.get(client_format, set()):
        if key not in request or request.get(key) is None:
            continue
        if client_format == "responses" and key == "store" and request.get(key) is False:
            continue
        if client_format == "responses" and target_format == "chat_completions" and key == "parallel_tool_calls":
            continue
        blockers.add(key)
    return tuple(sorted(blockers))


def format_compatibility_plan(
    request: Dict[str, Any],
    *,
    client_format: str,
    target_format: str,
    mode: str = "safe",
) -> FormatCompatibilityPlan:
    """Describe how one target format can preserve the request semantics."""
    core = analyze_agent_request(
        client_format,
        target_format,
        request,
        mode=str(mode or "safe").strip().lower(),
    )
    transformations = []
    dropped_hints = []
    for item in core.actions:
        payload = item.as_dict()
        if item.action in ("map", "preserve", "stateful"):
            transformations.append(payload)
        elif item.action == "safe_drop":
            dropped_hints.append(payload)
    return FormatCompatibilityPlan(
        target_format=target_format,
        allowed=core.allowed,
        transformations=tuple(transformations),
        dropped_hints=tuple(dropped_hints),
        blockers=core.blockers,
        fidelity=core.fidelity,
    )


def upstream_format_eligibility(
    request: Dict[str, Any],
    *,
    client_format: str,
    candidate_formats: list[str],
    mode: str = "safe",
) -> tuple[list[str], Dict[str, tuple[str, ...]]]:
    """Return allowed upstream formats and per-format semantic blockers."""
    allowed = []
    blocked: Dict[str, tuple[str, ...]] = {}
    for target_format in candidate_formats:
        plan = format_compatibility_plan(
            request,
            client_format=client_format,
            target_format=target_format,
            mode=mode,
        )
        if plan.blockers:
            blocked[target_format] = plan.blockers
        else:
            allowed.append(target_format)
    return allowed, blocked


def request_compatibility_profile(request: Dict[str, Any], *, client_format: str) -> str:
    """Return a stable, non-content signature for compatibility circuit isolation."""
    features = set()
    if request.get("tools"):
        features.add("tools")
    tool_choice = request.get("tool_choice")
    if tool_choice not in (None, "auto"):
        features.add("forced_tool_choice")
    if any(request.get(key) is not None for key in ("reasoning", "reasoning_effort", "thinking")):
        features.add("reasoning")
    if any(request.get(key) is not None for key in ("response_format", "text", "output_config")):
        features.add("structured_output")
    if request.get("audio") is not None or request.get("modalities"):
        features.add("audio")

    def scan(value: Any) -> None:
        if isinstance(value, dict):
            kind = str(value.get("type") or "")
            if "image" in kind:
                features.add("vision")
            if "audio" in kind:
                features.add("audio")
            for child in value.values():
                scan(child)
        elif isinstance(value, list):
            for child in value:
                scan(child)

    scan(request.get("messages"))
    scan(request.get("input"))
    return "+".join(sorted(features)) or "plain"


def parameter_adaptations(request: Dict[str, Any], *, client_format: str, target_format: str, output_token_field: Optional[str] = None, anthropic_default_max_tokens: Optional[int] = None, semantic_conversion_mode: str = "safe") -> list[Dict[str, Any]]:
    changes = []
    limit = extract_output_token_limit(request, client_format=client_format)
    if limit.present:
        target = output_token_field_for_target(target_format, output_token_field)
        if limit.source_field != target: changes.append({"source": limit.source_field, "target": target, "value": limit.value})
    elif target_format == "anthropic_messages" and anthropic_default_max_tokens:
        changes.append({"source": "proxy_default", "target": "max_tokens", "value": anthropic_default_max_tokens})
    stop = extract_stop_sequences(request, client_format=client_format)
    if stop.present:
        if target_format == "anthropic_messages":
            target = "stop_sequences"
        elif target_format == "google_generate":
            target = "generationConfig.stopSequences"
        else:
            target = "stop"
        if stop.source_field != target: changes.append({"source": stop.source_field, "target": target, "value": list(stop.value or ())})
    plan = format_compatibility_plan(
        request,
        client_format=client_format,
        target_format=target_format,
        mode=semantic_conversion_mode,
    )
    changes.extend(dict(item) for item in plan.transformations)
    changes.extend(dict(item) for item in plan.dropped_hints)
    return changes


def apply_output_token_limit(
    payload: Dict[str, Any],
    limit: OutputTokenLimit,
    *,
    target_format: str,
    configured_field: Optional[str] = None,
) -> Dict[str, Any]:
    """Return a copy with exactly one target-format output-token field."""
    out = dict(payload)
    for field in OUTPUT_TOKEN_FIELDS:
        out.pop(field, None)
    if limit.present:
        field = output_token_field_for_target(target_format, configured_field)
        out[field] = limit.value
    return out


def alternate_output_token_payload(
    payload: Dict[str, Any],
    *,
    upstream_format: str,
    status: int,
    error_body: str,
) -> Optional[Dict[str, Any]]:
    """Swap Chat token field once when a 400/422 explicitly rejects it."""
    if upstream_format != "chat_completions" or int(status or 0) not in (400, 422):
        return None
    text = str(error_body or "").lower()
    rejection_markers = ("unsupported", "unknown parameter", "unrecognized", "not supported", "not permitted")
    if not any(marker in text for marker in rejection_markers):
        return None

    if "max_completion_tokens" in payload and "max_completion_tokens" in text:
        old_field, new_field = "max_completion_tokens", "max_tokens"
    elif "max_tokens" in payload and "max_tokens" in text:
        old_field, new_field = "max_tokens", "max_completion_tokens"
    else:
        return None

    retry = dict(payload)
    value = retry.pop(old_field)
    retry[new_field] = value
    return retry


_REASONING_ERROR_KEYWORDS = (
    "reasoning_effort",
    "reasoning.effort",
    "reasoning",
    "thinking",
    "budget_tokens",
    "thinking_budget",
    "thinkingbudget",
    "thinking_level",
    "thinkinglevel",
    "thinking_config",
    "thinkingconfig",
    "enable_thinking",
    "output_config",
)
_REASONING_REJECTION_MARKERS = (
    "unsupported",
    "not supported",
    "does not support",
    "doesn't support",
    "unknown",
    "unrecognized",
    "invalid",
    "not allowed",
    "not permitted",
    "forbidden",
    "extra_forbidden",
    "additional properties",
    "unexpected",
    "cannot be used",
    "must be",
    "should be",
    "not enabled",
    "expected",
    "incompatible",
    "conflict",
    "may only be",
    "only be set",
    "when thinking is enabled",
)
_ENUM_ERROR_MARKERS = (
    "invalid",
    "expected",
    "must be",
    "should be",
    "one of",
    "allowed values",
    "enum",
    "valid values",
)
_EFFORT_DOWNGRADE = {
    "xhigh": "high",
    "minimal": "low",
}


def _has_reasoning_fields(payload: Dict[str, Any], upstream_format: str) -> bool:
    if not isinstance(payload, dict):
        return False
    if upstream_format == "chat_completions":
        return any(k in payload for k in ("reasoning_effort", "reasoning", "enable_thinking", "thinking"))
    if upstream_format == "responses":
        return "reasoning" in payload
    if upstream_format == "anthropic_messages":
        if "thinking" in payload:
            return True
        oc = payload.get("output_config")
        return isinstance(oc, dict) and "effort" in oc
    if upstream_format == "google_generate":
        gen = payload.get("generationConfig")
        return isinstance(gen, dict) and "thinkingConfig" in gen
    return False


def alternate_reasoning_payload(
    payload: Dict[str, Any],
    *,
    upstream_format: str,
    status: int,
    error_body: str,
) -> Optional[tuple[Dict[str, Any], str]]:
    """Degrade or strip reasoning/thinking parameters once when a 400/422 rejects them.

    Returns ``(retry_payload, reason)`` or ``None`` when the error is unrelated.
    Order of recovery:
    1. Anthropic sampling conflict (`temperature` / `top_p` / `top_k` with `thinking`).
    2. Anthropic `output_config.effort` rejection while keeping `thinking`.
    3. Effort enum downgrade (`xhigh` -> `high`, `minimal` -> `low`) on enum validation errors.
    4. Strip reasoning/thinking fields cleanly when unsupported by the model or gateway.
    """
    if int(status or 0) not in (400, 422) or not _has_reasoning_fields(payload, upstream_format):
        return None
    text = str(error_body or "").lower()
    if not any(kw in text for kw in _REASONING_ERROR_KEYWORDS):
        return None
    if not any(marker in text for marker in _REASONING_REJECTION_MARKERS):
        return None

    # 1. Anthropic thinking + sampling parameter conflict: keep thinking, drop conflicting sampling knobs.
    if upstream_format == "anthropic_messages" and "thinking" in payload:
        if any(tok in text for tok in ("temperature", "top_p", "top_k")):
            retry = dict(payload)
            changed = False
            if "temperature" in retry and retry["temperature"] != 1:
                retry.pop("temperature", None)
                changed = True
            if "top_k" in retry:
                retry.pop("top_k", None)
                changed = True
            if "top_p" in retry:
                retry.pop("top_p", None)
                changed = True
            if changed:
                return retry, "thinking_sampling_strip_retry"

    # 2. Anthropic output_config.effort rejected while thinking itself may work.
    if upstream_format == "anthropic_messages":
        oc = payload.get("output_config")
        if isinstance(oc, dict) and "effort" in oc and ("output_config" in text or "effort" in text):
            retry = dict(payload)
            new_oc = {k: v for k, v in oc.items() if k != "effort"}
            if new_oc:
                retry["output_config"] = new_oc
            else:
                retry.pop("output_config", None)
            return retry, "output_config_strip_retry"

    # 3. Effort enum downgrade before stripping completely (only when error looks like invalid value).
    is_field_unsupported = any(
        m in text for m in ("unknown", "unrecognized", "extra_forbidden", "additional properties", "does not support", "doesn't support")
    )
    if not is_field_unsupported and any(m in text for m in _ENUM_ERROR_MARKERS):
        if upstream_format == "chat_completions" and isinstance(payload.get("reasoning_effort"), str):
            cur = payload["reasoning_effort"].strip().lower()
            downgraded = _EFFORT_DOWNGRADE.get(cur)
            if downgraded:
                retry = dict(payload)
                retry["reasoning_effort"] = downgraded
                return retry, "reasoning_effort_downgrade_retry"
        elif upstream_format == "responses" and isinstance(payload.get("reasoning"), dict):
            cur = str(payload["reasoning"].get("effort") or "").strip().lower()
            downgraded = _EFFORT_DOWNGRADE.get(cur)
            if downgraded:
                retry = dict(payload)
                retry["reasoning"] = {**payload["reasoning"], "effort": downgraded}
                return retry, "reasoning_effort_downgrade_retry"
        elif upstream_format == "google_generate":
            gen = payload.get("generationConfig")
            tc = gen.get("thinkingConfig") if isinstance(gen, dict) else None
            if isinstance(tc, dict) and isinstance(tc.get("thinkingLevel"), str):
                cur = tc["thinkingLevel"].strip().lower()
                downgraded = _EFFORT_DOWNGRADE.get(cur)
                if downgraded:
                    retry = dict(payload)
                    retry["generationConfig"] = {**gen, "thinkingConfig": {**tc, "thinkingLevel": downgraded}}
                    return retry, "reasoning_effort_downgrade_retry"

    # 4. Strip reasoning/thinking fields completely so non-thinking models/gateways succeed.
    retry = dict(payload)
    changed = False
    if upstream_format == "chat_completions":
        for key in ("reasoning_effort", "reasoning", "enable_thinking", "thinking"):
            if key in retry:
                retry.pop(key, None)
                changed = True
    elif upstream_format == "responses":
        if "reasoning" in retry:
            retry.pop("reasoning", None)
            changed = True
    elif upstream_format == "anthropic_messages":
        if "thinking" in retry:
            retry.pop("thinking", None)
            changed = True
        oc = retry.get("output_config")
        if isinstance(oc, dict) and "effort" in oc:
            new_oc = {k: v for k, v in oc.items() if k != "effort"}
            if new_oc:
                retry["output_config"] = new_oc
            else:
                retry.pop("output_config", None)
            changed = True
    elif upstream_format == "google_generate":
        gen = retry.get("generationConfig")
        if isinstance(gen, dict) and "thinkingConfig" in gen:
            new_gen = {k: v for k, v in gen.items() if k != "thinkingConfig"}
            if new_gen:
                retry["generationConfig"] = new_gen
            else:
                retry.pop("generationConfig", None)
            changed = True
    if changed:
        return retry, "reasoning_field_strip_retry"
    return None

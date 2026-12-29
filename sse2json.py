#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import sys
if __name__ == "__main__":
    sys.modules["sse2json"] = sys.modules["__main__"]

"""Minimal proxy: Anthropic /v1/messages -> OpenAI /chat/completions
   Features: thinking blocks (native Anthropic format, rendered by Cherry Studio),
             true SSE streaming (chunk-by-chunk),
             tool call support with memory,
             count_tokens handler for Claude Code compatibility"""
import copy, gzip, hashlib, json, os, uuid, datetime, socket, select, concurrent.futures, time, re, threading, hmac, queue, errno, random
import dataclasses
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from typing import Any, Dict, List, Optional
from urllib.request import Request
from urllib.error import HTTPError, URLError

import model_registry
import model_discovery_queue
import scheduler_policy
from conversion_core import ConversionError
from conversion_core.codecs.google import thinking_override_for_effort
from conversion_diagnostics import ConversionDiagnosticStore
from audit_store import AdminAuditStore
from config_manager import ConfigValidationError, RuntimeConfigManager
from config_loader import apply_env_overlays, load_base_config, load_config, join_base_url, ZERO_CONFIG_ACTIVE
from format_adapters import (
    ANTHROPIC,
    CHAT,
    GOOGLE,
    RESPONSES,
    configure_google_signature_store,
    configure_responses_session_store,
    convert_request,
    convert_response,
    prepare_request_conversion,
)
from observability import ProxyObservability
from probe_coordinator import ProbeCoordinator
from parameter_compatibility import (
    ParameterCompatibilityError,
    alternate_output_token_payload,
    alternate_reasoning_payload,
    extract_output_token_limit,
    extract_stop_sequences,
    format_compatibility_plan,
    parameter_adaptations,
    request_compatibility_profile,
    upstream_format_eligibility,
)
from proxy_utils import key_fingerprint, key_proxy, key_value, mask_proxy_url, resolve_client_ip, resolve_upstream_proxy
from client_key_store import ClientKeyStore, allowed_providers_for_model, filter_models_payload
from request_routes import classify_get, classify_post
from router import UpstreamRouter, parse_retry_after_seconds
from routing_trace import RoutingTrace
from stream_adapters import (
    ClientDisconnectError,
    prefetch_first_stream_line,
    prefetch_initial_stream_lines,
    relay_sse_stream,
    stream_anthropic_sse_to_responses,
    stream_anthropic_sse_to_openai_chat,
    stream_google_sse_to_anthropic,
    stream_google_sse_to_openai_chat,
    stream_google_sse_to_responses,
    stream_openai_sse_to_anthropic,
    stream_openai_sse_to_responses,
    stream_responses_sse_to_openai_chat,
    stream_responses_sse_to_anthropic,
)
from upstream_client import OpenAIUpstreamClient
from usage_accounting import has_usage, normalize_usage

# ANSI color helpers.
try:
    # Windows Terminal / modern consoles support ANSI; older cmd.exe sets this env
    _HAS_ANSI = sys.platform != "win32" or bool(os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM"))
except Exception:
    _HAS_ANSI = False

def _hprov(provider: str) -> str:
    """Return provider=NAME with NAME highlighted in bold cyan."""
    name = f"\033[1;36m{provider}\033[0m" if _HAS_ANSI else provider
    return f"provider={name}"

def _h(provider: str) -> str:
    """Return provider name alone highlighted in bold cyan."""
    return f"\033[1;36m{provider}\033[0m" if _HAS_ANSI else provider

def _hkey(key: str) -> str:
    """Return key=NAME with key masked value highlighted in bold yellow."""
    name = f"\033[1;33m{key}\033[0m" if _HAS_ANSI else key
    return f"key={name}"

def _hmodel(model: str) -> str:
    """Return model name highlighted in bold magenta."""
    return f"\033[1;35m{model}\033[0m" if _HAS_ANSI else model

def _harrow(s: str) -> str:
    """Return arrow '->' highlighted in bold white."""
    return f"\033[1;37m->\033[0m" if _HAS_ANSI else "->"


def _observability_request_meta(handler, config, request_profile=""):
    PROBE_COORDINATOR.note_real_request()
    server_cfg = (config or {}).get("server") or {}
    peer_ip = ""
    try:
        peer_ip = handler.client_address[0]
    except Exception:
        pass
    client_ip, client_ip_source = resolve_client_ip(
        peer_ip,
        getattr(handler, "headers", {}),
        server_cfg.get("trusted_proxy_cidrs"),
        server_cfg.get("trusted_proxy_headers"),
    )
    headers = getattr(handler, "headers", {})
    return {
        "client_ip": client_ip,
        "client_ip_source": client_ip_source,
        "user_agent": str(headers.get("User-Agent") or "")[:500] if hasattr(headers, "get") else "",
        "request_bytes": max(0, int(getattr(handler, "_request_body_bytes", 0) or 0)),
        "request_profile": str(request_profile or "")[:64],
    }

# Configuration (config.json + env overlay).
BASE_CONFIG = load_base_config(apply_env=False)
CONFIG_MANAGER = RuntimeConfigManager(BASE_CONFIG)
CONFIG = apply_env_overlays(CONFIG_MANAGER.config)
configure_responses_session_store(CONFIG)
configure_google_signature_store(CONFIG)

PORT = int((CONFIG.get("server") or {}).get("port", 4894))
HOST = str((CONFIG.get("server") or {}).get("host", "0.0.0.0")).strip() or "0.0.0.0"
MAX_WORKERS = int((CONFIG.get("server") or {}).get("max_workers", 20))

LOG_DIR = (CONFIG.get("server") or {}).get("log_dir", os.path.join(os.path.dirname(__file__), "proxy_logs"))
if not os.path.isabs(LOG_DIR):
    LOG_DIR = os.path.join(os.path.dirname(__file__), LOG_DIR)

DEBUG_LOG = bool((CONFIG.get("server") or {}).get("debug_disk_log", False))
DIAGNOSTIC_LOG_LOCK = threading.Lock()
_DIAGNOSTIC_QUEUE = queue.Queue(maxsize=1000)
_DIAGNOSTIC_WRITER_THREAD = None
_DIAGNOSTIC_WRITER_RUNNING = False
_DIAGNOSTIC_WRITER_LOCK = threading.Lock()
_KEY_PROBE_LOCK = threading.Lock()
_KEY_PROBE_INFLIGHT = {}

# Runtime state persistence for router health and discovered model capabilities.
_ROUTER_STATE_FILE = os.path.join(os.path.dirname(__file__), "tmp", "router_state.json")
_ROUTER_STATE_INTERVAL_S = 60  # Save router state every 60 seconds.
_ROUTER_STATE_SAVE_LOCK = threading.Lock()
_ROUTER_STATE_SAVE_TIMER = None
_ROUTER_STATE_SAVE_TIMER_LOCK = threading.Lock()
_ROUTER_STATE_LAST_SAVED_KEY = None
_RUNTIME_CONFIG_APPLY_LOCK = threading.RLock()
_JSON_RESPONSE_CACHE: Dict[Any, tuple] = {}
_JSON_RESPONSE_CACHE_LOCK = threading.Lock()
_PATROL_LAST_PROBE_OUTCOME = threading.local()
_PATROL_SCHEDULE_LOCK = threading.Lock()
_DASHBOARD_ASSET_CACHE: Dict[str, tuple] = {}
_DASHBOARD_ASSET_CACHE_LOCK = threading.Lock()
_MODEL_CAPABILITY_EPOCH_MS = int(time.time() * 1000)


def _set_probe_socket_timeout(stream_conn: Any, timeout_s: float) -> None:
    try:
        fp = getattr(stream_conn, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(max(0.05, float(timeout_s)))
    except Exception:
        pass


def _router_report_success(router_obj: Any, attempt: Any, *, latency_ms: Optional[float] = None) -> None:
    if latency_ms is not None and isinstance(router_obj, UpstreamRouter):
        router_obj.report_success(attempt, latency_ms=latency_ms)
        return
    if latency_ms is None:
        router_obj.report_success(attempt)
        return
    try:
        router_obj.report_success(attempt, latency_ms=latency_ms)
    except TypeError as exc:
        if "latency_ms" in str(exc):
            router_obj.report_success(attempt)
        else:
            raise


def _is_client_disconnected(conn: Any) -> bool:
    if conn is None:
        return False
    try:
        fileno = conn.fileno()
    except Exception:
        return False
    if not isinstance(fileno, int) or fileno < 0:
        return False
    try:
        readable, _w, _e = select.select([conn], [], [], 0.0)
    except Exception:
        return False
    if not readable:
        return False
    try:
        peeked = conn.recv(1, getattr(socket, "MSG_PEEK", 2))
        return peeked == b""
    except (BlockingIOError, TimeoutError, ValueError):
        return False
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return True
    except Exception:
        return False


def _safe_model_capabilities_for_state(config: Optional[dict] = None) -> dict:
    cfg = config if config is not None else CONFIG
    caps = ((cfg.get("models") or {}).get("provider_model_capabilities") or {})
    providers_cfg = cfg.get("providers") or {}
    out = {}
    if not isinstance(caps, dict):
        return out
    for provider, entry in list(caps.items()):
        if provider not in providers_cfg or not isinstance(entry, dict):
            continue
        item = {
            "status": str(entry.get("status") or "unknown"),
            "fetched_at": int(entry.get("fetched_at") or 0),
            "models": [str(model) for model in (entry.get("models") or []) if str(model or "").strip()],
            "canonical_map": {
                str(k): str(v)
                for k, v in (entry.get("canonical_map") or {}).items()
                if str(k or "").strip() and str(v or "").strip()
            },
            "formats": [str(fmt) for fmt in (entry.get("formats") or []) if str(fmt or "").strip()],
        }
        if entry.get("config_signature"):
            item["config_signature"] = str(entry.get("config_signature") or "")
        if entry.get("error"):
            item["error"] = str(entry.get("error"))[:500]
        out[str(provider)] = item
    return out


def _safe_models_union_snapshot_for_state(config: Optional[dict] = None) -> dict:
    cfg = config if config is not None else CONFIG
    snapshot = ((cfg.get("models") or {}).get("models_union_snapshot") or {})
    if not isinstance(snapshot, dict) or snapshot.get("status") != "ok":
        return {}
    payload = snapshot.get("payload") or {}
    data = payload.get("data") if isinstance(payload, dict) else []
    if not isinstance(data, list):
        return {}
    clean_payload = {
        "data": [
            {
                "type": str(item.get("type") or "model"),
                "id": str(item.get("id") or ""),
                "display_name": str(item.get("display_name") or item.get("id") or ""),
                "created_at": str(item.get("created_at") or ""),
            }
            for item in data
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ],
        "has_more": False,
    }
    clean_payload["first_id"] = clean_payload["data"][0]["id"] if clean_payload["data"] else ""
    clean_payload["last_id"] = clean_payload["data"][-1]["id"] if clean_payload["data"] else ""
    return {
        "status": "ok",
        "built_at": int(snapshot.get("built_at") or 0),
        "models_source": str(snapshot.get("models_source") or ""),
        "provider": str(snapshot.get("provider") or ""),
        "signature": copy.deepcopy(snapshot.get("signature") or {}),
        "model_ids": [item["id"] for item in clean_payload["data"]],
        "payload": clean_payload,
    }


def _restore_model_capabilities(caps: dict, union_model_ids: Optional[List[str]] = None) -> None:
    if not isinstance(caps, dict):
        return
    providers_cfg = CONFIG.get("providers") or {}
    models_cfg = CONFIG.setdefault("models", {})
    dest = models_cfg.setdefault("provider_model_capabilities", {})
    restored_union_ids = set(str(mid) for mid in (union_model_ids or []) if str(mid or "").strip())
    for provider, entry in list(caps.items()):
        if provider not in providers_cfg or not isinstance(entry, dict):
            continue
        clean = {
            "status": str(entry.get("status") or "unknown"),
            "fetched_at": int(entry.get("fetched_at") or 0),
            "models": [str(model) for model in (entry.get("models") or []) if str(model or "").strip()],
            "canonical_map": {
                str(k): str(v)
                for k, v in (entry.get("canonical_map") or {}).items()
                if str(k or "").strip() and str(v or "").strip()
            },
            "formats": [str(fmt) for fmt in (entry.get("formats") or []) if str(fmt or "").strip()],
        }
        if entry.get("config_signature"):
            clean["config_signature"] = str(entry.get("config_signature") or "")
        if entry.get("error"):
            clean["error"] = str(entry.get("error"))[:500]
        dest[str(provider)] = clean
        restored_union_ids.update(clean["canonical_map"].keys())
    if hasattr(model_registry, "restore_union_model_ids"):
        model_registry.restore_union_model_ids(restored_union_ids)
    model_registry.bump_models_version()


def _safe_key_model_capabilities_for_state(config: Optional[dict] = None) -> dict:
    cfg = config or CONFIG
    providers_cfg = cfg.get("providers") or {}
    source = ((cfg.get("models") or {}).get("provider_key_model_capabilities") or {})
    out = {}
    for provider, entries in source.items() if isinstance(source, dict) else []:
        pcfg = providers_cfg.get(provider) or {}
        current_hints = {key_fingerprint(entry) for entry in (pcfg.get("keys") or []) if key_fingerprint(entry)}
        if not isinstance(entries, dict):
            continue
        clean_entries = {}
        for hint, entry in entries.items():
            if hint not in current_hints or not isinstance(entry, dict):
                continue
            clean = {
                "status": str(entry.get("status") or "unknown"),
                "key_index": int(entry.get("key_index") or 0),
                "fetched_at": int(entry.get("fetched_at") or 0),
                "models": [str(model) for model in (entry.get("models") or []) if str(model or "").strip()],
                "canonical_map": {
                    str(k): str(v) for k, v in (entry.get("canonical_map") or {}).items()
                    if str(k or "").strip() and str(v or "").strip()
                },
            }
            if entry.get("error"):
                error = str(entry.get("error") or "")
                for key_entry in pcfg.get("keys") or []:
                    raw_key = key_value(key_entry)
                    if raw_key:
                        error = error.replace(raw_key, "***")
                clean["error"] = error[:500]
            clean_entries[str(hint)] = clean
        if clean_entries:
            out[str(provider)] = clean_entries
    return out


def _restore_key_model_capabilities(caps: dict) -> None:
    if not isinstance(caps, dict):
        return
    providers_cfg = CONFIG.get("providers") or {}
    destination = CONFIG.setdefault("models", {}).setdefault("provider_key_model_capabilities", {})
    for provider, entries in list(caps.items()):
        pcfg = providers_cfg.get(provider) or {}
        current_hints = {key_fingerprint(entry) for entry in (pcfg.get("keys") or []) if key_fingerprint(entry)}
        if not isinstance(entries, dict):
            continue
        retained = {
            str(hint): copy.deepcopy(entry)
            for hint, entry in entries.items()
            if hint in current_hints and isinstance(entry, dict)
        }
        if retained:
            destination[str(provider)] = retained


def _restore_models_union_snapshot(snapshot: dict) -> None:
    if not isinstance(snapshot, dict) or snapshot.get("status") != "ok":
        return
    payload = snapshot.get("payload") or {}
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return
    models_cfg = CONFIG.setdefault("models", {})
    models_cfg["models_union_snapshot"] = copy.deepcopy(snapshot)


def _save_router_state(*, if_changed: bool = False) -> None:
    """Persist router runtime state and discovered model capabilities atomically.

    Uses _request_runtime() to capture a consistent (config, router) snapshot
    so that a concurrent _apply_runtime_config() hot-swap cannot produce a
    torn state file (old config capabilities + new router state or vice
    versa). When ``if_changed=True`` (periodic autosave), skips the 1+ MB
    serialization and disk write if neither router state nor capabilities
    changed since the last save."""
    global _ROUTER_STATE_LAST_SAVED_KEY
    with _ROUTER_STATE_SAVE_TIMER_LOCK:
        global _ROUTER_STATE_SAVE_TIMER
        if _ROUTER_STATE_SAVE_TIMER is not None:
            try:
                _ROUTER_STATE_SAVE_TIMER.cancel()
            except Exception:
                pass
            _ROUTER_STATE_SAVE_TIMER = None
    try:
        rt = _request_runtime()
        with _ROUTER_STATE_SAVE_LOCK:
            router_dump = rt.router.dump_state()
            change_key = (
                model_registry.models_version(),
                model_registry.get_config_version(),
                id(rt.config),
                json.dumps(router_dump, sort_keys=True, separators=(",", ":")),
            )
            if if_changed and _ROUTER_STATE_LAST_SAVED_KEY == change_key:
                return
            state = {
                "saved_at": time.time(),
                "router": router_dump,
                "model_capabilities": _safe_model_capabilities_for_state(rt.config),
                "key_model_capabilities": _safe_key_model_capabilities_for_state(rt.config),
                "union_model_ids": sorted(model_registry.union_model_ids()),
                "models_union_snapshot": _safe_models_union_snapshot_for_state(rt.config),
            }
            os.makedirs(os.path.dirname(_ROUTER_STATE_FILE), exist_ok=True)
            tmp_path = _ROUTER_STATE_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            try:
                os.replace(tmp_path, _ROUTER_STATE_FILE)
            except OSError as e:
                if e.errno not in (errno.EBUSY, errno.EXDEV):
                    raise
                with open(_ROUTER_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(state, f)
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            _ROUTER_STATE_LAST_SAVED_KEY = change_key
    except Exception as e:
        print(f"[proxy] router state save failed: {e}", flush=True)


def _schedule_save_router_state(delay_s: float = 2.0) -> None:
    """Coalesce bursts of discovery completions into one router_state write."""
    global _ROUTER_STATE_SAVE_TIMER
    with _ROUTER_STATE_SAVE_TIMER_LOCK:
        if _ROUTER_STATE_SAVE_TIMER is not None:
            return
        timer = threading.Timer(max(0.1, float(delay_s)), _save_router_state)
        timer.daemon = True
        _ROUTER_STATE_SAVE_TIMER = timer
        timer.start()


def _load_router_state() -> None:
    """Load persisted router state and model capabilities if present."""
    try:
        if not os.path.exists(_ROUTER_STATE_FILE):
            return
        with open(_ROUTER_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        router_state = state.get("router") if isinstance(state, dict) and isinstance(state.get("router"), dict) else state
        ROUTER.load_state(router_state)
        if isinstance(state, dict):
            _restore_model_capabilities(
                state.get("model_capabilities") or state.get("provider_model_capabilities") or {},
                state.get("union_model_ids") or [],
            )
            _restore_key_model_capabilities(state.get("key_model_capabilities") or {})
            _restore_models_union_snapshot(state.get("models_union_snapshot") or {})
        saved_at = router_state.get("saved_at") if isinstance(router_state, dict) else 0
        saved_at = state.get("saved_at") if isinstance(state, dict) and state.get("saved_at") else saved_at
        age = max(0, int(time.time() - float(saved_at or 0)))
        print(f"[proxy] runtime state restored (saved {age}s ago)", flush=True)
    except Exception as e:
        print(f"[proxy] router state load failed: {e}", flush=True)


def _update_health_scores() -> None:
    """Compute provider health scores and feed them to the router for auto mode.

    Uses _request_runtime() so router and observability come from the same
    consistent snapshot, preventing a torn read during config hot-swap."""
    try:
        rt = _request_runtime()
        router = rt.router
        obs = rt.observability
        if router is None or obs is None:
            return
        snap = router.snapshot()
        scores = obs.provider_health_scores(router_snapshot=snap)
        router.update_health_scores(scores)
    except Exception:
        pass


def _trim_allocator() -> None:
    """Best-effort glibc malloc_trim on Linux: return freed arenas to the OS.

    LLM proxy payloads are multi-MB strings parsed outside pymalloc, so glibc
    arenas accumulate fragmented free pages and container RSS ratchets up to
    the daily watermark without ever dropping. Trimming once a minute keeps
    idle RSS close to the working set. No-op on Windows/macOS/pytest.
    ponytail: single-process only; jemalloc/mimalloc via LD_PRELOAD if arenas
    ever show up as the bottleneck in profiles.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        if hasattr(libc, "malloc_trim"):
            libc.malloc_trim(0)
    except Exception:
        pass


def _start_state_autosave() -> None:
    """Start background runtime state autosave."""
    def _loop():
        while True:
            time.sleep(_ROUTER_STATE_INTERVAL_S)
            _save_router_state(if_changed=True)
            _trim_allocator()
    t = threading.Thread(target=_loop, name="router-state-saver", daemon=True)
    t.start()


def _start_health_score_updater() -> None:
    """Start a lightweight background loop that refreshes provider health
    scores every 15 seconds for the auto routing mode."""
    def _loop():
        while True:
            time.sleep(15)
            _update_health_scores()
    t = threading.Thread(target=_loop, name="health-score-updater", daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# Idle health checker
# ---------------------------------------------------------------------------
# A background thread that proactively probes provider key availability when
# the proxy is idle (no active requests).  The goal is to discover stale
# cooldowns / dead keys *before* a real user request hits them, so the first
# request after an idle period routes to a working provider on the first try.
#
# Key design decisions:
#
# 1. **Adaptive cadence**: the probe interval adapts to request activity.
#    Right after a request finishes, we check every 30s (the user may send
#    another request soon).  As the idle period grows, we back off to 60s,
#    then 5min, and eventually 3-6h for long-idle "freshness" checks.
#
# 2. **Priority-ordered**: providers are probed in routing-mode order —
#    priority_failover sorts by priority (highest first), auto mode sorts by
#    health-adjusted priority.  We stop at the first healthy provider because
#    that is the one the next request will use.  Lower-priority providers
#    are only checked if higher-priority ones are unavailable.
#
# 3. **Non-interfering**: the probe uses upstream_client's own transport
#    (not the request worker pool), so it never blocks real traffic.  Probe
#    failures feed into the existing router.report_failure() cooldown
#    mechanism — no new state management.
#
# 4. **Only for priority-ordered modes**: round_robin / weighted_rr / random
#    have no fixed priority, so "check highest priority first" is meaningless.
#    In those modes the checker sleeps quietly.

_IDLE_CHECK_INTERVAL_RECENT_S = 30      # Last request finished < 2 min ago
_IDLE_CHECK_INTERVAL_MEDIUM_S = 60      # Last request finished 2-10 min ago
_IDLE_CHECK_INTERVAL_LONG_S = 300       # Last request finished 10+ min ago
_IDLE_CHECK_INTERVAL_DEEP_S = (3 * 3600, 6 * 3600)  # 3-6h random for deep idle
_IDLE_CHECK_INTERVAL_INITIAL_S = 45     # First-ever probe delay (cold start)

# Thresholds for the idle tiers (seconds since last request finished).
_IDLE_TIER_RECENT_S = 120        # < 2 min → "recent" (30s cadence)
_IDLE_TIER_MEDIUM_S = 600        # < 10 min → "medium" (60s cadence)
#                               # >= 10 min → "long" (5min cadence)
#                               # >= 30 min → "deep" (3-6h random cadence)
_IDLE_TIER_DEEP_S = 1800         # 30 min

# Pause between probing consecutive keys of the same provider in one idle
# round (mirrors patrol's inter-probe delay) so a provider with several
# failing keys is not hit with a back-to-back burst every round.
_IDLE_KEY_PROBE_DELAY_S = 1.5

# ---------------------------------------------------------------------------
# Idle probe schedule — shared state for metrics display
# ---------------------------------------------------------------------------
# The idle health checker stores its *actual* computed interval here so that
# the /admin/metrics endpoint can show a stable countdown instead of calling
# _idle_tier_info() (which returns a fresh random for the "deep" tier) on
# every 5-second poll.  Without this, the frontend's "cadence" value would
# jump randomly every poll.
#
# Thread-safety: Python's GIL guarantees that dict key reads/writes are
# atomic, so a simple dict is sufficient for display purposes.  The worst
# case is reading a stale value for one poll cycle, which is harmless.
_idle_probe_schedule = {"interval_s": 0.0, "computed_at": 0.0}

# Consecutive idle rounds that executed probes and found no healthy provider.
# Drives failed-round backoff in the idle checker loop; display-grade state
# (GIL-atomic int, same tolerance as _idle_probe_schedule).
_idle_failed_round_streak = 0

# Patrol probe schedule — shared state for metrics display.
# Tracks last run time, next scheduled run, and running state so the
# dashboard can show a countdown and a "run now" button.
_patrol_probe_schedule = {
    "last_run_at": 0.0,         # epoch seconds of last patrol round start
    "last_run_duration_s": 0.0,  # how long the last round took
    "last_result": "",           # "ok" | "partial" | "failed" | "postponed" | "interrupted" | ""
    "last_summary": "",          # e.g. "3/5 keys healthy"
    "next_run_at": 0.0,          # epoch seconds of next scheduled run
    "interval_s": 0.0,           # the computed interval for this cycle
    "running": False,            # is a patrol round currently in progress?
    "manual_trigger": False,     # was the current run triggered manually?
    # Resume cursor for interrupted rounds: {"provider": name, "key_index": n}
    # marks the NEXT (provider, key) to visit. Rounds cut short by real
    # traffic resume from here instead of restarting from the top, so
    # providers late in the priority order still get swept.
    "cursor": None,
    "swept_keys": None,
}

# NH8: serializes the check-and-set of _patrol_probe_schedule["running"] in
# _trigger_patrol_now so two concurrent manual triggers cannot both observe
# running=False and start overlapping patrol rounds.
_PATROL_TRIGGER_LOCK = threading.Lock()
PROBE_COORDINATOR = ProbeCoordinator(min_interval_s=0.0)


def _health_monitor_cfg(config=None) -> dict:
    """Return the effective health_monitor config dict, merged with defaults."""
    cfg = config if config is not None else CONFIG
    hm = (cfg.get("health_monitor") or {})
    if not isinstance(hm, dict):
        hm = {}
    defaults = {
        "idle_check_enabled": True,
        "idle_check_interval_recent_s": _IDLE_CHECK_INTERVAL_RECENT_S,
        "idle_check_interval_medium_s": _IDLE_CHECK_INTERVAL_MEDIUM_S,
        "idle_check_interval_long_s": _IDLE_CHECK_INTERVAL_LONG_S,
        "idle_check_interval_deep_min_s": _IDLE_CHECK_INTERVAL_DEEP_S[0],
        "idle_check_interval_deep_max_s": _IDLE_CHECK_INTERVAL_DEEP_S[1],
        "patrol_check_enabled": True,
        "patrol_interval_min_s": _PATROL_INTERVAL_S[0],
        "patrol_interval_max_s": _PATROL_INTERVAL_S[1],
        "patrol_delay_s": _PATROL_DELAY_S[0],
        "patrol_delay_jitter_s": _PATROL_DELAY_S[1] - _PATROL_DELAY_S[0],
        "patrol_first_byte_timeout_s": _PATROL_FIRST_BYTE_TIMEOUT_S,
        "patrol_concurrency": 6,
        "probe_recent_success_s": 600,
        "probe_max_tokens": _PROBE_MAX_TOKENS,
    }
    result = dict(defaults)
    result.update(hm)
    return result


def _idle_tier_info(last_finished_at: float, now: float, config=None) -> tuple[str, float]:
    """Return (tier_name, interval_s) for the current idle state.

    Tier names are stable strings used in probe events and the frontend:
      - "cold_start"   — no request has ever completed (45s cadence)
      - "recent"       — last request < 2 min ago (30s cadence)
      - "medium"       — 2-10 min ago (60s cadence)
      - "long"         — 10-30 min ago (5 min cadence)
      - "deep"         — 30+ min ago (3-6h random cadence)
    """
    hm = _health_monitor_cfg(config)
    if last_finished_at == 0.0:
        return "cold_start", _IDLE_CHECK_INTERVAL_INITIAL_S
    idle_s = max(0.0, now - last_finished_at)
    if idle_s < _IDLE_TIER_RECENT_S:
        return "recent", float(hm.get("idle_check_interval_recent_s", _IDLE_CHECK_INTERVAL_RECENT_S))
    if idle_s < _IDLE_TIER_MEDIUM_S:
        return "medium", float(hm.get("idle_check_interval_medium_s", _IDLE_CHECK_INTERVAL_MEDIUM_S))
    if idle_s < _IDLE_TIER_DEEP_S:
        return "long", float(hm.get("idle_check_interval_long_s", _IDLE_CHECK_INTERVAL_LONG_S))
    dmin = float(hm.get("idle_check_interval_deep_min_s", _IDLE_CHECK_INTERVAL_DEEP_S[0]))
    dmax = float(hm.get("idle_check_interval_deep_max_s", _IDLE_CHECK_INTERVAL_DEEP_S[1]))
    return "deep", random.uniform(min(dmin, dmax), max(dmin, dmax))


def _idle_check_interval_s(last_finished_at: float, now: float) -> float:
    """Return the probe interval based on how long since the last request."""
    return _idle_tier_info(last_finished_at, now)[1]


# ---------------------------------------------------------------------------
# Probe payload construction
# ---------------------------------------------------------------------------
# A probe must use the SAME payload shape as a real client request.  Previous
# versions used content="" and max_tokens=1, which many upstream APIs reject
# (OpenAI: "content must not be empty"; Anthropic: 400 invalid_request_error;
# DeepSeek: similar).  The probe would then look like a real failure and
# trigger cooldowns on healthy keys.
#
# The fix: use a minimal but valid message ("Hi") and a reasonable max_tokens
# (48).  We do NOT set temperature or other extra parameters — only the bare
# minimum (model, messages, max_tokens, stream).  We also apply the same
# provider-specific transformations that real requests go through
# (_force_chat_reasoning_content_if_needed and _force_anthropic_thinking_if_needed)
# so the probe is as close to a real request as possible.
#
# Both idle and patrol probes use STREAMING (stream=true).  After receiving a
# few SSE data events, we close the connection proactively to save time and
# tokens — we only need to know the provider accepted the request and started
# responding, not the full completion.

_PROBE_USER_CONTENT = "Hi"
_PROBE_MAX_TOKENS = 16


def _build_probe_payload(provider_model: str, *, stream: bool, fmt: str, attempt=None):
    """Build a probe payload that mirrors a real client request as closely as
    possible.

    Parameters
    ----------
    provider_model
        The upstream model name to use in the payload.
    stream
        Whether this is a streaming probe.
    fmt
        The upstream format (chat_completions / responses / anthropic_messages /
        google_generate).  Conversion happens through the shared codecs, so a
        Google probe sends a real generateContent body and its streaming URL
        must be the :streamGenerateContent?alt=sse endpoint (is_stream=True).
    attempt
        Optional Attempt namedtuple; if provided, provider-specific
        transformations (_force_chat_reasoning_content_if_needed,
        _force_anthropic_thinking_if_needed) are applied just like in real
        requests.
    """
    base_payload = {
        "model": provider_model,
        "messages": [{"role": "user", "content": _PROBE_USER_CONTENT}],
        "max_tokens": int(_health_monitor_cfg().get("probe_max_tokens", _PROBE_MAX_TOKENS)),
        "stream": stream,
    }
    payload = convert_request("chat_completions", fmt, base_payload, resolve_model=lambda m: m)

    # Apply the same provider-specific transformations as real requests.
    if attempt is not None:
        _force_chat_reasoning_content_if_needed(attempt, payload)
        _force_anthropic_thinking_if_needed(attempt, payload)

    return payload


def _probe_first_event_budget(config, provider: str, canonical_model: str, observability, fallback_s: float) -> float:
    """First-event budget for a streaming probe, adaptive to observed traffic.

    The probe payload is plain chat, so plain-profile first-event stats are
    the matching reference: a model whose p95 exceeds the fixed probe timeout
    is exactly the one the timeout would falsely fail (reasoning models
    routinely queue 30s+ before their first token even on a tiny prompt).
    Falls back to the configured health_monitor.patrol_first_byte_timeout_s
    until enough samples exist.
    """
    try:
        return float(_adaptive_first_event_budget(
            config, "plain", provider, str(canonical_model or ""), observability, float(fallback_s)
        ))
    except Exception:
        return float(fallback_s)


def _idle_probe_one_provider_impl(rt, provider: str, *, idle_tier: str = "", next_probe_in_s: float = 0, suggested_model: str = "", model_source: str = "") -> bool:
    """Probe a single provider, trying all available keys before giving up.

    Returns True if any key succeeds (provider is healthy), False if all keys
    fail or the provider should be skipped.

    This mirrors the real routing behavior in ``iter_attempts``: within a single
    provider, we try each available key in order.  Only when ALL keys have been
    tried (and failed) do we return False, allowing the caller to move on to
    the next provider.

    Uses the RuntimeContext snapshot (rt) for consistent access to config,
    router, and upstream_client.

    If suggested_model is provided, it will be used instead of auto-selecting
    a model for this provider. This enables the new global model selection
    strategy where we pick a model from any provider and test it on the
    highest priority provider that supports it.
    """
    _PATROL_LAST_PROBE_OUTCOME.error_type = None
    router = rt.router
    config = rt.config
    upstream_client = rt.upstream_client
    observability = rt.observability

    def _record_probe(**event) -> None:
        try:
            event.setdefault("provider", provider)
            if idle_tier:
                event.setdefault("idle_tier", idle_tier)
            if next_probe_in_s:
                event.setdefault("next_probe_in_s", int(next_probe_in_s))
            observability.record_health_probe(event)
        except Exception:
            pass

    pcfg = (config.get("providers") or {}).get(provider)
    if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
        _record_probe(outcome="skipped", reason="provider disabled", action="none")
        return False

    keys = pcfg.get("keys") or []
    if not keys:
        _record_probe(outcome="skipped", reason="no keys configured", action="none")
        return False

    # Build the ordered list of key indices to try:
    # 1. Available keys (not cooling down, not disabled)
    # 2. At most ONE disabled key — disabled keys have no other recovery
    #    path, so a single re-verification per round keeps recovery detection
    #    alive without hammering a dead key every tick.
    # Cooled-down keys are deliberately NOT probed: when their cooldown
    # expires they rejoin the available pool and the next round verifies
    # them then. Re-probing them every round would re-report the same
    # failure, refresh the cooldown that failure just created, and keep a
    # struggling provider pinned ("probe-sustained cooldown").
    now = time.time()
    available_key_indices: list[int] = []
    disabled_key_indices: list[int] = []
    with router._lock:
        for i in range(len(keys)):
            ks = router._keys_state.get((provider, i))
            if ks is None or ks.available(now):
                available_key_indices.append(i)
            elif ks.disabled_until > now:
                disabled_key_indices.append(i)
            elif ks.cooldown_until > now:
                continue  # cooling down — retry after expiry, not every round
            else:
                # Unavailable for another reason (e.g. runtime-disabled);
                # treat like disabled: at most one re-check per round.
                disabled_key_indices.append(i)

    key_indices_to_try = available_key_indices + disabled_key_indices[:1]

    if not key_indices_to_try:
        _record_probe(outcome="skipped", reason="keys cooling down or disabled", action="none")
        return False

    # --- Setup that doesn't change per-key: model, format, payload ---
    canonical_model = ""
    final_model_source = model_source

    # Use suggested model if provided and supported
    if suggested_model and _provider_supports_model(provider, suggested_model, config):
        canonical_model = str(suggested_model)
        if not final_model_source:
            final_model_source = "global_recent_success"
    else:
        canonical_model, final_model_source = _pick_probe_model_with_source(provider, observability=observability, config=config)

    if not canonical_model:
        _record_probe(outcome="skipped", reason="no probe model", action="none")
        return False

    fmt = router._first_supported_format(
        provider, ["chat_completions", "responses", "anthropic_messages", GOOGLE]
    )
    if not fmt:
        _record_probe(
            model=canonical_model,
            model_source=final_model_source,
            outcome="skipped",
            reason="no supported format",
            action="none",
        )
        return False

    # Keys of one provider can carry different catalogs (per-key /v1/models,
    # per-key model maps): give each key the raw id its own catalog maps the
    # canonical to, and skip keys whose own catalog does not support the
    # probe model — the same filter real routing applies in _select_key.
    # If no key's catalog supports the model (e.g. it exists only through a
    # provider-level manual map), keep the original order and probe as before.
    def _key_probe_raw(index: int) -> str:
        return model_registry.resolve_key_provider_model(config, provider, index, canonical_model)

    supported_key_indices = [
        index
        for index in key_indices_to_try
        if model_registry.key_supports_provider_model(
            config, provider, index, canonical_model, _key_probe_raw(index) or canonical_model
        ) is not False
    ]
    if supported_key_indices:
        key_indices_to_try = supported_key_indices

    # Build the base payload once — only the key/url/headers change per key.
    # We need a provider_model and an Attempt object for payload construction
    # (the Attempt is needed for provider-specific transformations like
    # force_reasoning_content and force_anthropic_thinking).
    from router import Attempt as _Attempt
    request_id_base = f"idle-probe-{provider}-{uuid.uuid4().hex[:8]}"

    first_raw_key = key_value(keys[key_indices_to_try[0]])
    first_url, first_headers, first_provider_model, first_proxy = router._build_attempt_details(
        provider,
        canonical_model,
        first_raw_key,
        key_index=key_indices_to_try[0],
        upstream_format=fmt,
        provider_model=_key_probe_raw(key_indices_to_try[0]) or None,
        is_stream=True,
    )
    provider_model = first_provider_model
    first_attempt = _Attempt(
        request_id=f"{request_id_base}-0",
        attempt_no=0,
        provider=provider,
        key_index=key_indices_to_try[0],
        key=first_raw_key,
        url=first_url,
        headers=first_headers,
        provider_model=first_provider_model or provider_model,
        upstream_format=fmt,
        proxy_url=first_proxy,
        canonical_model=canonical_model,
        compatibility_profile="plain",
    )
    try:
        payload = _build_probe_payload(first_provider_model or provider_model, stream=True, fmt=fmt, attempt=first_attempt)
    except Exception:
        _record_probe(
            model=canonical_model,
            model_source=final_model_source,
            upstream_model=provider_model,
            format=fmt,
            outcome="skipped",
            reason="request conversion failed",
            action="none",
        )
        return False

    # --- Try each key in order ---
    stream_conn = None
    for attempt_no, key_index in enumerate(key_indices_to_try, start=1):
        if attempt_no > 1:
            time.sleep(_IDLE_KEY_PROBE_DELAY_S)
        raw_key = key_value(keys[key_index])
        url, headers, key_provider_model, proxy_url = router._build_attempt_details(
            provider,
            canonical_model,
            raw_key,
            key_index=key_index,
            upstream_format=fmt,
            provider_model=_key_probe_raw(key_index) or None,
            is_stream=True,
        )
        # Keys of one provider can map the canonical to different raw ids
        # (per-key model maps / per-key discovered catalogs); send each key
        # the raw its own catalog recognizes.
        if key_provider_model and fmt != GOOGLE:
            # Google carries the model in the URL; a body field would fail
            # proto JSON validation.
            payload["model"] = key_provider_model

        probe_attempt = _Attempt(
            request_id=f"{request_id_base}-{attempt_no}",
            attempt_no=attempt_no,
            provider=provider,
            key_index=key_index,
            key=raw_key,
            url=url,
            headers=headers,
            provider_model=key_provider_model or provider_model,
            upstream_format=fmt,
            proxy_url=proxy_url,
            canonical_model=canonical_model,
            compatibility_profile="plain",
        )

        probe_base = {
            "key_index": key_index,
            "key_id": router.key_id(raw_key),
            "model": canonical_model,
            "model_source": final_model_source,
            "upstream_model": key_provider_model or provider_model,
            "format": fmt,
        }
        health_scope = (provider, key_index, canonical_model, key_provider_model or provider_model, fmt)

        started_at = time.time()
        hm = _health_monitor_cfg(config)
        fb_timeout = int(hm.get("patrol_first_byte_timeout_s", _PATROL_FIRST_BYTE_TIMEOUT_S))
        probe_budget = _probe_first_event_budget(config, provider, canonical_model, observability, fb_timeout)
        try:
            stream_conn = upstream_client.open_stream(
                url, headers, payload,
                proxy_url=proxy_url,
                remaining_timeout_s=probe_budget,
                first_byte_timeout_s=probe_budget,
            )
            # Read lines until we find the first SSE "data:" event.
            # A valid data line means the provider accepted the request and
            # started streaming — the key is healthy.
            found_data = False
            read_deadline = time.monotonic() + max(0.5, float(probe_budget or fb_timeout or 5.0))
            for _line in range(64):  # Bounded read; skip comments/keepalives
                rem_read = read_deadline - time.monotonic()
                if rem_read <= 0:
                    break
                _set_probe_socket_timeout(stream_conn, rem_read)
                line = b""
                try:
                    line = stream_conn.readline()
                except socket.timeout:
                    break
                if not line:
                    break
                line_str = line.decode("utf-8", errors="replace").strip()
                if line_str.startswith("data:"):
                    data_content = line_str[5:].strip()
                    if data_content and data_content != "[DONE]":
                        found_data = True
                        break

            latency_ms = max(0, int((time.time() - started_at) * 1000))

            if found_data:
                # Key is healthy — use report_success to clear ALL key-level
                # state (cooldown, disabled, fails, transient_fails) AND
                # provider-level cooldown.
                _router_report_success(router, probe_attempt, latency_ms=latency_ms)
                PROBE_COORDINATOR.record_success(health_scope)
                _record_probe(
                    **probe_base,
                    outcome="success",
                    latency_ms=latency_ms,
                    reason="idle stream first event received",
                    action="reported_success",
                )
                print(f"[proxy] {_hprov(provider)} idle probe {_harrow('->')} {_h('ok')} {_hmodel(canonical_model)} key#{key_index} {latency_ms}ms", flush=True)
                return True
            else:
                # Stream opened but no data event within the read bound.
                # Reported as probe_first_event_timeout: a flat compatibility
                # circuit instead of the escalating provider_compat ladder —
                # reasoning models routinely exceed a short probe budget on
                # first token, and hour-long circuits would poison routing
                # for slow-but-healthy model+key pairs.
                apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, "first_event_timeout")
                state_action = None
                if apply_failure:
                    state_action = router.report_failure(
                        probe_attempt,
                        error_type="probe_first_event_timeout",
                    )
                _record_probe(
                    **probe_base,
                    outcome="failed",
                    error_type="first_event_timeout",
                    latency_ms=latency_ms,
                    reason="idle stream opened but no data event",
                    cooldown_s=(state_action or {}).get("cooldown_s", 0),
                    action="reported_failure" if apply_failure else "observed_only",
                )
                print(f"[proxy] {_hprov(provider)} idle probe {_harrow('->')} no-data {_hmodel(canonical_model)} key#{key_index}", flush=True)
                continue  # try next key
        except HTTPError as e:
            status = int(getattr(e, "code", 0) or 0)
            error_type = _probe_error_type(status)
            if error_type == "client_error" and final_model_source not in ("recent_success", "recent_success_global"):
                # Model-level rejection (e.g. 404 for a fallback model).
                # Trying other keys won't help — it's the same model.
                _record_probe(
                    **probe_base,
                    outcome="failed",
                    http_status=status,
                    error_type=error_type,
                    reason="fallback probe model rejected",
                    action="observed_only",
                )
                print(f"[proxy] {_hprov(provider)} idle probe {_harrow('->')} observed_only HTTP {status} {_hmodel(canonical_model)} key#{key_index}", flush=True)
                return False
            apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, error_type)
            if apply_failure:
                router.report_failure(
                    probe_attempt,
                    error_type=error_type,
                    http_status=status,
                )
            policy = scheduler_policy.failure_policy_for_error_type(config, error_type)
            _record_probe(
                **probe_base,
                outcome="failed",
                http_status=status,
                error_type=error_type,
                cooldown_s=policy.get("cooldown_s") if apply_failure else 0,
                provider_cooldown_s=policy.get("provider_cooldown_s") if apply_failure else 0,
                reason=f"HTTP {status}",
                action="reported_failure" if apply_failure else "observed_only",
            )
            print(f"[proxy] {_hprov(provider)} idle probe {_harrow('->')} FAIL HTTP {status} ({error_type}) {_hmodel(canonical_model)} key#{key_index}, trying next key...", flush=True)
            _close_upstream_conn(stream_conn)
            stream_conn = None
            continue  # try next key
        except (URLError, socket.timeout) as e:
            apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, "network_error")
            if apply_failure:
                router.report_failure(
                    probe_attempt,
                    error_type="network_error",
                )
            policy = scheduler_policy.failure_policy_for_error_type(config, "network_error")
            _record_probe(
                **probe_base,
                outcome="failed",
                error_type="network_error",
                cooldown_s=policy.get("cooldown_s") if apply_failure else 0,
                provider_cooldown_s=policy.get("provider_cooldown_s") if apply_failure else 0,
                reason=type(e).__name__,
                action="reported_failure" if apply_failure else "observed_only",
            )
            print(f"[proxy] {_hprov(provider)} idle probe {_harrow('->')} FAIL {type(e).__name__} {_hmodel(canonical_model)} key#{key_index}, trying next key...", flush=True)
            _close_upstream_conn(stream_conn)
            stream_conn = None
            continue  # try next key
        except Exception as e:
            apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, "unknown")
            if apply_failure:
                router.report_failure(
                    probe_attempt,
                    error_type="unknown",
                )
            policy = scheduler_policy.failure_policy_for_error_type(config, "unknown")
            _record_probe(
                **probe_base,
                outcome="failed",
                error_type="unknown",
                cooldown_s=policy.get("cooldown_s") if apply_failure else 0,
                provider_cooldown_s=policy.get("provider_cooldown_s") if apply_failure else 0,
                reason=type(e).__name__,
                action="reported_failure" if apply_failure else "observed_only",
            )
            print(f"[proxy] {_hprov(provider)} idle probe {_harrow('->')} FAIL {type(e).__name__} {_hmodel(canonical_model)} key#{key_index}, trying next key...", flush=True)
            _close_upstream_conn(stream_conn)
            stream_conn = None
            continue  # try next key
        finally:
            _close_upstream_conn(stream_conn)
            stream_conn = None

    # All keys exhausted — provider is unhealthy.
    return False


def _idle_probe_one_provider(rt, provider: str, *, idle_tier: str = "", next_probe_in_s: float = 0, suggested_model: str = "", model_source: str = "") -> bool:
    observability = rt.observability
    config = rt.config
    probe_model = str(suggested_model or "").strip()
    if not probe_model:
        try:
            probe_model = str(observability.latest_successful_model_for_provider(provider) or "")
        except Exception:
            probe_model = ""
    recent_at = observability.recent_real_success_at(provider, probe_model)
    recent_window = float(_health_monitor_cfg(config).get("probe_recent_success_s", 600))
    recent_success = bool(recent_at and time.time() - recent_at < recent_window)
    key = ("idle", str(provider), probe_model or "auto")
    executed, result = PROBE_COORDINATOR.run_auto(
        key,
        lambda: _idle_probe_one_provider_impl(
            rt,
            provider,
            idle_tier=idle_tier,
            next_probe_in_s=next_probe_in_s,
            suggested_model=suggested_model,
            model_source=model_source,
        ),
        recent_success=recent_success,
    )
    if not executed:
        try:
            observability.record_health_probe(
                {
                    "provider": provider,
                    "model": probe_model,
                    "idle_tier": idle_tier or "idle",
                    "outcome": "skipped",
                    "reason": "recent real success" if recent_success else "probe coordinator busy",
                    "action": "none",
                }
            )
        except Exception:
            pass
        return False
    return bool(result)


def _build_probe_plan(
    observability, config, router, *, limit: Optional[int] = None
) -> list[tuple[str, str, str]]:
    """Build a prioritized probe plan: list of (provider, model, source) tuples.

    The plan combines the global model selection with priority-ordered probing:

    1. Find the most recent successful model across ALL providers.
    2. Build a list of providers that support this model, sorted by priority
       descending.  These are the providers the next real request (if it uses
       the same model) would try in order — so we pre-check them in the same
       order.
    3. If no provider supports the recent model (or there is no recent model),
       fall back to probing all providers in priority order, each with their
       own default probe model.

    This ensures we identify the *first healthy provider* the next request
    would use, which is the whole point of idle health checking: prepare for
    routing so the next request doesn't have to try one-by-one.
    """
    cfg = config
    providers_cfg = cfg.get("providers") or {}

    # --- Build priority-ordered provider list ---
    provider_priorities = []
    for name, pcfg in providers_cfg.items():
        if not (pcfg or {}).get("enabled", True):
            continue
        if (pcfg or {}).get("skip_idle_probe", False):
            continue
        priority = router._provider_priority(str(name))
        if hasattr(router, '_auto_adjusted_priority'):
            priority = router._auto_adjusted_priority(str(name), priority)
        provider_priorities.append((str(name), priority))
    provider_priorities.sort(key=lambda x: -x[1])

    if not provider_priorities:
        return []

    # --- Find the most recent successful model globally ---
    # Use latest_successful_model_global() which iterates _recent in
    # temporal order (newest first) and returns the first success.
    # Previously we iterated providers in config-dict order and took the
    # last non-None result, which ignored temporal ordering — a request
    # for model B made AFTER model A could be overshadowed by A if A's
    # provider appeared later in the config dict.
    recent_model = None
    if observability is not None:
        try:
            recent_model = observability.latest_successful_model_global()
        except Exception:
            pass

    plan: list[tuple[str, str, str]] = []

    # --- Phase 1: providers that support the recent model, in priority order ---
    max_items = None if limit is None else max(0, int(limit))
    if max_items == 0:
        return []
    if recent_model:
        for provider_name, _priority in provider_priorities:
            if _provider_supports_model(provider_name, recent_model, cfg):
                plan.append((provider_name, str(recent_model), "recent_success_global"))
                if max_items is not None and len(plan) >= max_items:
                    return plan

    # --- Phase 2: remaining providers with their own default model ---
    # If Phase 1 produced entries, Phase 2 only covers providers not yet in
    # the plan.  If Phase 1 is empty (no recent model or no supporter), Phase 2
    # covers all providers — this is the fallback path.
    planned_providers = {p for p, _, _ in plan}
    for provider_name, _priority in provider_priorities:
        if provider_name in planned_providers:
            continue
        fallback_model, model_source = _pick_probe_model_with_source(
            provider_name, observability=observability, config=config
        )
        if fallback_model:
            source_label = f"fallback_{model_source}" if recent_model else f"no_recent_{model_source}"
            plan.append((provider_name, fallback_model, source_label))
            if max_items is not None and len(plan) >= max_items:
                return plan

    return plan


def _idle_health_check_round() -> Optional[bool]:
    """Run one round of idle health checking.

    Uses a probe plan that combines global model selection with
    priority-ordered probing:
    1. Find the most recent successful model across all providers
    2. Probe providers that support this model in priority order
    3. Stop at the first healthy provider — that is the one the next
       real request (if using the same model) will use

    This prepares for routing: the next request can immediately use the
    pre-verified healthy provider without trial-and-error failover.

    Only runs for priority_failover and auto modes (the only modes with a
    meaningful "highest priority" concept).

    Returns True when a healthy provider was found, False when the round ran
    and found none, and None when the round did not run (requests in flight,
    non-priority routing mode, or empty plan). The idle checker loop uses
    this for failed-round backoff.
    """
    global _idle_failed_round_streak
    try:
        rt = _request_runtime()
        router = rt.router
        config = rt.config
        observability = rt.observability

        # Don't run if there are active requests — we only probe when idle.
        with observability._lock:
            in_flight = int(observability._counters.get("requests_in_flight") or 0)
        if in_flight > 0:
            return None

        # Only run for priority-ordered modes.
        provider_select = str((config.get("routing") or {}).get("provider_select") or "priority_failover").strip()
        if provider_select not in ("priority_failover", "auto"):
            return None

        # Compute the current idle tier so each probe event carries it.
        last_finished = observability.last_request_finished_at()
        now = time.time()
        idle_tier, interval_s = _idle_tier_info(last_finished, now)

        # Build a prioritized probe plan: [(provider, model, source), ...]
        plan = _build_probe_plan(observability, config, router)

        if not plan:
            return None

        # Scale probe breadth by idle tier: right after activity only the
        # provider the next request would use needs pre-verification, so the
        # "recent" tier probes just plan[0] and "medium" the top three.
        # Deeper tiers can afford the full plan.
        tier_limit = {"recent": 1, "medium": 3}.get(idle_tier)
        if tier_limit is not None:
            plan = plan[:tier_limit]

        # Probe in priority order.  Stop at the first healthy provider —
        # that is the one the next real request will use, so there is no
        # need to check lower-priority ones.
        for provider_name, model, source in plan:
            healthy = _idle_probe_one_provider(
                rt, provider_name,
                idle_tier=idle_tier,
                next_probe_in_s=interval_s,
                suggested_model=model,
                model_source=source,
            )
            if healthy:
                _idle_failed_round_streak = 0
                return True

        # Every executed probe failed — count the streak so the loop can
        # stretch the next interval (a fully-down fleet gains nothing from
        # being re-probed at full cadence).
        _idle_failed_round_streak += 1
        return False

    except Exception as e:
        print(f"[proxy] idle health check round error: {type(e).__name__}: {e}", flush=True)
        return None


_IDLE_SLEEP_CHUNK_S = 30  # Max sleep before re-checking last_finished_at


def _start_idle_health_checker() -> None:
    """Start the adaptive idle health checker daemon thread.

    The sleep is chunked into ≤30s segments so that when a long deep-idle
    interval (3-6h) is in effect and a real request arrives, the loop wakes
    up within 30s, sees the updated ``last_request_finished_at``, and
    recomputes a much shorter interval — effectively waking up early.
    """

    def _loop():
        while True:
            try:
                rt = _request_runtime()
                observability = rt.observability
                config = rt.config
                hm = _health_monitor_cfg(config)
                if not hm.get("idle_check_enabled", True):
                    # Idle checker disabled — sleep and re-check periodically.
                    time.sleep(60)
                    continue
                last_finished = observability.last_request_finished_at()
                now = time.time()
                interval = _idle_tier_info(last_finished, now, config)[1]
                # Failed-round backoff: stretch the interval after consecutive
                # rounds that found nothing healthy (x2 per failure, capped).
                # Deep-idle intervals are already long, so the cap keeps the
                # multiplier from inflating them meaningfully.
                if _idle_failed_round_streak > 0:
                    multiplier = 2 ** min(_idle_failed_round_streak, 2)
                    interval = min(interval * multiplier, max(interval, 1800.0))
                # Store for /admin/metrics display (countdown).
                _idle_probe_schedule["interval_s"] = interval
                _idle_probe_schedule["computed_at"] = now

                # Chunk the sleep so we can detect activity changes mid-sleep.
                remaining = interval
                woken_early = False
                while remaining > 0:
                    chunk = min(remaining, _IDLE_SLEEP_CHUNK_S)
                    time.sleep(chunk)
                    remaining -= chunk
                    # If we're in a long idle interval but a request just
                    # finished, recompute the interval (it will be much
                    # shorter now) and break out of the chunked sleep.
                    if remaining > 0:
                        new_last = observability.last_request_finished_at()
                        if new_last != last_finished:
                            woken_early = True
                            break

                # Re-check: a request may have arrived during our sleep.
                with observability._lock:
                    in_flight = int(observability._counters.get("requests_in_flight") or 0)
                if in_flight > 0:
                    continue  # not idle anymore — skip this round

                # If we woke early due to activity change, skip this round
                # and let the next loop iteration recompute a fresh interval.
                if woken_early:
                    continue

                _idle_health_check_round()
            except Exception:
                # Never let the loop die — sleep and try again.
                time.sleep(30)

    t = threading.Thread(target=_loop, name="idle-health-checker", daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# Patrol health checker (全量巡检保活)
# ---------------------------------------------------------------------------
# A separate background thread that does a FULL sweep of all enabled
# providers × all keys at a long, fixed interval (6-12h random). Unlike the
# adaptive idle checker (which only probes the recent model's top providers
# and stops at the first healthy one), the patrol checks EVERY key to:
#
# 1. Discover stale cooldowns / dead keys that the idle checker missed
#    (especially during deep idle when the idle checker runs every 3-6h).
# 2. Proactively trigger the circuit breaker on repeatedly failing keys,
#    so the next real request skips them without trial-and-error.
#
# Uses STREAMING probes (stream=true) and reads only the first SSE data
# event before closing the connection — this minimises token consumption
# because the provider never actually generates meaningful content.
#
# Events are recorded with idle_tier="patrol" so the frontend can
# distinguish them from idle-checker probes in the same display area.

_PATROL_INTERVAL_S = (6 * 3600, 12 * 3600)   # 6-12 hours random between rounds
_PATROL_DELAY_S = (3, 5)                 # 3-5 seconds random between probes
_PATROL_FIRST_BYTE_TIMEOUT_S = 15         # Max wait for first SSE event
# When a patrol round is interrupted by real traffic, reschedule the next
# attempt soon instead of waiting another full 6-12h interval — the patrol
# is the main recovery path for disabled keys, and one stray in-flight
# request must not postpone it by half a day.
_PATROL_RESCHEDULE_AFTER_INTERRUPT_S = 600


def _patrol_probe_one_key_impl(rt, provider: str, key_index: int, *, canonical_model: str = "", model_source: str = "") -> bool:
    """Probe a single key of a provider using a streaming request.

    Sends a minimal streaming request (max_tokens=1, stream=true) and reads
    only the first SSE ``data:`` line.  If a valid data event is received,
    the key is healthy — we close the connection immediately without
    consuming the full response, minimising token usage.

    Reuses the same model selection, format selection, attempt building,
    and cooldown/circuit-breaker logic as the idle health checker, ensuring
    both mechanisms operate on consistent data.

    Returns True if the key is healthy, False otherwise.
    """
    _PATROL_LAST_PROBE_OUTCOME.error_type = None
    router = rt.router
    config = rt.config
    upstream_client = rt.upstream_client
    observability = rt.observability

    def _record_probe(**event) -> None:
        try:
            event.setdefault("provider", provider)
            event.setdefault("idle_tier", "patrol")
            observability.record_health_probe(event)
        except Exception:
            pass

    pcfg = (config.get("providers") or {}).get(provider)
    if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
        _record_probe(outcome="skipped", reason="provider disabled", action="none")
        return False

    keys = pcfg.get("keys") or []
    if not (0 <= key_index < len(keys)):
        _record_probe(key_index=key_index, outcome="skipped", reason="key index out of range", action="none")
        return False

    # Pick a model to probe (reuse the same selection logic as idle checker)
    if not canonical_model:
        canonical_model, model_source = _pick_probe_model_with_source(
            provider, observability=observability, config=config
        )
    if not canonical_model:
        _record_probe(key_index=key_index, outcome="skipped", reason="no probe model", action="none")
        return False

    fmt = router._first_supported_format(
        provider, ["chat_completions", "responses", "anthropic_messages", GOOGLE]
    )
    if not fmt:
        _record_probe(
            key_index=key_index,
            model=canonical_model,
            model_source=model_source,
            outcome="skipped",
            reason="no supported format",
            action="none",
        )
        return False

    raw_key = key_value(keys[key_index])
    # Keys of one provider can carry different catalogs (per-key /v1/models,
    # per-key model maps): probe with the raw id THIS key's own catalog maps
    # the canonical to, and skip the (key, model) pair outright when the
    # key's catalog provably lacks the model — the patrol driver then tries
    # the next candidate instead of burning a guaranteed 404 on this key.
    key_provider_model = model_registry.resolve_key_provider_model(
        config, provider, key_index, canonical_model
    )
    if model_registry.key_supports_provider_model(
        config, provider, key_index, canonical_model, key_provider_model or canonical_model
    ) is False:
        _record_probe(
            key_index=key_index,
            key_id=router.key_id(raw_key),
            model=canonical_model,
            model_source=model_source,
            format=fmt,
            outcome="skipped",
            reason="model not in key catalog",
            action="none",
        )
        return False
    url, headers, provider_model, proxy_url = router._build_attempt_details(
        provider,
        canonical_model,
        raw_key,
        key_index=key_index,
        upstream_format=fmt,
        provider_model=key_provider_model or None,
        is_stream=True,
    )

    # Build a STREAMING payload — stream=true so we can read just the first
    # SSE event and close, without waiting for the full completion.
    # We need the Attempt object first so _build_probe_payload can apply
    # provider-specific transformations (force_reasoning_content, etc).
    from router import Attempt as _Attempt
    request_id = f"patrol-{provider}-k{key_index}-{uuid.uuid4().hex[:8]}"
    probe_attempt = _Attempt(
        request_id=request_id,
        attempt_no=1,
        provider=provider,
        key_index=key_index,
        key=raw_key,
        url=url,
        headers=headers,
        provider_model=provider_model,
        upstream_format=fmt,
        proxy_url=proxy_url,
        canonical_model=canonical_model,
        compatibility_profile="plain",
    )
    try:
        payload = _build_probe_payload(provider_model, stream=True, fmt=fmt, attempt=probe_attempt)
    except Exception:
        _record_probe(
            key_index=key_index,
            key_id=router.key_id(raw_key),
            model=canonical_model,
            model_source=model_source,
            upstream_model=provider_model,
            format=fmt,
            outcome="skipped",
            reason="request conversion failed",
            action="none",
        )
        return False

    probe_base = {
        "key_index": key_index,
        "key_id": router.key_id(raw_key),
        "model": canonical_model,
        "model_source": model_source,
        "upstream_model": provider_model,
        "format": fmt,
    }
    health_scope = (provider, key_index, canonical_model, provider_model, fmt)

    stream_conn = None
    started_at = time.time()
    hm = _health_monitor_cfg(config)
    fb_timeout = int(hm.get("patrol_first_byte_timeout_s", _PATROL_FIRST_BYTE_TIMEOUT_S))
    probe_budget = _probe_first_event_budget(config, provider, canonical_model, observability, fb_timeout)
    try:
        stream_conn = upstream_client.open_stream(
            url, headers, payload,
            proxy_url=proxy_url,
            remaining_timeout_s=probe_budget,
            first_byte_timeout_s=probe_budget,
        )
        # Read lines until we find the first SSE "data:" event.
        # A valid data line means the provider accepted the request and
        # started streaming — the key is healthy.
        found_data = False
        read_deadline = time.monotonic() + max(0.5, float(probe_budget or fb_timeout or 5.0))
        for _line in range(64):  # Bounded read; skip comments/keepalives
            rem_read = read_deadline - time.monotonic()
            if rem_read <= 0:
                break
            _set_probe_socket_timeout(stream_conn, rem_read)
            line = b""
            try:
                line = stream_conn.readline()
            except socket.timeout:
                # Expected when first_byte_timeout fires before any data
                # arrives — treat as "no data event" (soft failure).
                break
            if not line:
                break
            line_str = line.decode("utf-8", errors="replace").strip()
            if line_str.startswith("data:"):
                data_content = line_str[5:].strip()
                if data_content and data_content != "[DONE]":
                    found_data = True
                    break
                # [DONE] or empty data — keep reading, the real event
                # should come before [DONE].

        latency_ms = max(0, int((time.time() - started_at) * 1000))

        if found_data:
            # Key is healthy — use report_success to clear ALL key-level
            # state (cooldown, disabled, fails, transient_fails) AND
            # provider-level cooldown.  This is critical for patrol probes:
            # a key that was disabled after 4 consecutive failures can
            # only be recovered via report_success — the admin
            # clear_provider_cooldown endpoint would also work, but probes
            # must self-heal without operator action.
            _router_report_success(router, probe_attempt, latency_ms=latency_ms)
            PROBE_COORDINATOR.record_success(health_scope)
            _record_probe(
                **probe_base,
                outcome="success",
                latency_ms=latency_ms,
                reason="patrol stream first event received",
                action="reported_success",
            )
            print(f"[proxy] {_hprov(provider)} patrol {_harrow('->')} {_h('ok')} {_hmodel(canonical_model)} key#{key_index} {latency_ms}ms", flush=True)
            return True
        else:
            # Stream opened but no data event within the read bound.
            # probe_first_event_timeout → flat compatibility circuit (see idle
            # probe); the escalating provider_compat ladder is reserved for
            # rare real-traffic evidence.
            apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, "first_event_timeout")
            state_action = None
            if apply_failure:
                state_action = router.report_failure(
                    probe_attempt,
                    error_type="probe_first_event_timeout",
                )
            _PATROL_LAST_PROBE_OUTCOME.error_type = "first_event_timeout"
            _record_probe(
                **probe_base,
                outcome="failed",
                error_type="first_event_timeout",
                latency_ms=latency_ms,
                reason="patrol stream opened but no data event",
                cooldown_s=(state_action or {}).get("cooldown_s", 0),
                action="reported_failure" if apply_failure else "observed_only",
            )
            print(f"[proxy] {_hprov(provider)} patrol {_harrow('->')} no-data {_hmodel(canonical_model)} key#{key_index}", flush=True)
            return False

    except HTTPError as e:
        status = int(getattr(e, "code", 0) or 0)
        error_type = _probe_error_type(status)
        _PATROL_LAST_PROBE_OUTCOME.error_type = error_type
        # Same logic as idle probe: model-level errors (404) don't try
        # other keys, but for patrol we're checking individual keys, so
        # we just record and report.
        if error_type == "client_error":
            # Model-level rejection (e.g. 404) — in patrol context this is
            # always a model issue, not a key issue.  Don't report_failure
            # or every key will be unfairly penalised for the same bad model.
            _record_probe(
                **probe_base,
                outcome="failed",
                http_status=status,
                error_type=error_type,
                reason="patrol model rejected",
                action="observed_only",
            )
        else:
            apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, error_type)
            if apply_failure:
                router.report_failure(
                    probe_attempt,
                    error_type=error_type,
                    http_status=status,
                )
            policy = scheduler_policy.failure_policy_for_error_type(config, error_type)
            _record_probe(
                **probe_base,
                outcome="failed",
                http_status=status,
                error_type=error_type,
                cooldown_s=policy.get("cooldown_s") if apply_failure else 0,
                provider_cooldown_s=policy.get("provider_cooldown_s") if apply_failure else 0,
                reason=f"HTTP {status}",
                action="reported_failure" if apply_failure else "observed_only",
            )
        print(f"[proxy] {_hprov(provider)} patrol {_harrow('->')} FAIL HTTP {status} ({error_type}) {_hmodel(canonical_model)} key#{key_index}", flush=True)
        return False
    except (URLError, socket.timeout) as e:
        _PATROL_LAST_PROBE_OUTCOME.error_type = "network_error"
        apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, "network_error")
        if apply_failure:
            router.report_failure(
                probe_attempt,
                error_type="network_error",
            )
        policy = scheduler_policy.failure_policy_for_error_type(config, "network_error")
        _record_probe(
            **probe_base,
            outcome="failed",
            error_type="network_error",
            cooldown_s=policy.get("cooldown_s") if apply_failure else 0,
            provider_cooldown_s=policy.get("provider_cooldown_s") if apply_failure else 0,
            reason=type(e).__name__,
            action="reported_failure" if apply_failure else "observed_only",
        )
        print(f"[proxy] {_hprov(provider)} patrol {_harrow('->')} FAIL {type(e).__name__} {_hmodel(canonical_model)} key#{key_index}", flush=True)
        return False
    except Exception as e:
        _PATROL_LAST_PROBE_OUTCOME.error_type = "unknown"
        apply_failure = PROBE_COORDINATOR.should_apply_failure(health_scope, "unknown")
        if apply_failure:
            router.report_failure(
                probe_attempt,
                error_type="unknown",
            )
        policy = scheduler_policy.failure_policy_for_error_type(config, "unknown")
        _record_probe(
            **probe_base,
            outcome="failed",
            error_type="unknown",
            cooldown_s=policy.get("cooldown_s") if apply_failure else 0,
            provider_cooldown_s=policy.get("provider_cooldown_s") if apply_failure else 0,
            reason=type(e).__name__,
            action="reported_failure" if apply_failure else "observed_only",
        )
        print(f"[proxy] {_hprov(provider)} patrol {_harrow('->')} FAIL {type(e).__name__} {_hmodel(canonical_model)} key#{key_index}", flush=True)
        return False
    finally:
        _close_upstream_conn(stream_conn)


def _patrol_probe_one_key(rt, provider: str, key_index: int, *, canonical_model: str = "", model_source: str = "") -> bool:
    observability = rt.observability
    config = rt.config
    recent_at = observability.recent_real_success_at(provider, canonical_model)
    recent_window = float(_health_monitor_cfg(config).get("probe_recent_success_s", 600))
    recent_success = bool(recent_at and time.time() - recent_at < recent_window)
    key = ("patrol", str(provider), int(key_index), str(canonical_model or "auto"))
    executed, result = PROBE_COORDINATOR.run_auto(
        key,
        lambda: _patrol_probe_one_key_impl(
            rt,
            provider,
            key_index,
            canonical_model=canonical_model,
            model_source=model_source,
        ),
        recent_success=recent_success,
    )
    if not executed:
        try:
            observability.record_health_probe(
                {
                    "provider": provider,
                    "key_index": key_index,
                    "model": canonical_model,
                    "idle_tier": "patrol",
                    "outcome": "skipped",
                    "reason": "recent real success" if recent_success else "probe coordinator busy",
                    "action": "none",
                }
            )
        except Exception:
            pass
        return False
    return bool(result)


def _collect_patrol_models(provider: str, observability=None, config=None, key_index=None) -> list[tuple[str, str]]:
    """Collect multiple candidate models for patrol probing.

    Unlike the idle checker (which picks one model), the patrol tries
    multiple models per key so that a provider isn't unfairly penalised
    just because the chosen model happens to be unavailable.  If ANY
    model works, the key is healthy.

    When key_index is given, the model that THIS key last succeeded with
    is preferred first (keys of one provider can differ via per-key model
    maps / permissions); provider-level candidates follow.

    Returns a list of (canonical_model, model_source) tuples, deduplicated,
    ordered by preference: key_recent_success → recent_success → capability
    → manual_map → static → route.  Capped at 5 candidates to limit
    token consumption.
    """
    cfg = config if config is not None else CONFIG
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    # 0. Model that this specific key last succeeded with (if key_index given)
    if observability is not None and key_index is not None:
        try:
            key_model = observability.latest_successful_model_for_key(provider, int(key_index))
            if key_model:
                mid = str(key_model)
                if mid not in seen and not model_registry.provider_model_disabled(cfg, provider, mid):
                    candidates.append((mid, "key_recent_success"))
                    seen.add(mid)
        except Exception:
            pass

    # 1. Recent success model (if any)
    #    If a model was recently used successfully on this provider, it is
    #    by definition supported — include it regardless of whether it
    #    appears in the provider's formal model lists (it may have been
    #    routed via assume_supports_unknown_models).  Only skip if the
    #    model has been explicitly disabled by the user.
    if observability is not None:
        try:
            recent_model = observability.latest_successful_model_for_provider(provider)
            if recent_model:
                mid = str(recent_model)
                if mid not in seen and not model_registry.provider_model_disabled(cfg, provider, mid):
                    candidates.append((mid, "recent_success"))
                    seen.add(mid)
        except Exception:
            pass

    # 2. All capability-discovered models
    caps = ((cfg.get("models") or {}).get("provider_model_capabilities") or {}).get(provider) or {}
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else None
    if isinstance(canonical_map, dict) and canonical_map:
        for mid in canonical_map.keys():
            mid_str = str(mid)
            if mid_str not in seen and not model_registry.provider_model_id_disabled(
                cfg, provider, mid_str, canonical_map
            ):
                candidates.append((mid_str, "capability"))
                seen.add(mid_str)
                if len(candidates) >= 5:
                    return candidates

    # 3. Manual map models
    manual_map = ((cfg.get("models") or {}).get("provider_model_map") or {}).get(provider) or {}
    if isinstance(manual_map, dict) and manual_map:
        for mid in manual_map.keys():
            mid_str = str(mid)
            if mid_str not in seen and not model_registry.provider_model_request_disabled(
                cfg, provider, mid_str, canonical_map
            ):
                candidates.append((mid_str, "manual_map"))
                seen.add(mid_str)
                if len(candidates) >= 5:
                    return candidates

    # 4. Static models
    for mid in model_registry.provider_static_models(cfg, provider):
        if mid not in seen and not model_registry.provider_model_disabled(cfg, provider, mid):
            candidates.append((mid, "static"))
            seen.add(mid)
            if len(candidates) >= 5:
                return candidates

    # 5. Route models
    routes = ((cfg.get("models") or {}).get("routes") or {})
    if isinstance(routes, dict):
        for model, route in routes.items():
            if route is None:
                continue
            providers = (route or {}).get("providers") if isinstance(route, dict) else []
            for item in providers or []:
                name = item if isinstance(item, str) else (item or {}).get("name")
                if str(name or "") == provider and str(model or "").strip():
                    mid = str(model).strip()
                    if mid not in seen and not model_registry.provider_model_request_disabled(
                        cfg, provider, mid, canonical_map
                    ):
                        candidates.append((mid, "route"))
                        seen.add(mid)
                        if len(candidates) >= 5:
                            return candidates

    return candidates


def _patrol_health_check_round(*, manual: bool = False) -> None:
    """Run one full patrol round: check ALL enabled providers × ALL keys.

    Unlike the idle health checker (which stops at the first healthy
    provider), the patrol checks every key of every provider to build a
    complete picture of the system's health.

    Different providers are probed concurrently (up to `patrol_concurrency`,
    default 6), while keys within the same provider are paced by the
    configured inter-probe delay. Network/auth/5xx failures exit the candidate
    model list early, and unreachable (base_url, proxy_url) endpoints are
    short-circuited within the round.

    If manual=True, the round is marked as manually triggered in the
    schedule state so the dashboard can distinguish it.
    """
    _round_start = time.time()
    _patrol_probe_schedule["running"] = True
    _patrol_probe_schedule["last_run_at"] = _round_start
    _patrol_probe_schedule["manual_trigger"] = manual
    try:
        rt = _request_runtime()
        _PATROL_LAST_PROBE_OUTCOME.error_type = None
        router = rt.router
        config = rt.config
        observability = rt.observability

        # Don't run if there are active requests.
        with observability._lock:
            in_flight = int(observability._counters.get("requests_in_flight") or 0)
        if in_flight > 0:
            _patrol_probe_schedule["running"] = False
            _patrol_probe_schedule["last_result"] = "postponed"
            _patrol_probe_schedule["last_summary"] = "postponed: request in flight"
            _patrol_probe_schedule["last_run_duration_s"] = 0.0
            _patrol_probe_schedule["interval_s"] = _PATROL_RESCHEDULE_AFTER_INTERRUPT_S
            _patrol_probe_schedule["next_run_at"] = time.time() + _PATROL_RESCHEDULE_AFTER_INTERRUPT_S
            return

        providers_cfg = config.get("providers") or {}
        hm = _health_monitor_cfg(config)
        try:
            patrol_concurrency = max(1, min(16, int(hm.get("patrol_concurrency", 6) or 6)))
        except (TypeError, ValueError):
            patrol_concurrency = 6
        base_delay = float(hm.get("patrol_delay_s", _PATROL_DELAY_S[0]))
        jitter = float(hm.get("patrol_delay_jitter_s", _PATROL_DELAY_S[1] - _PATROL_DELAY_S[0]))

        # Build priority-ordered provider list.
        provider_priorities = []
        for name, pcfg in providers_cfg.items():
            if not (pcfg or {}).get("enabled", True):
                continue
            priority = router._provider_priority(str(name))
            if hasattr(router, "_auto_adjusted_priority"):
                priority = router._auto_adjusted_priority(str(name), priority)
            provider_priorities.append((str(name), priority))
        provider_priorities.sort(key=lambda x: -x[1])

        if not provider_priorities:
            _patrol_probe_schedule["running"] = False
            _patrol_probe_schedule["last_run_duration_s"] = round(time.time() - _round_start, 1)
            _patrol_probe_schedule["last_summary"] = "0/0 keys healthy"
            _patrol_probe_schedule["cursor"] = None
            _patrol_probe_schedule["swept_keys"] = None
            _patrol_probe_schedule["last_result"] = "skipped"
            return

        # Resume cursor: on automatic rounds, continue an interrupted sweep
        # where it left off. A cursor whose provider has vanished from the
        # config is discarded so a stale pointer can never wedge the sweep.
        raw_cursor = _patrol_probe_schedule.get("cursor")
        cursor = raw_cursor if isinstance(raw_cursor, dict) and raw_cursor else {}
        cursor_provider = str(cursor.get("provider") or "")
        try:
            cursor_key = int(cursor.get("key_index") or 0)
        except (TypeError, ValueError):
            cursor_key = 0
        if not cursor:
            _patrol_probe_schedule["swept_keys"] = None
        if cursor_provider and not any(name == cursor_provider for name, _p in provider_priorities):
            cursor_provider = ""
            cursor_key = 0
        reached_cursor = not cursor_provider

        swept_set: set[tuple[str, int]] = set()
        if cursor_provider and isinstance(_patrol_probe_schedule.get("swept_keys"), list):
            for item in _patrol_probe_schedule.get("swept_keys") or []:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    try:
                        swept_set.add((str(item[0]), int(item[1])))
                    except (TypeError, ValueError):
                        pass

        provider_tasks = []
        for provider_name, _priority in provider_priorities:
            if not reached_cursor:
                if provider_name != cursor_provider:
                    continue
                reached_cursor = True
            start_key = cursor_key if provider_name == cursor_provider else 0
            pcfg = providers_cfg.get(provider_name) or {}
            keys = pcfg.get("keys") or []
            if not keys:
                continue
            if pcfg.get("skip_patrol_probe", False):
                observability.record_health_probe({
                    "provider": provider_name,
                    "idle_tier": "patrol",
                    "outcome": "skipped",
                    "reason": "skip_patrol_probe",
                    "action": "none",
                })
                continue
            provider_tasks.append((provider_name, pcfg, keys, start_key))

        state_lock = threading.Lock()
        fetch_lock = threading.Lock()
        stats = {"probes": 0, "ok": 0}
        dead_endpoints: set[tuple[str, str]] = set()
        interrupted_event = threading.Event()
        prepared_providers: dict[str, bool] = {}

        def _has_in_flight() -> bool:
            if interrupted_event.is_set():
                return True
            with observability._lock:
                if int(observability._counters.get("requests_in_flight") or 0) > 0:
                    interrupted_event.set()
                    return True
            return False

        def _prepare_provider_models(provider_name: str) -> bool:
            with state_lock:
                if provider_name in prepared_providers:
                    return prepared_providers[provider_name]
            has_models = bool(_collect_patrol_models(
                provider_name, observability=observability, config=config
            ))
            if not has_models:
                print(f"[proxy] {_hprov(provider_name)} patrol: no probe model, fetching models...", flush=True)
                try:
                    with fetch_lock:
                        model_registry.fetch_upstream_models(
                            config, router, rt.upstream_client,
                            format_provider=_hprov, only_provider=provider_name,
                        )
                    has_models = bool(_collect_patrol_models(
                        provider_name, observability=observability, config=config
                    ))
                    if has_models:
                        print(f"[proxy] {_hprov(provider_name)} patrol: fetched models, proceeding", flush=True)
                    else:
                        caps_entry = ((config.get("models") or {}).get("provider_model_capabilities") or {}).get(provider_name) or {}
                        cap_status = caps_entry.get("status", "missing") if isinstance(caps_entry, dict) else "missing"
                        cap_error = caps_entry.get("error", "") if isinstance(caps_entry, dict) else ""
                        print(f"[proxy] {_hprov(provider_name)} patrol: fetch done but no models (status={cap_status}, error={cap_error})", flush=True)
                except Exception as e:
                    print(f"[proxy] {_hprov(provider_name)} patrol: model fetch failed: {type(e).__name__}: {e}", flush=True)
            if not has_models:
                observability.record_health_probe({
                    "provider": provider_name,
                    "idle_tier": "patrol",
                    "outcome": "skipped",
                    "reason": "no probe model (fetch failed or empty)",
                    "action": "none",
                })
            with state_lock:
                prepared_providers[provider_name] = has_models
            return has_models

        def _probe_key(provider_name: str, pcfg: dict, keys: list, key_index: int, *, wait_before_probe: bool) -> str:
            if _has_in_flight():
                return "interrupted"
            if wait_before_probe:
                delay = base_delay + random.uniform(0, max(0, jitter))
                if delay > 0:
                    time.sleep(delay)
                    if _has_in_flight():
                        return "interrupted"

            candidate_models = _collect_patrol_models(
                provider_name, observability=observability, config=config, key_index=key_index
            )
            if not candidate_models:
                observability.record_health_probe({
                    "provider": provider_name,
                    "key_index": key_index,
                    "idle_tier": "patrol",
                    "outcome": "skipped",
                    "reason": "no probe model",
                    "action": "none",
                })
                with state_lock:
                    swept_set.add((provider_name, key_index))
                return "skipped"

            base_url = str(pcfg.get("base_url") or "")
            try:
                eff_proxy = str(key_proxy(keys[key_index]) or resolve_upstream_proxy(config, provider_name) or "")
            except Exception:
                eff_proxy = ""
            endpoint = (base_url, eff_proxy) if base_url else None

            with state_lock:
                if endpoint is not None and endpoint in dead_endpoints:
                    stats["probes"] += 1
                    swept_set.add((provider_name, key_index))
                    is_dead = True
                else:
                    is_dead = False
            if is_dead:
                observability.record_health_probe({
                    "provider": provider_name,
                    "key_index": key_index,
                    "idle_tier": "patrol",
                    "outcome": "failed",
                    "error_type": "network_error",
                    "reason": "endpoint unreachable earlier in round",
                    "action": "short_circuited",
                })
                return "failed"

            with state_lock:
                stats["probes"] += 1
            key_healthy = False
            for canonical_model, model_source in candidate_models:
                _PATROL_LAST_PROBE_OUTCOME.error_type = None
                healthy = _patrol_probe_one_key(
                    rt, provider_name, key_index,
                    canonical_model=canonical_model,
                    model_source=model_source,
                )
                if healthy:
                    key_healthy = True
                    break
                err_type = getattr(_PATROL_LAST_PROBE_OUTCOME, "error_type", None)
                if err_type == "network_error" and endpoint is not None:
                    with state_lock:
                        dead_endpoints.add(endpoint)
                # Only client_error (e.g. 404 bad model) benefits from trying
                # another candidate model; network/auth/5xx/timeout apply to the key.
                if err_type and err_type != "client_error":
                    break
            with state_lock:
                if key_healthy:
                    stats["ok"] += 1
                swept_set.add((provider_name, key_index))
            return "ok" if key_healthy else "failed"

        def _next_unswept_cursor():
            for p_name, _pcfg, ks, s_key in provider_tasks:
                for k_idx in range(s_key, len(ks)):
                    if (p_name, k_idx) not in swept_set:
                        return {"provider": p_name, "key_index": k_idx}
            return None

        def _finish_interrupted():
            print(f"[proxy] patrol round interrupted: request in flight", flush=True)
            _patrol_probe_schedule["running"] = False
            _patrol_probe_schedule["last_result"] = "interrupted"
            _patrol_probe_schedule["last_summary"] = "interrupted: request in flight"
            _patrol_probe_schedule["last_run_duration_s"] = round(time.time() - _round_start, 1)
            next_cur = _next_unswept_cursor()
            if next_cur is not None:
                _patrol_probe_schedule["cursor"] = next_cur
            _patrol_probe_schedule["swept_keys"] = [[p, k] for p, k in swept_set]
            _patrol_probe_schedule["interval_s"] = _PATROL_RESCHEDULE_AFTER_INTERRUPT_S
            _patrol_probe_schedule["next_run_at"] = time.time() + _PATROL_RESCHEDULE_AFTER_INTERRUPT_S

        # Probe the first eligible unswept key synchronously so callers that
        # inspect/interrupt immediately after the 1st probe observe exact cursor order.
        first_sync_provider = None
        first_sync_done = False
        for provider_name, pcfg, keys, start_key in provider_tasks:
            if _has_in_flight():
                _finish_interrupted()
                return
            if not _prepare_provider_models(provider_name):
                with state_lock:
                    for k_idx in range(start_key, len(keys)):
                        swept_set.add((provider_name, k_idx))
                continue
            for key_index in range(start_key, len(keys)):
                if (provider_name, key_index) in swept_set:
                    continue
                res = _probe_key(provider_name, pcfg, keys, key_index, wait_before_probe=False)
                if res == "interrupted":
                    _finish_interrupted()
                    return
                if res in ("ok", "failed"):
                    first_sync_provider = provider_name
                    first_sync_done = True
                    break
            if first_sync_done:
                break

        if _has_in_flight():
            _finish_interrupted()
            return

        def _run_provider_task(task: tuple[str, dict, list, int]) -> None:
            provider_name, pcfg, keys, start_key = task
            if _has_in_flight():
                return
            if not _prepare_provider_models(provider_name):
                with state_lock:
                    for k_idx in range(start_key, len(keys)):
                        swept_set.add((provider_name, k_idx))
                return
            probed_in_provider = 1 if provider_name == first_sync_provider else 0
            for key_index in range(start_key, len(keys)):
                if (provider_name, key_index) in swept_set:
                    continue
                res = _probe_key(
                    provider_name,
                    pcfg,
                    keys,
                    key_index,
                    wait_before_probe=(probed_in_provider > 0),
                )
                if res == "interrupted":
                    return
                if res in ("ok", "failed"):
                    probed_in_provider += 1

        remaining_tasks = []
        for provider_name, pcfg, keys, start_key in provider_tasks:
            with state_lock:
                has_unswept = any((provider_name, k_idx) not in swept_set for k_idx in range(start_key, len(keys)))
            if has_unswept:
                remaining_tasks.append((provider_name, pcfg, keys, start_key))

        if patrol_concurrency > 1 and len(remaining_tasks) > 1:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(patrol_concurrency, len(remaining_tasks))
            ) as executor:
                futures = [executor.submit(_run_provider_task, task) for task in remaining_tasks]
                for fut in futures:
                    fut.result()
        else:
            for task in remaining_tasks:
                _run_provider_task(task)
                if interrupted_event.is_set():
                    break

        if interrupted_event.is_set():
            _finish_interrupted()
            return

        total_probes = stats["probes"]
        total_ok = stats["ok"]
        print(f"[proxy] patrol round complete: {total_ok}/{total_probes} keys healthy", flush=True)
        _duration = time.time() - _round_start
        _patrol_probe_schedule["running"] = False
        _patrol_probe_schedule["last_run_duration_s"] = round(_duration, 1)
        _patrol_probe_schedule["last_summary"] = f"{total_ok}/{total_probes} keys healthy"
        _patrol_probe_schedule["cursor"] = None
        _patrol_probe_schedule["swept_keys"] = None
        if total_probes == 0:
            _patrol_probe_schedule["last_result"] = "skipped"
        elif total_ok == total_probes:
            _patrol_probe_schedule["last_result"] = "ok"
        elif total_ok > 0:
            _patrol_probe_schedule["last_result"] = "partial"
        else:
            _patrol_probe_schedule["last_result"] = "failed"

    except Exception as e:
        print(f"[proxy] patrol round error: {type(e).__name__}: {e}", flush=True)
        _patrol_probe_schedule["running"] = False
        _patrol_probe_schedule["last_run_duration_s"] = round(time.time() - _round_start, 1)
        _patrol_probe_schedule["last_result"] = "failed"
        _patrol_probe_schedule["last_summary"] = f"error: {type(e).__name__}: {e}"


def _patrol_checker_loop() -> None:
    """Patrol daemon body: wait until a round is due, run it, repeat.

    The wait re-reads `health_monitor` every 30s chunk, so changing the
    interval (or toggling the checker) takes effect on the CURRENT cycle —
    including shrinking the window below the already-elapsed time, which
    pulls `next_run_at` into the past and fires the round immediately.

    The random jitter is rolled ONCE per cycle as a fraction of the
    configured [min, max] window: `interval = min + fraction * (max - min)`.
    A mid-cycle config change therefore remaps the same spot into the new
    window (e.g. 9h into a 6-12h roll becomes ~2h when the window moves to
    3-6h) instead of re-rolling and making the countdown jump around.

    A short retry after an interrupted/postponed round keeps its ~10min
    interval regardless of window changes.
    """
    fraction = None        # this cycle's random spot in the [min, max] window
    short_interval = None  # fixed ~10min retry after interrupted/postponed
    cycle_start = 0.0
    while True:
        try:
            rt = _request_runtime()
            hm = _health_monitor_cfg(rt.config)
            if not hm.get("patrol_check_enabled", True):
                _patrol_probe_schedule["next_run_at"] = 0.0
                time.sleep(60)
                continue
            try:
                pmin = float(hm.get("patrol_interval_min_s", _PATROL_INTERVAL_S[0]))
                pmax = float(hm.get("patrol_interval_max_s", _PATROL_INTERVAL_S[1]))
            except (TypeError, ValueError):
                pmin, pmax = _PATROL_INTERVAL_S
            pmin, pmax = min(pmin, pmax), max(pmin, pmax)
            if fraction is None:
                fraction = random.uniform(0.0, 1.0)
                cycle_start = time.time()
                if _patrol_probe_schedule.get("last_result") in ("interrupted", "postponed"):
                    short_interval = _PATROL_RESCHEDULE_AFTER_INTERRUPT_S + random.uniform(0, 300)
            interval = short_interval if short_interval is not None else pmin + fraction * (pmax - pmin)
            due = cycle_start + interval
            _patrol_probe_schedule["interval_s"] = interval
            _patrol_probe_schedule["next_run_at"] = due
            remaining = due - time.time()
            if remaining <= 0:
                _patrol_health_check_round()
                # Fresh cycle: re-roll the fraction and clear the short retry.
                fraction = None
                short_interval = None
                continue
            # Chunked sleep so config changes are noticed within one chunk
            # and shutdown is not blocked for hours.
            time.sleep(min(remaining, 30))
        except Exception:
            # Never let the loop die.
            time.sleep(60)


def _start_patrol_health_checker() -> None:
    """Start the patrol health checker daemon thread.

    Runs on a random interval inside the configured
    `patrol_interval_min_s`..`patrol_interval_max_s` window (default 6-12h),
    independent of the adaptive idle checker's cadence.  The patrol does a
    full sweep of all providers × keys to discover dead keys and trigger
    circuit breakers.  Config changes to the interval take effect on the
    running cycle within one 30s chunk (see _patrol_checker_loop).
    """
    t = threading.Thread(target=_patrol_checker_loop, name="patrol-health-checker", daemon=True)
    t.start()


def _trigger_patrol_now() -> dict:
    """Trigger a patrol round immediately in a background thread.

    Returns a dict with the current schedule state.  If a patrol is
    already running, returns the running state without starting a new one.
    """
    # NH8: check-and-set "running" atomically under a lock. Previously the
    # flag was only set inside _patrol_health_check_round (after the thread
    # started), leaving a window where two concurrent manual triggers both
    # saw running=False and launched overlapping rounds — wasting upstream
    # quota and corrupting schedule state.
    with _PATROL_TRIGGER_LOCK:
        if _patrol_probe_schedule.get("running"):
            return _patrol_schedule_snapshot()
        _patrol_probe_schedule["running"] = True

    def _bg():
        try:
            _patrol_health_check_round(manual=True)
        except Exception:
            # Ensure running is cleared if the round itself failed to reach
            # its own finally/except (defensive — the round already handles
            # this, but a bare exception before its try-block would strand it).
            with _PATROL_TRIGGER_LOCK:
                _patrol_probe_schedule["running"] = False

    threading.Thread(target=_bg, name="patrol-manual-trigger", daemon=True).start()
    return _patrol_schedule_snapshot()


def _patrol_schedule_snapshot() -> dict:
    """Return a JSON-safe snapshot of the patrol schedule state."""
    now = time.time()
    next_at = float(_patrol_probe_schedule.get("next_run_at") or 0.0)
    return {
        "running": bool(_patrol_probe_schedule.get("running")),
        "enabled": _health_monitor_cfg().get("patrol_check_enabled", True),
        "last_run_at": float(_patrol_probe_schedule.get("last_run_at") or 0.0),
        "last_run_ago_s": round(now - float(_patrol_probe_schedule.get("last_run_at") or 0.0), 1) if _patrol_probe_schedule.get("last_run_at") else 0.0,
        "last_run_duration_s": float(_patrol_probe_schedule.get("last_run_duration_s") or 0.0),
        "last_result": str(_patrol_probe_schedule.get("last_result") or ""),
        "last_summary": str(_patrol_probe_schedule.get("last_summary") or ""),
        "manual_trigger": bool(_patrol_probe_schedule.get("manual_trigger")),
        "next_run_at": next_at,
        "next_run_in_s": max(0, int(next_at - now)) if next_at > 0 else 0,
        "interval_s": float(_patrol_probe_schedule.get("interval_s") or 0.0),
        # Resume position for a round cut short by real traffic; None when
        # the last sweep completed. Surfaced so the dashboard can explain
        # why some providers have not been swept yet.
        "cursor": _patrol_probe_schedule.get("cursor") if isinstance(_patrol_probe_schedule.get("cursor"), dict) else None,
    }


ROUTER = UpstreamRouter(CONFIG)
UPSTREAM_CLIENT = OpenAIUpstreamClient(CONFIG)
OBSERVABILITY = ProxyObservability(CONFIG)
AUDIT = AdminAuditStore(CONFIG)
CLIENT_KEYS = ClientKeyStore(CONFIG)

# Per-request client-key context for usage accounting and model-scope
# filtering. Set at auth time in the handler thread; read by the observability
# usage listener at request end and by GET /v1/models before responding.
_client_key_tls = threading.local()


def _client_key_models_scope():
    """Model scope of the client key authenticated for this request.

    The admin-key bypass and the open (no-key) mode leave no TLS context, so
    they keep receiving the full catalog.
    """
    ctx = getattr(_client_key_tls, "ctx", None)
    return (ctx or {}).get("models") or "*"


def _client_key_allowed_providers(model):
    """Provider restriction for the authenticated key and this client model id.

    ``None`` means unrestricted. A scoped allowlist entry (``'alpha:gpt-5'``)
    pins the model to that provider; the router then skips every other
    provider instead of failing over to it. Uses the same raw ``req.model``
    as :meth:`ClientKeyStore.check_access`, never the resolved/canonical id.
    """
    ctx = getattr(_client_key_tls, "ctx", None)
    if not ctx:
        return None
    return allowed_providers_for_model(ctx.get("models"), model)


def _client_key_usage_listener(recent_item):
    ctx = getattr(_client_key_tls, "ctx", None)
    if not ctx:
        return
    usage = recent_item.get("usage") or {}
    tokens = int(usage.get("total_tokens") or 0)
    if tokens <= 0:
        tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    status = int(recent_item.get("status_code") or 0)
    try:
        CLIENT_KEYS.add_usage(
            int(ctx.get("id") or 0),
            tokens,
            float(recent_item.get("cost_usd") or 0.0),
            status < 400,
        )
    except Exception:
        # Quota accounting must never break the response path.
        pass


OBSERVABILITY.add_usage_listener(_client_key_usage_listener)


def _client_key_observability_ctx() -> dict:
    """Snapshot the per-request client-key context for observability.

    Returns the flat field names the request record persists, so a request
    made with a client key stays attributable (name + masked preview) in the
    history store even after the key is later renamed or deleted.
    """
    ctx = getattr(_client_key_tls, "ctx", None)
    if not ctx:
        return {}
    return {
        "client_key_id": max(0, int(ctx.get("id") or 0)),
        "client_key_name": str(ctx.get("name") or "")[:80],
        "client_key_masked": str(ctx.get("masked") or "")[:64],
    }


def _apply_model_mapping_migrations(provider, migrations):
    """Persist drift migrations (0731 -> 0921) through the config manager,
    audit them, and rebuild the runtime so routing picks up the new raw id."""
    if not migrations:
        return
    CONFIG_MANAGER = globals().get("CONFIG_MANAGER")
    if CONFIG_MANAGER is None:
        return
    for canonical, old_raw, new_raw in migrations:
        try:
            CONFIG_MANAGER.update_provider_model_mapping(
                provider,
                model=canonical,
                raw_model=new_raw,
                old_model=canonical,
            )
            # Keep per-key whitelists in sync: any key whose models map value
            # pointed at the old raw follows to the new raw.
            keys = ((CONFIG_MANAGER.config.get("providers") or {}).get(provider) or {}).get("keys") or []
            for index, entry in enumerate(keys):
                if not isinstance(entry, dict):
                    continue
                models = entry.get("models")
                if not isinstance(models, dict):
                    continue
                changed = False
                for key_name, value in list(models.items()):
                    if str(value or "").strip() == old_raw or str(value or "").strip() == f"v:{old_raw}":
                        models[key_name] = new_raw
                        changed = True
                if changed:
                    CONFIG_MANAGER.update_key(provider, index, {"models": models})
            _apply_runtime_config(CONFIG_MANAGER.config)
            model_registry.bump_models_version()
            AUDIT.record(
                "model_mapping_auto_migrated",
                target=f"{provider}/models/{canonical}",
                detail={"provider": provider, "model": canonical, "old_raw": old_raw, "new_raw": new_raw},
            )
            print(
                f"[model-registry] auto-migrated mapping {provider}: {canonical} -> "
                f"{old_raw} => {new_raw} (upstream id changed)",
                flush=True,
            )
        except Exception as exc:
            print(
                f"[model-registry] migration failed for {provider}/{canonical}: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )


model_registry.model_mapping_migration_hook = _apply_model_mapping_migrations
CONVERSION_DIAGNOSTICS = ConversionDiagnosticStore(CONFIG)


class RuntimeContext:
    """Immutable snapshot of the live runtime objects.

    Config hot-swap reassigns the single module global RUNTIME to a freshly
    built RuntimeContext in one atomic step, so a request thread that captures
    RUNTIME once sees a consistent (config, router, client, observability,
    audit) set instead of a torn mix during reload.

    Fields are intentionally not frozen: the bundle object identity is what
    matters; mutations happen by swapping the whole RUNTIME reference, not by
    editing fields in place.
    """

    __slots__ = ("config", "router", "upstream_client", "observability", "audit")

    def __init__(self, config, router, upstream_client, observability, audit):
        self.config = config
        self.router = router
        self.upstream_client = upstream_client
        self.observability = observability
        self.audit = audit


RUNTIME = RuntimeContext(CONFIG, ROUTER, UPSTREAM_CLIENT, OBSERVABILITY, AUDIT)


# Model mapping (client model -> canonical model)
DISABLE_MAP = bool((CONFIG.get("models") or {}).get("disable_client_model_map", False))
MODEL_MAP = (CONFIG.get("models") or {}).get("client_model_map") or {}


def _refresh_model_mapping_globals() -> None:
    global DISABLE_MAP, MODEL_MAP
    DISABLE_MAP = bool((CONFIG.get("models") or {}).get("disable_client_model_map", False))
    MODEL_MAP = (CONFIG.get("models") or {}).get("client_model_map") or {}


def _apply_runtime_config(
    new_config: dict,
    *,
    persist_state: bool = True,
    defer_state_save: bool = False,
) -> None:
    global CONFIG, ROUTER, UPSTREAM_CLIENT, OBSERVABILITY, AUDIT, CONVERSION_DIAGNOSTICS, RUNTIME
    with _RUNTIME_CONFIG_APPLY_LOCK:
        old_router = ROUTER
        old_obs = OBSERVABILITY
        old_audit = AUDIT
        old_upstream_client = UPSTREAM_CLIENT
        old_conversion_diagnostics = CONVERSION_DIAGNOSTICS
        old_caps = dict(((CONFIG.get("models") or {}).get("provider_model_capabilities") or {})) if CONFIG else {}
        old_key_caps = dict(((CONFIG.get("models") or {}).get("provider_key_model_capabilities") or {})) if CONFIG else {}
        new_config = apply_env_overlays(new_config)
        # Preserve provider model capabilities across runtime config reloads.
        # Capability entries are replaced atomically per provider on discovery
        # rather than mutated in place, so a shallow dict copy avoids deep-copying
        # >1 MB of nested capability dicts on every admin save.
        if old_caps:
            providers_cfg = new_config.get("providers") or {}
            models_cfg = new_config.setdefault("models", {})
            caps = models_cfg.setdefault("provider_model_capabilities", {})
            for prov, entry in list(old_caps.items()):
                if prov in providers_cfg and isinstance(entry, dict):
                    caps[prov] = dict(entry)
        if old_key_caps:
            providers_cfg = new_config.get("providers") or {}
            models_cfg = new_config.setdefault("models", {})
            key_caps = models_cfg.setdefault("provider_key_model_capabilities", {})
            for prov, entries in list(old_key_caps.items()):
                if prov not in providers_cfg or not isinstance(entries, dict):
                    continue
                current_hints = {
                    key_fingerprint(entry)
                    for entry in ((providers_cfg.get(prov) or {}).get("keys") or [])
                    if key_fingerprint(entry)
                }
                retained = {
                    hint: dict(entry)
                    for hint, entry in entries.items()
                    if hint in current_hints and isinstance(entry, dict)
                }
                # Always overwrite: when every key was replaced, `retained` is empty
                # and the merged snapshot would otherwise keep the previous
                # provider's dead fingerprints alive in the live config.
                if retained:
                    key_caps[prov] = retained
                else:
                    key_caps.pop(prov, None)
        model_registry.clear_cache()
        new_router = UpstreamRouter(new_config)
        if old_router is not None:
            new_router.migrate_state_from(old_router)
        model_registry.rebuild_models_union_snapshot(new_config, new_router)
        new_routing = new_config.get("routing") or {}
        old_routing = (CONFIG.get("routing") or {}) if CONFIG else {}
        new_transport = (
            bool(new_routing.get("verify_ssl", True)),
            new_routing.get("connect_timeout_s", 15),
            new_routing.get("pool_maxsize"),
            (new_config.get("server") or {}).get("max_workers", 20),
        )
        old_transport = (
            bool(old_routing.get("verify_ssl", True)),
            old_routing.get("connect_timeout_s", 15),
            old_routing.get("pool_maxsize"),
            (CONFIG.get("server") or {}).get("max_workers", 20) if CONFIG else None,
        )
        if (
            old_upstream_client is not None
            and isinstance(OpenAIUpstreamClient, type)
            and type(old_upstream_client) is OpenAIUpstreamClient
            and new_transport == old_transport
        ):
            old_upstream_client.config = new_config
            new_upstream_client = old_upstream_client
        else:
            new_upstream_client = OpenAIUpstreamClient(new_config)
        new_observability = ProxyObservability(new_config, restore_history=old_obs is None)
        if old_obs is not None:
            new_observability.migrate_counters_from(old_obs)
        # Audit tail and conversion-diagnostics counters are handed over from the
        # previous instances instead of being re-read from disk. On a hot-swap the
        # old objects already hold that state in memory, so re-scanning the audit
        # JSONL tail and line-counting every retained diagnostics file (up to
        # retained_files x max_file_bytes) would be wasted I/O on every admin save.
        new_audit = AdminAuditStore(new_config, load_tail=old_audit is None)
        if old_audit is not None:
            new_audit.migrate_state_from(old_audit)
        new_conversion_diagnostics = ConversionDiagnosticStore(new_config, load_existing=old_conversion_diagnostics is None)
        if old_conversion_diagnostics is not None:
            new_conversion_diagnostics.migrate_state_from(old_conversion_diagnostics)

        # Atomic swap: a single STORE_GLOBAL on RUNTIME is the linearization point.
        # Every reader that captured RUNTIME before this line keeps the old set;
        # every reader after sees the new set. The legacy module globals below are
        # refreshed for backwards compatibility only and are not relied on for
        # request-thread consistency.
        new_runtime = RuntimeContext(new_config, new_router, new_upstream_client, new_observability, new_audit)
        RUNTIME = new_runtime
        CONFIG = new_config
        configure_responses_session_store(new_config)
        configure_google_signature_store(new_config)
        ROUTER = new_router
        UPSTREAM_CLIENT = new_upstream_client
        OBSERVABILITY = new_observability
        AUDIT = new_audit
        CONVERSION_DIAGNOSTICS = new_conversion_diagnostics
        _refresh_model_mapping_globals()
        with _JSON_RESPONSE_CACHE_LOCK:
            _JSON_RESPONSE_CACHE.clear()
        # After a config reload, re-scan providers through the discovery queue so
        # newly added providers get discovered and removed ones are dropped. The
        # queue's per-provider TTL/retry cadence prevents a reload storm.
        if MODEL_DISCOVERY_QUEUE is not None:
            MODEL_DISCOVERY_QUEUE.enqueue_all(force=False)
        if persist_state:
            if defer_state_save:
                _schedule_save_router_state(delay_s=1.5)
            else:
                _save_router_state()

    # Deferred cleanup of the old upstream client. We must NOT close it
    # synchronously because in-flight requests may still be using the old
    # RuntimeContext (which holds old_upstream_client). Stream requests can
    # last minutes; closing the pool immediately would break their sockets.
    # A delayed close (driven by the configured read timeout) gives all
    # in-flight requests time to finish naturally.
    if old_upstream_client is not None and old_upstream_client is not new_upstream_client:
        _close_fn = getattr(old_upstream_client, "close", None)
        if callable(_close_fn):
            _retire_delay = max(
                int((new_config.get("routing") or {}).get("read_timeout_s", 120)) * 3,
                300,
            )
            _timer = threading.Timer(_retire_delay, _close_fn)
            _timer.daemon = True
            _timer.start()
    if old_conversion_diagnostics is not None and old_conversion_diagnostics is not new_conversion_diagnostics:
        _timer = threading.Timer(5.0, old_conversion_diagnostics.close)
        _timer.daemon = True
        _timer.start()


def _request_runtime() -> "RuntimeContext":
    """Return a consistent runtime snapshot for one request/operation.

    In production the legacy module globals are always kept in sync with the
    RUNTIME bundle (see _apply_runtime_config), so the identity check matches
    and we return the cached bundle -- a single atomic snapshot taken at swap
    time. Request threads that capture this once see a consistent
    (config, router, client, observability, audit) set.

    In tests the legacy globals are frequently patched directly
    (patch.object(sse2json, "ROUTER", ...)). When that happens the identity
    check fails and we rebuild a fresh bundle from the (patched) globals, so
    request handlers still observe the fake objects the test installed.
    """
    if (
        RUNTIME.config is CONFIG
        and RUNTIME.router is ROUTER
        and RUNTIME.upstream_client is UPSTREAM_CLIENT
        and RUNTIME.observability is OBSERVABILITY
        and RUNTIME.audit is AUDIT
    ):
        return RUNTIME
    return RuntimeContext(CONFIG, ROUTER, UPSTREAM_CLIENT, OBSERVABILITY, AUDIT)


# ---------------------------------------------------------------------------
# Thread-local request runtime
# ---------------------------------------------------------------------------
# Request handlers capture a RuntimeContext snapshot at entry and set it here
# so that module-level helper functions (_record_*, compat retry, etc.) can
# access the same consistent (config, router, client, observability) set
# instead of reading the module globals which may have been swapped by a
# concurrent _apply_runtime_config() hot-reload.
_request_rt = threading.local()


def _set_request_rt(rt: "RuntimeContext") -> None:
    """Bind a RuntimeContext to the current thread for the duration of a request."""
    _request_rt.ctx = rt


def _clear_request_rt() -> None:
    """Clear the thread-local runtime after the request finishes."""
    _request_rt.ctx = None


def _current_rt() -> "RuntimeContext":
    """Return the thread-local runtime if set, otherwise fall back to _request_runtime()."""
    rt = getattr(_request_rt, "ctx", None)
    if rt is not None:
        return rt
    return _request_runtime()


def resolve_model(name, config=None):
    """Resolve the client-facing model to the canonical model.
    
    Uses provided config to avoid race conditions during hot-swaps.
    Falls back to global CONFIG if no config provided (for backwards compatibility).
    """
    # Use provided config to avoid race conditions during hot-swaps.
    # When config is passed (from request handlers), read model_map and
    # disable_map directly from it so the mapping is consistent with the
    # runtime snapshot. When no config is passed (tests, admin paths),
    # fall back to the global MODEL_MAP / DISABLE_MAP which are kept in
    # sync with CONFIG by _refresh_model_mapping_globals().
    if config is not None:
        cfg = config
        models_cfg = cfg.get("models") or {}
        disable_map = bool(models_cfg.get("disable_client_model_map", False))
        model_map = models_cfg.get("client_model_map") or {}
    else:
        cfg = CONFIG
        disable_map = DISABLE_MAP
        model_map = MODEL_MAP
    
    if model_registry.is_group_alias(cfg, name):
        return name
    if disable_map:
        return name  # Pass through, no mapping
    canonical = model_map.get(name)
    if not canonical:
        # If no explicit client map exists, accept discovered union model aliases.
        try:
            models_source = str((cfg.get("models") or {}).get("models_source", "first_healthy_provider"))
            union_model_ids = model_registry.union_model_ids()
            if models_source == "union" and union_model_ids:
                _best, cands = model_registry.normalize_model_id("", name or "")
                for c in cands:
                    if c in union_model_ids:
                        return c
        except Exception:
            pass
        if _should_log_each_request():
            print(f"[proxy] model pass-through: {name}", flush=True)
        return name or ""
    # Reconcile mapped canonical models against discovered union model aliases.
    try:
        models_source = str((cfg.get("models") or {}).get("models_source", "first_healthy_provider"))
        union_model_ids = model_registry.union_model_ids()
        if models_source == "union" and union_model_ids:
            if canonical in union_model_ids:
                return canonical
            _best, cands = model_registry.normalize_model_id("", canonical or "")
            for c in cands:
                if c in union_model_ids:
                    return c
    except Exception:
        pass
    return canonical


def fetch_upstream_models():
    return model_registry.fetch_upstream_models(CONFIG, ROUTER, UPSTREAM_CLIENT, format_provider=_hprov)


def fetch_provider_models(provider: str):
    return model_registry.fetch_upstream_models(CONFIG, ROUTER, UPSTREAM_CLIENT, format_provider=_hprov, only_provider=provider)


def _provider_model_refresh_signature(config: dict, provider: str) -> str:
    pcfg = ((config.get("providers") or {}).get(provider) or {})
    payload = {
        "base_url": pcfg.get("base_url") or "",
        "models_path": pcfg.get("models_path") or ("/v1beta/models" if model_registry.is_google_native_provider(pcfg) else "/v1/models"),
        "keys": [
            {
                "value": key_value(entry),
                "proxy": key_proxy(entry),
            }
            for entry in (pcfg.get("keys") or [])
        ],
        "proxy": pcfg.get("proxy") or {},
        "headers": pcfg.get("headers") or {},
        "user_agent": pcfg.get("user_agent") or "",
    }
    return json.dumps(payload, sort_keys=True, default=str)


def _merge_provider_model_capability_from(source_config: dict, provider: str) -> bool:
    source_caps = ((source_config.get("models") or {}).get("provider_model_capabilities") or {})
    entry = source_caps.get(provider) if isinstance(source_caps, dict) else None
    if not isinstance(entry, dict):
        return False
    if provider not in (CONFIG.get("providers") or {}):
        return False
    if source_config is not CONFIG:
        if _provider_model_refresh_signature(source_config, provider) != _provider_model_refresh_signature(CONFIG, provider):
            return False

    for target in (CONFIG, CONFIG_MANAGER.config):
        providers_cfg = target.get("providers") or {}
        if provider not in providers_cfg:
            continue
        # Use the thread-safe store_capability() to avoid the
        # "dictionary changed size during iteration" race that occurs when
        # an unsynchronized caps[provider] = ... runs concurrently with
        # readers iterating caps.items().
        model_registry.store_capability(target, provider, entry)
        models_cfg = target.setdefault("models", {})
        source_key_caps = ((source_config.get("models") or {}).get("provider_key_model_capabilities") or {})
        provider_key_caps = source_key_caps.get(provider) if isinstance(source_key_caps, dict) else None
        if isinstance(provider_key_caps, dict):
            target_key_caps = models_cfg.setdefault("provider_key_model_capabilities", {})
            target_key_caps[provider] = copy.deepcopy(provider_key_caps)
    model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
    model_registry.bump_models_version()
    return True


def _probe_error_type(status: int) -> str:
    if status in (401, 403):
        return "key_invalid"
    if status == 429:
        return "rate_limited"
    if status == 402:
        return "quota_or_balance"
    if status >= 500:
        return "server_error"
    if 400 <= status < 500:
        return "client_error"
    return "unknown"


def _provider_supports_model(provider: str, model: str, config: dict) -> bool:
    """Check whether *provider* currently has *model* in its configured model
    lists (manual map, discovered capabilities, static_models, or routes)
    AND the model is not disabled for this provider.

    Used by _pick_probe_model_with_source to validate that a model returned
    by latest_successful_model_for_provider is still recognised by the
    provider's current configuration.  Without this check, a stale model
    name from a previous config (or a custom test model that no real provider
    recognises) would cause the probe to fail with HTTP 404.

    Also checks provider_model_disabled — a model may be listed in the config
    but explicitly disabled (e.g. via the dashboard toggle).  Such models
    must not be selected for probing.
    """
    if not model or not provider:
        return False
    model = str(model).strip()
    lower_model = model.lower()
    models_cfg = config.get("models") or {}

    # 1. provider_model_map (manual configuration)
    #    Keys are client model names; values are upstream provider model names.
    #    Check both sides since latest_successful_model_for_provider may
    #    return either form.
    manual_map = (models_cfg.get("provider_model_map") or {}).get(provider) or {}
    if isinstance(manual_map, dict):
        if model in manual_map or lower_model in manual_map:
            caps = (models_cfg.get("provider_model_capabilities") or {}).get(provider) or {}
            canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
            return not model_registry.provider_model_request_disabled(
                config, provider, model, canonical_map
            )
        for v in manual_map.values():
            if str(v or "").strip() == model:
                for k, val in manual_map.items():
                    if str(val or "").strip() == model and not model_registry.provider_model_disabled(config, provider, model):
                        return True
                return False

    # 2. Discovered capabilities canonical_map
    #    Keys are client-facing model names; values are upstream provider
    #    model names.  latest_successful_model_for_provider returns the
    #    provider-side name (a value), so we must check both sides.
    caps = (models_cfg.get("provider_model_capabilities") or {}).get(provider) or {}
    if isinstance(caps, dict):
        canonical_map = caps.get("canonical_map") or {}
        if model_registry.provider_model_id_disabled(
            config, provider, model, canonical_map
        ):
            return False
        if model in canonical_map or lower_model in canonical_map:
            return True
        for v in canonical_map.values():
            if str(v or "").strip() == model:
                # Check that at least one canonical key mapping to this
                # upstream model is not disabled.
                for k, val in canonical_map.items():
                    if str(val or "").strip() == model and not model_registry.provider_model_disabled(config, provider, str(k)):
                        return True
                return False

    if model_registry.provider_model_disabled(config, provider, model):
        return False

    # 3. static_models
    for mid in model_registry.provider_static_models(config, provider):
        if mid == model:
            return True

    # 4. Routes that include this provider
    routes = models_cfg.get("routes") or {}
    if isinstance(routes, dict):
        for route_model, route in routes.items():
            if route is None:
                continue
            providers = (route or {}).get("providers") if isinstance(route, dict) else []
            for item in providers or []:
                name = item if isinstance(item, str) else (item or {}).get("name")
                if str(name or "") == provider and str(route_model or "").strip() == model:
                    return True

    return False


def _pick_probe_model_with_source(provider: str, observability=None, config=None) -> tuple[Optional[str], str]:
    """Pick a discovered canonical model for provider key probing.

    *config* should be the runtime snapshot (``rt.config``) to ensure the
    probe sees a consistent view during config hot-swap.  Falls back to the
    module-level ``CONFIG`` for callers that are not inside a request/
    probe context (e.g. the manual key-test endpoint).

    Model selection priority:
    1. ``recent_success`` — the upstream model from the most recent successful
       request on THIS provider, BUT only if the provider's current config
       still recognises that model (validated via _provider_supports_model).
       This prevents 404s when the model name is stale (e.g. from a previous
       config) or is a custom test name that no real provider supports.
    2. ``capability`` — first model from the provider's discovered canonical_map.
    3. ``manual_map`` — first model from provider_model_map config.
    4. ``static`` — first entry from the provider's static_models list.
    5. ``route`` / ``route_fallback`` — model from routing config.
    """
    cfg = config if config is not None else CONFIG
    if observability is not None:
        try:
            recent_model = observability.latest_successful_model_for_provider(provider)
        except Exception:
            recent_model = None
        if recent_model and _provider_supports_model(provider, recent_model, cfg):
            return str(recent_model), "recent_success"
    caps = ((cfg.get("models") or {}).get("provider_model_capabilities") or {}).get(provider) or {}
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else None
    if isinstance(canonical_map, dict) and canonical_map:
        for mid in canonical_map.keys():
            mid_str = str(mid)
            if not model_registry.provider_model_id_disabled(
                cfg, provider, mid_str, canonical_map
            ):
                return mid_str, "capability"
    manual_map = ((cfg.get("models") or {}).get("provider_model_map") or {}).get(provider) or {}
    if isinstance(manual_map, dict) and manual_map:
        for mid in manual_map.keys():
            mid_str = str(mid)
            if not model_registry.provider_model_request_disabled(
                cfg, provider, mid_str, canonical_map
            ):
                return mid_str, "manual_map"
    for mid in model_registry.provider_static_models(cfg, provider):
        if not model_registry.provider_model_disabled(cfg, provider, mid):
            return mid, "static"
    routes = ((cfg.get("models") or {}).get("routes") or {})
    if isinstance(routes, dict):
        for model, route in routes.items():
            if route is None:
                continue
            providers = (route or {}).get("providers") if isinstance(route, dict) else []
            for item in providers or []:
                name = item if isinstance(item, str) else (item or {}).get("name")
                if str(name or "") == provider and str(model or "").strip():
                    if not model_registry.provider_model_request_disabled(
                        cfg, provider, str(model), canonical_map
                    ):
                        return str(model), "route"
        for model, route in routes.items():
            if route is not None and str(model or "").strip():
                if not model_registry.provider_model_request_disabled(
                    cfg, provider, str(model), canonical_map
                ):
                    return str(model), "route_fallback"
    return None, ""


def _pick_probe_model(provider: str, observability=None, config=None) -> Optional[str]:
    model, _source = _pick_probe_model_with_source(provider, observability=observability, config=config)
    return model


def _request_filter_payload(value) -> dict:
    allowed = {
        "status",
        "client_format",
        "endpoint",
        "model",
        "status_code",
        "provider",
        "upstream_format",
        "error_type",
        "failure_reason",
        "reason",
        "http_status",
    }
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in allowed:
        text = str(value.get(key) or "").strip()
        if text:
            out[key] = text
    return out


def probe_provider_key(provider: str, key_index: int, model: str = "") -> dict:
    """Send a minimal request with one provider key to verify availability.

    Concurrent dashboard clicks for the same provider/key/model share one
    upstream probe so the request history does not fill with duplicate tests.
    """
    probe_key = (str(provider), int(key_index), str(model or "").strip())
    with _KEY_PROBE_LOCK:
        future = _KEY_PROBE_INFLIGHT.get(probe_key)
        if future is None:
            future = concurrent.futures.Future()
            _KEY_PROBE_INFLIGHT[probe_key] = future
            owner = True
        else:
            owner = False

    if not owner:
        try:
            result = future.result(timeout=20)
            copied = copy.deepcopy(result)
            copied["deduped"] = True
            return copied
        except Exception as e:
            return {"ok": False, "error_type": "probe_inflight_error", "error": _sanitize_diagnostic_text(e, 200)}

    try:
        result = PROBE_COORDINATOR.run_manual(
            ("manual", str(provider), int(key_index), str(model or "")),
            lambda: _probe_provider_key_once(provider, key_index, model=model),
        )
        future.set_result(copy.deepcopy(result))
        return result
    except Exception as e:
        future.set_exception(e)
        raise
    finally:
        with _KEY_PROBE_LOCK:
            if _KEY_PROBE_INFLIGHT.get(probe_key) is future:
                _KEY_PROBE_INFLIGHT.pop(probe_key, None)


def _probe_provider_key_once(provider: str, key_index: int, model: str = "") -> dict:
    """Send a minimal request with one provider key to verify availability."""
    rt = _request_runtime()
    cfg = rt.config
    router = rt.router
    upstream_client = rt.upstream_client
    observability = rt.observability

    pcfg = (cfg.get("providers") or {}).get(provider)
    if not isinstance(pcfg, dict):
        return {"ok": False, "error_type": "unknown", "error": f"unknown provider: {provider}"}
    keys = pcfg.get("keys") or []
    if not (0 <= key_index < len(keys)):
        return {"ok": False, "error_type": "unknown", "error": f"unknown key: {provider}/{key_index}"}

    canonical_model = str(model or "").strip() or _pick_probe_model(provider)
    if not canonical_model:
        try:
            model_registry.models_from_capabilities(cfg, router)
        except Exception:
            pass
        canonical_model = _pick_probe_model(provider)
    if not canonical_model:
        return {"ok": False, "error_type": "no_model", "error": "no models available to probe"}

    # Reject models that are explicitly disabled for this provider —
    # sending a probe with a disabled model wastes an upstream request
    # and always fails with 404.
    caps = ((cfg.get("models") or {}).get("provider_model_capabilities") or {}).get(provider) or {}
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
    if model_registry.provider_model_request_disabled(
        cfg, provider, canonical_model, canonical_map
    ):
        return {"ok": False, "error_type": "model_disabled", "error": f"model '{canonical_model}' is disabled for provider '{provider}'"}

    fmt = router._first_supported_format(
        provider, ["chat_completions", "responses", "anthropic_messages", GOOGLE]
    )
    if not fmt:
        return {"ok": False, "error_type": "no_format", "error": "no enabled upstream format"}

    raw_key = key_value(keys[key_index])
    # Probe with the raw id THIS key's own catalog maps the canonical to —
    # keys of one provider can carry different catalogs/model maps, and the
    # provider-level resolution prefers the first key's raw.
    key_provider_model = model_registry.resolve_key_provider_model(
        cfg, provider, key_index, canonical_model
    )
    url, headers, provider_model, proxy_url = router._build_attempt_details(
        provider,
        canonical_model,
        raw_key,
        key_index=key_index,
        upstream_format=fmt,
        provider_model=key_provider_model or None,
    )

    request_id = f"probe-{provider}-k{key_index}-{uuid.uuid4().hex[:8]}"
    observability.record_request_start(
        request_id,
        client_format="admin_probe",
        endpoint="key_test",
        model=canonical_model,
        stream=False,
        path=f"/-/admin/providers/{provider}/keys/{key_index}/test",
    )
    from router import Attempt as _Attempt
    probe_attempt = _Attempt(
        request_id=request_id,
        attempt_no=1,
        provider=provider,
        key_index=key_index,
        key=raw_key,
        url=url,
        headers=headers,
        provider_model=provider_model,
        upstream_format=fmt,
        proxy_url=proxy_url,
        canonical_model=canonical_model,
        compatibility_profile="health_probe",
    )
    try:
        payload = _build_probe_payload(provider_model, stream=False, fmt=fmt, attempt=probe_attempt)
    except Exception as e:
        return {"ok": False, "error_type": "unknown", "error": _sanitize_diagnostic_text(e, 200)}
    actual_user_agent = str(headers.get("User-Agent") or headers.get("user-agent") or "")

    try:
        _resp, latency_ms = upstream_client.request_json_with_timing(
            url, headers, payload, proxy_url=proxy_url, remaining_timeout_s=15
        )
        observability.record_first_byte(request_id, latency_ms)
        observability.record_attempt(request_id, probe_attempt, outcome="success", first_byte_ms=latency_ms)
        observability.record_request_end(request_id, status_code=200)
        return {"ok": True, "model": canonical_model, "requested_model": canonical_model, "upstream_model": provider_model, "format": fmt, "latency_ms": latency_ms, "user_agent": actual_user_agent}
    except HTTPError as e:
        status = int(getattr(e, "code", 0) or 0)
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        error_type = _probe_error_type(status)
        observability.record_attempt(
            request_id, probe_attempt,
            outcome="failed",
            error_type=error_type,
            http_status=status,
            upstream_error_summary=err_body,
        )
        observability.record_request_end(request_id, status_code=status, error=err_body)
        return {
            "ok": False,
            "http_status": status,
            "error_type": error_type,
            "model": canonical_model,
            "requested_model": canonical_model,
            "upstream_model": provider_model,
            "format": fmt,
            "user_agent": actual_user_agent,
        }
    except (URLError, socket.timeout) as e:
        msg = _sanitize_diagnostic_text(e, 200)
        observability.record_attempt(
            request_id, probe_attempt,
            outcome="failed",
            error_type="network_error",
            upstream_error_summary=msg,
        )
        observability.record_request_end(request_id, status_code=0, error=msg)
        return {
            "ok": False,
            "error_type": "network_error",
            "error": msg,
            "model": canonical_model,
            "requested_model": canonical_model,
            "upstream_model": provider_model,
            "format": fmt,
            "user_agent": actual_user_agent,
        }
    except Exception as e:
        msg = _sanitize_diagnostic_text(e, 200)
        observability.record_attempt(
            request_id, probe_attempt,
            outcome="failed",
            error_type="unknown",
            upstream_error_summary=msg,
        )
        observability.record_request_end(request_id, status_code=0, error=msg)
        return {
            "ok": False,
            "error_type": "unknown",
            "error": msg,
            "model": canonical_model,
            "requested_model": canonical_model,
            "upstream_model": provider_model,
            "format": fmt,
            "user_agent": actual_user_agent,
        }


def _mark_provider_models_pending(provider: str) -> None:
    """Flag a provider's capability snapshot as refreshing.

    The background discovery thread overwrites this with status "ok" or "error"
    when it finishes. Until then the dashboard can show a "refreshing" state
    instead of an empty models list. Existing models/canonical_map are preserved
    so a failed refresh still surfaces the last known list rather than nothing.
    """
    if not provider:
        return
    caps = (CONFIG.get("models") or {}).setdefault("provider_model_capabilities", {})
    existing = caps.get(provider) if isinstance(caps.get(provider), dict) else {}
    caps[provider] = {
        "status": "pending",
        "fetched_at": int(time.time()),
        "models": list(existing.get("models") or []),
        "canonical_map": dict(existing.get("canonical_map") or {}),
        "formats": list(existing.get("formats") or []),
        "config_signature": model_registry.provider_config_signature(CONFIG, provider),
    }
    if existing.get("error"):
        caps[provider]["error"] = str(existing.get("error"))[:500]
    model_registry.bump_models_version()


def _refresh_models_after_config_change(provider: Optional[str] = None, *, force: bool = False) -> None:
    """Refresh only the affected provider after config changes.

    Client /v1/models is served from saved capabilities/config; discovery I/O is
    limited to startup, manual refresh, and provider-level changes.
    """
    if not force:
        # The caller already published the new config through
        # _apply_runtime_config(), which clears derived caches and rebuilds the
        # local union snapshot. No upstream discovery or second rebuild is
        # needed for routing-only/static metadata changes.
        return

    models_source = str((CONFIG.get("models") or {}).get("models_source", "first_healthy_provider"))
    if models_source not in ("union", "first_healthy_provider"):
        model_registry.clear_cache(provider)
        model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
        return

    if not provider:
        model_registry.clear_cache()
        model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
        return

    if provider not in (CONFIG.get("providers") or {}):
        model_registry.clear_cache(provider)
        model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
        return

    pcfg = ((CONFIG.get("providers") or {}).get(provider) or {})
    if not pcfg.get("enabled", True):
        model_registry.clear_cache(provider)
        model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
        return

    model_registry.clear_cache(provider)
    _mark_provider_models_pending(provider)
    model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
    # Route through the background discovery queue when available: it caches ok
    # snapshots (so an unchanged provider is not re-fetched), retries failures
    # on a slow cadence, and runs in its own thread (never the request worker
    # pool). Fall back to the legacy per-call thread only if the queue is not
    # running yet (e.g. very early startup).
    if MODEL_DISCOVERY_QUEUE is not None:
        MODEL_DISCOVERY_QUEUE.enqueue(provider, force=True)
        return
    config_ref = CONFIG
    router_ref = ROUTER
    upstream_client_ref = UPSTREAM_CLIENT

    def _bg_refresh_provider():
        try:
            model_registry.fetch_upstream_models(
                config_ref,
                router_ref,
                upstream_client_ref,
                format_provider=_hprov,
                only_provider=provider,
            )
            if _merge_provider_model_capability_from(config_ref, provider):
                _save_router_state()
        except Exception as e:
            print(
                f"[proxy] provider model refresh after config change failed ({_hprov(provider)}): {_sanitize_diagnostic_text(e, 200)}",
                flush=True,
            )

    threading.Thread(target=_bg_refresh_provider, name=f"model-refresh-{provider}", daemon=True).start()


# ---------------------------------------------------------------------------
# Background model discovery queue
# ---------------------------------------------------------------------------
# Replaces the previous "one-shot union fetch at startup with an 8s timeout".
# A single daemon worker pulls providers from a queue and discovers their
# models sequentially, caching ok snapshots for a TTL and retrying
# missing/failed providers on a slow cadence. This runs in its own thread and
# never touches the request-forwarding worker pool, so it cannot block or slow
# down real traffic. Providers that were unreachable at startup (slow /v1/models,
# proxy required) get discovered automatically once they come back, without the
# user having to click "Refresh models" for each one.
def _enabled_provider_names() -> list:
    rt = _request_runtime()
    providers = rt.config.get("providers") or {}
    return [str(name) for name, pcfg in providers.items() if (pcfg or {}).get("enabled", True)]


def _provider_capability_snapshot(provider: str):
    rt = _request_runtime()
    caps = ((rt.config.get("models") or {}).get("provider_model_capabilities") or {})
    entry = caps.get(provider)
    if isinstance(entry, dict):
        current_sig = model_registry.provider_config_signature(rt.config, provider)
        if entry.get("config_signature") != current_sig:
            stale = dict(entry)
            stale["status"] = "stale"
            stale["fetched_at"] = 0
            return stale
    return entry


def _discovery_fetch_provider(provider: str) -> None:
    """Fetch one provider's models inside the discovery worker thread.

    Uses _request_runtime() to capture a consistent (config, router,
    upstream_client) snapshot so that a concurrent _apply_runtime_config()
    hot-swap cannot produce a torn set of objects from different config
    generations. Exceptions are absorbed by the queue, which schedules a retry.
    """
    rt = _request_runtime()
    config_ref = rt.config
    router_ref = rt.router
    upstream_client_ref = rt.upstream_client
    try:
        _mark_provider_models_pending(provider)
    except Exception:
        pass
    model_registry.fetch_upstream_models(
        config_ref,
        router_ref,
        upstream_client_ref,
        format_provider=_hprov,
        only_provider=provider,
    )
    if _merge_provider_model_capability_from(config_ref, provider):
        _schedule_save_router_state()


MODEL_DISCOVERY_QUEUE: Optional[model_discovery_queue.ModelDiscoveryQueue] = None


def _background_network_busy() -> bool:
    """True while real traffic owns the network: a request is in flight or one
    finished within background.quiet_window_s. Background upstream fetches
    (model discovery, AA pricing, startup summary prefetch) consult this and
    defer; urgent user-triggered fetches bypass it entirely."""
    try:
        return not _request_runtime().observability.background_network_clear()
    except Exception:
        return False


def _background_max_defer_s() -> float:
    try:
        raw = ((CONFIG.get("background") or {}).get("max_defer_s"))
        return max(0.0, float(raw)) if raw is not None else 1800.0
    except (TypeError, ValueError):
        return 1800.0


def _start_model_discovery_queue() -> None:
    global MODEL_DISCOVERY_QUEUE
    models_source = str((CONFIG.get("models") or {}).get("models_source", "first_healthy_provider"))
    if models_source not in ("union", "first_healthy_provider"):
        return
    if MODEL_DISCOVERY_QUEUE is not None:
        MODEL_DISCOVERY_QUEUE.stop()
    MODEL_DISCOVERY_QUEUE = model_discovery_queue.ModelDiscoveryQueue(
        fetch_provider_fn=_discovery_fetch_provider,
        get_snapshot_fn=_provider_capability_snapshot,
        providers_fn=_enabled_provider_names,
        enabled_fn=lambda: True,
        network_busy_fn=_background_network_busy,
        max_defer_s=_background_max_defer_s(),
    )
    MODEL_DISCOVERY_QUEUE.start()


def _default_models():
    return model_registry.default_models()


def _should_log_each_request() -> bool:
    """Whether per-request path logging is enabled.

    Reads the global CONFIG so callers inside do_POST (which shadows CONFIG with
    a local runtime snapshot later in the method) do not hit UnboundLocalError.
    """
    return bool((CONFIG.get("observability") or {}).get("log_provider_on_each_request", False))


def _admin_key() -> str:
    return str((CONFIG.get("server") or {}).get("admin_key") or "").strip()


def _allow_query_admin_key() -> bool:
    """Whether admin auth may be supplied via the ?admin_key= query string.

    Default False: the query string can leak into proxy/gateway access logs and
    browser history. The dashboard always sends the X-Admin-Key header, so it is
    unaffected. Set server.allow_query_admin_key=true to re-enable for bare curl."""
    return bool((CONFIG.get("server") or {}).get("allow_query_admin_key", False))


def _max_request_body_bytes() -> int:
    """Upper bound on the client request body the proxy will buffer.

    Default 32 MiB. 0 or negative disables the limit. Guards against a single
    request declaring a huge Content-Length and exhausting memory under the
    multi-threaded server."""
    try:
        return int((CONFIG.get("server") or {}).get("max_request_body_bytes", 32 * 1024 * 1024))
    except Exception:
        return 32 * 1024 * 1024


def _stream_flush_policy():
    try:
        routing = (_current_rt().config.get("routing") or {})
        interval_ms = int(routing.get("stream_flush_interval_ms", 0))
        flush_bytes = int(routing.get("stream_flush_bytes", 0))
        return interval_ms, flush_bytes
    except Exception:
        return 0, 0


def _config_choice(config: dict, section: str, key: str, default: str, allowed: set) -> str:
    try:
        value = str(((config.get(section) or {}).get(key, default)) or default).strip().lower()
    except Exception:
        return default
    return value if value in allowed else default



def _provider_output_token_field(config: dict, attempt) -> str:
    """Return a provider/format-specific output-token field override."""
    provider_cfg = ((config or {}).get("providers") or {}).get(getattr(attempt, "provider", "")) or {}
    format_cfg = ((provider_cfg.get("formats") or {}).get(getattr(attempt, "upstream_format", "")) or {})
    parameters = format_cfg.get("parameters") or {}
    return str(parameters.get("output_token_field") or "auto")

def _native_nonstream_mode(config: dict = None) -> str:
    return _config_choice(config or CONFIG, "routing", "native_nonstream_mode", "validated", {"safe", "validated"})


def _native_stream_mode(config: dict = None) -> str:
    return _config_choice(config or CONFIG, "routing", "native_stream_mode", "safe", {"safe", "guarded"})


def _first_event_budgets(config: dict, compatibility_profile: str) -> tuple[float, float]:
    routing = (config or {}).get("routing") or {}
    features = set(str(compatibility_profile or "plain").split("+"))
    extended = bool(features.intersection({"tools", "vision", "reasoning"}))
    candidate_key = "agent_first_event_timeout_s" if extended else "first_event_timeout_s"
    total_key = "agent_first_event_total_timeout_s" if extended else "first_event_total_timeout_s"
    candidate_default = 45.0 if extended else 25.0
    total_default = 150.0 if extended else 90.0
    try:
        candidate = max(0.1, float(routing.get(candidate_key, candidate_default)))
    except Exception:
        candidate = candidate_default
    try:
        total = max(candidate, float(routing.get(total_key, total_default)))
    except Exception:
        total = total_default
    return candidate, total


def _adaptive_first_event_budget(
    config: dict,
    compatibility_profile: str,
    provider: str,
    canonical_model: str,
    observability,
    fallback_s: float,
) -> float:
    features = set(str(compatibility_profile or "plain").split("+"))
    extended = bool(features.intersection({"tools", "vision", "reasoning"}))
    # Reasoning models routinely queue 30s+ before their first token; the
    # adaptive budget must be able to follow the observed p95 instead of
    # clamping it back down to the plain ceiling.
    minimum_s, maximum_s = (30.0, 90.0) if extended else (20.0, 45.0)
    try:
        stats = observability.first_event_latency_stats(
            provider,
            canonical_model,
            compatibility_profile or "plain",
            min_samples=20,
        )
        sample_count = int(stats.get("count") or 0)
        p95_s = max(0.0, float(stats.get("p95_ms") or 0) / 1000.0)
        budget_s = float(fallback_s)
        if sample_count >= 20:
            budget_s = max(budget_s, p95_s * 1.5)

        # A first-event timeout is right-censored: the actual latency is
        # greater than the time we waited. Success-only percentiles therefore
        # lock a slow model at the same failing threshold forever. Let recent
        # censored samples raise the next budget only for genuinely slow models
        # (observed p95 already >= 50% of fallback_s) so fast models and dead
        # providers do not escalate past reverse-proxy read timeouts.
        if (
            int(stats.get("recent_timeout_count") or 0) > 0
            and sample_count > 0
            and p95_s >= float(fallback_s) * 0.5
        ):
            timeout_floor_s = max(0.0, float(stats.get("timeout_floor_ms") or 0) / 1000.0)
            budget_s = max(budget_s, timeout_floor_s * 1.5)

        return min(max(maximum_s, float(fallback_s)), max(minimum_s, budget_s))
    except Exception:
        return float(fallback_s)


def _candidate_first_event_budget(deadline: float, per_attempt_s: float) -> float:
    remaining = float(deadline) - time.time()
    if remaining <= 0:
        raise socket.timeout("overall first stream event budget exhausted")
    # Never strangle a late attempt with the sliver of total budget left after
    # earlier attempts overspent: grant at least 60% of this attempt's own
    # adaptive budget so slow-but-healthy providers still get a fair chance.
    budget = min(float(per_attempt_s), max(remaining, float(per_attempt_s) * 0.6))
    return max(0.001, budget)


def _native_stream_usage_mode(config: dict = None) -> str:
    return _config_choice(config or CONFIG, "observability", "native_stream_usage", "full", {"full", "off"})


def _semantic_conversion_mode(config: dict = None) -> str:
    return _config_choice(config or CONFIG, "routing", "semantic_conversion", "safe", {"safe", "strict"})


def _trace_format_compatibility(
    trace: RoutingTrace,
    request: dict,
    *,
    client_format: str,
    candidate_formats: list,
    mode: str,
):
    allowed = []
    blocked = {}
    for target_format in candidate_formats:
        plan = format_compatibility_plan(
            request,
            client_format=client_format,
            target_format=target_format,
            mode=mode,
        )
        if plan.allowed:
            allowed.append(target_format)
            trace.record(
                "format_eligible",
                stage="format_compatibility",
                target_format=target_format,
                fidelity=plan.fidelity,
            )
        else:
            blocked[target_format] = plan.blockers
        for item in plan.transformations:
            trace.record(
                "format_parameter_mapped",
                stage="format_compatibility",
                owner="proxy_conversion",
                target_format=target_format,
                **dict(item),
            )
        for item in plan.dropped_hints:
            trace.record(
                "format_hint_dropped",
                stage="format_compatibility",
                owner="proxy_conversion",
                target_format=target_format,
                **dict(item),
            )
        for field in plan.blockers:
            trace.record(
                "format_blocked_by_parameter",
                stage="format_compatibility",
                owner="proxy_conversion",
                target_format=target_format,
                field=field,
            )
    return allowed, blocked


def _no_candidate_error(trace: RoutingTrace, canonical_model: str) -> dict:
    blocked = []
    for event in trace.snapshot():
        if event.get("code") != "format_blocked_by_parameter":
            continue
        blocked.append(
            {
                "target_format": str(event.get("target_format") or ""),
                "field": str(event.get("field") or ""),
            }
        )
    message = f"No eligible upstream candidate for model '{canonical_model}'."
    if blocked:
        summary = ", ".join(
            f"{item['target_format']} blocked by {item['field']}" for item in blocked
        )
        message += f" Format constraints: {summary}."
    return {
        "error": {
            "type": "proxy_routing_error",
            "code": "no_eligible_candidate",
            "owner": "proxy_routing",
            "message": message,
            "details": {"format_blockers": blocked},
        }
    }


def _conversion_failure_payload(exception, request_id: str, *, client_format: str) -> dict:
    if isinstance(exception, ConversionError):
        error = exception.as_dict()
    else:
        error = {
            "message": str(exception),
            "type": "conversion_error",
            "code": str(getattr(exception, "code", "request_conversion_unsupported")),
            "param": str(getattr(exception, "field", "") or "") or None,
            "details": {},
        }
    code = str(error.get("code") or "conversion_error")
    if code.startswith("session_"):
        owner = "proxy_session"
    elif code in {
        "invalid_tool_arguments",
        "invalid_output_token_limit",
        "invalid_stop_sequences",
        "missing_tool_result",
        "missing_tool_call_id",
        "orphan_tool_result",
        "duplicate_tool_result",
        "duplicate_tool_call",
    }:
        owner = "client"
    else:
        owner = "proxy_conversion"
    error["failure_owner"] = owner
    error["request_id"] = request_id
    if client_format == ANTHROPIC:
        anthropic_error = dict(error)
        anthropic_error["type"] = "invalid_request_error"
        return {"type": "error", "error": anthropic_error}
    return {"error": error}


def _discovery_status() -> dict:
    """Expose the background discovery-queue state so the dashboard can show
    which providers are queued / cooling down, and the TTL/retry cadence."""
    if MODEL_DISCOVERY_QUEUE is None:
        return {
            "running": False,
            "queued": 0,
            "queued_providers": [],
            "scheduled": 0,
            "scheduled_providers": [],
            "active": 0,
            "active_providers": [],
            "recent_results": [],
            "cooldowns": [],
            "worker_count": 0,
        }
    return MODEL_DISCOVERY_QUEUE.snapshot_status()


def _model_capabilities_snapshot() -> dict:
    caps = ((CONFIG.get("models") or {}).get("provider_model_capabilities") or {})
    key_caps = ((CONFIG.get("models") or {}).get("provider_key_model_capabilities") or {})
    providers_cfg = CONFIG.get("providers") or {}
    providers = {}
    for provider, entry in caps.items():
        if not isinstance(entry, dict):
            continue
        if provider not in providers_cfg:
            continue
        status = entry.get("status", "unknown")
        try:
            if entry.get("config_signature") and entry.get("config_signature") != model_registry.provider_config_signature(CONFIG, provider):
                status = "stale"
        except Exception:
            pass
        # Key-level capabilities are runtime snapshots keyed by key fingerprint.
        # They outlive the key itself: deleting or rotating a key leaves the old
        # fingerprint behind until the next successful discovery, and the stored
        # key_index goes stale the moment any earlier key is removed. Expose
        # only fingerprints that still map to a configured key, and report the
        # live index instead of the snapshot value so the console cannot offer a
        # deleted key or test the wrong one.
        pcfg = providers_cfg.get(provider) or {}
        live_key_indexes: Dict[str, int] = {}
        for index, key_entry in enumerate(pcfg.get("keys") or []):
            fingerprint = key_fingerprint(key_entry)
            if fingerprint:
                live_key_indexes.setdefault(fingerprint, index)
        provider_keys = []
        for key_hint, key_entry in (
            (key_caps.get(provider) or {}).items()
            if isinstance(key_caps.get(provider), dict)
            else []
        ):
            if not isinstance(key_entry, dict):
                continue
            live_index = live_key_indexes.get(str(key_hint))
            if live_index is None:
                continue
            provider_keys.append(
                {
                    "key_id": str(key_hint)[:10],
                    "key_index": live_index,
                    "status": str(key_entry.get("status") or "unknown"),
                    "fetched_at": int(key_entry.get("fetched_at") or 0),
                    "models": list(key_entry.get("models") or []),
                    "canonical_map": dict(key_entry.get("canonical_map") or {}),
                    "error": _sanitize_diagnostic_text(key_entry.get("error") or "", 500),
                }
            )
        provider_keys.sort(key=lambda item: (item["key_index"], item["key_id"]))
        providers[provider] = {
            "status": status,
            "fetched_at": entry.get("fetched_at", 0),
            "models": list(entry.get("models") or []),
            "canonical_map": dict(entry.get("canonical_map") or {}),
            "formats": list(entry.get("formats") or []),
            "keys": provider_keys,
        }
        if entry.get("error"):
            providers[provider]["error"] = str(entry.get("error"))[:500]
    return {
        # Stable process epoch + monotonic version let the dashboard reject an
        # older GET that arrives after a newer capability response.  Keeping
        # the epoch stable also preserves useful ETag/304 responses while the
        # model snapshot is unchanged.
        "models_epoch_ms": _MODEL_CAPABILITY_EPOCH_MS,
        "models_version": model_registry.models_version(),
        "models_source": str((CONFIG.get("models") or {}).get("models_source", "first_healthy_provider")),
        "union_model_ids": sorted(model_registry.union_model_ids()),
        "providers": providers,
    }


def log_request(req_body, oai_payload, upstream_data, anth_resp):
    os.makedirs(LOG_DIR, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    with open(os.path.join(LOG_DIR, f"req_{ts}.json"), "w", encoding="utf-8") as f:
        json.dump({
            "timestamp": ts,
            "cherry_request": req_body,
            "openai_payload": oai_payload,
            "upstream_response": upstream_data,
            "anthropic_response": anth_resp,
        }, f, ensure_ascii=False, indent=2)


def _response_usage(*payloads):
    for payload in payloads:
        usage = normalize_usage(payload)
        if has_usage(usage):
            return usage
    return {}


def _classify_http_error(code: int) -> str:
    return scheduler_policy.classify_http_error(_current_rt().config, int(code or 0)).error_type


def _is_retryable_http(code: int) -> bool:
    return scheduler_policy.classify_http_error(_current_rt().config, int(code or 0)).retryable


def _same_key_retries_for_transient_errors() -> int:
    retry_cfg = _current_rt().config.get("retry") or {}
    value = retry_cfg.get("same_key_retries")
    if value is None:
        value = retry_cfg.get("same_key_retry_count", 1)
    try:
        return max(0, min(int(value), 3))
    except Exception:
        return 1


def _is_same_key_retryable_http(status: int, error_body: str, model_name: str) -> bool:
    decision = scheduler_policy.classify_http_error(
        _current_rt().config,
        int(status or 0),
        error_body=error_body,
        model_name=model_name,
    )
    return bool(decision.retryable and decision.error_type in ("server_error", "network_error", "unknown"))


def _is_model_not_found_error(error_body: str, model_name: str) -> bool:
    return scheduler_policy.is_model_not_found_error(error_body, model_name)


def _is_reasoning_content_error(error_body: str) -> bool:
    return scheduler_policy.is_reasoning_content_error(error_body)


class CachedHTTPError(Exception):
    def __init__(self, code: int, body: str, headers=None):
        super().__init__(body)
        self.code = int(code or 0)
        self.body = body or ""
        self.headers = headers or {}


def _http_error_details(e):
    status = getattr(e, "code", 0) or 0
    headers = getattr(e, "headers", {}) or {}
    if isinstance(e, CachedHTTPError):
        return int(status), e.body[:500], headers
    # NH9: e.read() can raise (e.g. OSError when the underlying socket is
    # already closed) — if it escapes, the caller's ``except HTTPError``
    # handler is bypassed and the error gets misclassified as a generic
    # network/proxy exception, losing the HTTP status (e.g. a 429's
    # Retry-After). Fall back to an empty body so the status/headers survive.
    try:
        body = e.read().decode("utf-8", errors="replace")[:500]
    except Exception:
        body = ""
    finally:
        # A real urllib HTTPError holds an open socket; close it after reading the
        # body so the connection is released immediately instead of at GC time.
        try:
            e.close()
        except Exception:
            pass
    return int(status), body, headers


def _mask_diag_secret(value: str) -> str:
    text = str(value or "")
    if len(text) <= 8:
        return "***"
    return f"{text[:6]}**{text[-4:]}"


# Header names whose values must never be written to disk in debug logs.
_SENSITIVE_LOG_HEADERS = {
    "authorization", "x-admin-key", "x-api-key", "api-key",
    "cookie", "proxy-authorization", "anthropic-api-key", "set-cookie",
}


def _redact_headers_for_log(headers) -> dict:
    """Return a copy of ``headers`` with sensitive header values masked.

    NC2: debug request logs previously wrote the raw ``Authorization`` /
    ``X-Admin-Key`` headers to disk, leaking all client API keys whenever
    ``PROXY_DEBUG=true``. Only the value is masked; the header name is kept
    so the log still shows which auth scheme was used.
    """
    out = {}
    try:
        items = dict(headers).items() if headers is not None else []
    except Exception:
        items = []
    for k, v in items:
        if str(k).lower() in _SENSITIVE_LOG_HEADERS:
            out[k] = _mask_diag_secret(str(v))
        else:
            out[k] = v
    return out


def _client_socket_timeout_s() -> float:
    """Per-connection socket receive timeout (NC1: Slowloris hardening).

    Bounds how long a single recv on the client socket may block. A Slowloris
    client that sends a large ``Content-Length`` then trickles the body can
    otherwise pin a worker thread indefinitely. Default 60s; configurable via
    ``server.client_socket_timeout_s``.
    """
    try:
        cfg = _current_rt().config
        return float((cfg.get("server") or {}).get("client_socket_timeout_s", 60))
    except Exception:
        return 60.0


_DIAG_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-]{10,})")
_DIAG_SK_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,})\b")
_DIAG_NAMED_KEY_RE = re.compile(r"(?i)\b((?:api[_-]?key|authorization|x-api-key)[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9._\-]{10,})")


def _sanitize_diagnostic_text(value, limit: int = 500) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return ""

    def bearer_repl(match):
        return f"{match.group(1)}{_mask_diag_secret(match.group(2))}"

    def key_repl(match):
        return _mask_diag_secret(match.group(1))

    def named_key_repl(match):
        return f"{match.group(1)}{_mask_diag_secret(match.group(2))}"

    text = _DIAG_BEARER_RE.sub(bearer_repl, text)
    text = _DIAG_SK_RE.sub(key_repl, text)
    text = _DIAG_NAMED_KEY_RE.sub(named_key_repl, text)
    if len(text) > limit:
        return text[: max(0, limit - 3)].rstrip() + "..."
    return text


def _upstream_error_diagnostics(stage: str, error_body: str = "", *, exception=None) -> dict:
    diag = {"diagnostic_stage": _sanitize_diagnostic_text(stage, 80) or "unknown"}
    summary = ""
    err_type = ""
    err_code = ""
    err_param = ""
    body = str(error_body or "")
    if body:
        try:
            data = json.loads(body)
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                summary = err.get("message") or err.get("detail") or err.get("error") or ""
                err_type = err.get("type") or ""
                err_code = err.get("code") or ""
                err_param = err.get("param") or ""
            elif err is not None:
                summary = str(err)
            elif isinstance(data, dict):
                summary = data.get("message") or data.get("detail") or json.dumps(data, ensure_ascii=False)
            else:
                summary = str(data)
        except (json.JSONDecodeError, ValueError, TypeError):
            summary = body
    elif exception is not None:
        summary = f"{type(exception).__name__}: {exception}"

    fields = {
        "upstream_error_summary": summary,
        "upstream_error_type": err_type,
        "upstream_error_code": err_code,
        "upstream_error_param": err_param,
    }
    for key, value in fields.items():
        clean = _sanitize_diagnostic_text(value)
        if clean:
            diag[key] = clean
    return diag


def _attempt_duration_ms(started_at) -> int:
    try:
        return max(0, int((time.time() - float(started_at)) * 1000))
    except Exception:
        return 0


def _attempt_first_byte_ms(started_at) -> int:
    """Compute per-attempt first-byte latency from attempt start time."""
    try:
        return max(0, int((time.time() - float(started_at)) * 1000))
    except Exception:
        return 0


def _remaining_first_event_timeout(started_at, timeout_s):
    if not timeout_s or timeout_s <= 0:
        return None
    elapsed = time.time() - float(started_at)
    remaining = float(timeout_s) - elapsed
    if remaining <= 0:
        raise socket.timeout(f"first stream event timeout after {float(timeout_s):.1f}s")
    return max(0.001, remaining)


def _transport_stage_for_exception(exception, default_stage: str = "transport_error") -> str:
    text = f"{type(exception).__name__}: {exception}".lower()
    if "first stream event" in text or "first byte" in text or "first token" in text:
        return "before_first_event"
    if "timed out" in text or "timeout" in text:
        return "before_upstream_response"
    return default_stage


# Windows socket disconnect error codes (WSAE*) surfaced via OSError.winerror.
# 10053 = WSAECONNABORTED, 10054 = WSAECONNRESET, 10058 = WSAESHUTDOWN.
_WINDOWS_DISCONNECT_WINERRORS = {10053, 10054, 10058}


def is_client_disconnect_error(exc: BaseException) -> bool:
    """Return True when exc indicates the *client* (not the upstream provider)
    closed or reset the connection.

    Treating these as client-side 499 prevents cooling a healthy provider just
    because the downstream client went away. Covers the explicit exception
    classes plus generic OSError with common disconnect errno/winerror values
    (the latter shows up on Windows and some TLS stacks). Also unwraps
    urllib URLError whose .reason carries the underlying OSError.
    """
    # Unwrap URLError.reason (urllib wraps socket errors).
    if isinstance(exc, URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            exc = reason
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ConnectionRefusedError)):
        return True
    if isinstance(exc, OSError):
        code = getattr(exc, "errno", None)
        if code in (errno.EPIPE, errno.ECONNRESET, errno.ESHUTDOWN):
            return True
        winerr = getattr(exc, "winerror", None)
        if winerr in _WINDOWS_DISCONNECT_WINERRORS:
            return True
    return False


def _log_upstream_error(request_id, attempt, status, error_type: str, reason: str, diagnostics: dict) -> None:
    code = diagnostics.get("upstream_error_code") or "-"
    upstream_type = diagnostics.get("upstream_error_type") or "-"
    summary = diagnostics.get("upstream_error_summary") or "-"
    print(
        f"[proxy] UPSTREAM ERROR req={request_id} {_h(attempt.provider)} "
        f"status={status} error_type={error_type} reason={reason} upstream_type={upstream_type} "
        f"upstream_code={code}: {summary}",
        flush=True,
    )


def _diagnostic_log_path() -> str:
    obs = CONFIG.get("observability") or {}
    diag = obs.get("diagnostics") or {}
    raw = str(diag.get("path") or os.path.join("tmp", "proxy_diagnostics.jsonl"))
    if os.path.isabs(raw):
        return raw
    return os.path.join(os.path.dirname(__file__), raw)


def _diagnostic_log_enabled() -> bool:
    obs = CONFIG.get("observability") or {}
    diag = obs.get("diagnostics") or {}
    return bool(diag.get("enabled", True))


def _attempt_key_masked(attempt) -> str:
    raw = str(getattr(attempt, "key", "") or "")
    if not raw:
        return ""
    try:
        return ROUTER.masked_key(raw)
    except Exception:
        return _mask_diag_secret(raw)


def _diagnostic_write_loop() -> None:
    while _DIAGNOSTIC_WRITER_RUNNING:
        try:
            task = _DIAGNOSTIC_QUEUE.get(timeout=1.0)
        except queue.Empty:
            continue
        if task is None:
            _DIAGNOSTIC_QUEUE.task_done()
            break
        path, line = task
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with DIAGNOSTIC_LOG_LOCK:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass
        finally:
            _DIAGNOSTIC_QUEUE.task_done()


def _start_diagnostic_writer_if_needed() -> None:
    global _DIAGNOSTIC_WRITER_THREAD, _DIAGNOSTIC_WRITER_RUNNING
    if _DIAGNOSTIC_WRITER_RUNNING:
        return
    with _DIAGNOSTIC_WRITER_LOCK:
        if _DIAGNOSTIC_WRITER_RUNNING:
            return
        _DIAGNOSTIC_WRITER_RUNNING = True
        _DIAGNOSTIC_WRITER_THREAD = threading.Thread(
            target=_diagnostic_write_loop,
            name="diagnostic-writer",
            daemon=True
        )
        _DIAGNOSTIC_WRITER_THREAD.start()


def _write_attempt_diagnostic_log(
    request_id,
    attempt,
    *,
    outcome: str,
    error_type: str = "",
    reason: str = "",
    http_status=None,
    duration_ms=None,
    diagnostics=None,
) -> None:
    if not _diagnostic_log_enabled():
        return
    diagnostics = diagnostics or {}
    item = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "request_id": str(request_id or ""),
        "attempt_no": int(getattr(attempt, "attempt_no", 0) or 0),
        "provider": str(getattr(attempt, "provider", "") or ""),
        "key_index": int(getattr(attempt, "key_index", 0) or 0),
        "key_masked": _attempt_key_masked(attempt),
        "provider_model": str(getattr(attempt, "provider_model", "") or ""),
        "upstream_format": str(getattr(attempt, "upstream_format", "") or ""),
        "outcome": str(outcome or ""),
        "error_type": str(error_type or ""),
        "reason": str(reason or ""),
    }
    if duration_ms is not None:
        item["duration_ms"] = max(0, int(duration_ms or 0))
    if http_status is not None:
        item["http_status"] = int(http_status)
    for key in (
        "diagnostic_stage",
        "upstream_error_summary",
        "upstream_error_type",
        "upstream_error_code",
        "upstream_error_param",
    ):
        value = diagnostics.get(key)
        if value:
            item[key] = _sanitize_diagnostic_text(value)
    try:
        path = _diagnostic_log_path()
        line = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        import sys
        if "unittest" in sys.modules:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with DIAGNOSTIC_LOG_LOCK:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            return
        _start_diagnostic_writer_if_needed()
        _DIAGNOSTIC_QUEUE.put((path, line), block=False)
    except Exception:
        return


def _clear_diagnostic_log() -> dict:
    path = _diagnostic_log_path()
    result = {"path": path, "cleared": False}
    try:
        while not _DIAGNOSTIC_QUEUE.empty():
            try:
                _DIAGNOSTIC_QUEUE.get_nowait()
                _DIAGNOSTIC_QUEUE.task_done()
            except queue.Empty:
                break
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with DIAGNOSTIC_LOG_LOCK:
            with open(path, "w", encoding="utf-8"):
                pass
        result["cleared"] = True
    except Exception as e:
        result["error"] = str(e)
    return result


def _record_failed_attempt(
    request_id,
    attempt,
    *,
    error_type: str,
    reason: str,
    http_status=None,
    duration_ms=None,
    diagnostics=None,
    failure_owner: str = "",
    state_action=None,
) -> None:
    diagnostics = diagnostics or {}
    _current_rt().observability.record_attempt(
        request_id,
        attempt,
        outcome="failed",
        error_type=error_type,
        http_status=int(http_status) if http_status is not None else None,
        reason=reason,
        duration_ms=duration_ms,
        failure_owner=failure_owner,
        state_action=state_action,
        **diagnostics,
    )
    _write_attempt_diagnostic_log(
        request_id,
        attempt,
        outcome="failed",
        error_type=error_type,
        reason=reason,
        http_status=http_status,
        duration_ms=duration_ms,
        diagnostics=diagnostics,
    )


def _record_upstream_http_failure(request_id, attempt, status, error_body, decision, retry_after_s, attempt_errors, *, reason=None, duration_ms=None):
    err_type = decision.error_type
    final_reason = reason or decision.reason
    diagnostics = _upstream_error_diagnostics("upstream_http_error", error_body)
    state_action = _current_rt().router.report_failure(
        attempt,
        error_type=err_type,
        http_status=int(status) if status else None,
        retry_after_s=retry_after_s,
    )
    _record_failed_attempt(
        request_id,
        attempt,
        error_type=err_type,
        reason=final_reason,
        http_status=int(status) if status else None,
        duration_ms=duration_ms,
        diagnostics=diagnostics,
        failure_owner="upstream",
        state_action=state_action,
    )
    attempt_errors.append(f"{attempt.provider}:{status}:{err_type}:{final_reason}")
    _log_upstream_error(request_id, attempt, status, err_type, final_reason, diagnostics)
    return err_type


def _record_conversion_diagnostic(
    request_id,
    attempt,
    exception,
    *,
    stage: str,
    source_format: str,
    target_format: str,
    context=None,
) -> None:
    try:
        CONVERSION_DIAGNOSTICS.record(
            request_id=request_id,
            stage=stage,
            source_format=source_format,
            target_format=target_format,
            provider=str(getattr(attempt, "provider", "") or ""),
            attempt_no=int(getattr(attempt, "attempt_no", 0) or 0),
            key_index=int(getattr(attempt, "key_index", 0) or 0),
            key_id=key_fingerprint(getattr(attempt, "key", "")),
            provider_model=str(getattr(attempt, "provider_model", "") or ""),
            error=exception,
            context=context,
        )
    except Exception:
        pass


def _stream_conversion_error_recorder(request_id, attempt, source_format: str, target_format: str, context=None):
    errors = []
    def record(exception):
        errors.append(exception)
    record.errors = errors
    record.request_id = request_id
    record.attempt = attempt
    record.source_format = source_format
    record.target_format = target_format
    record.context = context
    return record


def _record_stream_result_failure(request_id, attempt, recorder, attempt_errors, *, duration_ms=None) -> str:
    errors = list(getattr(recorder, "errors", []) or [])
    if errors:
        _record_proxy_exception(
            request_id,
            attempt,
            errors[-1],
            attempt_errors,
            duration_ms=duration_ms,
            conversion_stage="stream",
            conversion_target=str(getattr(recorder, "target_format", "") or ""),
            context=getattr(recorder, "context", None),
        )
        return "conversion_error"
    _record_stream_interrupted(
        request_id,
        attempt,
        attempt_errors,
        duration_ms=duration_ms,
    )
    return "stream_interrupted"


def _record_request_conversion_failure(request_id, attempt, client_format: str, exception, attempt_errors, *, duration_ms=None, context=None) -> None:
    reason = str(getattr(exception, "code", "") or "request_conversion_unsupported")
    summary = f"Could not convert client {client_format} request to upstream {attempt.upstream_format}: {exception}"
    diagnostics = _upstream_error_diagnostics("request_conversion", exception=exception)
    diagnostics["upstream_error_summary"] = _sanitize_diagnostic_text(summary)
    details = getattr(exception, "details", None)
    if isinstance(details, dict) and details:
        diagnostics["conversion_details"] = details
    _record_failed_attempt(
        request_id,
        attempt,
        error_type="conversion_error",
        reason=reason,
        duration_ms=duration_ms,
        diagnostics=diagnostics,
        failure_owner="proxy_conversion",
        state_action={"action": "none", "reason": "proxy conversion failures do not affect provider health"},
    )
    _record_conversion_diagnostic(
        request_id,
        attempt,
        exception,
        stage="request",
        source_format=client_format,
        target_format=str(getattr(attempt, "upstream_format", "") or ""),
        context=context,
    )
    attempt_errors.append(f"{attempt.provider}:request_conversion:{attempt.upstream_format}:{reason}")
    print(
        f"[proxy] REQUEST CONVERSION ERROR req={request_id} {_h(attempt.provider)} "
        f"{client_format}->{attempt.upstream_format}: {_sanitize_diagnostic_text(exception, 200)}",
        flush=True,
    )


def _record_transport_failure(
    request_id,
    attempt,
    exception,
    attempt_errors,
    *,
    reason: str = "",
    stage: str = "transport_error",
    duration_ms=None,
    upstream_headers_ms=None,
    first_event_ms=None,
    generation_wait_ms=None,
) -> None:
    decision = scheduler_policy.classify_transport_error(type(exception).__name__, _current_rt().config)
    before_first_event = stage == "before_first_event"
    final_reason = reason or ("first_event_timeout" if before_first_event else decision.reason)
    diagnostics = _upstream_error_diagnostics(stage, exception=exception)
    if upstream_headers_ms is not None:
        diagnostics["upstream_headers_ms"] = max(0, int(upstream_headers_ms or 0))
    if first_event_ms is not None:
        diagnostics["first_event_ms"] = max(0, int(first_event_ms or 0))
    if generation_wait_ms is not None:
        diagnostics["generation_wait_ms"] = max(0, int(generation_wait_ms or 0))
    state_action = _current_rt().router.report_failure(
        attempt,
        # A slow or silent stream is a transport/latency failure, not proof
        # that this model, key and upstream format are incompatible. Keep the
        # detailed attempt error below, and report first_event_timeout so its
        # dedicated cooldown policy prevents rapid retries into a hung key.
        error_type="first_event_timeout" if before_first_event else decision.error_type,
    )
    _record_failed_attempt(
        request_id,
        attempt,
        error_type="first_event_timeout" if before_first_event else decision.error_type,
        reason=final_reason,
        duration_ms=duration_ms,
        diagnostics=diagnostics,
        failure_owner="transport",
        state_action=state_action,
    )
    attempt_errors.append(f"{attempt.provider}:{final_reason}:{type(exception).__name__}")
    print(
        f"[proxy] NETWORK ERROR req={request_id} {_h(attempt.provider)} "
        f"stage={stage} reason={final_reason}: {type(exception).__name__}",
        flush=True,
    )


def _record_proxy_exception(
    request_id,
    attempt,
    exception,
    attempt_errors,
    *,
    duration_ms=None,
    conversion_stage: str = "response",
    conversion_target: str = "",
    context=None,
) -> None:
    is_conversion = isinstance(exception, ConversionError)
    diagnostics = _upstream_error_diagnostics(
        f"{conversion_stage}_conversion" if is_conversion else "proxy_exception",
        exception=exception,
    )
    if is_conversion:
        details = getattr(exception, "details", None)
        if isinstance(details, dict) and details:
            diagnostics["conversion_details"] = details
        _record_conversion_diagnostic(
            request_id,
            attempt,
            exception,
            stage=conversion_stage,
            source_format=str(getattr(attempt, "upstream_format", "") or ""),
            target_format=conversion_target,
            context=context,
        )
        error_type = "conversion_error"
        reason = str(getattr(exception, "code", "") or "response_conversion_error")
        failure_owner = "proxy_conversion"
        state_action = {"action": "none", "reason": "proxy conversion failures do not affect provider health"}
    else:
        state_action = _current_rt().router.report_failure(attempt, error_type="network_error")
        error_type = "network_error"
        reason = "unknown_exception"
        failure_owner = "proxy"
    _record_failed_attempt(
        request_id,
        attempt,
        error_type=error_type,
        reason=reason,
        duration_ms=duration_ms,
        diagnostics=diagnostics,
        failure_owner=failure_owner,
        state_action=state_action,
    )
    attempt_errors.append(f"{attempt.provider}:{reason}:{type(exception).__name__}")
    print(
        f"[proxy] ERROR req={request_id} {_h(attempt.provider)} "
        f"stage=proxy_exception: {_sanitize_diagnostic_text(exception, 200)}",
        flush=True,
    )


def _record_stream_interrupted(request_id, attempt, attempt_errors, *, duration_ms=None, stage="stream_interrupted") -> None:
    diagnostics = _upstream_error_diagnostics(stage, exception=RuntimeError("upstream stream interrupted after client response started"))
    _current_rt().router.report_failure(attempt, error_type="network_error")
    _record_failed_attempt(
        request_id,
        attempt,
        error_type="network_error",
        reason="stream_interrupted",
        duration_ms=duration_ms,
        diagnostics=diagnostics,
    )
    attempt_errors.append(f"{attempt.provider}:stream_interrupted")
    print(
        f"[proxy] STREAM INTERRUPTED req={request_id} {_h(attempt.provider)} "
        f"stage={stage}",
        flush=True,
    )


def _has_forced_tool_choice(payload) -> bool:
    tc = (payload or {}).get("tool_choice")
    if not tc:
        return False
    if isinstance(tc, str):
        return tc not in ("auto", "none")
    if isinstance(tc, dict):
        tc_type = str(tc.get("type") or "").lower()
        return bool(tc_type and tc_type not in ("auto", "none"))
    return False


def _downgrade_tool_choice_for_retry(payload, upstream_format: str) -> None:
    if upstream_format == ANTHROPIC:
        payload["tool_choice"] = {"type": "auto"}
    else:
        payload["tool_choice"] = "auto"


def _chat_upstream_requires_reasoning_content(attempt) -> bool:
    pcfg = (_current_rt().config.get("providers") or {}).get(getattr(attempt, "provider", "") or "") or {}
    return bool(pcfg.get("force_reasoning_content", False)) or getattr(attempt, "provider", "") in ("deepseek", "opencode")


def _force_chat_reasoning_content_if_needed(attempt, payload, *, log_each: bool = False) -> int:
    if getattr(attempt, "upstream_format", "") != CHAT:
        return 0
    if not _chat_upstream_requires_reasoning_content(attempt):
        return 0

    filled = 0
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        if msg.get("reasoning_content") is None or msg.get("reasoning_content") == "":
            # Keep this as a small marker instead of duplicating visible content into hidden reasoning.
            msg["reasoning_content"] = "."
            filled += 1
    if filled and log_each:
        print(f"[proxy] force_reasoning_content provider={attempt.provider} filled={filled}", flush=True)
    return filled


def _anthropic_upstream_requires_thinking(attempt) -> bool:
    pcfg = (_current_rt().config.get("providers") or {}).get(getattr(attempt, "provider", "") or "") or {}
    return bool(pcfg.get("force_anthropic_thinking", False)) or getattr(attempt, "provider", "") == "deepseek"


def _force_anthropic_thinking_if_needed(attempt, payload, *, log_each: bool = False) -> int:
    if getattr(attempt, "upstream_format", "") != ANTHROPIC:
        return 0
    if not _anthropic_upstream_requires_thinking(attempt):
        return 0

    filled = 0
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if not content.strip():
                continue
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            continue
        has_thinking = any(isinstance(block, dict) and block.get("type") == "thinking" for block in content)
        if has_thinking:
            continue
        msg["content"] = [{"type": "thinking", "thinking": "."}] + content
        filled += 1
    if filled and log_each:
        print(f"[proxy] force_anthropic_thinking provider={attempt.provider} filled={filled}", flush=True)
    return filled


def _request_json_once_with_timing(attempt, payload, *, proxy_url=None, remaining_timeout_s=None):
    _client = _current_rt().upstream_client
    if hasattr(_client, "request_json_with_timing"):
        return _client.request_json_with_timing(
            attempt.url,
            attempt.headers,
            payload,
            proxy_url=proxy_url,
            remaining_timeout_s=remaining_timeout_s,
        )
    started = time.time()
    data = _client.request_json(
        attempt.url,
        attempt.headers,
        payload,
        proxy_url=proxy_url,
        remaining_timeout_s=remaining_timeout_s,
    )
    return data, max(0, int((time.time() - started) * 1000))


def _request_raw_once_with_timing(attempt, payload, *, proxy_url=None, remaining_timeout_s=None):
    _client = _current_rt().upstream_client
    if hasattr(_client, "request_raw_with_timing"):
        return _client.request_raw_with_timing(
            attempt.url,
            attempt.headers,
            payload,
            proxy_url=proxy_url,
            remaining_timeout_s=remaining_timeout_s,
        )
    data, first_byte_ms = _request_json_once_with_timing(
        attempt,
        payload,
        proxy_url=proxy_url,
        remaining_timeout_s=remaining_timeout_s,
    )
    return json.dumps(data).encode("utf-8"), first_byte_ms


def _retry_remaining_budget(remaining_timeout_s, started_monotonic: float):
    if remaining_timeout_s is None:
        return None
    try:
        rem = float(remaining_timeout_s) - max(0.0, time.monotonic() - started_monotonic)
        return max(1.0, rem)
    except (TypeError, ValueError):
        return remaining_timeout_s


def _retry_reasoning_compat(request_id, attempt, payload, status, error_body, headers, invoke):
    """Attempt up to 2 progressive same-key retries when upstream rejects thinking/reasoning fields."""
    cur_payload = payload
    cur_status, cur_body, cur_headers = status, error_body, headers
    for _step in range(2):
        alt = alternate_reasoning_payload(
            cur_payload,
            upstream_format=attempt.upstream_format,
            status=cur_status,
            error_body=cur_body,
        )
        if alt is None:
            return None, cur_status, cur_body, cur_headers
        retry_payload, reason = alt
        _record_failed_attempt(
            request_id,
            attempt,
            error_type="provider_compat",
            http_status=int(cur_status) if cur_status else None,
            reason=reason,
            diagnostics=_upstream_error_diagnostics("provider_compat_retry", cur_body),
        )
        print(
            f"[proxy] {reason} req={request_id} {_h(attempt.provider)} fmt={attempt.upstream_format}",
            flush=True,
        )
        try:
            result = invoke(retry_payload)
            payload.clear()
            payload.update(retry_payload)
            return result, cur_status, cur_body, cur_headers
        except HTTPError as retry_err:
            cur_payload = retry_payload
            cur_status, cur_body, cur_headers = _http_error_details(retry_err)
    return None, cur_status, cur_body, cur_headers


def _request_json_with_compat_retry(request_id, attempt, payload, *, proxy_url=None, remaining_timeout_s=None):
    same_key_retries = _same_key_retries_for_transient_errors()
    attempt_payload = payload
    call_started = time.monotonic()
    try:
        data, first_byte_ms = _request_json_once_with_timing(
            attempt,
            attempt_payload,
            proxy_url=proxy_url,
            remaining_timeout_s=remaining_timeout_s,
        )
        _current_rt().observability.record_first_byte(request_id, first_byte_ms)
        return data
    except HTTPError as e:
        status, error_body, headers = _http_error_details(e)
        token_retry_payload = alternate_output_token_payload(
            attempt_payload,
            upstream_format=attempt.upstream_format,
            status=status,
            error_body=error_body,
        )
        if token_retry_payload is not None:
            _record_failed_attempt(
                request_id,
                attempt,
                error_type="provider_compat",
                http_status=int(status),
                reason="output_token_field_retry",
                diagnostics=_upstream_error_diagnostics("provider_compat_retry", error_body),
            )
            data, first_byte_ms = _request_json_once_with_timing(
                attempt,
                token_retry_payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            )
            payload.clear()
            payload.update(token_retry_payload)
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return data
        reasoning_res, status, error_body, headers = _retry_reasoning_compat(
            request_id,
            attempt,
            attempt_payload,
            status,
            error_body,
            headers,
            lambda rp: _request_json_once_with_timing(
                attempt,
                rp,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            ),
        )
        if reasoning_res is not None:
            data, first_byte_ms = reasoning_res
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return data
        if (
            int(status) in (400, 404)
            and _has_forced_tool_choice(payload)
            and scheduler_policy.should_downgrade_tool_choice(attempt.upstream_format, error_body)
        ):
            _downgrade_tool_choice_for_retry(payload, attempt.upstream_format)
            _record_failed_attempt(
                request_id,
                attempt,
                error_type="provider_compat",
                http_status=int(status) if status else None,
                reason="tool_choice_auto_retry",
                diagnostics=_upstream_error_diagnostics("provider_compat_retry", error_body),
            )
            print(
                f"[proxy] tool_choice downgraded to auto for retry req={request_id} {_h(attempt.provider)}",
                flush=True,
            )
            data, first_byte_ms = _request_json_once_with_timing(
                attempt,
                payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            )
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return data
        if same_key_retries > 0 and _is_same_key_retryable_http(status, error_body, attempt_payload.get("model", "")):
            print(
                f"[proxy] same-key retry req={request_id} {_h(attempt.provider)} "
                f"status={int(status) if status else 0}",
                flush=True,
            )
            retry_payload = dict(attempt_payload)
            try:
                data, first_byte_ms = _request_json_once_with_timing(
                    attempt,
                    retry_payload,
                    proxy_url=proxy_url,
                    remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                )
                _current_rt().observability.record_first_byte(request_id, first_byte_ms)
                return data
            except HTTPError as retry_error:
                status, error_body, headers = _http_error_details(retry_error)
        raise CachedHTTPError(status, error_body, headers)
    except (URLError, socket.timeout) as e:
        if same_key_retries > 0 and not isinstance(e, (socket.timeout, TimeoutError)):
            print(
                f"[proxy] same-key retry req={request_id} {_h(attempt.provider)} "
                f"error={type(e).__name__}",
                flush=True,
            )
            retry_payload = dict(attempt_payload)
            data, first_byte_ms = _request_json_once_with_timing(
                attempt,
                retry_payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            )
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return data
        raise


def _request_raw_with_compat_retry(request_id, attempt, payload, *, proxy_url=None, remaining_timeout_s=None):
    same_key_retries = _same_key_retries_for_transient_errors()
    attempt_payload = payload
    call_started = time.monotonic()
    try:
        raw, first_byte_ms = _request_raw_once_with_timing(
            attempt,
            attempt_payload,
            proxy_url=proxy_url,
            remaining_timeout_s=remaining_timeout_s,
        )
        _current_rt().observability.record_first_byte(request_id, first_byte_ms)
        return raw
    except HTTPError as e:
        status, error_body, headers = _http_error_details(e)
        token_retry_payload = alternate_output_token_payload(
            attempt_payload,
            upstream_format=attempt.upstream_format,
            status=status,
            error_body=error_body,
        )
        if token_retry_payload is not None:
            _record_failed_attempt(
                request_id,
                attempt,
                error_type="provider_compat",
                http_status=int(status),
                reason="output_token_field_retry",
                diagnostics=_upstream_error_diagnostics("provider_compat_retry", error_body),
            )
            raw, first_byte_ms = _request_raw_once_with_timing(
                attempt,
                token_retry_payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            )
            payload.clear()
            payload.update(token_retry_payload)
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return raw
        reasoning_res, status, error_body, headers = _retry_reasoning_compat(
            request_id,
            attempt,
            attempt_payload,
            status,
            error_body,
            headers,
            lambda rp: _request_raw_once_with_timing(
                attempt,
                rp,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            ),
        )
        if reasoning_res is not None:
            raw, first_byte_ms = reasoning_res
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return raw
        if (
            int(status) in (400, 404)
            and _has_forced_tool_choice(payload)
            and scheduler_policy.should_downgrade_tool_choice(attempt.upstream_format, error_body)
        ):
            _downgrade_tool_choice_for_retry(payload, attempt.upstream_format)
            _record_failed_attempt(
                request_id,
                attempt,
                error_type="provider_compat",
                http_status=int(status) if status else None,
                reason="tool_choice_auto_retry",
                diagnostics=_upstream_error_diagnostics("provider_compat_retry", error_body),
            )
            print(
                f"[proxy] tool_choice downgraded to auto for raw retry req={request_id} {_h(attempt.provider)}",
                flush=True,
            )
            raw, first_byte_ms = _request_raw_once_with_timing(
                attempt,
                payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            )
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return raw
        if same_key_retries > 0 and _is_same_key_retryable_http(status, error_body, attempt_payload.get("model", "")):
            print(
                f"[proxy] same-key raw retry req={request_id} {_h(attempt.provider)} "
                f"status={int(status) if status else 0}",
                flush=True,
            )
            retry_payload = dict(attempt_payload)
            try:
                raw, first_byte_ms = _request_raw_once_with_timing(
                    attempt,
                    retry_payload,
                    proxy_url=proxy_url,
                    remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                )
                _current_rt().observability.record_first_byte(request_id, first_byte_ms)
                return raw
            except HTTPError as retry_error:
                status, error_body, headers = _http_error_details(retry_error)
        raise CachedHTTPError(status, error_body, headers)
    except (URLError, socket.timeout) as e:
        if same_key_retries > 0 and not isinstance(e, (socket.timeout, TimeoutError)):
            print(
                f"[proxy] same-key raw retry req={request_id} {_h(attempt.provider)} "
                f"error={type(e).__name__}",
                flush=True,
            )
            retry_payload = dict(attempt_payload)
            raw, first_byte_ms = _request_raw_once_with_timing(
                attempt,
                retry_payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
            )
            _current_rt().observability.record_first_byte(request_id, first_byte_ms)
            return raw
        raise


def _has_text(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_has_text(item) for item in value)
    if isinstance(value, dict):
        for key in ("text", "content", "thinking", "summary"):
            if _has_text(value.get(key)):
                return True
        return False
    return bool(str(value).strip())


def _response_visibility_flags(response_format, response):
    flags = {"has_visible_output": False, "has_reasoning": False, "is_truncated": False}
    if not isinstance(response, dict):
        return flags

    if response_format == CHAT:
        for choice in response.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason") == "length":
                flags["is_truncated"] = True
            msg = choice.get("message") or {}
            if not isinstance(msg, dict):
                continue
            if _has_text(msg.get("content")) or bool(msg.get("tool_calls")):
                flags["has_visible_output"] = True
            if _has_text(msg.get("reasoning_content")):
                flags["has_reasoning"] = True
        return flags

    if response_format == ANTHROPIC:
        if response.get("stop_reason") == "max_tokens":
            flags["is_truncated"] = True
        for block in response.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and _has_text(block.get("text")):
                flags["has_visible_output"] = True
            elif btype == "tool_use":
                flags["has_visible_output"] = True
            elif btype == "thinking" and _has_text(block.get("thinking")):
                flags["has_reasoning"] = True
        return flags

    if response_format == RESPONSES:
        if response.get("status") == "incomplete" or response.get("incomplete_details"):
            flags["is_truncated"] = True
        if _has_text(response.get("output_text")):
            flags["has_visible_output"] = True
        for item in response.get("output") or []:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("status") == "incomplete":
                flags["is_truncated"] = True
            if itype == "message" and _has_text(item.get("content")):
                flags["has_visible_output"] = True
            elif itype == "function_call":
                flags["has_visible_output"] = True
            elif itype == "reasoning":
                flags["has_reasoning"] = True
        return flags

    if response_format == GOOGLE:
        candidates = [c for c in (response.get("candidates") or []) if isinstance(c, dict)]
        candidate = candidates[0] if candidates else {}
        if candidate.get("finishReason") == "MAX_TOKENS":
            flags["is_truncated"] = True
        for part in (candidate.get("content") or {}).get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("functionCall"), dict):
                flags["has_visible_output"] = True
            elif part.get("thought") and _has_text(part.get("text")):
                flags["has_reasoning"] = True
            elif _has_text(part.get("text")):
                flags["has_visible_output"] = True
        return flags

    return flags


def _visible_output_status(client_format, client_response, *, upstream_format=None, upstream_response=None):
    client_flags = _response_visibility_flags(client_format, client_response)
    upstream_flags = (
        _response_visibility_flags(upstream_format, upstream_response)
        if upstream_format and upstream_response is not None
        else {"has_visible_output": False, "has_reasoning": False, "is_truncated": False}
    )
    return {
        "has_visible_output": bool(client_flags["has_visible_output"]),
        "has_reasoning": bool(client_flags["has_reasoning"] or upstream_flags["has_reasoning"]),
        "is_truncated": bool(client_flags["is_truncated"] or upstream_flags["is_truncated"]),
    }


def _is_empty_visible_output(client_format, client_response, *, upstream_format=None, upstream_response=None):
    status = _visible_output_status(
        client_format,
        client_response,
        upstream_format=upstream_format,
        upstream_response=upstream_response,
    )
    return (
        not status["has_visible_output"]
        and status["has_reasoning"]
        and status["is_truncated"]
    )


def _empty_output_fallback_enabled(config) -> bool:
    routing = (config or {}).get("routing") or {}
    return bool(routing.get("empty_visible_output_fallback", True))


def _reasoning_effort_for_model(config, canonical_model: str) -> str:
    routes = ((config or {}).get("models") or {}).get("routes") or {}
    route = routes.get(canonical_model) if isinstance(routes, dict) else None
    if not isinstance(route, dict):
        return ""
    return str(route.get("reasoning_effort") or "").strip().lower()


_ANTHROPIC_EFFORT_BUDGETS = {"minimal": 1024, "low": 4096, "medium": 10000, "high": 20000}


def _client_reasoning_effort(req, client_format: str) -> str:
    """Best-effort extraction of the client-requested thinking intensity."""
    if not isinstance(req, dict):
        return ""
    try:
        if client_format == CHAT:
            value = req.get("reasoning_effort")
            if isinstance(value, str) and value.strip():
                return value.strip().lower()[:32]
            reasoning = req.get("reasoning")
            if isinstance(reasoning, dict):
                effort = reasoning.get("effort")
                if isinstance(effort, str) and effort.strip():
                    return effort.strip().lower()[:32]
                enabled = reasoning.get("enabled")
                if enabled is False:
                    return "off"
            return ""
        if client_format == RESPONSES:
            reasoning = req.get("reasoning")
            if isinstance(reasoning, str) and reasoning.strip():
                return reasoning.strip().lower()[:32]
            if isinstance(reasoning, dict):
                effort = reasoning.get("effort")
                if isinstance(effort, str) and effort.strip():
                    return effort.strip().lower()[:32]
            return ""
        if client_format == ANTHROPIC:
            thinking = req.get("thinking")
            if not isinstance(thinking, dict):
                return ""
            if str(thinking.get("type") or "") == "disabled":
                return "off"
            budget = thinking.get("budget_tokens")
            if isinstance(budget, (int, float)) and budget > 0:
                return f"budget:{int(budget)}"
            return "on"
    except Exception:
        return ""
    return ""


def _apply_reasoning_effort_override(payload, upstream_format: str, canonical_model: str, config):
    """Replace the client's thinking intensity with the model-route override.

    Returns an adaptation entry when an override was applied, else None.
    """
    value = _reasoning_effort_for_model(config, canonical_model)
    if not value or value in ("client", "default"):
        return None
    if upstream_format == CHAT:
        client_value = payload.get("reasoning_effort")
        if value == "off":
            for key in ("reasoning_effort", "reasoning", "enable_thinking", "thinking"):
                payload.pop(key, None)
        else:
            for key in ("reasoning", "enable_thinking", "thinking"):
                payload.pop(key, None)
            payload["reasoning_effort"] = value
    elif upstream_format == RESPONSES:
        reasoning = payload.get("reasoning")
        client_value = reasoning.get("effort") if isinstance(reasoning, dict) else reasoning
        if value == "off":
            payload.pop("reasoning", None)
        else:
            payload["reasoning"] = {"effort": value}
    elif upstream_format == ANTHROPIC:
        thinking = payload.get("thinking")
        client_value = f"budget:{int(thinking['budget_tokens'])}" if isinstance(thinking, dict) and thinking.get("budget_tokens") else ""
        if value == "off":
            payload.pop("thinking", None)
            oc = payload.get("output_config")
            if isinstance(oc, dict) and "effort" in oc:
                oc = {k: v for k, v in oc.items() if k != "effort"}
                if oc:
                    payload["output_config"] = oc
                else:
                    payload.pop("output_config", None)
        else:
            budget = int(_ANTHROPIC_EFFORT_BUDGETS.get(value, _ANTHROPIC_EFFORT_BUDGETS["medium"]))
            max_tokens = 0
            for key in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
                raw = payload.get(key)
                if isinstance(raw, (int, float)) and raw > 0:
                    max_tokens = int(raw)
                    break
            # Anthropic requires max_tokens > thinking.budget_tokens; clamp so
            # the override can never push a valid request into a 400.
            if max_tokens > 0:
                budget = min(budget, max(1024, max_tokens - 512))
                if budget >= max_tokens:
                    payload.pop("thinking", None)
                    return {"field": "reasoning_effort", "action": "drop", "from": client_value, "to": "off", "reason": "max_tokens_too_small"}
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if payload.get("temperature") is not None and payload["temperature"] != 1:
                payload.pop("temperature", None)
            payload.pop("top_k", None)
    elif upstream_format == GOOGLE:
        override = thinking_override_for_effort(value, canonical_model)
        if not override:
            return None
        gen = payload.get("generationConfig") if isinstance(payload.get("generationConfig"), dict) else {}
        previous = gen.get("thinkingConfig") if isinstance(gen.get("thinkingConfig"), dict) else {}
        if previous.get("thinkingBudget") is not None:
            client_value = f"budget:{int(previous.get('thinkingBudget') or 0)}"
        elif previous.get("thinkingLevel"):
            client_value = str(previous.get("thinkingLevel"))
        else:
            client_value = "default" if previous.get("includeThoughts") else ""
        gen["thinkingConfig"] = override
        payload["generationConfig"] = gen
    else:
        return None
    return {
        "field": "reasoning_effort",
        "action": "override",
        "from": str(client_value if client_value is not None else "")[:32],
        "to": value,
    }


def _record_empty_visible_output_failure(
    request_id,
    attempt,
    attempt_errors,
    *,
    client_format=None,
    client_response=None,
    upstream_format=None,
    upstream_response=None,
    request_payload=None,
):
    _current_rt().router.report_failure(attempt, error_type="empty_visible_output", http_status=200)
    flags = {}
    try:
        if client_format:
            flags = _visible_output_status(
                client_format,
                client_response,
                upstream_format=upstream_format,
                upstream_response=upstream_response,
            )
    except Exception:
        flags = {}
    conversion_details = {
        "visibility": flags,
        "upstream_format": str(upstream_format or ""),
        "max_tokens": next(
            (
                request_payload.get(key)
                for key in ("max_tokens", "max_output_tokens", "max_completion_tokens")
                if isinstance(request_payload, dict) and isinstance(request_payload.get(key), int)
            ),
            None,
        ),
    }
    _record_failed_attempt(
        request_id,
        attempt,
        error_type="empty_visible_output",
        http_status=200,
        reason="empty_visible_output_retry",
        diagnostics={
            "diagnostic_stage": "conversion_empty_output",
            "upstream_error_summary": "Converted response contained reasoning/truncation but no visible client text; retrying next candidate.",
            "conversion_details": conversion_details,
        },
    )
    try:
        error = ConversionError(
            "upstream returned reasoning but no visible client output before truncation",
            code="empty_visible_output",
            source_format=str(upstream_format or ""),
            target_format=str(client_format or ""),
            details=conversion_details,
        )
        _record_conversion_diagnostic(
            request_id,
            attempt,
            error,
            stage="response",
            source_format=str(upstream_format or ""),
            target_format=str(client_format or ""),
            context={
                "client_request": request_payload,
                "upstream_response": upstream_response,
                "client_response": client_response,
            },
        )
    except Exception:
        pass
    attempt_errors.append(f"{attempt.provider}:200:empty_visible_output")
    print(
        f"[proxy] EMPTY VISIBLE OUTPUT req={request_id} {_h(attempt.provider)}: retrying next provider",
        flush=True,
    )


def _close_upstream_conn(conn) -> None:
    """Best-effort close of an upstream stream response/connection.

    Safe to call with None or an already-consumed/closed response. Guarantees the
    underlying socket is released on every attempt path (success, retry, error)
    instead of waiting for GC, which otherwise leaks sockets during failover."""
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _open_stream_with_compat_retry(
    request_id,
    attempt,
    payload,
    *,
    proxy_url=None,
    remaining_timeout_s=None,
    first_byte_timeout_s=None,
    attempt_started_at=None,
):
    same_key_retries = _same_key_retries_for_transient_errors()
    attempt_payload = payload
    started_at = attempt_started_at or time.time()
    call_started = time.monotonic()

    def first_event_remaining():
        return _remaining_first_event_timeout(started_at, first_byte_timeout_s)

    try:
        return _current_rt().upstream_client.open_stream(
            attempt.url,
            attempt.headers,
            attempt_payload,
            proxy_url=proxy_url,
            remaining_timeout_s=remaining_timeout_s,
            first_byte_timeout_s=first_event_remaining(),
        )
    except HTTPError as e:
        status, error_body, headers = _http_error_details(e)
        token_retry_payload = alternate_output_token_payload(
            attempt_payload,
            upstream_format=attempt.upstream_format,
            status=status,
            error_body=error_body,
        )
        if token_retry_payload is not None:
            _record_failed_attempt(
                request_id,
                attempt,
                error_type="provider_compat",
                http_status=int(status),
                reason="output_token_field_retry",
                diagnostics=_upstream_error_diagnostics("provider_compat_retry", error_body),
            )
            stream = _current_rt().upstream_client.open_stream(
                attempt.url,
                attempt.headers,
                token_retry_payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                first_byte_timeout_s=first_event_remaining(),
            )
            payload.clear()
            payload.update(token_retry_payload)
            return stream
        reasoning_stream, status, error_body, headers = _retry_reasoning_compat(
            request_id,
            attempt,
            attempt_payload,
            status,
            error_body,
            headers,
            lambda rp: _current_rt().upstream_client.open_stream(
                attempt.url,
                attempt.headers,
                rp,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                first_byte_timeout_s=first_event_remaining(),
            ),
        )
        if reasoning_stream is not None:
            return reasoning_stream
        if (
            int(status) in (400, 404)
            and _has_forced_tool_choice(payload)
            and scheduler_policy.should_downgrade_tool_choice(attempt.upstream_format, error_body)
        ):
            _downgrade_tool_choice_for_retry(payload, attempt.upstream_format)
            _record_failed_attempt(
                request_id,
                attempt,
                error_type="provider_compat",
                http_status=int(status) if status else None,
                reason="tool_choice_auto_retry",
                diagnostics=_upstream_error_diagnostics("provider_compat_retry", error_body),
            )
            print(
                f"[proxy] tool_choice downgraded to auto for stream retry req={request_id} {_h(attempt.provider)}",
                flush=True,
            )
            return _current_rt().upstream_client.open_stream(
                attempt.url,
                attempt.headers,
                payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                first_byte_timeout_s=first_event_remaining(),
            )
        if same_key_retries > 0 and _is_same_key_retryable_http(status, error_body, attempt_payload.get("model", "")):
            print(
                f"[proxy] same-key stream retry req={request_id} {_h(attempt.provider)} "
                f"status={int(status) if status else 0}",
                flush=True,
            )
            retry_payload = dict(attempt_payload)
            try:
                return _current_rt().upstream_client.open_stream(
                    attempt.url,
                    attempt.headers,
                    retry_payload,
                    proxy_url=proxy_url,
                    remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                    first_byte_timeout_s=first_event_remaining(),
                )
            except HTTPError as retry_error:
                status, error_body, headers = _http_error_details(retry_error)
        raise CachedHTTPError(status, error_body, headers)
    except (URLError, socket.timeout) as e:
        if same_key_retries > 0 and not isinstance(e, (socket.timeout, TimeoutError)):
            print(
                f"[proxy] same-key stream retry req={request_id} {_h(attempt.provider)} transport_error",
                flush=True,
            )
            retry_payload = dict(attempt_payload)
            return _current_rt().upstream_client.open_stream(
                attempt.url,
                attempt.headers,
                retry_payload,
                proxy_url=proxy_url,
                remaining_timeout_s=_retry_remaining_budget(remaining_timeout_s, call_started),
                first_byte_timeout_s=first_event_remaining(),
            )
        raise


# True streaming: upstream OpenAI SSE to Anthropic SSE.

def _stream_prefetch_bounds():
    """Read prelude bounds from routing config. 0 disables a bound."""
    routing = (_current_rt().config.get("routing") or {})
    try:
        max_lines = int(routing.get("stream_prefetch_max_lines", 128))
    except Exception:
        max_lines = 128
    try:
        max_bytes = int(routing.get("stream_prefetch_max_bytes", 65536))
    except Exception:
        max_bytes = 65536
    return max_lines, max_bytes


def _prefetch_first_stream_line(upstream, timeout_s, *, client_disconnect_fn=None):
    max_lines, max_bytes = _stream_prefetch_bounds()
    return prefetch_first_stream_line(upstream, timeout_s, client_disconnect_fn=client_disconnect_fn)


def _prefetch_initial_stream_lines(upstream, timeout_s, *, client_disconnect_fn=None):
    # prefetch_initial_stream_lines only buffers skipped lines when
    # preserve_skipped=True (native pass-through). The bounds protect that path.
    max_lines, max_bytes = _stream_prefetch_bounds()
    return prefetch_initial_stream_lines(
        upstream,
        timeout_s,
        preserve_skipped=True,
        max_skipped_lines=max_lines,
        max_skipped_bytes=max_bytes,
        client_disconnect_fn=client_disconnect_fn,
    )


def do_stream(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s=None,
    read_timeout_s=None,
    initial_lines=None,
    conversion_context=None,
    on_conversion_error=None,
):
    return stream_openai_sse_to_anthropic(
        upstream,
        wfile,
        original_model,
        first_byte_timeout_s=first_byte_timeout_s,
        read_timeout_s=read_timeout_s,
        initial_lines=initial_lines,
        conversion_context=conversion_context,
        on_conversion_error=on_conversion_error,
    )

# HTTP Handler.

import admin_routes


def _header_safe(value) -> str:
    """Return a header value the http.server latin-1 encoder accepts.

    ``BaseHTTPRequestHandler`` encodes header values as latin-1, so a non-ASCII
    provider or model name (e.g. "硅基流动") raises ``UnicodeEncodeError`` from
    ``send_header`` *after* the status line is already buffered. That corrupts
    the whole response: the client reads the stale status line and its
    ``Content-Length``, so it sees ``200`` plus a truncated body. Trace headers
    are optional decoration, so escape the value instead of failing the request.
    The dashboard decodes the ``\\uXXXX`` form back to the original text.
    """
    text = str(value if value is not None else "")
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return text.encode("unicode_escape").decode("ascii")

class Handler(BaseHTTPRequestHandler, admin_routes.AdminRoutesMixin):
    def setup(self):
        super().setup()
        # Disable Nagle's algorithm so SSE events are sent immediately,
        # not buffered by TCP kernel.
        try:
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        # NC1: bound client-socket receive time to prevent Slowloris-style
        # resource exhaustion. A client that opens a connection and trickles
        # the request body (or headers) can otherwise pin a worker thread
        # indefinitely. This timeout covers header/body reads and any blocked
        # write to a stalled client; active streams are unaffected because the
        # thread waits on the *upstream* socket (which has its own timeout)
        # between SSE writes, not on the client socket.
        try:
            self.request.settimeout(_client_socket_timeout_s())
        except OSError:
            pass

    def _send_route_trace_headers(self, attempt, key_masked=None):
        """Inject routing trace headers so the dashboard Playground can display
        which provider/key was selected for this request."""
        try:
            self.send_header("X-Route-Provider", _header_safe(attempt.provider))
            self.send_header("X-Route-Key", _header_safe(key_masked))
            self.send_header("X-Route-Format", _header_safe(attempt.upstream_format))
            self.send_header("X-Route-Model", _header_safe(getattr(attempt, "provider_model", "")))
            self.send_header("X-Route-Attempt", _header_safe(attempt.attempt_no))
        except Exception:
            pass

    def _resp_json(self, data, status=200, extra_headers=None, etag=False):
        b = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            headers_obj = getattr(self, "headers", None)
            if_none_match = headers_obj.get("If-None-Match") if headers_obj is not None else None
            accept_enc = str(headers_obj.get("Accept-Encoding") or "").lower() if headers_obj is not None else ""
            response_etag = None
            if etag and status == 200:
                import hashlib
                response_etag = '"' + hashlib.sha256(b).hexdigest() + '"'
                if if_none_match == response_etag:
                    self.send_response(304)
                    self.send_header("ETag", response_etag)
                    self.end_headers()
                    return
            payload_bytes = b
            use_gzip = len(b) >= 2048 and "gzip" in accept_enc
            if use_gzip:
                payload_bytes = gzip.compress(b, compresslevel=4)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            if response_etag:
                self.send_header("ETag", response_etag)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, _header_safe(v))
            self.end_headers()
            self.wfile.write(payload_bytes)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, UnicodeEncodeError):
            # Client disconnected while receiving the response. UnicodeEncodeError
            # is a ValueError, not an OSError, and would otherwise escape to the
            # caller after the status line was already buffered.
            pass

    def _resp_json_cached(self, cache_key, producer, status=200, extra_headers=None, etag=False):
        """Serve a JSON response with cached serialized/gzipped bytes and ETag.

        Avoids rebuilding large snapshots (e.g. 1.1 MB capabilities), running
        json.dumps, hashing SHA-256, and gzipping on every poll or 304 check.
        """
        entry = None
        if status == 200 and cache_key is not None:
            with _JSON_RESPONSE_CACHE_LOCK:
                entry = _JSON_RESPONSE_CACHE.get(cache_key)
        if entry is None:
            data = producer()
            raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            gz = gzip.compress(raw, compresslevel=4) if len(raw) >= 2048 else None
            tag = ('"' + hashlib.sha256(raw).hexdigest() + '"') if etag and status == 200 else None
            entry = (raw, gz, tag)
            if status == 200 and cache_key is not None:
                with _JSON_RESPONSE_CACHE_LOCK:
                    if len(_JSON_RESPONSE_CACHE) >= 24:
                        _JSON_RESPONSE_CACHE.clear()
                    _JSON_RESPONSE_CACHE[cache_key] = entry
        raw, gz, response_etag = entry
        try:
            headers_obj = getattr(self, "headers", None)
            if_none_match = headers_obj.get("If-None-Match") if headers_obj is not None else None
            accept_enc = str(headers_obj.get("Accept-Encoding") or "").lower() if headers_obj is not None else ""
            if etag and response_etag and if_none_match == response_etag:
                self.send_response(304)
                self.send_header("ETag", response_etag)
                self.end_headers()
                return
            use_gzip = gz is not None and "gzip" in accept_enc
            payload_bytes = gz if use_gzip else raw
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            if response_etag:
                self.send_header("ETag", response_etag)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, _header_safe(v))
            self.end_headers()
            self.wfile.write(payload_bytes)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, UnicodeEncodeError):
            pass

    def _resp_bytes(self, data: bytes, *, content_type: str, status: int = 200, extra_headers=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            overridden = {str(k).lower() for k in (extra_headers or {})}
            if "cache-control" not in overridden:
                self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, _header_safe(v))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, UnicodeEncodeError):
            # Same as _resp_json: UnicodeEncodeError is a ValueError and would
            # otherwise escape after the status line was already buffered.
            pass

    def _resp_icons(self, endpoint: str):
        """品牌图标本地代理：/-/icons/<slug>.svg?type=color|mono（免鉴权）。

        图标是公开静态资源，<img> 发不出鉴权头，故不走 admin 鉴权；
        slug 经 icon_cache.normalize 严格校验，仅返回校验过的 SVG 字节。
        """
        from urllib.parse import unquote

        import icon_cache

        name = unquote(str(endpoint or "")).strip("/").lower()
        slug = name[:-4] if name.endswith(".svg") else name
        try:
            from urllib.parse import parse_qs, urlparse

            typ = (parse_qs(urlparse(self.path).query or "").get("type") or ["mono"])[0]
        except Exception:
            typ = "mono"
        data = icon_cache.get_icon(slug, typ)
        if data is None:
            return self._resp_json({"error": {"message": f"unknown icon: {endpoint}"}}, 404)
        return self._resp_bytes(
            data,
            content_type="image/svg+xml; charset=utf-8",
            extra_headers={"Cache-Control": "public, max-age=86400"},
        )

    def _resp_dashboard(self, endpoint: str):
        allowed = {
            "index.html": ("index.html", "text/html; charset=utf-8"),
            "styles.css": ("styles.css", "text/css; charset=utf-8"),
            "app.js": ("app.js", "application/javascript; charset=utf-8"),
        }
        endpoint = str(endpoint or "index.html").replace("\\", "/").strip("/")
        if not endpoint:
            endpoint = "index.html"
        if endpoint not in allowed:
            return self._resp_json({"error": {"message": f"unknown dashboard asset: {endpoint}"}}, 404)

        filename, content_type = allowed[endpoint]
        path = os.path.join(os.path.dirname(__file__), "dashboard", filename)
        try:
            st = os.stat(path)
        except OSError:
            return self._resp_json({"error": {"message": f"dashboard asset missing: {endpoint}"}}, 404)

        cache_sig = (int(st.st_mtime_ns), int(st.st_size))
        with _DASHBOARD_ASSET_CACHE_LOCK:
            cached = _DASHBOARD_ASSET_CACHE.get(endpoint)
        if cached is not None and cached[:2] == cache_sig:
            _, _, data, gz_data, asset_etag = cached
        else:
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                return self._resp_json({"error": {"message": f"dashboard asset missing: {endpoint}"}}, 404)
            import hashlib
            asset_etag = '"' + hashlib.sha256(data).hexdigest() + '"'
            gz_data = gzip.compress(data, compresslevel=5) if len(data) >= 1024 else None
            with _DASHBOARD_ASSET_CACHE_LOCK:
                _DASHBOARD_ASSET_CACHE[endpoint] = (cache_sig[0], cache_sig[1], data, gz_data, asset_etag)

        headers_obj = getattr(self, "headers", None)
        if_none_match = headers_obj.get("If-None-Match") if headers_obj is not None else None
        if if_none_match == asset_etag:
            try:
                self.send_response(304)
                self.send_header("ETag", asset_etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return

        accept_enc = str(headers_obj.get("Accept-Encoding") or "").lower() if headers_obj is not None else ""
        if gz_data is not None and "gzip" in accept_enc:
            return self._resp_bytes(
                gz_data,
                content_type=content_type,
                extra_headers={
                    "Cache-Control": "no-cache",
                    "ETag": asset_etag,
                    "Content-Encoding": "gzip",
                    "Vary": "Accept-Encoding",
                },
            )
        return self._resp_bytes(
            data,
            content_type=content_type,
            extra_headers={"Cache-Control": "no-cache", "ETag": asset_etag},
        )

    def _read_body_bounded(self):
        """Read the request body defensively.

        Returns (body_bytes, None) on success, or (b"", (error_dict, status)) when
        Content-Length is malformed (400) or exceeds the configured limit (413)."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return b"", ({"error": {"message": "invalid Content-Length"}}, 400)
        if length <= 0:
            return b"", None
        limit = _max_request_body_bytes()
        if limit > 0 and length > limit:
            return b"", ({"error": {"message": f"request body too large (max {limit} bytes)"}}, 413)
        return self.rfile.read(length), None

    def _read_json_body(self):
        body, err = self._read_body_bounded()
        if err is not None:
            return err
        if not body:
            return {}
        try:
            data = json.loads(body)
        except Exception as e:
            return {"error": {"message": f"invalid JSON: {e}"}}, 400
        if not isinstance(data, dict):
            return {"error": {"message": "JSON body must be an object"}}, 400
        return data

    MODELS = _default_models()

    def log_request_detail(self, prefix, path, headers, body=None):
        """Log request details to a file for debugging. Only active when PROXY_DEBUG=true."""
        if not DEBUG_LOG:
            return
        import datetime
        os.makedirs(LOG_DIR, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        with open(os.path.join(LOG_DIR, f"debug_{ts}_{prefix}.txt"), "w", encoding="utf-8") as f:
            f.write(f"Path: {str(path).split('?', 1)[0]}\n")
            # NC2: never write raw auth headers to disk — mask sensitive
            # values (Authorization, X-Admin-Key, Cookie, ...) before logging.
            f.write(f"Headers: {_redact_headers_for_log(headers)}\n")
            if body:
                f.write(f"Body:\n{body[:5000]}\n")

    # ---- Client virtual key auth (settings page: Client Keys) ----

    @staticmethod
    def _client_key_error(message, code, err_type="invalid_request_error"):
        return {"error": {"message": message, "type": err_type, "code": code}}

    def _bearer_token(self):
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (
            self.headers.get("X-Api-Key")
            or self.headers.get("x-api-key")
            # The admin console authenticates with X-Admin-Key; honoring it here
            # lets console traffic (playground, model list) ride the admin-key
            # bypass in _enforce_client_key instead of needing a client key.
            or self.headers.get("X-Admin-Key")
            or self.headers.get("x-admin-key")
            or ""
        ).strip()

    def _enforce_client_key(self, route, model=None):
        """Returns None when the request may proceed, else (payload, status).

        Open behavior: no keys configured (or section disabled) keeps client
        endpoints open for backward compatibility. The server admin key always
        bypasses client-key checks but is not attributed to any key quota.
        """
        try:
            if not CLIENT_KEYS.enabled or not CLIENT_KEYS.has_any_keys():
                return None
        except Exception:
            return None
        token = self._bearer_token()
        if not token:
            return (
                self._client_key_error(
                    "Missing API key. Provide a client key via Authorization: Bearer.",
                    "invalid_api_key",
                ),
                401,
            )
        try:
            owner_bypass = hmac.compare_digest(str(token), _admin_key())
        except TypeError:
            # compare_digest requires ASCII strs; a non-ASCII token can never
            # match the ASCII admin key this bypass is meant for.
            owner_bypass = False
        if owner_bypass:
            return None  # owner bypass; no key attribution
        record = CLIENT_KEYS.authenticate(token)
        if record is None:
            return (
                self._client_key_error("Invalid API key.", "invalid_api_key"),
                401,
            )
        ok, status, code, message = CLIENT_KEYS.check_access(record, model=model)
        if not ok:
            err_type = "rate_limit_error" if status == 429 else "invalid_request_error"
            return (self._client_key_error(message, code, err_type), status)
        CLIENT_KEYS.stamp_rate_limit(record["id"])
        _client_key_tls.ctx = {
            "id": record["id"],
            "name": record.get("name") or "",
            "masked": CLIENT_KEYS.masked_preview(record),
            "models": record.get("models", "*"),
        }
        return None

    def do_GET(self):
        try:
            return self._do_GET_impl()
        finally:
            _client_key_tls.ctx = None
            _clear_request_rt()

    def _do_GET_impl(self):
        from urllib.parse import urlparse
        clean_path = urlparse(self.path).path
        route = classify_get(clean_path)
        if _should_log_each_request():
            print(f"[proxy] GET {clean_path}")
        self.log_request_detail("GET", self.path, self.headers)
        if route.endpoint == "health":
            self._resp_json({"status": "ok"})
        elif route.family == "icons":
            self._resp_icons(route.endpoint)
        elif route.family == "dashboard":
            self._resp_dashboard(route.endpoint)
        elif route.family == "admin":
            self._resp_admin(route.endpoint)
        elif route.endpoint == "models" and route.implemented:
            models_auth_error = self._enforce_client_key(route)
            if models_auth_error is not None:
                return self._resp_json(models_auth_error[0], models_auth_error[1])
            rt = _request_runtime()
            models_source = str((rt.config.get("models") or {}).get("models_source", "first_healthy_provider"))
            if models_source in ("first_healthy_provider", "union"):
                if _should_log_each_request():
                    print(f"[proxy] Models: using saved capabilities ({models_source})")
                models_payload = model_registry.models_from_capabilities(rt.config, rt.router)
            else:
                if _should_log_each_request():
                    print(f"[proxy] Models: using hardcoded list")
                models_payload = self.MODELS
            # A key with a model allowlist must not see models it cannot call;
            # admin bypass / open mode keep scope '*' and the full catalog.
            scope = _client_key_models_scope()
            no_store = {"Cache-Control": "no-store"}
            if scope == "*" and isinstance(models_payload, dict):
                cache_key = (
                    "v1_models",
                    id(models_payload),
                    len(models_payload.get("data") or ()),
                    model_registry.models_version(),
                    model_registry.get_config_version(),
                )
                self._resp_json_cached(cache_key, lambda: models_payload, extra_headers=no_store)
            else:
                self._resp_json(
                    filter_models_payload(models_payload, scope),
                    extra_headers=no_store,
                )
        else:
            self._resp_json({"error": {"message": f"unknown endpoint: {self.path}"}}, 404)

    def _proxy_fatal_guard(self, exc, req, request_id, start_ts):
        """Last-resort safety net for chat/responses/aux proxy handlers.

        Mirrors the anthropic branch's guard: log loudly, close the
        observability record ONLY while the request is still active (a second
        record_request_end would double-count status and steal an in-flight
        slot from another request), and answer 502. Without this net, one
        exception between record_request_start and the attempt loop leaks the
        _active entry forever and requests_in_flight never returns to zero,
        which permanently freezes model discovery and pricing resolution.
        """
        dur_ms = int((time.time() - start_ts) * 1000)
        err_msg = f"{type(exc).__name__}: {str(exc)[:500]}"
        print(f"[proxy] FATAL req={request_id} {dur_ms}ms: {err_msg}", flush=True)
        if DEBUG_LOG:
            try:
                log_request(req, {"stream": bool((req or {}).get("stream"))}, {"error": err_msg}, None)
            except Exception:
                pass
        observability = None
        try:
            observability = _current_rt().observability
        except Exception:
            observability = globals().get("OBSERVABILITY")
        try:
            if observability is not None and observability.is_request_active(request_id):
                observability.record_request_end(request_id, status_code=502, error=err_msg)
        except Exception:
            pass
        try:
            # A handler can raise after the status line and headers were already
            # buffered (e.g. an unencodable header value). Flush that away first:
            # otherwise this 502 is appended to the half-written response and the
            # client parses the stale status line plus its Content-Length, so it
            # sees e.g. "200 OK" with a truncated body instead of a clean error.
            self._headers_buffer = []
        except Exception:
            pass
        try:
            return self._resp_json({"error": {"message": err_msg, "request_id": request_id}}, 502)
        except Exception:
            return None

    def _proxy_openai_chat_completions(self, req, request_id, start_ts):
        try:
            return self._proxy_openai_chat_completions_impl(req, request_id, start_ts)
        except Exception as e:
            return self._proxy_fatal_guard(e, req, request_id, start_ts)

    def _proxy_openai_chat_completions_impl(self, req, request_id, start_ts):
        # Snapshot the live runtime once so the whole request sees a consistent
        # (config, router, client, observability, audit) set even if a config
        # hot-swap happens concurrently in another thread. Local names shadow
        # the module globals for reads; nothing here reassigns them.
        rt = _request_runtime()
        _set_request_rt(rt)
        CONFIG = rt.config
        ROUTER = rt.router
        UPSTREAM_CLIENT = rt.upstream_client
        OBSERVABILITY = rt.observability
        is_stream = bool(req.get("stream", False))
        original_model = req.get("model", "")
        resolved_model = resolve_model(original_model or "", rt.config)
        canonical_model = resolved_model
        routing_trace = RoutingTrace()
        compatibility_profile = request_compatibility_profile(req, client_format=CHAT)
        OBSERVABILITY.record_request_start(
            request_id,
            client_format=CHAT,
            endpoint="chat_completions",
            model=canonical_model,
            stream=is_stream,
            path="/v1/chat/completions",
            routing_trace=routing_trace,
            reasoning_effort=_client_reasoning_effort(req, CHAT),
            client_key=_client_key_observability_ctx() or None,
            **_observability_request_meta(
                self,
                CONFIG,
                compatibility_profile,
            ),
        )
        msgs_count = len(req.get("messages", []))
        attempt_errors = []
        conversion_failures = []
        log_each = bool((CONFIG.get("observability") or {}).get("log_provider_on_each_request", False))
        if log_each:
            print(f"[proxy] openai passthrough stream={is_stream} model={_hmodel(original_model)} msgs={msgs_count}", flush=True)
            if resolved_model != original_model:
                print(f"[proxy] model alias: {original_model} -> {resolved_model}", flush=True)
        has_attempt = False
        total_start = time.time()
        routing_cfg = CONFIG.get("routing") or {}
        connect_t = int(routing_cfg.get("connect_timeout_s", 15))
        read_t = int(routing_cfg.get("read_timeout_s", 120))
        first_event_per_attempt_t, first_event_total_t = _first_event_budgets(CONFIG, compatibility_profile)
        first_event_deadline = total_start + first_event_total_t
        max_attempts = int(routing_cfg.get("max_attempts", 6))
        max_budget = (connect_t + read_t) * min(3, max(1, max_attempts))
        semantic_conversion_mode = _semantic_conversion_mode(CONFIG)
        allowed_formats, blocked_formats = _trace_format_compatibility(
            routing_trace, req, client_format=CHAT, candidate_formats=[CHAT, RESPONSES, ANTHROPIC, GOOGLE],
            mode=semantic_conversion_mode,
        )
        if blocked_formats and log_each:
            print(f"[proxy] req={request_id} format exclusions={blocked_formats}", flush=True)
        prepared_payloads = {}
        last_empty_output = None
        disconnect_fn = lambda: _is_client_disconnected(getattr(self, "connection", None))

        for attempt in ROUTER.iter_attempts(
            canonical_model,
            is_stream,
            request_id,
            client_headers=self.headers,
            client_format="chat_completions",
            allowed_upstream_formats=allowed_formats,
            compatibility_profile=compatibility_profile,
            allowed_providers=_client_key_allowed_providers(original_model),
            routing_trace=routing_trace,
        ):
            if has_attempt and disconnect_fn():
                print(f"[proxy] CLIENT DISCONNECTED req={request_id} before failover", flush=True)
                OBSERVABILITY.record_request_end(request_id, status_code=499, error="client_disconnected")
                return
            has_attempt = True
            elapsed = time.time() - total_start
            remaining = max(connect_t, int(max_budget - elapsed))
            key_masked = ROUTER.masked_key(attempt.key)
            if log_each:
                proxy_tag = f" proxy={mask_proxy_url(attempt.proxy_url)}" if attempt.proxy_url else " proxy=direct"
                print(
                    f"[proxy] req={request_id} attempt={attempt.attempt_no} {_hprov(attempt.provider)} {_hkey(key_masked)}{proxy_tag} format={attempt.upstream_format} model={_hmodel(canonical_model)} {_harrow('->')} {_hmodel(attempt.provider_model)}",
                    flush=True,
                )

            attempt_started = time.time()
            attempt_parameter_adaptations = []
            fmt = attempt.upstream_format
            output_token_field = _provider_output_token_field(CONFIG, attempt)
            anthropic_default_max_tokens = int((CONFIG.get("routing") or {}).get("anthropic_default_max_tokens", 4096))
            payload_cache_key = (fmt, output_token_field, anthropic_default_max_tokens)
            if payload_cache_key not in prepared_payloads:
                try:
                    prepared_payloads[payload_cache_key] = prepare_request_conversion(
                        CHAT,
                        fmt,
                        req,
                        resolve_model=resolve_model,
                        output_token_field=output_token_field,
                        anthropic_default_max_tokens=anthropic_default_max_tokens,
                        semantic_conversion_mode=semantic_conversion_mode,
                    )
                except ValueError as e:
                    conversion_failures.append(e)
                    _record_request_conversion_failure(request_id, attempt, CHAT, e, attempt_errors, duration_ms=_attempt_duration_ms(attempt_started), context=req)
                    continue
            prepared_request = prepared_payloads[payload_cache_key]
            payload = dict(prepared_request.payload)
            conversion_context = prepared_request.context
            if attempt.upstream_format != GOOGLE:
                # Google carries the model in the URL and switches streaming by
                # endpoint action; injecting model/stream would make the
                # generateContent body fail proto JSON validation.
                payload["model"] = attempt.provider_model
                payload["stream"] = is_stream if attempt.upstream_format in (CHAT, RESPONSES, ANTHROPIC) else False
            _force_chat_reasoning_content_if_needed(attempt, payload, log_each=log_each)
            _force_anthropic_thinking_if_needed(attempt, payload, log_each=log_each)
            actual_token_field = next((field for field in ("max_output_tokens", "max_completion_tokens", "max_tokens") if field in payload), output_token_field)
            attempt_parameter_adaptations = parameter_adaptations(req, client_format=CHAT, target_format=fmt, output_token_field=actual_token_field, anthropic_default_max_tokens=anthropic_default_max_tokens, semantic_conversion_mode=semantic_conversion_mode)
            effort_adaptation = _apply_reasoning_effort_override(payload, fmt, canonical_model, CONFIG)
            if effort_adaptation:
                attempt_parameter_adaptations.append(effort_adaptation)
                OBSERVABILITY.update_reasoning_effort(request_id, str(effort_adaptation.get("to") or ""))
            response_started = False
            upstream_conn = None
            stream_conversion_recorder = None
            upstream_data = None
            upstream_headers_ms = 0
            first_event_ms = 0
            generation_wait_ms = 0

            try:
                if is_stream:
                    adaptive_first_event_t = _adaptive_first_event_budget(
                        CONFIG,
                        compatibility_profile,
                        attempt.provider,
                        canonical_model,
                        OBSERVABILITY,
                        first_event_per_attempt_t,
                    )
                    candidate_first_event_t = _candidate_first_event_budget(
                        first_event_deadline, adaptive_first_event_t
                    )
                    upstream_conn = _open_stream_with_compat_retry(
                        request_id,
                        attempt,
                        payload,
                        proxy_url=attempt.proxy_url,
                        remaining_timeout_s=remaining,
                        first_byte_timeout_s=candidate_first_event_t,
                        attempt_started_at=attempt_started,
                    )
                    upstream_headers_ms = _attempt_duration_ms(attempt_started)
                    first_event_remaining = _remaining_first_event_timeout(
                        attempt_started, candidate_first_event_t
                    )
                    if attempt.upstream_format == CHAT and _native_stream_mode(CONFIG) == "guarded":
                        initial_lines = None
                    else:
                        initial_lines = _prefetch_initial_stream_lines(
                            upstream_conn, first_event_remaining, client_disconnect_fn=disconnect_fn
                        )
                    first_event_ms = _attempt_first_byte_ms(attempt_started)
                    generation_wait_ms = max(0, first_event_ms - upstream_headers_ms)
                    OBSERVABILITY.record_first_byte(request_id)

                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self._send_route_trace_headers(attempt, key_masked)
                    self.end_headers()
                    response_started = True

                    interval_ms, flush_bytes = _stream_flush_policy()
                    from stream_adapters import BufferedSSEWriter
                    bwfile = BufferedSSEWriter(self.wfile, interval_ms, flush_bytes)
                    _stream_aborted = False

                    try:
                        if attempt.upstream_format == CHAT:
                            stream_resp = relay_sse_stream(
                                upstream_conn,
                                bwfile,
                                initial_lines=initial_lines,
                                collect_usage=_native_stream_usage_mode(CONFIG) != "off",
                                read_timeout_s=read_t,
                                client_format="chat_completions",
                            )
                        elif attempt.upstream_format == RESPONSES:
                            stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, RESPONSES, CHAT, req)
                            stream_resp = stream_responses_sse_to_openai_chat(
                                upstream_conn,
                                bwfile,
                                original_model,
                                read_timeout_s=read_t,
                                initial_lines=initial_lines,
                                conversion_context=conversion_context,
                                on_conversion_error=stream_conversion_recorder,
                            )
                        elif attempt.upstream_format == GOOGLE:
                            stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, GOOGLE, CHAT, req)
                            stream_resp = stream_google_sse_to_openai_chat(
                                upstream_conn,
                                bwfile,
                                original_model,
                                read_timeout_s=read_t,
                                initial_lines=initial_lines,
                                conversion_context=conversion_context,
                                on_conversion_error=stream_conversion_recorder,
                            )
                        else:
                            stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, ANTHROPIC, CHAT, req)
                            stream_resp = stream_anthropic_sse_to_openai_chat(
                                upstream_conn,
                                bwfile,
                                original_model,
                                read_timeout_s=read_t,
                                initial_lines=initial_lines,
                                conversion_context=conversion_context,
                                on_conversion_error=stream_conversion_recorder,
                            )
                    except ClientDisconnectError:
                        _stream_aborted = True
                        raise
                    finally:
                        if not _stream_aborted:
                            bwfile.force_flush()

                    if stream_resp is None:
                        failure = _record_stream_result_failure(
                            request_id, attempt, stream_conversion_recorder, attempt_errors,
                            duration_ms=_attempt_duration_ms(attempt_started),
                        )
                        OBSERVABILITY.record_request_end(request_id, status_code=502, error=failure)
                        return
                    _router_report_success(ROUTER, attempt, latency_ms=first_event_ms)
                    OBSERVABILITY.record_attempt(
                        request_id,
                        attempt,
                        outcome="success",
                        usage=_response_usage(stream_resp),
                        duration_ms=_attempt_duration_ms(attempt_started),
                        first_byte_ms=first_event_ms,
                        upstream_headers_ms=upstream_headers_ms,
                        first_event_ms=first_event_ms,
                        generation_wait_ms=generation_wait_ms,
                        parameter_adaptations=attempt_parameter_adaptations,
                    )
                    OBSERVABILITY.record_request_end(request_id, status_code=200)
                    return

                raw_response = None
                if attempt.upstream_format == CHAT and _native_nonstream_mode(CONFIG) == "validated":
                    raw_response = _request_raw_with_compat_retry(
                        request_id,
                        attempt,
                        payload,
                        proxy_url=attempt.proxy_url,
                        remaining_timeout_s=remaining,
                    )
                    upstream_data = json.loads(raw_response)
                    client_response = upstream_data
                else:
                    upstream_data = _request_json_with_compat_retry(
                        request_id,
                        attempt,
                        payload,
                        proxy_url=attempt.proxy_url,
                        remaining_timeout_s=remaining,
                    )
                    client_response = convert_response(
                        attempt.upstream_format,
                        CHAT,
                        upstream_data,
                        original_model=original_model,
                        context=conversion_context,
                    )
                if _is_empty_visible_output(
                    CHAT,
                    client_response,
                    upstream_format=attempt.upstream_format,
                    upstream_response=upstream_data,
                ):
                    _record_empty_visible_output_failure(
                        request_id,
                        attempt,
                        attempt_errors,
                        client_format=CHAT,
                        client_response=client_response,
                        upstream_format=attempt.upstream_format,
                        upstream_response=upstream_data,
                        request_payload=payload,
                    )
                    last_empty_output = (attempt, raw_response, client_response, key_masked)
                    continue
                first_byte_ms = _attempt_first_byte_ms(attempt_started)
                _router_report_success(ROUTER, attempt, latency_ms=first_byte_ms)
                OBSERVABILITY.record_attempt(
                    request_id,
                    attempt,
                    outcome="success",
                    usage=_response_usage(client_response, upstream_data),
                    duration_ms=_attempt_duration_ms(attempt_started),
                    first_byte_ms=first_byte_ms,
                    parameter_adaptations=attempt_parameter_adaptations,
                )
                OBSERVABILITY.record_request_end(request_id, status_code=200)
                _route_hdrs = {
                    "X-Route-Provider": str(attempt.provider),
                    "X-Route-Key": str(key_masked or ""),
                    "X-Route-Format": str(attempt.upstream_format),
                    "X-Route-Model": str(getattr(attempt, "provider_model", "")),
                    "X-Route-Attempt": str(attempt.attempt_no),
                }
                if raw_response is not None:
                    return self._resp_bytes(raw_response, content_type="application/json", extra_headers=_route_hdrs)
                return self._resp_json(client_response, extra_headers=_route_hdrs)

            except (HTTPError, CachedHTTPError) as e:
                status, error_body, headers = _http_error_details(e)
                retry_after_s = parse_retry_after_seconds(headers.get("Retry-After"))
                decision = scheduler_policy.classify_http_error(
                    CONFIG,
                    int(status),
                    error_body=error_body,
                    model_name=payload.get("model", ""),
                )
                _record_upstream_http_failure(
                    request_id,
                    attempt,
                    status,
                    error_body,
                    decision,
                    retry_after_s,
                    attempt_errors,
                    duration_ms=_attempt_duration_ms(attempt_started),
                )
                if decision.stop_attempts:
                    break
                continue

            except ClientDisconnectError as e:
                print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                OBSERVABILITY.record_request_end(request_id, status_code=499, error="client_disconnected")
                return

            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
                if response_started:
                    print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                    OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                    return
                _record_transport_failure(request_id, attempt, e, attempt_errors, stage="client_disconnected", duration_ms=_attempt_duration_ms(attempt_started))
                continue

            except (URLError, socket.timeout) as e:
                # Once bytes were sent to the client, a disconnect-style error on
                # a write is the client going away, not an upstream failure.
                # Treat it as 499 and do NOT cool the provider/key.
                if response_started and is_client_disconnect_error(e):
                    print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                    OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                    return
                err_label = "timeout" if isinstance(e, socket.timeout) else "network_error"
                stage = "streaming_idle_timeout" if response_started and isinstance(e, socket.timeout) else _transport_stage_for_exception(e)
                if is_stream and isinstance(e, socket.timeout) and not response_started:
                    stage = "before_first_event"
                    err_label = "first_event_timeout"
                _record_transport_failure(
                    request_id,
                    attempt,
                    e,
                    attempt_errors,
                    reason=err_label,
                    stage=stage,
                    duration_ms=_attempt_duration_ms(attempt_started),
                    upstream_headers_ms=upstream_headers_ms,
                    first_event_ms=first_event_ms,
                    generation_wait_ms=generation_wait_ms,
                )
                if response_started:
                    OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                    return
                continue

            except Exception as e:
                if response_started:
                    print(f"[proxy] STREAM ERROR req={request_id} {_h(attempt.provider)}: {type(e).__name__}", flush=True)
                    _record_proxy_exception(
                        request_id, attempt, e, attempt_errors,
                        duration_ms=_attempt_duration_ms(attempt_started),
                        conversion_target=CHAT,
                        context={"client_request": req, "upstream_response": locals().get("upstream_data")},
                    )
                    OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                    return
                _record_proxy_exception(
                    request_id, attempt, e, attempt_errors,
                    duration_ms=_attempt_duration_ms(attempt_started),
                    conversion_target=CHAT,
                    context={"client_request": req, "upstream_response": locals().get("upstream_data")},
                )
                continue

            finally:
                _close_upstream_conn(upstream_conn)

        if not has_attempt:
            routing_trace.record(
                "no_candidate",
                stage="routing",
                owner="proxy_routing",
                canonical_model=canonical_model,
            )
            payload = _no_candidate_error(routing_trace, canonical_model)
            payload["error"]["request_id"] = request_id
            OBSERVABILITY.record_request_end(request_id, status_code=503, error=payload["error"]["message"])
            return self._resp_json(payload, 503)

        if conversion_failures and attempt_errors and all(":request_conversion:" in item for item in attempt_errors):
            payload = _conversion_failure_payload(conversion_failures[-1], request_id, client_format=CHAT)
            OBSERVABILITY.record_request_end(request_id, status_code=400, error=payload["error"]["message"])
            return self._resp_json(payload, 400)

        if last_empty_output is not None and _empty_output_fallback_enabled(CONFIG):
            fb_attempt, fb_raw, fb_client_resp, fb_key_masked = last_empty_output
            print(
                f"[proxy] EMPTY OUTPUT FALLBACK req={request_id} {_h(fb_attempt.provider)}: "
                "all candidates empty, returning truncated upstream response",
                flush=True,
            )
            OBSERVABILITY.record_request_end(request_id, status_code=200)
            fb_hdrs = {
                "X-Route-Provider": str(fb_attempt.provider),
                "X-Route-Key": str(fb_key_masked or ""),
                "X-Route-Format": str(fb_attempt.upstream_format),
                "X-Route-Model": str(getattr(fb_attempt, "provider_model", "")),
                "X-Route-Attempt": str(fb_attempt.attempt_no),
                "X-Route-Note": "empty-visible-output-fallback",
            }
            if fb_raw is not None:
                return self._resp_bytes(fb_raw, content_type="application/json", extra_headers=fb_hdrs)
            return self._resp_json(fb_client_resp, extra_headers=fb_hdrs)

        dur_ms = int((time.time() - start_ts) * 1000)
        detail_log = "; ".join(attempt_errors[-10:])
        print(f"[proxy] ALL ATTEMPTS FAILED req={request_id} {dur_ms}ms: {detail_log}", flush=True)
        err_msg = f"All upstream providers are currently unavailable (req={request_id}, {dur_ms}ms)"
        final_status = 504 if attempt_errors and all(":first_event_timeout:" in item for item in attempt_errors) else 502
        OBSERVABILITY.record_request_end(request_id, status_code=final_status, error=detail_log)
        return self._resp_json({"error": {"message": err_msg, "request_id": request_id}}, final_status)

    def _proxy_openai_responses(self, req, request_id, start_ts, path="/openai/v1/responses"):
        try:
            return self._proxy_openai_responses_impl(req, request_id, start_ts, path=path)
        except Exception as e:
            return self._proxy_fatal_guard(e, req, request_id, start_ts)

    def _proxy_openai_responses_impl(self, req, request_id, start_ts, path="/openai/v1/responses"):
        # Snapshot the live runtime once for whole-request consistency during
        # config hot-swap. See _proxy_openai_chat_completions for rationale.
        rt = _request_runtime()
        _set_request_rt(rt)
        CONFIG = rt.config
        ROUTER = rt.router
        UPSTREAM_CLIENT = rt.upstream_client
        OBSERVABILITY = rt.observability
        is_stream = bool(req.get("stream", False))
        original_model = req.get("model", "")
        resolved_model = resolve_model(original_model or "", rt.config)
        canonical_model = resolved_model
        routing_trace = RoutingTrace()
        compatibility_profile = request_compatibility_profile(req, client_format=RESPONSES)
        OBSERVABILITY.record_request_start(
            request_id,
            client_format=RESPONSES,
            endpoint="responses",
            model=canonical_model,
            stream=is_stream,
            path=path,
            routing_trace=routing_trace,
            reasoning_effort=_client_reasoning_effort(req, RESPONSES),
            client_key=_client_key_observability_ctx() or None,
            **_observability_request_meta(
                self,
                CONFIG,
                compatibility_profile,
            ),
        )
        semantic_conversion_mode = _semantic_conversion_mode(CONFIG)
        allowed_formats, blocked_formats = _trace_format_compatibility(
            routing_trace, req, client_format=RESPONSES, candidate_formats=[RESPONSES, CHAT, ANTHROPIC, GOOGLE],
            mode=semantic_conversion_mode,
        )
        attempt_errors = []
        conversion_failures = []
        log_each = bool((CONFIG.get("observability") or {}).get("log_provider_on_each_request", False))
        if blocked_formats and log_each:
            print(f"[proxy] req={request_id} format exclusions={blocked_formats}", flush=True)
        if log_each:
            print(f"[proxy] responses stream={is_stream} model={_hmodel(original_model)}", flush=True)
            if resolved_model != original_model:
                print(f"[proxy] model alias: {original_model} -> {resolved_model}", flush=True)
        has_attempt = False
        total_start = time.time()
        routing_cfg = CONFIG.get("routing") or {}
        connect_t = int(routing_cfg.get("connect_timeout_s", 15))
        read_t = int(routing_cfg.get("read_timeout_s", 120))
        first_event_per_attempt_t, first_event_total_t = _first_event_budgets(CONFIG, compatibility_profile)
        first_event_deadline = total_start + first_event_total_t
        max_attempts = int(routing_cfg.get("max_attempts", 6))
        max_budget = (connect_t + read_t) * min(3, max(1, max_attempts))
        prepared_payloads = {}
        last_empty_output = None
        disconnect_fn = lambda: _is_client_disconnected(getattr(self, "connection", None))

        for attempt in ROUTER.iter_attempts(
            canonical_model,
            is_stream,
            request_id,
            client_headers=self.headers,
            client_format="responses",
            allowed_upstream_formats=allowed_formats,
            compatibility_profile=compatibility_profile,
            allowed_providers=_client_key_allowed_providers(original_model),
            routing_trace=routing_trace,
        ):
            if has_attempt and disconnect_fn():
                print(f"[proxy] CLIENT DISCONNECTED req={request_id} before failover", flush=True)
                OBSERVABILITY.record_request_end(request_id, status_code=499, error="client_disconnected")
                return
            has_attempt = True
            elapsed = time.time() - total_start
            remaining = max(connect_t, int(max_budget - elapsed))
            key_masked = ROUTER.masked_key(attempt.key)
            if log_each:
                proxy_tag = f" proxy={mask_proxy_url(attempt.proxy_url)}" if attempt.proxy_url else " proxy=direct"
                print(
                    f"[proxy] req={request_id} attempt={attempt.attempt_no} {_hprov(attempt.provider)} {_hkey(key_masked)}{proxy_tag} format={attempt.upstream_format} model={_hmodel(canonical_model)} {_harrow('->')} {_hmodel(attempt.provider_model)}",
                    flush=True,
                )

            attempt_started = time.time()
            attempt_parameter_adaptations = []
            fmt = attempt.upstream_format
            output_token_field = _provider_output_token_field(CONFIG, attempt)
            anthropic_default_max_tokens = int((CONFIG.get("routing") or {}).get("anthropic_default_max_tokens", 4096))
            payload_cache_key = (fmt, output_token_field, anthropic_default_max_tokens)
            if payload_cache_key not in prepared_payloads:
                try:
                    prepared_payloads[payload_cache_key] = prepare_request_conversion(
                        RESPONSES,
                        fmt,
                        req,
                        resolve_model=resolve_model,
                        output_token_field=output_token_field,
                        anthropic_default_max_tokens=anthropic_default_max_tokens,
                        semantic_conversion_mode=semantic_conversion_mode,
                    )
                except ValueError as e:
                    conversion_failures.append(e)
                    _record_request_conversion_failure(request_id, attempt, RESPONSES, e, attempt_errors, duration_ms=_attempt_duration_ms(attempt_started), context=req)
                    continue
            prepared_request = prepared_payloads[payload_cache_key]
            payload = dict(prepared_request.payload)
            conversion_context = prepared_request.context
            if attempt.upstream_format != GOOGLE:
                payload["model"] = attempt.provider_model
                payload["stream"] = is_stream if attempt.upstream_format in (RESPONSES, CHAT, ANTHROPIC) else False
            _force_chat_reasoning_content_if_needed(attempt, payload, log_each=log_each)
            _force_anthropic_thinking_if_needed(attempt, payload, log_each=log_each)
            actual_token_field = next((field for field in ("max_output_tokens", "max_completion_tokens", "max_tokens") if field in payload), output_token_field)
            attempt_parameter_adaptations = parameter_adaptations(req, client_format=RESPONSES, target_format=fmt, output_token_field=actual_token_field, anthropic_default_max_tokens=anthropic_default_max_tokens, semantic_conversion_mode=semantic_conversion_mode)
            effort_adaptation = _apply_reasoning_effort_override(payload, fmt, canonical_model, CONFIG)
            if effort_adaptation:
                attempt_parameter_adaptations.append(effort_adaptation)
                OBSERVABILITY.update_reasoning_effort(request_id, str(effort_adaptation.get("to") or ""))

            response_started = False
            upstream_conn = None
            stream_conversion_recorder = None
            upstream_data = None
            upstream_headers_ms = 0
            first_event_ms = 0
            generation_wait_ms = 0
            try:
                if is_stream:
                    adaptive_first_event_t = _adaptive_first_event_budget(
                        CONFIG,
                        compatibility_profile,
                        attempt.provider,
                        canonical_model,
                        OBSERVABILITY,
                        first_event_per_attempt_t,
                    )
                    candidate_first_event_t = _candidate_first_event_budget(
                        first_event_deadline, adaptive_first_event_t
                    )
                    upstream_conn = _open_stream_with_compat_retry(
                        request_id,
                        attempt,
                        payload,
                        proxy_url=attempt.proxy_url,
                        remaining_timeout_s=remaining,
                        first_byte_timeout_s=candidate_first_event_t,
                        attempt_started_at=attempt_started,
                    )
                    upstream_headers_ms = _attempt_duration_ms(attempt_started)
                    first_event_remaining = _remaining_first_event_timeout(
                        attempt_started, candidate_first_event_t
                    )
                    if attempt.upstream_format == RESPONSES and _native_stream_mode(CONFIG) == "guarded":
                        initial_lines = None
                    elif attempt.upstream_format in (RESPONSES, ANTHROPIC, GOOGLE):
                        initial_lines = _prefetch_initial_stream_lines(
                            upstream_conn, first_event_remaining, client_disconnect_fn=disconnect_fn
                        )
                    else:
                        first_line = _prefetch_first_stream_line(
                            upstream_conn, first_event_remaining, client_disconnect_fn=disconnect_fn
                        )
                        initial_lines = [first_line] if first_line else None
                    first_event_ms = _attempt_first_byte_ms(attempt_started)
                    generation_wait_ms = max(0, first_event_ms - upstream_headers_ms)
                    OBSERVABILITY.record_first_byte(request_id)

                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self._send_route_trace_headers(attempt, key_masked)
                    self.end_headers()
                    response_started = True

                    interval_ms, flush_bytes = _stream_flush_policy()
                    from stream_adapters import BufferedSSEWriter
                    bwfile = BufferedSSEWriter(self.wfile, interval_ms, flush_bytes)
                    _stream_aborted = False

                    stream_resp = None
                    try:
                        if attempt.upstream_format == RESPONSES:
                            stream_resp = relay_sse_stream(
                                upstream_conn,
                                bwfile,
                                initial_lines=initial_lines,
                                collect_usage=_native_stream_usage_mode(CONFIG) != "off",
                                read_timeout_s=read_t,
                                client_format="responses",
                                conversion_context=conversion_context,
                            )
                        elif attempt.upstream_format == CHAT:
                            stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, CHAT, RESPONSES, req)
                            stream_resp = stream_openai_sse_to_responses(
                                upstream_conn,
                                bwfile,
                                original_model,
                                read_timeout_s=read_t,
                                initial_lines=initial_lines,
                                conversion_context=conversion_context,
                                on_conversion_error=stream_conversion_recorder,
                            )
                        elif attempt.upstream_format == GOOGLE:
                            stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, GOOGLE, RESPONSES, req)
                            stream_resp = stream_google_sse_to_responses(
                                upstream_conn,
                                bwfile,
                                original_model,
                                read_timeout_s=read_t,
                                initial_lines=initial_lines,
                                conversion_context=conversion_context,
                                on_conversion_error=stream_conversion_recorder,
                            )
                        else:
                            stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, ANTHROPIC, RESPONSES, req)
                            stream_resp = stream_anthropic_sse_to_responses(
                                upstream_conn,
                                bwfile,
                                original_model,
                                read_timeout_s=read_t,
                                initial_lines=initial_lines,
                                conversion_context=conversion_context,
                                on_conversion_error=stream_conversion_recorder,
                            )
                    except ClientDisconnectError:
                        _stream_aborted = True
                        raise
                    finally:
                        if not _stream_aborted:
                            bwfile.force_flush()

                    if stream_resp is None:
                        failure = _record_stream_result_failure(
                            request_id, attempt, stream_conversion_recorder, attempt_errors,
                            duration_ms=_attempt_duration_ms(attempt_started),
                        )
                        OBSERVABILITY.record_request_end(request_id, status_code=502, error=failure)
                        return
                    _router_report_success(ROUTER, attempt, latency_ms=first_event_ms)
                    OBSERVABILITY.record_attempt(
                        request_id,
                        attempt,
                        outcome="success",
                        usage=_response_usage(stream_resp),
                        duration_ms=_attempt_duration_ms(attempt_started),
                        first_byte_ms=first_event_ms,
                        upstream_headers_ms=upstream_headers_ms,
                        first_event_ms=first_event_ms,
                        generation_wait_ms=generation_wait_ms,
                        parameter_adaptations=attempt_parameter_adaptations,
                    )
                    OBSERVABILITY.record_request_end(request_id, status_code=200)
                    return

                raw_response = None
                if attempt.upstream_format == RESPONSES and _native_nonstream_mode(CONFIG) == "validated":
                    raw_response = _request_raw_with_compat_retry(
                        request_id,
                        attempt,
                        payload,
                        proxy_url=attempt.proxy_url,
                        remaining_timeout_s=remaining,
                    )
                    upstream_data = json.loads(raw_response)
                    client_response = upstream_data
                else:
                    upstream_data = _request_json_with_compat_retry(
                        request_id,
                        attempt,
                        payload,
                        proxy_url=attempt.proxy_url,
                        remaining_timeout_s=remaining,
                    )
                    client_response = convert_response(
                        attempt.upstream_format,
                        RESPONSES,
                        upstream_data,
                        original_model=original_model,
                        context=conversion_context,
                    )
                if _is_empty_visible_output(
                    RESPONSES,
                    client_response,
                    upstream_format=attempt.upstream_format,
                    upstream_response=upstream_data,
                ):
                    _record_empty_visible_output_failure(
                        request_id,
                        attempt,
                        attempt_errors,
                        client_format=RESPONSES,
                        client_response=client_response,
                        upstream_format=attempt.upstream_format,
                        upstream_response=upstream_data,
                        request_payload=payload,
                    )
                    last_empty_output = (attempt, raw_response, client_response, key_masked)
                    continue
                first_byte_ms = _attempt_first_byte_ms(attempt_started)
                _router_report_success(ROUTER, attempt, latency_ms=first_byte_ms)
                OBSERVABILITY.record_attempt(
                    request_id,
                    attempt,
                    outcome="success",
                    usage=_response_usage(client_response, upstream_data),
                    duration_ms=_attempt_duration_ms(attempt_started),
                    first_byte_ms=first_byte_ms,
                    parameter_adaptations=attempt_parameter_adaptations,
                )
                OBSERVABILITY.record_request_end(request_id, status_code=200)
                _route_hdrs = {
                    "X-Route-Provider": str(attempt.provider),
                    "X-Route-Key": str(key_masked or ""),
                    "X-Route-Format": str(attempt.upstream_format),
                    "X-Route-Model": str(getattr(attempt, "provider_model", "")),
                    "X-Route-Attempt": str(attempt.attempt_no),
                }
                if raw_response is not None:
                    return self._resp_bytes(raw_response, content_type="application/json", extra_headers=_route_hdrs)
                return self._resp_json(client_response, extra_headers=_route_hdrs)

            except (HTTPError, CachedHTTPError) as e:
                status, error_body, headers = _http_error_details(e)
                retry_after_s = parse_retry_after_seconds(headers.get("Retry-After"))
                decision = scheduler_policy.classify_http_error(
                    CONFIG,
                    int(status),
                    error_body=error_body,
                    model_name=payload.get("model", ""),
                )
                _record_upstream_http_failure(
                    request_id,
                    attempt,
                    status,
                    error_body,
                    decision,
                    retry_after_s,
                    attempt_errors,
                    duration_ms=_attempt_duration_ms(attempt_started),
                )
                if decision.stop_attempts:
                    break
                continue

            except ClientDisconnectError as e:
                print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                OBSERVABILITY.record_request_end(request_id, status_code=499, error="client_disconnected")
                return

            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
                if response_started:
                    print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                    OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                    return
                _record_transport_failure(request_id, attempt, e, attempt_errors, stage="client_disconnected", duration_ms=_attempt_duration_ms(attempt_started))
                continue

            except (URLError, socket.timeout) as e:
                # Once bytes were sent to the client, a disconnect-style error on
                # a write is the client going away, not an upstream failure.
                # Treat it as 499 and do NOT cool the provider/key.
                if response_started and is_client_disconnect_error(e):
                    print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                    OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                    return
                err_label = "timeout" if isinstance(e, socket.timeout) else "network_error"
                stage = "streaming_idle_timeout" if response_started and isinstance(e, socket.timeout) else _transport_stage_for_exception(e)
                if is_stream and isinstance(e, socket.timeout) and not response_started:
                    stage = "before_first_event"
                    err_label = "first_event_timeout"
                _record_transport_failure(
                    request_id,
                    attempt,
                    e,
                    attempt_errors,
                    reason=err_label,
                    stage=stage,
                    duration_ms=_attempt_duration_ms(attempt_started),
                    upstream_headers_ms=upstream_headers_ms,
                    first_event_ms=first_event_ms,
                    generation_wait_ms=generation_wait_ms,
                )
                if response_started:
                    OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                    return
                continue

            except Exception as e:
                if response_started:
                    print(f"[proxy] STREAM ERROR req={request_id} {_h(attempt.provider)}: {type(e).__name__}", flush=True)
                    _record_proxy_exception(
                        request_id, attempt, e, attempt_errors,
                        duration_ms=_attempt_duration_ms(attempt_started),
                        conversion_target=RESPONSES,
                        context={"client_request": req, "upstream_response": locals().get("upstream_data")},
                    )
                    OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                    return
                _record_proxy_exception(
                    request_id, attempt, e, attempt_errors,
                    duration_ms=_attempt_duration_ms(attempt_started),
                    conversion_target=RESPONSES,
                    context={"client_request": req, "upstream_response": locals().get("upstream_data")},
                )
                continue

            finally:
                _close_upstream_conn(upstream_conn)

        if not has_attempt:
            routing_trace.record(
                "no_candidate",
                stage="routing",
                owner="proxy_routing",
                canonical_model=canonical_model,
            )
            payload = _no_candidate_error(routing_trace, canonical_model)
            payload["error"]["request_id"] = request_id
            OBSERVABILITY.record_request_end(request_id, status_code=503, error=payload["error"]["message"])
            return self._resp_json(payload, 503)

        if conversion_failures and attempt_errors and all(":request_conversion:" in item for item in attempt_errors):
            payload = _conversion_failure_payload(conversion_failures[-1], request_id, client_format=RESPONSES)
            OBSERVABILITY.record_request_end(request_id, status_code=400, error=payload["error"]["message"])
            return self._resp_json(payload, 400)

        if last_empty_output is not None and _empty_output_fallback_enabled(CONFIG):
            fb_attempt, fb_raw, fb_client_resp, fb_key_masked = last_empty_output
            print(
                f"[proxy] EMPTY OUTPUT FALLBACK req={request_id} {_h(fb_attempt.provider)}: "
                "all candidates empty, returning truncated upstream response",
                flush=True,
            )
            OBSERVABILITY.record_request_end(request_id, status_code=200)
            fb_hdrs = {
                "X-Route-Provider": str(fb_attempt.provider),
                "X-Route-Key": str(fb_key_masked or ""),
                "X-Route-Format": str(fb_attempt.upstream_format),
                "X-Route-Model": str(getattr(fb_attempt, "provider_model", "")),
                "X-Route-Attempt": str(fb_attempt.attempt_no),
                "X-Route-Note": "empty-visible-output-fallback",
            }
            if fb_raw is not None:
                return self._resp_bytes(fb_raw, content_type="application/json", extra_headers=fb_hdrs)
            return self._resp_json(fb_client_resp, extra_headers=fb_hdrs)

        dur_ms = int((time.time() - start_ts) * 1000)
        detail_log = "; ".join(attempt_errors[-10:])
        print(f"[proxy] ALL ATTEMPTS FAILED req={request_id} {dur_ms}ms: {detail_log}", flush=True)
        err_msg = f"All upstream providers are currently unavailable (req={request_id}, {dur_ms}ms)"
        final_status = 504 if attempt_errors and all(":first_event_timeout:" in item for item in attempt_errors) else 502
        OBSERVABILITY.record_request_end(request_id, status_code=final_status, error=detail_log)
        return self._resp_json({"error": {"message": err_msg, "request_id": request_id}}, final_status)

    def _proxy_openai_aux(self, req, request_id, start_ts, *, endpoint: str, upstream_path: str, client_format: str):
        try:
            return self._proxy_openai_aux_impl(
                req, request_id, start_ts, endpoint=endpoint, upstream_path=upstream_path, client_format=client_format
            )
        except Exception as e:
            return self._proxy_fatal_guard(e, req, request_id, start_ts)

    def _proxy_openai_aux_impl(self, req, request_id, start_ts, *, endpoint: str, upstream_path: str, client_format: str):
        """Non-streaming passthrough for OpenAI-compatible auxiliary endpoints
        (embeddings, image generations): same routing/failover/observability as
        chat, but no format conversion and no stream handling."""
        rt = _request_runtime()
        _set_request_rt(rt)
        CONFIG = rt.config
        ROUTER = rt.router
        UPSTREAM_CLIENT = rt.upstream_client
        OBSERVABILITY = rt.observability
        original_model = req.get("model", "")
        resolved_model = resolve_model(original_model or "", rt.config)
        canonical_model = resolved_model
        routing_trace = RoutingTrace()
        OBSERVABILITY.record_request_start(
            request_id,
            client_format=client_format,
            endpoint=endpoint,
            model=canonical_model,
            stream=False,
            path=upstream_path,
            routing_trace=routing_trace,
            client_key=_client_key_observability_ctx() or None,
            **_observability_request_meta(self, CONFIG),
        )
        attempt_errors = []
        has_attempt = False
        routing_cfg = CONFIG.get("routing") or {}
        connect_t = int(routing_cfg.get("connect_timeout_s", 15))
        # Image generation can take far longer than a chat turn; keep the full
        # configured read budget per attempt instead of the chat-style budget.
        read_t = int(routing_cfg.get("read_timeout_s", 120))
        max_attempts = int(routing_cfg.get("max_attempts", 6))
        total_start = time.time()
        max_budget = (connect_t + read_t) * min(3, max(1, max_attempts))
        if original_model != resolved_model:
            print(f"[proxy] model alias: {original_model} -> {resolved_model}", flush=True)

        for attempt in ROUTER.iter_attempts(
            canonical_model,
            False,
            request_id,
            client_headers=self.headers,
            client_format=client_format,
            allowed_upstream_formats=[client_format, CHAT],
            allowed_providers=_client_key_allowed_providers(original_model),
            routing_trace=routing_trace,
        ):
            has_attempt = True
            remaining = max(connect_t, int(max_budget - (time.time() - total_start)))
            key_masked = ROUTER.masked_key(attempt.key)
            attempt_started = time.time()
            base_url = str(((CONFIG.get("providers") or {}).get(attempt.provider) or {}).get("base_url") or "")
            if attempt.upstream_format == client_format:
                # The provider declares this auxiliary endpoint, so the router
                # already resolved formats.<fmt>.path for it (Azure, Cohere and
                # self-hosted gateways do not share /v1/embeddings or /v1/rerank).
                aux_attempt = attempt
            elif base_url:
                # Chat-only provider serving an auxiliary endpoint: keep the
                # historical "base_url + conventional path" behaviour.
                aux_attempt = dataclasses.replace(attempt, url=join_base_url(base_url, upstream_path))
            else:
                aux_attempt = attempt
            payload = dict(req)
            payload["model"] = attempt.provider_model
            payload.pop("stream", None)
            payload.pop("reasoning_effort", None)
            payload.pop("reasoning", None)

            try:
                upstream_data, first_byte_ms = _request_json_once_with_timing(
                    aux_attempt,
                    payload,
                    proxy_url=attempt.proxy_url,
                    remaining_timeout_s=remaining,
                )
                OBSERVABILITY.record_first_byte(request_id, first_byte_ms)
                _router_report_success(ROUTER, attempt, latency_ms=first_byte_ms)
                OBSERVABILITY.record_attempt(
                    request_id,
                    attempt,
                    outcome="success",
                    usage=_response_usage(upstream_data),
                    duration_ms=_attempt_duration_ms(attempt_started),
                    first_byte_ms=first_byte_ms,
                )
                OBSERVABILITY.record_request_end(request_id, status_code=200)
                _route_hdrs = {
                    "X-Route-Provider": str(attempt.provider),
                    "X-Route-Key": str(key_masked or ""),
                    "X-Route-Format": str(attempt.upstream_format),
                    "X-Route-Model": str(getattr(attempt, "provider_model", "")),
                    "X-Route-Attempt": str(attempt.attempt_no),
                }
                return self._resp_json(upstream_data, extra_headers=_route_hdrs)

            except (HTTPError, CachedHTTPError) as e:
                status, error_body, headers = _http_error_details(e)
                retry_after_s = parse_retry_after_seconds(headers.get("Retry-After"))
                decision = scheduler_policy.classify_http_error(
                    CONFIG,
                    int(status),
                    error_body=error_body,
                    model_name=str(payload.get("model", "")),
                )
                _record_upstream_http_failure(
                    request_id,
                    attempt,
                    status,
                    error_body,
                    decision,
                    retry_after_s,
                    attempt_errors,
                    duration_ms=_attempt_duration_ms(attempt_started),
                )
                if decision.stop_attempts:
                    break
                continue

            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
                _record_transport_failure(
                    request_id,
                    attempt,
                    e,
                    attempt_errors,
                    stage="client_disconnected",
                    duration_ms=_attempt_duration_ms(attempt_started),
                )
                OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                return

            except (URLError, socket.timeout) as e:
                err_label = "timeout" if isinstance(e, socket.timeout) else "network_error"
                _record_transport_failure(
                    request_id,
                    attempt,
                    e,
                    attempt_errors,
                    reason=err_label,
                    stage=_transport_stage_for_exception(e),
                    duration_ms=_attempt_duration_ms(attempt_started),
                )
                continue

            except Exception as e:
                _record_proxy_exception(
                    request_id,
                    attempt,
                    e,
                    attempt_errors,
                    duration_ms=_attempt_duration_ms(attempt_started),
                    conversion_target=client_format,
                    context={"client_request": req},
                )
                continue

        if not has_attempt:
            routing_trace.record(
                "no_candidate",
                stage="routing",
                owner="proxy_routing",
                canonical_model=canonical_model,
            )
            payload = _no_candidate_error(routing_trace, canonical_model)
            payload["error"]["request_id"] = request_id
            OBSERVABILITY.record_request_end(request_id, status_code=503, error=payload["error"]["message"])
            return self._resp_json(payload, 503)

        dur_ms = int((time.time() - start_ts) * 1000)
        detail_log = "; ".join(attempt_errors[-10:])
        print(f"[proxy] ALL ATTEMPTS FAILED req={request_id} {dur_ms}ms: {detail_log}", flush=True)
        err_msg = f"All upstream providers are currently unavailable (req={request_id}, {dur_ms}ms)"
        OBSERVABILITY.record_request_end(request_id, status_code=502, error=detail_log)
        return self._resp_json({"error": {"message": err_msg, "request_id": request_id}}, 502)

    def do_PATCH(self):
        try:
            return self._do_PATCH_impl()
        finally:
            _clear_request_rt()

    def _do_PATCH_impl(self):
        from urllib.parse import urlparse
        clean_path = urlparse(self.path).path
        route = classify_post(clean_path)
        self.log_request_detail("PATCH", self.path, self.headers)
        print(f"[proxy] PATCH {clean_path}", flush=True)

        if route.family == "admin":
            return self._resp_admin_patch(route.endpoint)
        return self._resp_json({"error": {"message": f"unknown endpoint: {self.path}"}}, 404)

    def do_POST(self):
        try:
            return self._do_POST_impl()
        finally:
            _client_key_tls.ctx = None
            _clear_request_rt()

    def _do_POST_impl(self):
        from urllib.parse import urlparse
        clean_path = urlparse(self.path).path
        route = classify_post(clean_path)
        self.log_request_detail("POST", self.path, self.headers)
        if _should_log_each_request():
            print(f"[proxy] POST {clean_path}")

        if route.family == "admin":
            return self._resp_admin_mutation(route.endpoint)

        # Handle count_tokens endpoint (Claude Code calls this)
        if route.endpoint == "count_tokens" and route.implemented:
            count_auth_error = self._enforce_client_key(route)
            if count_auth_error is not None:
                return self._resp_json(count_auth_error[0], count_auth_error[1])
            body, err = self._read_body_bounded()
            if err is not None:
                return self._resp_json(err[0], err[1])
            try:
                req = json.loads(body)
            except Exception:
                return self._resp_json({"error": {"message": "invalid JSON"}}, 400)
            # Estimate token count (rough char/4 count)
            text = json.dumps(req)
            est_tokens = max(1, len(text) // 4)
            print(f"  count_tokens: est={est_tokens}", flush=True)
            return self._resp_json({"input_tokens": est_tokens, "output_tokens": 0})

        is_responses = route.endpoint == "responses" and route.family == "responses" and route.implemented
        is_anthropic_messages = route.endpoint == "messages" and route.family == "anthropic" and route.implemented
        is_chat_completions = route.endpoint == "chat_completions" and route.family == "chat_completions" and route.implemented
        aux_endpoints = {
            "embeddings": ("embeddings", "/v1/embeddings", "embeddings"),
            "rerank": ("rerank", "/v1/rerank", "rerank"),
            "images_generations": ("images_generations", "/v1/images/generations", "images"),
        }
        aux_spec = aux_endpoints.get(route.endpoint) if route.implemented else None
        if not (is_anthropic_messages or is_chat_completions or is_responses or aux_spec):
            print(f"[proxy] UNKNOWN POST path: {self.path}", flush=True)
            return self._resp_json({"error": {"message": f"unknown endpoint: {self.path}"}}, 404)

        body, err = self._read_body_bounded()
        if err is not None:
            return self._resp_json(err[0], err[1])
        try:
            req = json.loads(body)
        except Exception as e:
            return self._resp_json({"error": {"message": str(e)}}, 400)
        self._request_body_bytes = len(body)

        auth_error = self._enforce_client_key(route, model=req.get("model"))
        if auth_error is not None:
            return self._resp_json(auth_error[0], auth_error[1])

        if aux_spec:
            aux_endpoint, aux_path, aux_format = aux_spec
            request_id = self.headers.get("X-Request-Id") or self.headers.get("X-Request-ID") or uuid.uuid4().hex
            start_ts = time.time()
            return self._proxy_openai_aux(
                req,
                request_id,
                start_ts,
                endpoint=aux_endpoint,
                upstream_path=aux_path,
                client_format=aux_format,
            )

        client_format = CHAT if is_chat_completions else RESPONSES if is_responses else ANTHROPIC
        try:
            extract_output_token_limit(req, client_format=client_format)
            extract_stop_sequences(req, client_format=client_format)
        except ParameterCompatibilityError as e:
            return self._resp_json(
                {"error": {"type": "invalid_request_error", "code": e.code, "message": str(e)}},
                400,
            )
        request_id = self.headers.get("X-Request-Id") or self.headers.get("X-Request-ID") or uuid.uuid4().hex
        start_ts = time.time()

        if is_chat_completions:
            return self._proxy_openai_chat_completions(req, request_id, start_ts)
        if is_responses:
            return self._proxy_openai_responses(req, request_id, start_ts, path=clean_path)

        # Anthropic Messages branch: snapshot the live runtime once for
        # whole-request consistency during config hot-swap.
        rt = _request_runtime()
        _set_request_rt(rt)
        CONFIG = rt.config
        ROUTER = rt.router
        UPSTREAM_CLIENT = rt.upstream_client
        OBSERVABILITY = rt.observability
        is_stream = req.get("stream", False)
        original_model = req.get("model", "")
        msgs_count = len(req.get("messages", []))
        tools_count = len(req.get("tools", []))
        log_each = bool((CONFIG.get("observability") or {}).get("log_provider_on_each_request", False))
        if log_each:
            print(f"[proxy] stream={is_stream} model={_hmodel(original_model)} msgs={msgs_count} tools={tools_count}", flush=True)

        try:
            # Rebuild union aliases from saved capabilities/config without upstream I/O.
            try:
                if str((CONFIG.get("models") or {}).get("models_source", "first_healthy_provider")) == "union":
                    if not model_registry.has_cached_models("__union__"):
                        model_registry.models_from_capabilities(CONFIG, ROUTER)
            except Exception:
                pass
            resolved_model = resolve_model(original_model or "", rt.config)
            if resolved_model != original_model and log_each:
                print(f"[proxy] model alias: {original_model} -> {resolved_model}", flush=True)
            canonical_model = resolved_model
            routing_trace = RoutingTrace()
            compatibility_profile = request_compatibility_profile(req, client_format=ANTHROPIC)
            OBSERVABILITY.record_request_start(
                request_id,
                client_format=ANTHROPIC,
                endpoint="messages",
                model=canonical_model,
                stream=bool(is_stream),
                path="/anthropic/v1/messages" if not route.legacy else "/v1/messages",
                routing_trace=routing_trace,
                reasoning_effort=_client_reasoning_effort(req, ANTHROPIC),
                client_key=_client_key_observability_ctx() or None,
                **_observability_request_meta(
                    self,
                    CONFIG,
                    compatibility_profile,
                ),
            )

            payload_base = None
            if DEBUG_LOG:
                payload_base = convert_request(
                    ANTHROPIC,
                    CHAT,
                    req,
                    resolve_model=resolve_model,
                    semantic_conversion_mode=_semantic_conversion_mode(CONFIG),
                )
                for i, m in enumerate(payload_base.get("messages", [])[:5]):
                    if "reasoning_content" in m:
                        rv = m.get("reasoning_content")
                        rlen = len(rv) if isinstance(rv, str) else 0
                        rc = f" reasoning=SET(len={rlen})"
                    else:
                        rc = " reasoning=NO"
                    tc = " tools=" + str(len(m.get("tool_calls", [])))
                    c_preview = (m.get("content") or "")[:60]
                    print(f"  msg[{i}] role={m['role']}{rc}{tc} {c_preview!r}", flush=True)

            attempt_errors = []
            conversion_failures = []
            has_attempt = False
            total_start = time.time()
            routing_cfg = (CONFIG.get("routing") or {})
            connect_t = int(routing_cfg.get("connect_timeout_s", 15))
            read_t = int(routing_cfg.get("read_timeout_s", 120))
            first_event_per_attempt_t, first_event_total_t = _first_event_budgets(CONFIG, compatibility_profile)
            first_event_deadline = total_start + first_event_total_t
            max_attempts = int(routing_cfg.get("max_attempts", 6))
            # Keep a bounded global routing budget across attempts.
            max_budget = (connect_t + read_t) * min(3, max(1, max_attempts))

            semantic_conversion_mode = _semantic_conversion_mode(CONFIG)
            allowed_formats, blocked_formats = _trace_format_compatibility(
                routing_trace, req, client_format=ANTHROPIC, candidate_formats=[ANTHROPIC, CHAT, RESPONSES, GOOGLE],
                mode=semantic_conversion_mode,
            )
            if blocked_formats and log_each:
                print(f"[proxy] req={request_id} format exclusions={blocked_formats}", flush=True)
            prepared_payloads = {}
            last_empty_output = None
            disconnect_fn = lambda: _is_client_disconnected(getattr(self, "connection", None))
            for attempt in ROUTER.iter_attempts(
                canonical_model,
                bool(is_stream),
                request_id,
                client_headers=self.headers,
                client_format=ANTHROPIC,
                allowed_upstream_formats=allowed_formats,
                compatibility_profile=compatibility_profile,
                allowed_providers=_client_key_allowed_providers(original_model),
                routing_trace=routing_trace,
            ):
                if has_attempt and disconnect_fn():
                    print(f"[proxy] CLIENT DISCONNECTED req={request_id} before failover", flush=True)
                    OBSERVABILITY.record_request_end(request_id, status_code=499, error="client_disconnected")
                    return
                has_attempt = True
                # Shrink per-attempt timeout as total routing budget is consumed.
                elapsed = time.time() - total_start
                remaining = max(connect_t, int(max_budget - elapsed))
                key_masked = ROUTER.masked_key(attempt.key)
                if log_each:
                    proxy_tag = f" proxy={mask_proxy_url(attempt.proxy_url)}" if attempt.proxy_url else " proxy=direct"
                    print(
                        f"[proxy] req={request_id} attempt={attempt.attempt_no} {_hprov(attempt.provider)} {_hkey(key_masked)}{proxy_tag} format={attempt.upstream_format} model={_hmodel(canonical_model)} {_harrow('->')} {_hmodel(attempt.provider_model)}",
                        flush=True,
                    )

                attempt_started = time.time()
                attempt_parameter_adaptations = []
                fmt = attempt.upstream_format
                output_token_field = _provider_output_token_field(CONFIG, attempt)
                anthropic_default_max_tokens = int((CONFIG.get("routing") or {}).get("anthropic_default_max_tokens", 4096))
                payload_cache_key = (fmt, output_token_field, anthropic_default_max_tokens)
                if payload_cache_key not in prepared_payloads:
                    try:
                        prepared_payloads[payload_cache_key] = prepare_request_conversion(
                            ANTHROPIC,
                            fmt,
                            req,
                            resolve_model=resolve_model,
                            output_token_field=output_token_field,
                            anthropic_default_max_tokens=anthropic_default_max_tokens,
                            semantic_conversion_mode=semantic_conversion_mode,
                        )
                    except ValueError as e:
                        conversion_failures.append(e)
                        _record_request_conversion_failure(request_id, attempt, ANTHROPIC, e, attempt_errors, duration_ms=_attempt_duration_ms(attempt_started), context=req)
                        continue
                prepared_request = prepared_payloads[payload_cache_key]
                payload = dict(prepared_request.payload)
                conversion_context = prepared_request.context
                if attempt.upstream_format != GOOGLE:
                    payload["model"] = attempt.provider_model
                    payload["stream"] = bool(is_stream) if attempt.upstream_format in (ANTHROPIC, CHAT, RESPONSES) else False
                _force_chat_reasoning_content_if_needed(attempt, payload, log_each=log_each)
                _force_anthropic_thinking_if_needed(attempt, payload, log_each=log_each)
                actual_token_field = next((field for field in ("max_output_tokens", "max_completion_tokens", "max_tokens") if field in payload), output_token_field)
                attempt_parameter_adaptations = parameter_adaptations(req, client_format=ANTHROPIC, target_format=fmt, output_token_field=actual_token_field, anthropic_default_max_tokens=anthropic_default_max_tokens, semantic_conversion_mode=semantic_conversion_mode)
                effort_adaptation = _apply_reasoning_effort_override(payload, fmt, canonical_model, CONFIG)
                if effort_adaptation:
                    attempt_parameter_adaptations.append(effort_adaptation)
                    OBSERVABILITY.update_reasoning_effort(request_id, str(effort_adaptation.get("to") or ""))

                response_started = False
                upstream_conn = None
                stream_conversion_recorder = None
                upstream_data = None
                upstream_headers_ms = 0
                first_event_ms = 0
                generation_wait_ms = 0
                try:
                    if is_stream:
                        # Open upstream stream and prefetch the first event before sending headers.
                        adaptive_first_event_t = _adaptive_first_event_budget(
                            CONFIG,
                            compatibility_profile,
                            attempt.provider,
                            canonical_model,
                            OBSERVABILITY,
                            first_event_per_attempt_t,
                        )
                        candidate_first_event_t = _candidate_first_event_budget(
                            first_event_deadline, adaptive_first_event_t
                        )
                        upstream_conn = _open_stream_with_compat_retry(request_id, attempt, payload, proxy_url=attempt.proxy_url, remaining_timeout_s=remaining, first_byte_timeout_s=candidate_first_event_t, attempt_started_at=attempt_started)
                        upstream_headers_ms = _attempt_duration_ms(attempt_started)
                        first_event_remaining = _remaining_first_event_timeout(
                            attempt_started, candidate_first_event_t
                        )
                        if attempt.upstream_format == ANTHROPIC and _native_stream_mode(CONFIG) == "guarded":
                            initial_lines = None
                        elif attempt.upstream_format in (ANTHROPIC, RESPONSES, GOOGLE):
                            initial_lines = _prefetch_initial_stream_lines(
                                upstream_conn, first_event_remaining, client_disconnect_fn=disconnect_fn
                            )
                        else:
                            first_line = _prefetch_first_stream_line(
                                upstream_conn, first_event_remaining, client_disconnect_fn=disconnect_fn
                            )
                            initial_lines = [first_line] if first_line else None
                        first_event_ms = _attempt_first_byte_ms(attempt_started)
                        generation_wait_ms = max(0, first_event_ms - upstream_headers_ms)
                        OBSERVABILITY.record_first_byte(request_id)

                        self.close_connection = True
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("X-Accel-Buffering", "no")
                        self._send_route_trace_headers(attempt, key_masked)
                        self.end_headers()
                        response_started = True

                        interval_ms, flush_bytes = _stream_flush_policy()
                        from stream_adapters import BufferedSSEWriter
                        bwfile = BufferedSSEWriter(self.wfile, interval_ms, flush_bytes)
                        _stream_aborted = False

                        try:
                            if attempt.upstream_format == "anthropic_messages":
                                native_usage = relay_sse_stream(
                                    upstream_conn,
                                    bwfile,
                                    initial_lines=initial_lines,
                                    collect_usage=_native_stream_usage_mode(CONFIG) != "off",
                                    read_timeout_s=read_t,
                                    client_format="anthropic_messages",
                                )
                                anth_resp = {"streamed": True, "native": True, "usage": native_usage}
                            elif attempt.upstream_format == RESPONSES:
                                stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, RESPONSES, ANTHROPIC, req)
                                anth_resp = stream_responses_sse_to_anthropic(
                                    upstream_conn,
                                    bwfile,
                                    original_model,
                                    read_timeout_s=read_t,
                                    initial_lines=initial_lines,
                                    conversion_context=conversion_context,
                                    on_conversion_error=stream_conversion_recorder,
                                )
                            elif attempt.upstream_format == GOOGLE:
                                stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, GOOGLE, ANTHROPIC, req)
                                anth_resp = stream_google_sse_to_anthropic(
                                    upstream_conn,
                                    bwfile,
                                    original_model,
                                    read_timeout_s=read_t,
                                    initial_lines=initial_lines,
                                    conversion_context=conversion_context,
                                    on_conversion_error=stream_conversion_recorder,
                                )
                            else:
                                stream_conversion_recorder = _stream_conversion_error_recorder(request_id, attempt, CHAT, ANTHROPIC, req)
                                anth_resp = do_stream(
                                    upstream_conn,
                                    bwfile,
                                    original_model,
                                    read_timeout_s=read_t,
                                    initial_lines=initial_lines,
                                    conversion_context=conversion_context,
                                    on_conversion_error=stream_conversion_recorder,
                                )
                        except ClientDisconnectError:
                            _stream_aborted = True
                            raise
                        finally:
                            if not _stream_aborted:
                                bwfile.force_flush()

                        if anth_resp is None:
                            failure = _record_stream_result_failure(
                                request_id, attempt, stream_conversion_recorder, attempt_errors,
                                duration_ms=_attempt_duration_ms(attempt_started),
                            )
                            OBSERVABILITY.record_request_end(request_id, status_code=502, error=failure)
                            return
                        _router_report_success(ROUTER, attempt, latency_ms=first_event_ms)
                        OBSERVABILITY.record_attempt(
                            request_id,
                            attempt,
                            outcome="success",
                            usage=_response_usage(anth_resp),
                            duration_ms=_attempt_duration_ms(attempt_started),
                            first_byte_ms=first_event_ms,
                            upstream_headers_ms=upstream_headers_ms,
                            first_event_ms=first_event_ms,
                            generation_wait_ms=generation_wait_ms,
                            parameter_adaptations=attempt_parameter_adaptations,
                        )
                        OBSERVABILITY.record_request_end(request_id, status_code=200)
                        if DEBUG_LOG:
                            log_request(
                                req,
                                payload,
                                {"streamed": True, "provider": attempt.provider, "key": key_masked},
                                anth_resp,
                            )
                        return

                    raw_response = None
                    if attempt.upstream_format == ANTHROPIC and _native_nonstream_mode(CONFIG) == "validated":
                        raw_response = _request_raw_with_compat_retry(request_id, attempt, payload, proxy_url=attempt.proxy_url, remaining_timeout_s=remaining)
                        upstream_data = json.loads(raw_response)
                        anth_resp = upstream_data
                    else:
                        upstream_data = _request_json_with_compat_retry(request_id, attempt, payload, proxy_url=attempt.proxy_url, remaining_timeout_s=remaining)
                        if attempt.upstream_format == ANTHROPIC:
                            anth_resp = upstream_data
                        else:
                            anth_resp = convert_response(
                                attempt.upstream_format,
                                ANTHROPIC,
                                upstream_data,
                                original_model=original_model,
                                context=conversion_context,
                            )
                    if _is_empty_visible_output(
                        ANTHROPIC,
                        anth_resp,
                        upstream_format=attempt.upstream_format,
                        upstream_response=upstream_data,
                    ):
                        _record_empty_visible_output_failure(
                            request_id,
                            attempt,
                            attempt_errors,
                            client_format=ANTHROPIC,
                            client_response=anth_resp,
                            upstream_format=attempt.upstream_format,
                            upstream_response=upstream_data,
                            request_payload=payload,
                        )
                        last_empty_output = (attempt, raw_response, anth_resp, key_masked)
                        continue
                    first_byte_ms = _attempt_first_byte_ms(attempt_started)
                    _router_report_success(ROUTER, attempt, latency_ms=first_byte_ms)
                    OBSERVABILITY.record_attempt(
                        request_id,
                        attempt,
                        outcome="success",
                        usage=_response_usage(anth_resp, upstream_data),
                        duration_ms=_attempt_duration_ms(attempt_started),
                        first_byte_ms=first_byte_ms,
                        parameter_adaptations=attempt_parameter_adaptations,
                    )
                    OBSERVABILITY.record_request_end(request_id, status_code=200)
                    _route_hdrs = {
                        "X-Route-Provider": str(attempt.provider),
                        "X-Route-Key": str(key_masked or ""),
                        "X-Route-Format": str(attempt.upstream_format),
                        "X-Route-Model": str(getattr(attempt, "provider_model", "")),
                        "X-Route-Attempt": str(attempt.attempt_no),
                    }
                    if raw_response is not None:
                        self._resp_bytes(raw_response, content_type="application/json", extra_headers=_route_hdrs)
                    else:
                        self._resp_json(anth_resp, extra_headers=_route_hdrs)
                    if DEBUG_LOG:
                        log_request(req, payload, upstream_data, anth_resp)
                    return

                except (HTTPError, CachedHTTPError) as e:
                    status, error_body, headers = _http_error_details(e)
                    retry_after_s = parse_retry_after_seconds(headers.get("Retry-After"))
                    decision = scheduler_policy.classify_http_error(
                        CONFIG,
                        int(status),
                        error_body=error_body,
                        model_name=payload.get("model", ""),
                    )
                    err_type = decision.error_type

                    # reasoning_content errors can be retried after stripping that field.
                    if scheduler_policy.should_strip_reasoning_content(attempt.upstream_format, error_body):
                        stripped = 0
                        for msg in payload.get("messages", []):
                            if msg.get("role") == "assistant" and "reasoning_content" in msg:
                                del msg["reasoning_content"]
                                stripped += 1
                        if stripped:
                            print(f"[proxy] reasoning_content stripped from {stripped} msg(s), retrying...", flush=True)
                        # Continue with the next attempt after reporting this failed attempt.
                        _record_upstream_http_failure(
                            request_id,
                            attempt,
                            status,
                            error_body,
                            decision,
                            retry_after_s,
                            attempt_errors,
                            reason="reasoning_content_retry",
                            duration_ms=_attempt_duration_ms(attempt_started),
                        )
                        continue

                    _record_upstream_http_failure(
                        request_id,
                        attempt,
                        status,
                        error_body,
                        decision,
                        retry_after_s,
                        attempt_errors,
                        duration_ms=_attempt_duration_ms(attempt_started),
                    )

                    if decision.stop_attempts:
                        break
                    continue

                except ClientDisconnectError as e:
                    print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                    OBSERVABILITY.record_request_end(request_id, status_code=499, error="client_disconnected")
                    return

                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
                    if response_started:
                        print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                        OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                        return
                    _record_transport_failure(request_id, attempt, e, attempt_errors, stage="client_disconnected", duration_ms=_attempt_duration_ms(attempt_started))
                    continue

                except URLError as e:
                    # Once bytes were sent to the client, a disconnect-style error
                    # on a write is the client going away, not an upstream failure.
                    # Treat it as 499 and do NOT cool the provider/key.
                    if response_started and is_client_disconnect_error(e):
                        print(f"[proxy] CLIENT DISCONNECTED req={request_id}: {type(e).__name__}", flush=True)
                        OBSERVABILITY.record_request_end(request_id, status_code=499, error=type(e).__name__)
                        return
                    stage = _transport_stage_for_exception(e)
                    _record_transport_failure(
                        request_id,
                        attempt,
                        e,
                        attempt_errors,
                        reason="network_error",
                        stage=stage,
                        duration_ms=_attempt_duration_ms(attempt_started),
                    )
                    if response_started:
                        OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                        return
                    continue

                except socket.timeout as e:
                    stage = "streaming_idle_timeout" if response_started else _transport_stage_for_exception(e)
                    reason = "timeout"
                    if is_stream and not response_started:
                        stage = "before_first_event"
                        reason = "first_event_timeout"
                    _record_transport_failure(
                        request_id,
                        attempt,
                        e,
                        attempt_errors,
                        reason=reason,
                        stage=stage,
                        duration_ms=_attempt_duration_ms(attempt_started),
                        upstream_headers_ms=upstream_headers_ms,
                        first_event_ms=first_event_ms,
                        generation_wait_ms=generation_wait_ms,
                    )
                    if response_started:
                        OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                        return
                    continue

                except Exception as e:
                    if response_started:
                        print(f"[proxy] STREAM ERROR req={request_id} {_h(attempt.provider)}: {type(e).__name__}", flush=True)
                        _record_proxy_exception(
                            request_id, attempt, e, attempt_errors,
                            duration_ms=_attempt_duration_ms(attempt_started),
                            conversion_target=ANTHROPIC,
                            context={"client_request": req, "upstream_response": locals().get("upstream_data")},
                        )
                        OBSERVABILITY.record_request_end(request_id, status_code=502, error=type(e).__name__)
                        return
                    _record_proxy_exception(
                        request_id, attempt, e, attempt_errors,
                        duration_ms=_attempt_duration_ms(attempt_started),
                        conversion_target=ANTHROPIC,
                        context={"client_request": req, "upstream_response": locals().get("upstream_data")},
                    )
                    continue

                finally:
                    _close_upstream_conn(upstream_conn)

            # All attempts failed before writing SSE/response body.
            if not has_attempt:
                routing_trace.record(
                    "no_candidate",
                    stage="routing",
                    owner="proxy_routing",
                    canonical_model=canonical_model,
                )
                payload = _no_candidate_error(routing_trace, canonical_model)
                payload["error"]["request_id"] = request_id
                OBSERVABILITY.record_request_end(request_id, status_code=503, error=payload["error"]["message"])
                return self._resp_json(payload, 503)
            if conversion_failures and attempt_errors and all(":request_conversion:" in item for item in attempt_errors):
                payload = _conversion_failure_payload(conversion_failures[-1], request_id, client_format=ANTHROPIC)
                OBSERVABILITY.record_request_end(request_id, status_code=400, error=payload["error"]["message"])
                return self._resp_json(payload, 400)

            if last_empty_output is not None and _empty_output_fallback_enabled(CONFIG):
                fb_attempt, fb_raw, fb_client_resp, fb_key_masked = last_empty_output
                print(
                    f"[proxy] EMPTY OUTPUT FALLBACK req={request_id} {_h(fb_attempt.provider)}: "
                    "all candidates empty, returning truncated upstream response",
                    flush=True,
                )
                OBSERVABILITY.record_request_end(request_id, status_code=200)
                fb_hdrs = {
                    "X-Route-Provider": str(fb_attempt.provider),
                    "X-Route-Key": str(fb_key_masked or ""),
                    "X-Route-Format": str(fb_attempt.upstream_format),
                    "X-Route-Model": str(getattr(fb_attempt, "provider_model", "")),
                    "X-Route-Attempt": str(fb_attempt.attempt_no),
                    "X-Route-Note": "empty-visible-output-fallback",
                }
                if fb_raw is not None:
                    self._resp_bytes(fb_raw, content_type="application/json", extra_headers=fb_hdrs)
                else:
                    self._resp_json(fb_client_resp, extra_headers=fb_hdrs)
                return

            dur_ms = int((time.time() - start_ts) * 1000)
            detail_log = "; ".join(attempt_errors[-10:])
            print(f"[proxy] ALL ATTEMPTS FAILED req={request_id} {dur_ms}ms: {detail_log}", flush=True)
            err_msg = f"All upstream providers are currently unavailable (req={request_id}, {dur_ms}ms)"
            if DEBUG_LOG:
                try:
                    log_request(req, {"stream": bool(is_stream)}, {"error": detail_log}, None)
                except Exception:
                    pass
            final_status = 504 if attempt_errors and all(":first_event_timeout:" in item for item in attempt_errors) else 502
            OBSERVABILITY.record_request_end(request_id, status_code=final_status, error=detail_log)
            return self._resp_json({"error": {"message": err_msg, "request_id": request_id}}, final_status)

        except Exception as e:
            dur_ms = int((time.time() - start_ts) * 1000)
            err_msg = f"{type(e).__name__}: {str(e)[:500]}"
            print(f"[proxy] FATAL req={request_id} {dur_ms}ms: {err_msg}", flush=True)
            if DEBUG_LOG:
                try:
                    log_request(req, {"stream": bool(is_stream)}, {"error": err_msg}, None)
                except Exception:
                    pass
            try:
                OBSERVABILITY.record_request_end(request_id, status_code=502, error=err_msg)
            except Exception:
                pass
            return self._resp_json({"error": {"message": err_msg, "request_id": request_id}}, 502)

    def log_message(self, *args):
        pass

class _ThreadPoolHTTPServer(ThreadingMixIn, HTTPServer):
    """HTTPServer with a fixed-size thread pool. Prevents resource
    exhaustion from unlimited concurrent streaming connections."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, max_workers=20, **kwargs):
        self._executor = None  # Initialize before server_bind so server_close is safe after bind failures.
        self.request_queue_size = max(32, int(max_workers) * 2)
        super().__init__(*args, **kwargs)
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="proxy"
        )
        # NH11: cap accepted-but-not-yet-handled connections so a flood of
        # slow/streaming requests cannot grow the executor's internal work
        # queue without bound (each queued item holds an open client socket +
        # buffered body → FD/memory OOM). Beyond this cap new connections are
        # rejected immediately rather than queued.
        self._max_active = max(8, int(max_workers) * 4)
        self._active = 0
        self._active_lock = threading.Lock()

    def process_request(self, request, client_address):
        # NH11: reject over-capacity connections up front.
        with self._active_lock:
            if self._active >= self._max_active:
                # Server is saturated; drop the connection instead of queuing.
                try:
                    self.shutdown_request(request)
                except Exception:
                    pass
                return
            self._active += 1
        # NH10: if submit() raises (e.g. executor shut down / BrokenExecutor),
        # close the request socket instead of leaking it.
        try:
            self._executor.submit(self._process_request_thread_safe, request, client_address)
        except Exception:
            with self._active_lock:
                self._active -= 1
            try:
                self.shutdown_request(request)
            except Exception:
                pass

    def _process_request_thread_safe(self, request, client_address):
        try:
            self.process_request_thread(request, client_address)
        finally:
            with self._active_lock:
                self._active -= 1

    def server_close(self):
        if self._executor is not None:
            self._executor.shutdown(wait=False)
        super().server_close()


def _model_summary_network_prefetch_enabled(config: Optional[dict] = None) -> bool:
    cfg = config if config is not None else CONFIG
    try:
        pricing = ((cfg.get("observability") or {}).get("pricing") or {})
        return bool(pricing.get("prefetch_model_summaries", False))
    except Exception:
        return False


def _prefetch_model_summaries():
    try:
        models = set()
        models_cfg = CONFIG.get("models") or {}
        
        # 1. Configured routes
        routes = models_cfg.get("routes") or {}
        if isinstance(routes, dict):
            for m in routes.keys():
                if m:
                    models.add(str(m))
                    
        # 2. Configured provider model mapping
        prov_map = models_cfg.get("provider_model_map") or {}
        if isinstance(prov_map, dict):
            for mapping in prov_map.values():
                if isinstance(mapping, dict):
                    for client_m, prov_m in mapping.items():
                        if client_m:
                            models.add(str(client_m))
                        if prov_m:
                            models.add(str(prov_m))
                            
        # 3. Client model map
        client_map = models_cfg.get("client_model_map") or {}
        if isinstance(client_map, dict):
            for client_m, mapped_m in client_map.items():
                if client_m:
                    models.add(str(client_m))
                if mapped_m:
                    models.add(str(mapped_m))
                    
        # 4. Provider model capabilities
        caps = models_cfg.get("provider_model_capabilities") or {}
        if isinstance(caps, dict):
            for entry in caps.values():
                if isinstance(entry, dict) and "models" in entry:
                    for m in entry["models"]:
                        if m:
                            models.add(str(m))
                            
        # 5. Union model ids from registry
        try:
            import model_registry
            for m in model_registry.union_model_ids():
                if m:
                    models.add(str(m))
        except Exception:
            pass
            
        # 6. Default models
        try:
            import model_registry
            for m in model_registry.default_models().get("data", []):
                mid = m.get("id")
                if mid:
                    models.add(str(mid))
        except Exception:
            pass
            
        # 7. Historical request models and attempt models from SQLite database
        try:
            if OBSERVABILITY and hasattr(OBSERVABILITY, "_history") and OBSERVABILITY._history and OBSERVABILITY._history.enabled:
                with OBSERVABILITY._history._connection() as conn:
                    # Get models from requests
                    for row in conn.execute("SELECT DISTINCT model FROM requests WHERE model IS NOT NULL AND model != ''"):
                        if row[0]:
                            models.add(str(row[0]))
                    # Get provider models from attempts
                    for row in conn.execute("SELECT DISTINCT provider_model FROM attempts WHERE provider_model IS NOT NULL AND provider_model != ''"):
                        if row[0]:
                            models.add(str(row[0]))
        except Exception as e:
            print(f"[proxy] Failed to fetch historical models for prefetching: {e}", flush=True)

        # Remove empty strings
        models = {m.strip() for m in models if m and m.strip()}
        if not models:
            return
            
        network_prefetch = _model_summary_network_prefetch_enabled(CONFIG)
        print(f"[proxy] Warming local Model Summary index for {len(models)} models...", flush=True)
        def do_prefetch():
            import time
            from artificial_analysis_api import aa
            # Warm the resolve cache for every known model name FIRST, before
            # the sleep, so it is ready by the time the first dashboard pricing
            # query arrives. This is pure local index work, no network.
            # warm() 只做确定性级别：未知模型跳过 SequenceMatcher 慢路径
            # （单个 ~126ms，几百个即烧满 GIL 约一分钟，拖慢启动后的管理
            # 接口），且不污染缓存语义（按需 resolve() 仍走完整管线）。
            try:
                aa._index.load_local()
                warmed = 0
                for m in sorted(list(models)):
                    try:
                        aa._index.warm(m)
                    except Exception:
                        pass
                    # Yield the GIL periodically: 3000+ warm() calls in one
                    # tight loop burned the GIL for ~4s right after bind and
                    # made the first dashboard interactions crawl.
                    warmed += 1
                    if warmed % 200 == 0:
                        time.sleep(0.05)
                print(f"[proxy] Resolve cache warmed for {warmed} models.", flush=True)
            except Exception:
                pass
            # Pricing enrichment is optional and already fetched on demand by
            # the admin model-summary endpoint.  A startup-wide network sweep
            # can issue hundreds of requests and previously kept doing so even
            # after the remote site returned 403.  Keep startup local-only by
            # default; deployments that explicitly want eager enrichment can
            # opt in through observability.pricing.prefetch_model_summaries.
            if not network_prefetch:
                return
            # Wait a few seconds for the proxy to start serving, then start fetching
            time.sleep(5)
            # Optional proxy for fetching from artificialanalysis.ai (faster
            # from regions with restricted direct access). Read from config
            # observability.pricing.proxy or AA_PROXY env.
            aa_proxy = ""
            try:
                aa_proxy = str(((CONFIG.get("observability") or {}).get("pricing") or {}).get("proxy") or os.environ.get("AA_PROXY") or "").strip()
            except Exception:
                pass
            for m in sorted(list(models)):
                try:
                    # Yield to live traffic: if a real request arrives (or just
                    # finished within the quiet window), wait instead of
                    # competing for bandwidth with instant requests.
                    waited = 0.0
                    while _background_network_busy() and waited < 600:
                        time.sleep(3)
                        waited += 3
                    # aa.get performs a resolved check; if cached locally, it returns immediately.
                    # Otherwise it fetches & parses (through aa_proxy if configured).
                    res = aa.get(m, proxy=aa_proxy or None)
                    # Sleep slightly between network fetches to avoid spamming artificial analysis
                    if res and not res.get("cached") and not res.get("error"):
                        time.sleep(1.5)
                except Exception as e:
                    print(f"[proxy] Failed to prefetch summary for {m}: {e}", flush=True)
            print("[proxy] Background network prefetch of Model Summaries complete.", flush=True)
            
        import threading
        t = threading.Thread(target=do_prefetch, daemon=True)
        t.start()
    except Exception as e:
        print(f"[proxy] Failed to start prefetcher: {e}", flush=True)


def _open_proxy_warning(cfg, client_keys) -> str:
    """Warning text when the proxy is network-reachable with no auth at all.

    The zero-config defaults (host 0.0.0.0, empty admin_key, no client keys)
    leave every proxy endpoint open: anyone who can reach the port spends the
    owner's upstream provider keys. Docker needs 0.0.0.0 inside the container,
    so we warn loudly instead of silently rebinding.
    """
    has_admin_key = bool(str(((cfg or {}).get("server") or {}).get("admin_key") or "").strip())
    try:
        client_keys_open = (not client_keys.enabled) or (not client_keys.has_any_keys())
    except Exception:
        client_keys_open = True
    if has_admin_key or not client_keys_open:
        return ""
    return (
        "[proxy][WARN] *** OPEN PROXY: bound to all interfaces with no admin key and no "
        "client keys — anyone who can reach this port can use your upstream provider keys "
        "and quota. Set server.admin_key in config.json (or issue client keys), or set "
        "server.host to 127.0.0.1."
    )


def main():
    """CLI entry point. Supports --config, --port, --host, --init."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="litellm-proxy",
        description="Format-aware LLM API proxy with 3-format conversion, smart routing & web dashboard.",
    )
    parser.add_argument("--config", type=str, default=None, help="Path to config.json (default: auto-detect)")
    parser.add_argument("--port", type=int, default=None, help="Override server.port (default: 4894)")
    parser.add_argument("--host", type=str, default=None, help="Override server.host (default: 0.0.0.0)")
    parser.add_argument("--init", action="store_true", help="Create config.json from template and exit")
    args = parser.parse_args()

    # --init: create a config from the example and exit
    if args.init:
        import shutil
        example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.jsonc")
        target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
        if os.path.exists(target):
            print(f"config.json already exists at {target}")
            return
        if os.path.exists(example):
            shutil.copy2(example, target)
            print(f"Created config.json from template. Edit it and add your API keys, then run:")
            print(f"  python sse2json.py")
        else:
            print("Template config.example.jsonc not found. Please create config.json manually.")
        return

    # Apply CLI overrides to environment so they get picked up by config loader
    if args.config:
        os.environ["PROXY_CONFIG_PATH"] = args.config
    if args.port:
        os.environ["PROXY_PORT"] = str(args.port)
    if args.host:
        os.environ["PROXY_HOST"] = args.host

    # Reload configuration from disk (picks up PROXY_CONFIG_PATH) and apply
    # environment overlays (picks up PROXY_HOST / PROXY_PORT / etc.), then
    # rebuild all runtime objects (router, upstream client, observability).
    # This is necessary because the module-level CONFIG / ROUTER / etc. were
    # created during import, before CLI args were parsed.
    CONFIG_MANAGER.reload(load_base_config(apply_env=False))
    _apply_runtime_config(CONFIG_MANAGER.config, persist_state=False)

    # Restore runtime state before model prefetch.
    _load_router_state()
    model_registry.rebuild_models_union_snapshot(CONFIG, ROUTER)
    _prefetch_model_summaries()
    # Start autosave before serving requests.
    _start_state_autosave()
    _start_health_score_updater()

    # Start the background model-discovery queue.
    _start_model_discovery_queue()

    # Start the adaptive idle health checker.
    _start_idle_health_checker()

    # Start the patrol health checker (full sweep every 6-12h).
    _start_patrol_health_checker()

    # Read host/port/max_workers from the freshly rebuilt CONFIG
    global HOST, PORT, MAX_WORKERS
    PORT = int((CONFIG.get("server") or {}).get("port", 4894))
    HOST = str((CONFIG.get("server") or {}).get("host", "0.0.0.0")).strip() or "0.0.0.0"
    MAX_WORKERS = int((CONFIG.get("server") or {}).get("max_workers", 20))

    s = _ThreadPoolHTTPServer((HOST, PORT), Handler, max_workers=MAX_WORKERS)
    s.timeout = 0.5
    log_info = f" (debug logging ON)" if DEBUG_LOG else ""
    print(f"Proxy on http://localhost:{PORT}/v1/messages", flush=True)
    print(f"Bind: {HOST}:{PORT}  Workers: {MAX_WORKERS}  Logs: {LOG_DIR}{log_info}", flush=True)
    if ZERO_CONFIG_ACTIVE:
        providers = list((CONFIG.get("providers") or {}).keys())
        print(f"[proxy] Zero-config mode: detected {len(providers)} provider(s) from environment variables: {', '.join(providers)}", flush=True)
        print(f"[proxy] Tip: create config.json for full control, or open the dashboard to configure providers.", flush=True)
    if HOST in ("0.0.0.0", "::"):
        print(
            "[proxy][WARN] Bound to all interfaces; the proxy and Admin API are reachable "
            "from the network and protected only by the admin key. "
            "Set server.host to 127.0.0.1 to restrict to localhost.",
            flush=True,
        )
        open_warning = _open_proxy_warning(CONFIG, CLIENT_KEYS)
        if open_warning:
            print(open_warning, flush=True)
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        print("\n[proxy] Shutting down...", flush=True)
        _save_router_state()
        UPSTREAM_CLIENT.close()
        s.server_close()


if __name__ == "__main__":
    main()

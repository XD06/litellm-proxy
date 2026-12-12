#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import errno
import json
import queue
import socket
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, Optional

from conversion_core.model import ConversionContext
from conversion_core.engine import persist_response_session
from conversion_core.errors import ConversionError
from conversion_core.streaming import ToolCallRegistry, original_tool_name
from usage_accounting import empty_usage, has_usage, normalize_usage
from upstream_client import set_response_read_timeout


class ClientDisconnectError(ConnectionError):
    """Raised when writing SSE output fails because the downstream client disconnected."""


_CLIENT_DISCONNECT_ERRNOS = frozenset(
    code
    for name in ("EPIPE", "ECONNRESET", "ECONNABORTED", "ENOTCONN", "ESHUTDOWN", "WSAECONNABORTED", "WSAECONNRESET", "WSAESHUTDOWN")
    if (code := getattr(errno, name, None)) is not None
)


def _is_client_write_disconnect(exc: BaseException) -> bool:
    if isinstance(exc, ClientDisconnectError):
        return True
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
        return True
    if isinstance(exc, OSError):
        err_no = getattr(exc, "errno", None)
        win_err = getattr(exc, "winerror", None)
        if err_no in _CLIENT_DISCONNECT_ERRNOS or win_err in (10053, 10054, 10058):
            return True
    return False


class _ClientWriteGuard:
    """Wrap downstream wfile so client socket disconnects raise ClientDisconnectError
    instead of being caught as upstream stream interruptions.
    """
    __slots__ = ("_wfile",)

    def __init__(self, wfile):
        self._wfile = wfile

    def write(self, data: bytes):
        try:
            return self._wfile.write(data)
        except Exception as exc:
            if _is_client_write_disconnect(exc):
                raise ClientDisconnectError(str(exc)) from exc
            raise

    def flush(self):
        try:
            return self._wfile.flush()
        except Exception as exc:
            if _is_client_write_disconnect(exc):
                raise ClientDisconnectError(str(exc)) from exc
            raise

    def force_flush(self):
        fn = getattr(self._wfile, "force_flush", None)
        try:
            if fn is not None:
                return fn()
            return self._wfile.flush()
        except Exception as exc:
            if _is_client_write_disconnect(exc):
                raise ClientDisconnectError(str(exc)) from exc
            raise


def _wrap_client_writer(wfile):
    if isinstance(wfile, (BufferedSSEWriter, _ClientWriteGuard)):
        return wfile
    return _ClientWriteGuard(wfile)


_PREFETCH_POOL = None
_PREFETCH_POOL_LOCK = threading.Lock()


def _persist_streamed_response(context: Optional[ConversionContext], response: Dict[str, Any]) -> None:
    try:
        persist_response_session(context, response)
    except Exception as exc:
        # The upstream response is already complete. Do not corrupt a valid SSE
        # result because local continuation storage is unavailable; the next
        # previous_response_id request will return a deterministic session error.
        print(f"[proxy] Responses session persistence failed: {str(exc)[:300]}", flush=True)


def _write_chat_conversion_error(wfile, exc: ConversionError) -> None:
    payload = {"error": exc.as_dict()}
    wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
    wfile.write(b"data: [DONE]\n\n")
    wfile.flush()


def _notify_conversion_error(callback: Optional[Callable[[ConversionError], None]], exc: ConversionError) -> None:
    if callback is None:
        return
    try:
        callback(exc)
    except Exception:
        pass

def _get_prefetch_pool():
    global _PREFETCH_POOL
    if _PREFETCH_POOL is not None:
        return _PREFETCH_POOL
    with _PREFETCH_POOL_LOCK:
        if _PREFETCH_POOL is None:
            import concurrent.futures
            _PREFETCH_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=20,
                thread_name_prefix="prefetch"
            )
        return _PREFETCH_POOL


def _release_prefetch_pool():
    """Keep the persistent prefetch pool warm across sequential requests."""
    return None


class BufferedSSEWriter:
    def __init__(self, wfile, flush_interval_ms=0, flush_bytes=0):
        self._wfile = wfile
        self._flush_interval_s = max(0, flush_interval_ms) / 1000.0 if flush_interval_ms else 0
        self._flush_bytes = max(0, flush_bytes) if flush_bytes else 0
        self._buf_len = 0
        self._chunks: list[bytes] = []
        self._last_flush_time = time.monotonic()
        self._batch_mode = (self._flush_interval_s > 0 or self._flush_bytes > 0)

    def write(self, data: bytes):
        if self._batch_mode:
            self._chunks.append(data)
            self._buf_len += len(data)
            return
        try:
            self._wfile.write(data)
        except Exception as exc:
            if _is_client_write_disconnect(exc):
                raise ClientDisconnectError(str(exc)) from exc
            raise

    def flush(self):
        if not self._batch_mode:
            try:
                self._wfile.flush()
            except Exception as exc:
                if _is_client_write_disconnect(exc):
                    raise ClientDisconnectError(str(exc)) from exc
                raise
            return

        should_flush = False
        if self._flush_bytes > 0 and self._buf_len >= self._flush_bytes:
            should_flush = True
        elif self._flush_interval_s > 0:
            if time.monotonic() - self._last_flush_time >= self._flush_interval_s:
                should_flush = True

        if should_flush:
            self.force_flush()

    def force_flush(self):
        if not self._batch_mode:
            try:
                self._wfile.flush()
            except Exception as exc:
                if _is_client_write_disconnect(exc):
                    raise ClientDisconnectError(str(exc)) from exc
                raise
            return
        if self._chunks or self._buf_len > 0:
            payload = b"".join(self._chunks) if len(self._chunks) > 1 else (self._chunks[0] if self._chunks else b"")
            self._chunks.clear()
            self._buf_len = 0
            self._last_flush_time = time.monotonic()
            try:
                if payload:
                    self._wfile.write(payload)
                self._wfile.flush()
            except Exception as exc:
                if _is_client_write_disconnect(exc):
                    raise ClientDisconnectError(str(exc)) from exc
                raise


def sse_data_payload(line: str) -> Optional[str]:
    """Return the payload of an SSE `data:` line, or None if not a data line.

    Tolerant per the SSE spec: accepts both `data: x` and `data:x` (the single
    optional leading space after the colon is stripped). Returns the raw payload
    without surrounding whitespace. Callers decide what to do with `[DONE]`."""
    if not line.startswith("data:"):
        return None
    payload = line[5:]
    if payload.startswith(" "):
        payload = payload[1:]
    return payload.strip()


def _parse_tool_arguments(buffer: str) -> Dict[str, Any]:
    """Parse a complete streamed tool argument buffer without fabricating data."""
    if not buffer or not buffer.strip():
        return {}
    try:
        parsed = json.loads(buffer)
        if isinstance(parsed, dict):
            return parsed
        raise ConversionError(
            "streamed tool arguments must decode to a JSON object",
            code="invalid_tool_arguments",
            field="stream.tool_arguments",
            details={"raw_arguments": buffer},
        )
    except (json.JSONDecodeError, TypeError) as exc:
        raise ConversionError(
            f"streamed tool arguments contain invalid JSON: {exc}",
            code="invalid_tool_arguments",
            field="stream.tool_arguments",
            details={"raw_arguments": buffer},
        ) from exc


def sse_event_name(line: str) -> Optional[str]:
    """Return the name of an SSE `event:` line, or None if not an event line."""
    if not line.startswith("event:"):
        return None
    name = line[6:]
    if name.startswith(" "):
        name = name[1:]
    return name.strip()


def is_sse_done(payload: Optional[str]) -> bool:
    """Whether an SSE data payload marks end of stream (`[DONE]`)."""
    return payload == "[DONE]"


def prefetch_first_stream_line(upstream, timeout_s, *, client_disconnect_fn=None):
    """Return the first upstream SSE data line, or raise timeout before client headers are sent."""
    lines = prefetch_initial_stream_lines(
        upstream,
        timeout_s,
        preserve_skipped=False,
        client_disconnect_fn=client_disconnect_fn,
    )
    return lines[0] if lines else None


def prefetch_initial_stream_lines(
    upstream,
    timeout_s,
    preserve_skipped=True,
    *,
    max_skipped_lines=None,
    max_skipped_bytes=None,
    client_disconnect_fn=None,
):
    """Return lines read up to the first SSE data line for native pass-through.

    Uses direct socket timeout on the handler thread when the underlying socket
    supports ``set_response_read_timeout``, avoiding per-request ThreadPoolExecutor
    overhead and enabling responsive client-disconnect polling. Falls back to the
    persistent prefetch thread pool for mock/test streams without sockets.
    """
    if not timeout_s or timeout_s <= 0:
        return []

    timeout_f = float(timeout_s)
    initial_slice = min(timeout_f, 1.5) if client_disconnect_fn is not None else timeout_f
    if set_response_read_timeout(upstream, initial_slice):
        deadline = time.monotonic() + timeout_f
        next_disconnect_check = 0.0
        initial = []
        skipped_count = 0
        skipped_bytes = 0
        while True:
            now = time.monotonic()
            # Heartbeats can keep readline succeeding indefinitely without data.
            if client_disconnect_fn is not None and now >= next_disconnect_check:
                if client_disconnect_fn():
                    try:
                        upstream.close()
                    except Exception:
                        pass
                    raise ClientDisconnectError("client disconnected before first stream event")
                next_disconnect_check = now + 0.25
            remaining = deadline - now
            if remaining <= 0:
                try:
                    upstream.close()
                except Exception:
                    pass
                raise socket.timeout(f"first stream event timeout after {timeout_s}s")
            step_timeout = min(remaining, 1.5) if client_disconnect_fn is not None else remaining
            set_response_read_timeout(upstream, max(0.05, step_timeout))
            try:
                raw = upstream.readline()
            except socket.timeout:
                if client_disconnect_fn is not None and client_disconnect_fn():
                    try:
                        upstream.close()
                    except Exception:
                        pass
                    raise ClientDisconnectError("client disconnected before first stream event")
                if time.monotonic() < deadline:
                    continue
                try:
                    upstream.close()
                except Exception:
                    pass
                raise socket.timeout(f"first stream event timeout after {timeout_s}s")
            if not raw:
                try:
                    upstream.close()
                except Exception:
                    pass
                if client_disconnect_fn is not None and client_disconnect_fn():
                    raise ClientDisconnectError("client disconnected before first stream event")
                raise socket.timeout("upstream closed before first stream event")
            line = raw.decode("utf-8", errors="replace").strip()
            data_payload = sse_data_payload(line)
            if (
                not line
                or line.startswith(":")
                or data_payload is None
                or not str(data_payload).strip()
                or is_sse_done(str(data_payload).strip())
            ):
                if preserve_skipped:
                    initial.append(raw)
                    skipped_count += 1
                    skipped_bytes += len(raw)
                    if max_skipped_lines is not None and max_skipped_lines > 0 and skipped_count > max_skipped_lines:
                        try:
                            upstream.close()
                        except Exception:
                            pass
                        raise socket.timeout(
                            f"stream prefetch exceeded max_skipped_lines={max_skipped_lines} before first data event"
                        )
                    if max_skipped_bytes is not None and max_skipped_bytes > 0 and skipped_bytes > max_skipped_bytes:
                        try:
                            upstream.close()
                        except Exception:
                            pass
                        raise socket.timeout(
                            f"stream prefetch exceeded max_skipped_bytes={max_skipped_bytes} before first data event"
                        )
                continue
            initial.append(raw)
            return initial if preserve_skipped else [raw]

    q = queue.Queue(maxsize=1)

    def read_first_line():
        try:
            initial = []
            skipped_count = 0
            skipped_bytes = 0
            while True:
                raw = upstream.readline()
                if not raw:
                    q.put(socket.timeout("upstream closed before first stream event"))
                    return
                line = raw.decode("utf-8", errors="replace").strip()
                data_payload = sse_data_payload(line)
                if (
                    not line
                    or line.startswith(":")
                    or data_payload is None
                    or not str(data_payload).strip()
                    or is_sse_done(str(data_payload).strip())
                ):
                    if preserve_skipped:
                        initial.append(raw)
                        skipped_count += 1
                        skipped_bytes += len(raw)
                        if max_skipped_lines is not None and max_skipped_lines > 0 and skipped_count > max_skipped_lines:
                            q.put(socket.timeout(
                                f"stream prefetch exceeded max_skipped_lines={max_skipped_lines} before first data event"
                            ))
                            return
                        if max_skipped_bytes is not None and max_skipped_bytes > 0 and skipped_bytes > max_skipped_bytes:
                            q.put(socket.timeout(
                                f"stream prefetch exceeded max_skipped_bytes={max_skipped_bytes} before first data event"
                            ))
                            return
                    continue
                initial.append(raw)
                q.put(initial if preserve_skipped else [raw])
                return
        except Exception as e:
            q.put(e)

    _get_prefetch_pool().submit(read_first_line)
    try:
        item = q.get(timeout=timeout_f)
    except queue.Empty:
        try:
            upstream.close()
        except Exception:
            pass
        raise socket.timeout(f"first stream event timeout after {timeout_s}s")

    if isinstance(item, Exception):
        raise item
    return item


def relay_sse_stream(
    upstream,
    wfile,
    initial_lines: Optional[Iterable[bytes]] = None,
    *,
    collect_usage: bool = True,
    read_timeout_s: Optional[int] = None,
    client_format: str = "chat_completions",
    conversion_context: Optional[ConversionContext] = None,
) -> Optional[Dict[str, int]]:
    """Pass-through raw SSE bytes from upstream to client.

    On upstream interruption *after* bytes have been written to the client,
    sends a format-appropriate error/close event and returns ``None`` so the
    caller can record the interruption. Raises ``ClientDisconnectError`` if
    writing to the client fails because the client disconnected. Returns the
    accumulated usage dict on success.
    """
    usage = empty_usage()
    timeout_switched = False
    is_responses_persist = client_format == "responses" and conversion_context is not None

    # If wfile is already a BufferedSSEWriter (created by the caller with
    # user-configured flush policy), use it directly to avoid double buffering
    # — wrapping it in a second BufferedSSEWriter would add latency and
    # ignore the caller's flush interval/byte thresholds.
    if isinstance(wfile, BufferedSSEWriter):
        buffered_writer = wfile
    else:
        buffered_writer = BufferedSSEWriter(wfile, flush_interval_ms=100, flush_bytes=8192)
    
    try:
        for raw in initial_lines or []:
            if not timeout_switched and read_timeout_s:
                set_response_read_timeout(upstream, read_timeout_s)
                timeout_switched = True
            buffered_writer.write(raw)
            buffered_writer.flush()  # Uses intelligent buffering
            if collect_usage:
                line_usage = _usage_from_sse_line(raw)
                if line_usage is not None:
                    usage = _merge_usage(usage, line_usage)
            if is_responses_persist:
                _persist_native_responses_line(raw, conversion_context)
        for raw in upstream:
            if not timeout_switched and read_timeout_s:
                set_response_read_timeout(upstream, read_timeout_s)
                timeout_switched = True
            buffered_writer.write(raw)
            buffered_writer.flush()  # Uses intelligent buffering
            if collect_usage:
                line_usage = _usage_from_sse_line(raw)
                if line_usage is not None:
                    usage = _merge_usage(usage, line_usage)
            if is_responses_persist:
                _persist_native_responses_line(raw, conversion_context)
    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        # Best-effort graceful close — send a format-appropriate terminal
        # event so the client sees a clean end-of-stream instead of a hang.
        try:
            if client_format == "anthropic_messages":
                buffered_writer.write(b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":0,"output_tokens":0}}\n\n')
                buffered_writer.write(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
            elif client_format == "responses":
                buffered_writer.write(b'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed","error":{"message":"[Stream interrupted]"}}}\n\n')
            else:
                # Chat Completions (default)
                buffered_writer.write(b'data: [DONE]\n\n')
            buffered_writer.force_flush()  # Ensure error message is sent immediately
        except Exception:
            pass
        return None
    
    # Ensure all data is flushed at the end
    buffered_writer.force_flush()
    return usage


def _persist_native_responses_line(raw: bytes, context: ConversionContext) -> None:
    if b"response.completed" not in raw:
        return
    try:
        line = raw.decode("utf-8", errors="replace").strip()
        data = sse_data_payload(line)
        if data is None or is_sse_done(data):
            return
        payload = json.loads(data)
        if not isinstance(payload, dict) or payload.get("type") != "response.completed":
            return
        response = payload.get("response")
        if isinstance(response, dict):
            _persist_streamed_response(context, response)
    except (TypeError, ValueError, json.JSONDecodeError):
        return


def _usage_from_sse_line(raw: bytes) -> Optional[Dict[str, int]]:
    if b'"usage"' not in raw:
        return None
    stripped = raw.strip()
    if not stripped.startswith(b"data:"):
        return None
    data = stripped[5:]
    if data.startswith(b" "):
        data = data[1:]
    data = data.strip()
    if not data or data == b"[DONE]":
        return None
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    return _usage_from_sse_payload(payload)


def _merge_usage_fast(current_norm: Optional[Dict[str, int]], candidate: Any) -> Optional[Dict[str, int]]:
    if not isinstance(candidate, dict) or not candidate:
        return current_norm
    cand_norm = normalize_usage(candidate)
    if (
        cand_norm["input_tokens"] <= 0
        and cand_norm["output_tokens"] <= 0
        and cand_norm["total_tokens"] <= 0
    ):
        return current_norm
    if current_norm is None:
        return cand_norm
    merged = {
        "input_tokens": max(current_norm["input_tokens"], cand_norm["input_tokens"]),
        "uncached_input_tokens": max(current_norm["uncached_input_tokens"], cand_norm["uncached_input_tokens"]),
        "cached_input_tokens": max(current_norm["cached_input_tokens"], cand_norm["cached_input_tokens"]),
        "cache_write_tokens": max(current_norm["cache_write_tokens"], cand_norm["cache_write_tokens"]),
        "output_tokens": max(current_norm["output_tokens"], cand_norm["output_tokens"]),
        "reasoning_tokens": max(current_norm["reasoning_tokens"], cand_norm["reasoning_tokens"]),
        "total_tokens": 0,
    }
    in_tok = max(
        merged["input_tokens"],
        merged["uncached_input_tokens"] + merged["cached_input_tokens"] + merged["cache_write_tokens"],
    )
    merged["input_tokens"] = in_tok
    merged["total_tokens"] = in_tok + merged["output_tokens"]
    return merged


def _usage_from_sse_payload(payload: Any) -> Dict[str, int]:
    if not isinstance(payload, dict):
        return empty_usage()
    usage: Optional[Dict[str, int]] = _merge_usage_fast(None, payload.get("usage"))
    resp = payload.get("response")
    if isinstance(resp, dict):
        usage = _merge_usage_fast(usage, resp.get("usage"))
    msg = payload.get("message")
    if isinstance(msg, dict):
        usage = _merge_usage_fast(usage, msg.get("usage"))
    return usage if usage is not None else empty_usage()


def _merge_usage(current: Dict[str, int], candidate: Any) -> Dict[str, int]:
    if not candidate:
        return current
    candidate_usage = normalize_usage(candidate)
    if (
        candidate_usage["input_tokens"] <= 0
        and candidate_usage["output_tokens"] <= 0
        and candidate_usage["total_tokens"] <= 0
    ):
        return current
    normalized_current = normalize_usage(current)
    merged = {
        "input_tokens": max(normalized_current["input_tokens"], candidate_usage["input_tokens"]),
        "uncached_input_tokens": max(normalized_current["uncached_input_tokens"], candidate_usage["uncached_input_tokens"]),
        "cached_input_tokens": max(normalized_current["cached_input_tokens"], candidate_usage["cached_input_tokens"]),
        "cache_write_tokens": max(normalized_current["cache_write_tokens"], candidate_usage["cache_write_tokens"]),
        "output_tokens": max(normalized_current["output_tokens"], candidate_usage["output_tokens"]),
        "reasoning_tokens": max(normalized_current["reasoning_tokens"], candidate_usage["reasoning_tokens"]),
        "total_tokens": 0,
    }
    in_tok = max(
        merged["input_tokens"],
        merged["uncached_input_tokens"] + merged["cached_input_tokens"] + merged["cache_write_tokens"],
    )
    merged["input_tokens"] = in_tok
    merged["total_tokens"] = in_tok + merged["output_tokens"]
    return merged


def stream_openai_sse_to_anthropic(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream OpenAI SSE and write Anthropic SSE events chunk by chunk."""
    wfile = _wrap_client_writer(wfile)
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    reasoning_chunks: list[str] = []
    content_chunks: list[str] = []
    tool_calls_buf = {}
    tool_registry = ToolCallRegistry(conversion_context)
    tool_block_idx = {}
    finish_reason = None
    usage = {}
    block_idx = 0
    thinking_open = False
    thinking_emitted = False
    text_open = False
    first_byte_received = False
    stream_start_time = time.monotonic()

    def sse(event, data):
        wfile.write(
            f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
        )

    sse(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": original_model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )
    wfile.flush()

    def close_block(bidx):
        sse("content_block_stop", {"type": "content_block_stop", "index": bidx})

    def close_all_blocks():
        nonlocal block_idx
        if thinking_open:
            close_block(block_idx)
            block_idx += 1
        if text_open:
            close_block(block_idx)
            block_idx += 1
        for idx in sorted(tool_calls_buf):
            if idx in tool_block_idx:
                close_block(tool_block_idx[idx])

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")

            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            data = sse_data_payload(line)
            if data is None or is_sse_done(data):
                continue

            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)

            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue

            choices = chunk.get("choices", [])
            if not choices:
                if chunk.get("usage"):
                    usage = chunk["usage"]
                continue

            delta = choices[0].get("delta", {})
            finish = choices[0].get("finish_reason")
            if chunk.get("usage"):
                usage = chunk["usage"]

            r = delta.get("reasoning_content", "")
            if r:
                # Chat reasoning has no reusable Anthropic signature. Exposing
                # it as a thinking block would make the next Claude turn
                # invalid, so retain it only for diagnostics.
                reasoning_chunks.append(r)

            c = delta.get("content", "")
            if c:
                if thinking_open:
                    close_block(block_idx)
                    block_idx += 1
                    thinking_open = False
                if not text_open:
                    sse(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": block_idx,
                            "content_block": {"type": "text", "text": ""},
                        },
                    )
                    text_open = True
                content_chunks.append(c)
                sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": block_idx,
                        "delta": {"type": "text_delta", "text": c},
                    },
                )
                wfile.flush()

            tcs = delta.get("tool_calls", [])
            if tcs:
                if thinking_open:
                    close_block(block_idx)
                    block_idx += 1
                    thinking_open = False
                if text_open:
                    close_block(block_idx)
                    block_idx += 1
                    text_open = False

                for tc in tcs:
                    idx = tc.get("index", 0)
                    if idx not in tool_calls_buf:
                        tool_calls_buf[idx] = {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "_arg_chunks": []},
                        }
                    entry = tool_calls_buf[idx]
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    if tc.get("type"):
                        entry["type"] = tc["type"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        entry["function"]["name"] = fn["name"]
                    state = tool_registry.get(int(idx))
                    state.update(
                        call_id=str(entry.get("id") or ""),
                        name=str(entry["function"].get("name") or ""),
                    )
                    if fn.get("arguments"):
                        entry["function"]["_arg_chunks"].append(fn["arguments"])

                    if idx not in tool_block_idx:
                        tool_block_idx[idx] = block_idx
                        sse(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": block_idx,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": entry["id"] or f"call_{uuid.uuid4().hex[:24]}",
                                    "name": state.name or "unknown",
                                },
                            },
                        )
                        block_idx += 1

                    args_chunk = fn.get("arguments", "")
                    if args_chunk:
                        sse(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": tool_block_idx[idx],
                                "delta": {"type": "input_json_delta", "partial_json": args_chunk},
                            },
                        )
                        wfile.flush()

            if finish:
                finish_reason = finish

    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            close_all_blocks()
            sse("content_block_start", {"type": "content_block_start", "index": block_idx, "content_block": {"type": "text", "text": ""}})
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": block_idx,
                    "delta": {"type": "text_delta", "text": err_text},
                },
            )
            close_block(block_idx)
            block_idx += 1
            sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            sse("message_stop", {"type": "message_stop"})
            wfile.flush()
        except Exception:
            pass
        return None

    parsed_tool_inputs = {}
    try:
        for idx in sorted(tool_calls_buf):
            parsed_tool_inputs[idx] = _parse_tool_arguments("".join(tool_calls_buf[idx]["function"]["_arg_chunks"]))
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        close_all_blocks()
        sse("error", {"type": "error", "error": {"type": "conversion_error", **exc.as_dict()}})
        sse("message_stop", {"type": "message_stop"})
        wfile.flush()
        return None

    close_all_blocks()

    reason_map = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}
    anth_stop = reason_map.get(finish_reason, finish_reason) if finish_reason else "end_turn"
    sse(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": anth_stop, "stop_sequence": None},
            "usage": {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
            },
        },
    )
    sse("message_stop", {"type": "message_stop"})
    wfile.flush()

    content_log = []
    if content_chunks:
        content_log.append({"type": "text", "text": "".join(content_chunks)})
    for idx in sorted(tool_calls_buf):
        tc = tool_calls_buf[idx]
        args = parsed_tool_inputs[idx]
        state = tool_registry.get(int(idx))
        state.update(
            call_id=str(tc.get("id") or ""),
            name=str(tc["function"].get("name") or ""),
        )
        content_log.append(
            {
                "type": "tool_use",
                "id": tc["id"] or f"call_{uuid.uuid4().hex[:24]}",
                "name": state.name or "unknown",
                "input": args,
            }
        )
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "content": content_log,
        "model": original_model,
        "stop_reason": anth_stop,
        "stop_sequence": None,
        "usage": {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)},
    }


def stream_openai_sse_to_responses(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream Chat Completions SSE and write OpenAI Responses-style SSE events."""
    wfile = _wrap_client_writer(wfile)
    response_id = f"resp_{uuid.uuid4().hex}"
    message_item_id = f"msg_{uuid.uuid4().hex[:24]}"
    reasoning_item_id = f"rs_{uuid.uuid4().hex[:24]}"
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    tool_calls_buf = {}
    tool_registry = ToolCallRegistry(conversion_context)
    tool_item_ids = {}
    tool_output_indices = {}
    output_order = []
    usage = {}
    finish_reason = None
    text_output_index = None
    reasoning_output_index = None
    text_started = False
    text_done = False
    reasoning_done = False
    first_byte_received = False
    stream_start_time = time.monotonic()
    sequence_number = 0

    def sse(event, data):
        nonlocal sequence_number
        sequence_number += 1
        # OpenAI Responses streaming events carry a monotonic sequence_number so
        # strict clients can order events and detect gaps. Inject it without
        # mutating the caller's dict.
        if isinstance(data, dict) and "sequence_number" not in data:
            payload = dict(data)
            payload["sequence_number"] = sequence_number
        else:
            payload = data
        wfile.write(
            f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        )

    def response_obj(status="in_progress", output=None):
        out = {
            "id": response_id,
            "object": "response",
            "created_at": int(time.time()),
            "status": status,
            "model": original_model,
            "output": output or [],
            "parallel_tool_calls": True,
        }
        if status == "completed":
            out["usage"] = _responses_usage(usage)
        return out

    def next_output_index(kind, ref=None):
        output_order.append((kind, ref))
        return len(output_order) - 1

    sse("response.created", {"type": "response.created", "response": response_obj()})
    wfile.flush()

    def ensure_reasoning_started():
        nonlocal reasoning_output_index
        if reasoning_output_index is not None:
            return reasoning_output_index
        reasoning_output_index = next_output_index("reasoning")
        sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": reasoning_output_index,
                "item": {"id": reasoning_item_id, "type": "reasoning", "summary": [], "status": "in_progress"},
            },
        )
        return reasoning_output_index

    def emit_reasoning_delta(text):
        output_index = ensure_reasoning_started()
        sse(
            "response.reasoning_summary_text.delta",
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": reasoning_item_id,
                "output_index": output_index,
                "summary_index": 0,
                "delta": text,
            },
        )
        wfile.flush()

    def finish_reasoning_if_needed():
        nonlocal reasoning_done
        if reasoning_output_index is None or reasoning_done:
            return
        reasoning_done = True
        reasoning_text = "".join(reasoning_chunks)
        sse(
            "response.reasoning_summary_text.done",
            {
                "type": "response.reasoning_summary_text.done",
                "item_id": reasoning_item_id,
                "output_index": reasoning_output_index,
                "summary_index": 0,
                "text": reasoning_text,
            },
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": reasoning_output_index,
                "item": {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": reasoning_text}],
                },
            },
        )

    def ensure_text_started():
        nonlocal text_started, text_output_index
        if text_started:
            return text_output_index
        text_started = True
        text_output_index = next_output_index("message")
        sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": text_output_index,
                "item": {"id": message_item_id, "type": "message", "role": "assistant", "content": []},
            },
        )
        sse(
            "response.content_part.added",
            {
                "type": "response.content_part.added",
                "item_id": message_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": ""},
            },
        )
        return text_output_index

    def finish_text_if_needed():
        nonlocal text_done
        if not text_started or text_done:
            return
        text_done = True
        content_text = "".join(content_chunks)
        sse(
            "response.output_text.done",
            {
                "type": "response.output_text.done",
                "item_id": message_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "text": content_text,
            },
        )
        sse(
            "response.content_part.done",
            {
                "type": "response.content_part.done",
                "item_id": message_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": content_text},
            },
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": text_output_index,
                "item": {
                    "id": message_item_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content_text}],
                    "status": "completed",
                },
            },
        )

    def ensure_tool_started(idx, entry):
        state = tool_registry.get(idx)
        state.update(call_id=str(entry.get("id") or ""), name=str(entry["function"].get("name") or ""))
        if idx in tool_item_ids:
            return tool_item_ids[idx]
        item_id = entry.get("id") or f"call_{uuid.uuid4().hex[:24]}"
        tool_item_ids[idx] = item_id
        output_index = next_output_index("tool", idx)
        tool_output_indices[idx] = output_index
        sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": output_index,
                "item": state.responses_item(status="in_progress", item_id=item_id),
            },
        )
        return item_id

    def finish_tools():
        for idx in sorted(tool_calls_buf):
            entry = tool_calls_buf[idx]
            item_id = tool_item_ids.get(idx) or ensure_tool_started(idx, entry)
            output_index = tool_output_indices.get(idx, idx)
            fn_obj = entry["function"]
            args = "".join(fn_obj.get("_arg_chunks") or [])
            fn_obj["arguments"] = args
            state = tool_registry.get(idx)
            state.update(call_id=str(entry.get("id") or ""), name=str(fn_obj.get("name") or ""))
            if state.arguments != args:
                state.arguments = args
            state.validate_arguments()
            done_event = "response.custom_tool_call_input.done" if state.custom else "response.function_call_arguments.done"
            done_payload = {
                "type": done_event,
                "item_id": item_id,
                "output_index": output_index,
            }
            done_payload["input" if state.custom else "arguments"] = state.custom_input() if state.custom else args
            sse(done_event, done_payload)
            sse(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": output_index,
                    "item": state.responses_item(status="completed", item_id=item_id),
                },
            )

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")

            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            data = sse_data_payload(line)
            if data is None or is_sse_done(data):
                continue

            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)

            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue

            choices = chunk.get("choices") or []
            if chunk.get("usage"):
                usage = chunk["usage"]
            if not choices:
                continue

            choice = choices[0]
            delta = choice.get("delta") or {}
            finish = choice.get("finish_reason")
            if finish:
                finish_reason = finish

            reasoning = _chat_delta_reasoning_text(delta)
            if reasoning and (reasoning.strip() or reasoning_chunks):
                reasoning_chunks.append(reasoning)
                emit_reasoning_delta(reasoning)

            content = delta.get("content") or ""
            if content:
                output_index = ensure_text_started()
                content_chunks.append(content)
                sse(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": message_item_id,
                        "output_index": output_index,
                        "content_index": 0,
                        "delta": content,
                    },
                )
                wfile.flush()

            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0) or 0)
                if idx not in tool_calls_buf:
                    tool_calls_buf[idx] = {"id": "", "type": "function", "function": {"name": "", "_arg_chunks": []}}
                entry = tool_calls_buf[idx]
                if tc.get("id"):
                    entry["id"] = tc["id"]
                if tc.get("type"):
                    entry["type"] = tc["type"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] = fn["name"]
                state = tool_registry.get(idx)
                state.update(call_id=str(entry.get("id") or ""), name=str(entry["function"].get("name") or ""))
                item_id = ensure_tool_started(idx, entry)
                args_chunk = fn.get("arguments") or ""
                if args_chunk:
                    entry["function"]["_arg_chunks"].append(args_chunk)
                    client_delta = state.append_arguments(args_chunk)
                    delta_event = "response.custom_tool_call_input.delta" if state.custom else "response.function_call_arguments.delta"
                    if not client_delta:
                        continue
                    sse(
                        delta_event,
                        {
                            "type": delta_event,
                            "item_id": item_id,
                            "output_index": tool_output_indices.get(idx, idx),
                            "delta": client_delta,
                        },
                    )
                    wfile.flush()

    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            sse(
                "response.failed",
                {
                    "type": "response.failed",
                    "response": {
                        "id": response_id,
                        "object": "response",
                        "status": "failed",
                        "model": original_model,
                        "error": {"message": err_text},
                    },
                },
            )
            wfile.flush()
        except Exception:
            pass
        return None

    finish_reasoning_if_needed()
    finish_text_if_needed()
    try:
        finish_tools()
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        sse(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "failed",
                    "model": original_model,
                    "error": exc.as_dict(),
                },
            },
        )
        wfile.flush()
        return None
    reasoning_full = "".join(reasoning_chunks)
    content_full = "".join(content_chunks)
    output = []
    for kind, ref in output_order:
        if kind == "reasoning":
            output.append(
                {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": reasoning_full}],
                }
            )
        elif kind == "message":
            output.append(
                {
                    "id": message_item_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content_full}],
                    "status": "completed",
                }
            )
        elif kind == "tool":
            entry = tool_calls_buf.get(ref) or {"function": {}}
            item_id = tool_item_ids.get(ref) or entry.get("id") or f"call_{uuid.uuid4().hex[:24]}"
            state = tool_registry.get(ref)
            state.update(call_id=str(entry.get("id") or ""), name=str(entry["function"].get("name") or ""))
            args = entry["function"].get("arguments") or "".join(entry["function"].get("_arg_chunks") or [])
            if state.arguments != args:
                state.arguments = args
            output.append(state.responses_item(status="completed", item_id=item_id))
    completed = response_obj(status="completed", output=output)
    completed["output_text"] = content_full
    completed["finish_reason"] = finish_reason or "stop"
    _persist_streamed_response(conversion_context, completed)
    sse("response.completed", {"type": "response.completed", "response": completed})
    wfile.flush()
    return completed


def stream_anthropic_sse_to_responses(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream Anthropic Messages SSE and write OpenAI Responses-style SSE events."""
    wfile = _wrap_client_writer(wfile)
    response_id = f"resp_{uuid.uuid4().hex}"
    message_item_id = f"msg_{uuid.uuid4().hex[:24]}"
    reasoning_item_id = f"rs_{uuid.uuid4().hex[:24]}"
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    blocks = {}
    tool_registry = ToolCallRegistry(conversion_context)
    tool_item_ids = {}
    tool_output_indices = {}
    tool_done = set()
    output_order = []
    usage = empty_usage()
    finish_reason = None
    text_output_index = None
    text_started = False
    text_done = False
    reasoning_output_index = None
    reasoning_done = False
    current_event = None
    first_byte_received = False
    stream_start_time = time.monotonic()
    sequence_number = 0

    def sse(event, data):
        nonlocal sequence_number
        sequence_number += 1
        if isinstance(data, dict) and "sequence_number" not in data:
            payload = dict(data)
            payload["sequence_number"] = sequence_number
        else:
            payload = data
        wfile.write(
            f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        )

    def next_output_index(kind, ref=None):
        output_order.append((kind, ref))
        return len(output_order) - 1

    def response_obj(status="in_progress", output=None):
        out = {
            "id": response_id,
            "object": "response",
            "created_at": int(time.time()),
            "status": status,
            "model": original_model,
            "output": output or [],
            "parallel_tool_calls": True,
        }
        if status in ("completed", "incomplete"):
            out["usage"] = _responses_usage(usage)
        return out

    def merge_usage(candidate):
        nonlocal usage
        usage = _merge_usage(usage, candidate)

    def ensure_reasoning_started():
        nonlocal reasoning_output_index
        if reasoning_output_index is not None:
            return reasoning_output_index
        reasoning_output_index = next_output_index("reasoning")
        sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": reasoning_output_index,
                "item": {"id": reasoning_item_id, "type": "reasoning", "summary": [], "status": "in_progress"},
            },
        )
        return reasoning_output_index

    def emit_reasoning_delta(text):
        output_index = ensure_reasoning_started()
        sse(
            "response.reasoning_summary_text.delta",
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": reasoning_item_id,
                "output_index": output_index,
                "summary_index": 0,
                "delta": text,
            },
        )
        wfile.flush()

    def finish_reasoning_if_needed():
        nonlocal reasoning_done
        if reasoning_output_index is None or reasoning_done:
            return
        reasoning_done = True
        reasoning_text = "".join(reasoning_chunks)
        sse(
            "response.reasoning_summary_text.done",
            {
                "type": "response.reasoning_summary_text.done",
                "item_id": reasoning_item_id,
                "output_index": reasoning_output_index,
                "summary_index": 0,
                "text": reasoning_text,
            },
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": reasoning_output_index,
                "item": {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": reasoning_text}],
                },
            },
        )

    def ensure_text_started():
        nonlocal text_started, text_output_index
        if text_started:
            return text_output_index
        text_started = True
        text_output_index = next_output_index("message")
        sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": text_output_index,
                "item": {"id": message_item_id, "type": "message", "role": "assistant", "content": []},
            },
        )
        sse(
            "response.content_part.added",
            {
                "type": "response.content_part.added",
                "item_id": message_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": ""},
            },
        )
        return text_output_index

    def finish_text_if_needed():
        nonlocal text_done
        if not text_started or text_done:
            return
        text_done = True
        content_text = "".join(content_chunks)
        sse(
            "response.output_text.done",
            {
                "type": "response.output_text.done",
                "item_id": message_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "text": content_text,
            },
        )
        sse(
            "response.content_part.done",
            {
                "type": "response.content_part.done",
                "item_id": message_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": content_text},
            },
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": text_output_index,
                "item": {
                    "id": message_item_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content_text}],
                    "status": "completed",
                },
            },
        )

    def ensure_tool_started(index, block):
        state = tool_registry.get(index)
        state.update(call_id=str(block.get("id") or ""), name=str(block.get("name") or ""))
        if index in tool_item_ids:
            return tool_item_ids[index]
        item_id = block.get("id") or f"call_{uuid.uuid4().hex[:24]}"
        tool_item_ids[index] = item_id
        output_index = next_output_index("tool", index)
        tool_output_indices[index] = output_index
        sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": output_index,
                "item": state.responses_item(status="in_progress", item_id=item_id),
            },
        )
        return item_id

    def finish_tool_if_needed(index):
        if index in tool_done:
            return
        block = blocks.get(index) or {"type": "tool_use", "arguments": ""}
        if block.get("type") != "tool_use":
            return
        item_id = tool_item_ids.get(index) or ensure_tool_started(index, block)
        output_index = tool_output_indices.get(index, index)
        args = "".join(block.get("_arg_chunks") or []) if "_arg_chunks" in block else (block.get("arguments") or "")
        block["arguments"] = args
        state = tool_registry.get(index)
        state.update(call_id=str(block.get("id") or ""), name=str(block.get("name") or ""))
        if state.arguments != args:
            state.arguments = args
        state.validate_arguments()
        tool_done.add(index)
        done_event = "response.custom_tool_call_input.done" if state.custom else "response.function_call_arguments.done"
        done_payload = {
            "type": done_event,
            "item_id": item_id,
            "output_index": output_index,
        }
        done_payload["input" if state.custom else "arguments"] = state.custom_input() if state.custom else args
        sse(
            done_event,
            done_payload,
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": output_index,
                "item": state.responses_item(status="completed", item_id=item_id),
            },
        )

    def finish_all_open_items():
        finish_reasoning_if_needed()
        finish_text_if_needed()
        for idx in sorted(blocks):
            finish_tool_if_needed(idx)

    def handle_payload(payload):
        nonlocal finish_reason
        if not isinstance(payload, dict):
            return
        event_type = payload.get("type") or current_event
        if event_type == "message_start":
            message = payload.get("message") or {}
            merge_usage(message.get("usage"))
            return
        if event_type == "message_delta":
            merge_usage(payload.get("usage"))
            delta = payload.get("delta") or {}
            if delta.get("stop_reason"):
                finish_reason = _anthropic_stop_to_chat_finish(delta.get("stop_reason"))
            return
        if event_type == "error":
            err = payload.get("error") or {}
            raise RuntimeError(str(err.get("message") or "upstream Anthropic stream error"))
        if event_type == "content_block_start":
            idx = int(payload.get("index", 0) or 0)
            content_block = payload.get("content_block") or {}
            block = dict(content_block)
            block["arguments"] = ""
            if block.get("type") == "tool_use":
                initial_input = block.get("input")
                if initial_input:
                    block["arguments"] = json.dumps(initial_input, ensure_ascii=False)
                    state = tool_registry.get(idx)
                    state.update(call_id=str(block.get("id") or ""), name=str(block.get("name") or ""))
                    state.append_arguments(block["arguments"])
                ensure_tool_started(idx, block)
            blocks[idx] = block
            return
        if event_type == "content_block_delta":
            idx = int(payload.get("index", 0) or 0)
            block = blocks.setdefault(idx, {})
            delta = payload.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                text = str(delta.get("text") or "")
                if text:
                    output_index = ensure_text_started()
                    content_chunks.append(text)
                    sse(
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": message_item_id,
                            "output_index": output_index,
                            "content_index": 0,
                            "delta": text,
                        },
                    )
                    wfile.flush()
            elif delta_type == "thinking_delta":
                text = str(delta.get("thinking") or "")
                if text:
                    reasoning_chunks.append(text)
                    emit_reasoning_delta(text)
            elif delta_type == "input_json_delta":
                chunk = str(delta.get("partial_json") or "")
                if chunk:
                    block.setdefault("type", "tool_use")
                    block.setdefault("_arg_chunks", [])
                    block["_arg_chunks"].append(chunk)
                    state = tool_registry.get(idx)
                    state.update(call_id=str(block.get("id") or ""), name=str(block.get("name") or ""))
                    client_delta = state.append_arguments(chunk)
                    item_id = ensure_tool_started(idx, block)
                    delta_event = "response.custom_tool_call_input.delta" if state.custom else "response.function_call_arguments.delta"
                    if not client_delta:
                        return
                    sse(
                        delta_event,
                        {
                            "type": delta_event,
                            "item_id": item_id,
                            "output_index": tool_output_indices.get(idx, idx),
                            "delta": client_delta,
                        },
                    )
                    wfile.flush()
            return
        if event_type == "content_block_stop":
            idx = int(payload.get("index", 0) or 0)
            block_type = (blocks.get(idx) or {}).get("type")
            if block_type == "text":
                finish_text_if_needed()
            elif block_type == "thinking":
                finish_reasoning_if_needed()
            elif block_type == "tool_use":
                finish_tool_if_needed(idx)

    sse("response.created", {"type": "response.created", "response": response_obj()})
    wfile.flush()

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")

            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                if not line:
                    current_event = None
                continue

            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)

            event_name = sse_event_name(line)
            if event_name is not None:
                current_event = event_name
                continue
            data = sse_data_payload(line)
            if data is None:
                continue
            if not data or is_sse_done(data):
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            handle_payload(payload)

    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            sse(
                "response.failed",
                {
                    "type": "response.failed",
                    "response": {
                        "id": response_id,
                        "object": "response",
                        "status": "failed",
                        "model": original_model,
                        "error": {"message": err_text},
                    },
                },
            )
            wfile.flush()
        except Exception:
            pass
        return None

    try:
        finish_all_open_items()
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        sse(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "failed",
                    "model": original_model,
                    "error": exc.as_dict(),
                },
            },
        )
        wfile.flush()
        return None
    reasoning_full = "".join(reasoning_chunks)
    content_full = "".join(content_chunks)
    output = []
    for kind, ref in output_order:
        if kind == "reasoning":
            output.append(
                {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": reasoning_full}],
                }
            )
        elif kind == "message":
            output.append(
                {
                    "id": message_item_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content_full}],
                    "status": "completed",
                }
            )
        elif kind == "tool":
            block = blocks.get(ref) or {}
            item_id = tool_item_ids.get(ref) or block.get("id") or f"call_{uuid.uuid4().hex[:24]}"
            state = tool_registry.get(ref)
            state.update(call_id=str(block.get("id") or ""), name=str(block.get("name") or ""))
            args = ("".join(block.get("_arg_chunks") or []) if "_arg_chunks" in block else (block.get("arguments") or "")) or block.get("arguments") or ""
            if state.arguments != args:
                state.arguments = args
            output.append(state.responses_item(status="completed", item_id=item_id))

    status = "incomplete" if finish_reason == "length" else "completed"
    completed = response_obj(status=status, output=output)
    completed["output_text"] = content_full
    completed["finish_reason"] = finish_reason or "stop"
    _persist_streamed_response(conversion_context, completed)
    sse("response.completed", {"type": "response.completed", "response": completed})
    wfile.flush()
    return completed


def stream_responses_sse_to_anthropic(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream OpenAI Responses SSE and write Anthropic Messages-style SSE events."""
    wfile = _wrap_client_writer(wfile)
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    items = {}
    item_order = []
    usage = empty_usage()
    response_status = "completed"
    finish_reason = None
    current_event = None
    block_idx = 0
    open_block = None
    text_or_tool_seen = False
    first_byte_received = False
    stream_start_time = time.monotonic()
    _anthropic_text_chunks: list[str] = []
    _anthropic_reasoning_chunks: list[str] = []

    def sse(event, data):
        wfile.write(
            f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
        )

    def merge_usage(candidate):
        nonlocal usage
        usage = _merge_usage(usage, candidate)

    def remember_item(item):
        if not isinstance(item, dict):
            return None
        item_id = item.get("id") or item.get("item_id") or item.get("call_id") or f"item_{uuid.uuid4().hex[:24]}"
        existing = items.setdefault(item_id, {"id": item_id, "type": item.get("type") or "message"})
        existing.update({k: v for k, v in item.items() if v is not None})
        if existing.get("name"):
            existing["name"] = original_tool_name(conversion_context, str(existing["name"]))
        if item_id not in item_order:
            item_order.append(item_id)
        return existing

    def item_by_payload(payload):
        item_id = payload.get("item_id")
        if item_id and item_id in items:
            return items[item_id]
        output_index = payload.get("output_index")
        if isinstance(output_index, int) and 0 <= output_index < len(item_order):
            return items.get(item_order[output_index])
        return None

    def close_open_block():
        nonlocal block_idx, open_block
        if open_block is None:
            return
        sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
        block_idx += 1
        open_block = None

    def ensure_block(kind, item):
        nonlocal open_block
        item_id = item.get("id") or item.get("call_id") or ""
        wanted = (kind, item_id)
        if open_block == wanted:
            return block_idx
        close_open_block()
        if kind == "thinking":
            content_block = {"type": "thinking", "thinking": "", "signature": ""}
        elif kind == "text":
            content_block = {"type": "text", "text": ""}
        else:
            content_block = {
                "type": "tool_use",
                "id": item.get("call_id") or item_id or f"call_{uuid.uuid4().hex[:24]}",
                "name": item.get("name") or "unknown",
            }
        sse("content_block_start", {"type": "content_block_start", "index": block_idx, "content_block": content_block})
        open_block = wanted
        return block_idx

    def text_from_response_content(item):
        parts = []
        for part in item.get("content") or []:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)

    def reasoning_from_item(item):
        parts = []
        for summary in item.get("summary") or []:
            if isinstance(summary, dict):
                text = summary.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join([part for part in parts if part])

    def emit_reasoning(text, item):
        if not text:
            return
        # Responses reasoning summaries have no reusable Anthropic signature.
        # Keep them in the internal log, but never forge a thinking block.
        item.setdefault("_thinking_chunks", []).append(text)
        _anthropic_reasoning_chunks.append(text)

    def emit_text(text, item):
        nonlocal text_or_tool_seen
        if not text:
            return
        text_or_tool_seen = True
        _anthropic_text_chunks.append(text)
        idx = ensure_block("text", item)
        item.setdefault("_text_chunks", []).append(text)
        sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": idx,
                "delta": {"type": "text_delta", "text": text},
            },
        )
        wfile.flush()

    def emit_tool_args(chunk, item):
        nonlocal text_or_tool_seen
        if not chunk:
            return
        text_or_tool_seen = True
        idx = ensure_block("tool", item)
        item.setdefault("_arg_chunks", []).append(chunk)
        sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": idx,
                "delta": {"type": "input_json_delta", "partial_json": chunk},
            },
        )
        wfile.flush()

    def finalize_item(item, output_index=None):
        if not isinstance(item, dict):
            return
        # Try to find the existing item by output_index first.  Some providers
        # send delta events with an item_id / output_index that does not match
        # the ``id`` field on the ``output_item.done`` payload.  When that
        # happens, ``remember_item`` would create a brand-new entry (without the
        # streamed text/reasoning) and we would re-emit the full content as a
        # duplicate delta.  Matching by output_index is more reliable because
        # the index is positional and stable across the item lifecycle.
        existing = None
        if isinstance(output_index, int) and 0 <= output_index < len(item_order):
            existing = items.get(item_order[output_index])
        if existing is not None:
            existing.update({k: v for k, v in item.items() if v is not None})
        else:
            existing = remember_item(item) or item

        item_type = existing.get("type")
        if item_type == "reasoning":
            if not existing.get("thinking") and not existing.get("_thinking_chunks"):
                reasoning_text = reasoning_from_item(existing)
                if reasoning_text and not _already_streamed(_anthropic_reasoning_chunks, reasoning_text):
                    emit_reasoning(reasoning_text, existing)
            close_open_block()
        elif item_type == "message":
            if not existing.get("text") and not existing.get("_text_chunks"):
                text = text_from_response_content(existing)
                if text and not _already_streamed(_anthropic_text_chunks, text):
                    emit_text(text, existing)
            close_open_block()
        elif item_type == "function_call":
            args = "".join(existing.get("_arg_chunks") or []) if existing.get("_arg_chunks") else (existing.get("arguments") or "")
            if args and not existing.get("_arguments_streamed"):
                emit_tool_args(args, existing)
            close_open_block()

    def handle_payload(payload):
        nonlocal response_status, finish_reason
        if not isinstance(payload, dict):
            return
        event_type = payload.get("type") or current_event
        if event_type == "response.completed":
            response = payload.get("response") or {}
            response_status = response.get("status") or response_status
            finish_reason = response.get("finish_reason") or finish_reason
            merge_usage(response.get("usage"))
            return
        if event_type == "response.failed":
            response = payload.get("response") or {}
            err = response.get("error") or {}
            raise RuntimeError(str(err.get("message") or "upstream Responses stream failed"))
        if event_type == "response.output_item.added":
            remember_item(payload.get("item") or {})
            return
        if event_type == "response.output_item.done":
            finalize_item(payload.get("item") or {}, output_index=payload.get("output_index"))
            return
        if event_type == "response.output_text.delta":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "message"}) or {}
            emit_text(str(payload.get("delta") or ""), item)
            return
        if event_type == "response.output_text.done":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "message"}) or {}
            if not item.get("text") and not item.get("_text_chunks"):
                text = str(payload.get("text") or "")
                if text and not _already_streamed(_anthropic_text_chunks, text):
                    emit_text(text, item)
            close_open_block()
            return
        if event_type in (
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary.delta",
            "response.reasoning_text.delta",
        ):
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "reasoning"}) or {}
            emit_reasoning(_responses_reasoning_text_from_payload(payload), item)
            return
        if event_type in (
            "response.reasoning_summary_text.done",
            "response.reasoning_summary.done",
            "response.reasoning_text.done",
        ):
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "reasoning"}) or {}
            if not item.get("thinking") and not item.get("_thinking_chunks"):
                reasoning_text = _responses_reasoning_text_from_payload(payload)
                if reasoning_text and not _already_streamed(_anthropic_reasoning_chunks, reasoning_text):
                    emit_reasoning(reasoning_text, item)
            close_open_block()
            return
        if event_type == "response.function_call_arguments.delta":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "function_call"}) or {}
            item["_arguments_streamed"] = True
            emit_tool_args(str(payload.get("delta") or ""), item)
            return
        if event_type == "response.function_call_arguments.done":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "function_call"}) or {}
            if not item.get("arguments") and not item.get("_arg_chunks"):
                emit_tool_args(str(payload.get("arguments") or ""), item)
            close_open_block()

    sse(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": original_model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )
    wfile.flush()

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")

            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                if not line:
                    current_event = None
                continue

            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)

            event_name = sse_event_name(line)
            if event_name is not None:
                current_event = event_name
                continue
            data = sse_data_payload(line)
            if data is None:
                continue
            if not data or is_sse_done(data):
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            handle_payload(payload)

    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            close_open_block()
            idx = ensure_block("text", {"id": "stream_error"})
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "text_delta", "text": err_text},
                },
            )
            close_open_block()
            sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            sse("message_stop", {"type": "message_stop"})
            wfile.flush()
        except Exception:
            pass
        return None

    parsed_tool_inputs = {}
    try:
        for position, item_id in enumerate(item_order):
            item = items.get(item_id) or {}
            if item.get("type") == "function_call":
                args = "".join(item.get("_arg_chunks") or []) if "_arg_chunks" in item else (item.get("arguments") or "")
                parsed_tool_inputs[item_id] = _parse_tool_arguments(args)
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        close_open_block()
        sse("error", {"type": "error", "error": {"type": "conversion_error", **exc.as_dict()}})
        sse("message_stop", {"type": "message_stop"})
        wfile.flush()
        return None

    close_open_block()
    stop_reason = _responses_finish_to_anthropic_stop(finish_reason, response_status, any((items.get(i) or {}).get("type") == "function_call" for i in item_order))
    usage_out = _responses_usage(usage)
    sse(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"input_tokens": usage_out["input_tokens"], "output_tokens": usage_out["output_tokens"]},
        },
    )
    sse("message_stop", {"type": "message_stop"})
    wfile.flush()

    content_log = []
    for item_id in item_order:
        item = items.get(item_id) or {}
        item_type = item.get("type")
        if item_type == "message":
            msg_text = "".join(item.get("_text_chunks") or []) if "_text_chunks" in item else (item.get("text") or "")
            if msg_text:
                content_log.append({"type": "text", "text": msg_text})
        elif item_type == "function_call":
            tool_input = parsed_tool_inputs[item_id]
            content_log.append(
                {
                    "type": "tool_use",
                    "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                    "name": item.get("name") or "unknown",
                    "input": tool_input,
                }
            )
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "content": content_log,
        "model": original_model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": usage_out["input_tokens"], "output_tokens": usage_out["output_tokens"]},
    }


def stream_responses_sse_to_openai_chat(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream OpenAI Responses SSE and write Chat Completions SSE chunks."""
    wfile = _wrap_client_writer(wfile)
    completion_id = f"chatcmpl_{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    items = {}
    item_order = []
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    usage = empty_usage()
    response_status = "completed"
    finish_reason = None
    current_event = None
    first_byte_received = False
    stream_start_time = time.monotonic()

    def write_chunk(delta, finish=None):
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": original_model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
        wfile.flush()

    def remember_item(item):
        if not isinstance(item, dict):
            return None
        item_id = item.get("id") or item.get("item_id") or item.get("call_id") or f"item_{uuid.uuid4().hex[:24]}"
        existing = items.setdefault(item_id, {"id": item_id, "type": item.get("type") or "message"})
        existing.update({k: v for k, v in item.items() if v is not None})
        if existing.get("name"):
            existing["name"] = original_tool_name(conversion_context, str(existing["name"]))
        if item_id not in item_order:
            item_order.append(item_id)
        return existing

    def item_by_payload(payload):
        item_id = payload.get("item_id")
        if item_id and item_id in items:
            return items[item_id]
        output_index = payload.get("output_index")
        if isinstance(output_index, int) and 0 <= output_index < len(item_order):
            return items.get(item_order[output_index])
        return None

    def merge_usage(candidate):
        nonlocal usage
        usage = _merge_usage(usage, candidate)

    def emit_reasoning(text, item):
        if not text:
            return
        reasoning_chunks.append(text)
        item.setdefault("_reasoning_chunks", []).append(text)
        write_chunk({"reasoning_content": text})

    def emit_text(text, item):
        if not text:
            return
        content_chunks.append(text)
        item.setdefault("_text_chunks", []).append(text)
        write_chunk({"content": text})

    def ensure_tool_started(item):
        if item.get("_tool_started"):
            return
        item["_tool_started"] = True
        index = len([i for i in item_order if (items.get(i) or {}).get("type") == "function_call"]) - 1
        if index < 0:
            index = 0
        item["_tool_index"] = index
        write_chunk(
            {
                "tool_calls": [
                    {
                        "index": index,
                        "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {"name": item.get("name") or "unknown", "arguments": ""},
                    }
                ]
            }
        )

    def emit_tool_args(chunk, item):
        if not chunk:
            return
        ensure_tool_started(item)
        item.setdefault("_arg_chunks", []).append(chunk)
        write_chunk(
            {
                "tool_calls": [
                    {
                        "index": item.get("_tool_index", 0),
                        "function": {"arguments": chunk},
                    }
                ]
            }
        )

    def text_from_response_content(item):
        parts = []
        for part in item.get("content") or []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)

    def reasoning_from_item(item):
        parts = []
        for summary in item.get("summary") or []:
            if isinstance(summary, dict) and isinstance(summary.get("text"), str):
                parts.append(summary["text"])
        return "\n".join([part for part in parts if part])

    def finalize_item(item, output_index=None):
        # Try to find the existing item by output_index first.  Some providers
        # send delta events with an item_id / output_index that does not match
        # the ``id`` field on the ``output_item.done`` payload.  When that
        # happens, ``remember_item`` would create a brand-new entry (without the
        # streamed text/reasoning) and we would re-emit the full content as a
        # duplicate delta.  Matching by output_index is more reliable because
        # the index is positional and stable across the item lifecycle.
        existing = None
        if isinstance(output_index, int) and 0 <= output_index < len(item_order):
            existing = items.get(item_order[output_index])
        if existing is not None:
            # Merge the done item's fields (content, summary, etc.) into the
            # already-tracked item without creating a new dict entry.
            existing.update({k: v for k, v in item.items() if v is not None})
        else:
            existing = remember_item(item) or item

        item_type = existing.get("type")
        if item_type == "reasoning" and not existing.get("reasoning_content") and not existing.get("_reasoning_chunks"):
            reasoning_text = reasoning_from_item(existing)
            # Guard: skip if this reasoning was already streamed via deltas
            # (happens when item tracking failed due to id mismatch).
            if reasoning_text and not _already_streamed(reasoning_chunks, reasoning_text):
                emit_reasoning(reasoning_text, existing)
        elif item_type == "message" and not existing.get("text") and not existing.get("_text_chunks"):
            text = text_from_response_content(existing)
            # Guard: skip if this text was already streamed via deltas.
            if text and not _already_streamed(content_chunks, text):
                emit_text(text, existing)
        elif item_type == "function_call":
            ensure_tool_started(existing)
            if existing.get("arguments") and not existing.get("_arguments_streamed"):
                emit_tool_args(existing.get("arguments") or "", existing)

    def handle_payload(payload):
        nonlocal response_status, finish_reason
        if not isinstance(payload, dict):
            return
        event_type = payload.get("type") or current_event
        if event_type == "response.completed":
            response = payload.get("response") or {}
            response_status = response.get("status") or response_status
            finish_reason = response.get("finish_reason") or finish_reason
            merge_usage(response.get("usage"))
            return
        if event_type == "response.failed":
            response = payload.get("response") or {}
            err = response.get("error") or {}
            raise RuntimeError(str(err.get("message") or "upstream Responses stream failed"))
        if event_type == "response.output_item.added":
            item = remember_item(payload.get("item") or {})
            if item and item.get("type") == "function_call":
                ensure_tool_started(item)
            return
        if event_type == "response.output_item.done":
            finalize_item(payload.get("item") or {}, output_index=payload.get("output_index"))
            return
        if event_type == "response.output_text.delta":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "message"}) or {}
            emit_text(str(payload.get("delta") or ""), item)
            return
        if event_type == "response.output_text.done":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "message"}) or {}
            if not item.get("text") and not item.get("_text_chunks"):
                text = str(payload.get("text") or "")
                if text and not _already_streamed(content_chunks, text):
                    emit_text(text, item)
            return
        if event_type in (
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary.delta",
            "response.reasoning_text.delta",
        ):
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "reasoning"}) or {}
            emit_reasoning(_responses_reasoning_text_from_payload(payload), item)
            return
        if event_type in (
            "response.reasoning_summary_text.done",
            "response.reasoning_summary.done",
            "response.reasoning_text.done",
        ):
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "reasoning"}) or {}
            if not item.get("reasoning_content") and not item.get("_reasoning_chunks"):
                reasoning_text = _responses_reasoning_text_from_payload(payload)
                if reasoning_text and not _already_streamed(reasoning_chunks, reasoning_text):
                    emit_reasoning(reasoning_text, item)
            return
        if event_type == "response.function_call_arguments.delta":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "function_call"}) or {}
            item["_arguments_streamed"] = True
            emit_tool_args(str(payload.get("delta") or ""), item)
            return
        if event_type == "response.function_call_arguments.done":
            item = item_by_payload(payload) or remember_item({"id": payload.get("item_id"), "type": "function_call"}) or {}
            if not item.get("arguments") and not item.get("_arg_chunks"):
                emit_tool_args(str(payload.get("arguments") or ""), item)

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                if not line:
                    current_event = None
                continue
            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)
            event_name = sse_event_name(line)
            if event_name is not None:
                current_event = event_name
                continue
            data = sse_data_payload(line)
            if data is None:
                continue
            if not data or is_sse_done(data):
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            handle_payload(payload)
    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            write_chunk({"content": err_text}, finish="stop")
            wfile.write(b"data: [DONE]\n\n")
            wfile.flush()
        except Exception:
            pass
        return None

    has_tool = any((items.get(i) or {}).get("type") == "function_call" for i in item_order)
    try:
        for item_id in item_order:
            item = items.get(item_id) or {}
            if item.get("type") == "function_call":
                args = "".join(item.get("_arg_chunks") or []) if "_arg_chunks" in item else (item.get("arguments") or "")
                item["arguments"] = args
                _parse_tool_arguments(args)
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        _write_chat_conversion_error(wfile, exc)
        return None
    final_finish = _responses_finish_to_chat_finish(finish_reason, response_status, has_tool)
    write_chunk({}, finish=final_finish)
    wfile.write(b"data: [DONE]\n\n")
    wfile.flush()

    usage_out = _chat_usage(usage)
    tool_calls = []
    for item_id in item_order:
        item = items.get(item_id) or {}
        if item.get("type") != "function_call":
            continue
        tool_calls.append(
            {
                "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": item.get("name") or "unknown", "arguments": item.get("arguments") or ""},
            }
        )
    content_full = "".join(content_chunks)
    reasoning_full = "".join(reasoning_chunks)
    message = {"role": "assistant", "content": content_full}
    if reasoning_full:
        message["reasoning_content"] = reasoning_full
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": original_model,
        "choices": [{"index": 0, "message": message, "finish_reason": final_finish}],
        "usage": usage_out,
    }


def stream_anthropic_sse_to_openai_chat(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream Anthropic Messages SSE and write Chat Completions SSE chunks."""
    wfile = _wrap_client_writer(wfile)
    completion_id = f"chatcmpl_{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    blocks = {}
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    usage = empty_usage()
    finish_reason = None
    current_event = None
    first_byte_received = False
    stream_start_time = time.monotonic()

    def write_chunk(delta, finish=None):
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": original_model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
        wfile.flush()

    def merge_usage(candidate):
        nonlocal usage
        usage = _merge_usage(usage, candidate)

    def emit_reasoning(text):
        if not text:
            return
        reasoning_chunks.append(text)
        write_chunk({"reasoning_content": text})

    def emit_text(text):
        if not text:
            return
        content_chunks.append(text)
        write_chunk({"content": text})

    def ensure_tool_started(idx, block):
        if block.get("_tool_started"):
            return
        block["_tool_started"] = True
        block["_tool_index"] = len([b for b in blocks.values() if b.get("type") == "tool_use" and b.get("_tool_started")]) - 1
        if block["_tool_index"] < 0:
            block["_tool_index"] = 0
        write_chunk(
            {
                "tool_calls": [
                    {
                        "index": block["_tool_index"],
                        "id": block.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {"name": block.get("name") or "unknown", "arguments": ""},
                    }
                ]
            }
        )

    def emit_tool_args(idx, chunk):
        if not chunk:
            return
        block = blocks.setdefault(idx, {"type": "tool_use", "arguments": ""})
        ensure_tool_started(idx, block)
        block.setdefault("_arg_chunks", []).append(chunk)
        write_chunk(
            {
                "tool_calls": [
                    {
                        "index": block.get("_tool_index", 0),
                        "function": {"arguments": chunk},
                    }
                ]
            }
        )

    def handle_payload(payload):
        nonlocal finish_reason
        if not isinstance(payload, dict):
            return
        event_type = payload.get("type") or current_event
        if event_type == "message_start":
            merge_usage((payload.get("message") or {}).get("usage"))
            return
        if event_type == "message_delta":
            merge_usage(payload.get("usage"))
            stop = (payload.get("delta") or {}).get("stop_reason")
            if stop:
                finish_reason = _anthropic_stop_to_chat_finish(stop)
            return
        if event_type == "error":
            err = payload.get("error") or {}
            raise RuntimeError(str(err.get("message") or "upstream Anthropic stream error"))
        if event_type == "content_block_start":
            idx = int(payload.get("index", 0) or 0)
            block = dict(payload.get("content_block") or {})
            if block.get("name"):
                block["name"] = original_tool_name(conversion_context, str(block["name"]))
            block.setdefault("arguments", "")
            blocks[idx] = block
            if block.get("type") == "tool_use":
                ensure_tool_started(idx, block)
            return
        if event_type == "content_block_delta":
            idx = int(payload.get("index", 0) or 0)
            delta = payload.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "thinking_delta":
                emit_reasoning(str(delta.get("thinking") or ""))
            elif delta_type == "text_delta":
                emit_text(str(delta.get("text") or ""))
            elif delta_type == "input_json_delta":
                emit_tool_args(idx, str(delta.get("partial_json") or ""))

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                if not line:
                    current_event = None
                continue
            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)
            event_name = sse_event_name(line)
            if event_name is not None:
                current_event = event_name
                continue
            data = sse_data_payload(line)
            if data is None:
                continue
            if not data or is_sse_done(data):
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            handle_payload(payload)
    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = f"[Stream interrupted: {type(e).__name__}]"
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            write_chunk({"content": err_text}, finish="stop")
            wfile.write(b"data: [DONE]\n\n")
            wfile.flush()
        except Exception:
            pass
        return None

    try:
        for block in blocks.values():
            if block.get("type") == "tool_use":
                args = "".join(block.get("_arg_chunks") or []) if "_arg_chunks" in block else (block.get("arguments") or "")
                block["arguments"] = args
                _parse_tool_arguments(args)
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        _write_chat_conversion_error(wfile, exc)
        return None

    final_finish = finish_reason or ("tool_calls" if any(b.get("type") == "tool_use" for b in blocks.values()) else "stop")
    write_chunk({}, finish=final_finish)
    wfile.write(b"data: [DONE]\n\n")
    wfile.flush()

    usage_out = _chat_usage(usage)
    tool_calls = []
    for idx in sorted(blocks):
        block = blocks[idx]
        if block.get("type") != "tool_use":
            continue
        tool_calls.append(
            {
                "id": block.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": block.get("name") or "unknown", "arguments": block.get("arguments") or ""},
            }
        )
    content_full = "".join(content_chunks)
    reasoning_full = "".join(reasoning_chunks)
    message = {"role": "assistant", "content": content_full}
    if reasoning_full:
        message["reasoning_content"] = reasoning_full
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": original_model,
        "choices": [{"index": 0, "message": message, "finish_reason": final_finish}],
        "usage": usage_out,
    }


def _anthropic_stop_to_chat_finish(stop_reason: Optional[str]) -> Optional[str]:
    stop_map = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length", "stop_sequence": "stop"}
    return stop_map.get(stop_reason, stop_reason)


def _responses_finish_to_chat_finish(finish_reason: Optional[str], status: Optional[str], has_tool: bool) -> str:
    if has_tool or finish_reason in ("tool_calls", "tool_use"):
        return "tool_calls"
    if status == "incomplete" or finish_reason in ("length", "max_tokens"):
        return "length"
    if finish_reason in ("stop", "end_turn", None, ""):
        return "stop"
    return str(finish_reason)


def _responses_finish_to_anthropic_stop(finish_reason: Optional[str], status: Optional[str], has_tool: bool) -> str:
    if has_tool or finish_reason in ("tool_calls", "tool_use"):
        return "tool_use"
    if status == "incomplete" or finish_reason in ("length", "max_tokens"):
        return "max_tokens"
    if finish_reason in ("stop", "end_turn", None, ""):
        return "end_turn"
    return str(finish_reason)


def _already_streamed(buffer: Any, text: str) -> bool:
    """Check whether *text* was already emitted as streaming deltas.

    Used by ``response.output_item.done`` / ``response.output_text.done``
    handlers to avoid re-emitting the full content as a duplicate delta when
    the upstream provider's item tracking is inconsistent (e.g. delta events
    carry a different ``item_id`` than the ``output_item.done`` payload).
    """
    if not buffer or not text:
        return False
    if isinstance(buffer, list):
        needed = len(text)
        tail_parts: list[str] = []
        collected = 0
        for piece in reversed(buffer):
            tail_parts.append(piece)
            collected += len(piece)
            if collected >= needed:
                break
        if collected < needed:
            return False
        tail_parts.reverse()
        return "".join(tail_parts).endswith(text)
    return buffer.endswith(text)


def _responses_reasoning_text_from_payload(payload: Dict[str, Any]) -> str:
    for key in ("delta", "text", "summary"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for nested_key in ("text", "content", "summary"):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    return nested
        if isinstance(value, list):
            parts = []
            for item in value:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
            if parts:
                return "".join(parts)
    return ""


def _chat_delta_reasoning_text(delta: Dict[str, Any]) -> str:
    for key in ("reasoning_content", "reasoning", "thinking"):
        if key not in delta:
            continue
        value = delta.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            parts = []
            for nested_key in ("text", "content", "summary", "thinking"):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    parts.append(nested)
                elif isinstance(nested, list):
                    parts.extend(_text_parts_from_reasoning_list(nested))
            return "".join(parts)
        if isinstance(value, list):
            return "".join(_text_parts_from_reasoning_list(value))
    return ""


def _text_parts_from_reasoning_list(items: Iterable[Any]) -> list:
    parts = []
    for item in items or []:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            for key in ("text", "content", "summary", "thinking"):
                value = item.get(key)
                if isinstance(value, str):
                    parts.append(value)
                    break
    return parts


def _responses_usage(usage: dict) -> dict:
    normalized = normalize_usage(usage)
    return {
        "input_tokens": normalized["input_tokens"],
        "output_tokens": normalized["output_tokens"],
        "total_tokens": normalized["total_tokens"],
    }


def _chat_usage(usage: dict) -> dict:
    normalized = normalize_usage(usage)
    return {
        "prompt_tokens": normalized["input_tokens"],
        "completion_tokens": normalized["output_tokens"],
        "total_tokens": normalized["total_tokens"],
    }


# ---------------------------------------------------------------------------
# Google Gemini native (generateContent SSE) -> client formats.
# The Google wire format streams `data: {GenerateContentResponse chunk}` with
# no event names and no [DONE]: text arrives in parts, thought parts are
# flagged {"thought": true}, functionCall arguments may be split across
# chunks (string values continue, other values overwrite), and the
# thoughtSignature + usageMetadata + finishReason live on the final chunks.
# ---------------------------------------------------------------------------

_GOOGLE_FINISH_TO_CHAT = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "MODEL_STACKING": "content_filter",
    "OTHER": "stop",
}
_GOOGLE_FINISH_TO_ANTHROPIC = {
    "STOP": "end_turn",
    "MAX_TOKENS": "max_tokens",
    "SAFETY": "refusal",
    "RECITATION": "refusal",
    "BLOCKLIST": "refusal",
    "PROHIBITED_CONTENT": "refusal",
    "SPII": "refusal",
    "MODEL_STACKING": "refusal",
    "OTHER": "end_turn",
}


class _GoogleCallSlot:
    __slots__ = ("call_id", "name", "args", "signature")

    def __init__(self) -> None:
        self.call_id = ""
        self.name = ""
        self.args: Dict[str, Any] = {}
        self.signature = ""

    def merged_arguments(self) -> str:
        return json.dumps(self.args, ensure_ascii=False)


class _GoogleStreamAccumulator:
    """Parse GenerateContentResponse SSE chunks into stream-agnostic events."""

    def __init__(self, context: Optional[ConversionContext] = None) -> None:
        self.context = context
        self.text_pieces: list = []
        self.thought_pieces: list = []
        self.thought_signature = ""
        self.calls: list = []
        self._index: Dict[str, _GoogleCallSlot] = {}
        self.finish = ""
        self.usage: Dict[str, Any] = {}
        self.response_id = ""
        self.model_version = ""

    def _slot_for(self, fc: Dict[str, Any]) -> _GoogleCallSlot:
        key = str(fc.get("id") or "") or str(fc.get("name") or "")
        if key:
            slot = self._index.get(key)
            if slot is None:
                slot = _GoogleCallSlot()
                self._index[key] = slot
                self.calls.append(slot)
            return slot
        # Fragment without id/name continues the most recent call.
        if self.calls:
            return self.calls[-1]
        slot = _GoogleCallSlot()
        self.calls.append(slot)
        return slot

    def feed(self, chunk: Any) -> list:
        """Return text/thought deltas found in one chunk as ("text"|"thought", str)."""
        events: list = []
        if not isinstance(chunk, dict):
            return events
        if isinstance(chunk.get("error"), dict):
            err = chunk["error"]
            raise RuntimeError(str(err.get("message") or "upstream Google stream error"))
        if chunk.get("responseId"):
            self.response_id = str(chunk["responseId"])
        if chunk.get("modelVersion"):
            self.model_version = str(chunk["modelVersion"])
        usage_meta = chunk.get("usageMetadata")
        if isinstance(usage_meta, dict) and usage_meta:
            self.usage = usage_meta
        prompt_feedback = chunk.get("promptFeedback")
        if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
            self.finish = str(prompt_feedback.get("blockReason") or "SAFETY")
        for candidate in chunk.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            if candidate.get("finishReason"):
                self.finish = str(candidate["finishReason"])
            for part in (candidate.get("content") or {}).get("parts") or []:
                if not isinstance(part, dict):
                    continue
                fc = part.get("functionCall") if isinstance(part.get("functionCall"), dict) else None
                if fc:
                    slot = self._slot_for(fc)
                    if fc.get("id"):
                        slot.call_id = str(fc["id"])
                    if fc.get("name"):
                        slot.name = str(fc["name"])
                    fc_signature = part.get("thoughtSignature") or fc.get("thoughtSignature")
                    if fc_signature:
                        slot.signature = str(fc_signature)
                    args = fc.get("args")
                    if isinstance(args, dict):
                        for key, value in args.items():
                            existing = slot.args.get(key)
                            if isinstance(existing, str) and isinstance(value, str):
                                slot.args[key] = existing + value
                            else:
                                slot.args[key] = value
                    continue
                text = str(part.get("text") or "")
                if not text:
                    continue
                if part.get("thought"):
                    if part.get("thoughtSignature"):
                        self.thought_signature = str(part["thoughtSignature"])
                    self.thought_pieces.append(text)
                    events.append(("thought", text))
                else:
                    self.text_pieces.append(text)
                    events.append(("text", text))
        return events

    @property
    def content(self) -> str:
        return "".join(self.text_pieces)

    @property
    def reasoning(self) -> str:
        return "".join(self.thought_pieces)

    def original_name(self, wire_name: str) -> str:
        return original_tool_name(self.context, wire_name)

    def collect_signatures(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        if self.thought_signature:
            out["__thought__"] = self.thought_signature
        for slot in self.calls:
            if slot.signature and slot.call_id:
                out[slot.call_id] = slot.signature
        return out

    def flush_to_context(self) -> None:
        """Persist functionCall signatures into the conversion context and the
        proxy-side thought signature store so the next request can replay them
        even when the client format has no signature slot."""
        signatures = self.collect_signatures()
        call_signatures = {
            call_id: signature
            for call_id, signature in signatures.items()
            if call_id != "__thought__"
        }
        if not call_signatures:
            return
        if self.context is not None:
            store = self.context.google_state.setdefault("signatures", {})
            store.update(call_signatures)
        try:
            from conversion_core.codecs import google as _google_codec

            _google_codec.persist_signatures(call_signatures)
        except Exception:
            pass


def _google_usage_chat(usage: Dict[str, Any]) -> Dict[str, Any]:
    prompt = int(usage.get("promptTokenCount", 0) or 0)
    completion = int(usage.get("candidatesTokenCount", 0) or 0)
    thoughts = int(usage.get("thoughtsTokenCount", 0) or 0)
    total = int(usage.get("totalTokenCount", prompt + completion + thoughts) or 0)
    out = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    if thoughts:
        out["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    cached = int(usage.get("cachedContentTokenCount", 0) or 0)
    if cached:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    return out


def _google_usage_pair(usage: Dict[str, Any]) -> Dict[str, int]:
    prompt = int(usage.get("promptTokenCount", 0) or 0)
    completion = int(usage.get("candidatesTokenCount", 0) or 0)
    thoughts = int(usage.get("thoughtsTokenCount", 0) or 0)
    return {
        "input": prompt,
        "output": completion + thoughts,
    }


def _google_interrupted(err_type_name: str) -> str:
    return f"[Stream interrupted: {err_type_name}]"


def stream_google_sse_to_openai_chat(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream Google generateContent SSE and write Chat Completions SSE chunks."""
    wfile = _wrap_client_writer(wfile)
    completion_id = f"chatcmpl_{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    acc = _GoogleStreamAccumulator(conversion_context)
    first_byte_received = False
    stream_start_time = time.monotonic()

    def write_chunk(delta, finish=None):
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": original_model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
        wfile.flush()

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            data = sse_data_payload(line)
            if data is None or is_sse_done(data):
                continue
            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            for kind, text in acc.feed(chunk):
                if kind == "thought":
                    write_chunk({"reasoning_content": text})
                else:
                    write_chunk({"content": text})
    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = _google_interrupted(type(e).__name__)
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            write_chunk({"content": err_text}, finish="stop")
            wfile.write(b"data: [DONE]\n\n")
            wfile.flush()
        except Exception:
            pass
        return None

    finish = _GOOGLE_FINISH_TO_CHAT.get(acc.finish, "stop")
    tool_calls = []
    for slot in acc.calls:
        call_id = slot.call_id or f"call_{uuid.uuid4().hex[:24]}"
        entry = {
            "id": call_id,
            "type": "function",
            "function": {"name": acc.original_name(slot.name) or "unknown", "arguments": slot.merged_arguments()},
        }
        if slot.signature:
            entry["provider_specific_fields"] = {"thought_signature": slot.signature}
        tool_calls.append(entry)
    for index, entry in enumerate(tool_calls):
        write_chunk(
            {
                "tool_calls": [
                    {
                        "index": index,
                        "id": entry["id"],
                        "type": "function",
                        "function": {"name": entry["function"]["name"], "arguments": entry["function"]["arguments"]},
                    }
                ]
            }
        )
    if tool_calls:
        finish = "tool_calls"
    write_chunk({}, finish=finish)
    wfile.write(b"data: [DONE]\n\n")
    wfile.flush()

    acc.flush_to_context()
    message = {"role": "assistant", "content": acc.content}
    if acc.reasoning:
        message["reasoning_content"] = acc.reasoning
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": original_model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": _google_usage_chat(acc.usage),
    }


def stream_google_sse_to_responses(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream Google generateContent SSE and write OpenAI Responses SSE events."""
    wfile = _wrap_client_writer(wfile)
    response_id = f"resp_{uuid.uuid4().hex}"
    message_item_id = f"msg_{uuid.uuid4().hex[:24]}"
    reasoning_item_id = f"rs_{uuid.uuid4().hex[:24]}"
    tool_registry = ToolCallRegistry(conversion_context)
    output_order: list = []
    sequence_number = 0
    text_started = False
    reasoning_started = False
    first_byte_received = False
    stream_start_time = time.monotonic()

    def sse(event, data):
        nonlocal sequence_number
        sequence_number += 1
        if isinstance(data, dict) and "sequence_number" not in data:
            payload = dict(data)
            payload["sequence_number"] = sequence_number
        else:
            payload = data
        wfile.write(
            f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        )

    def response_obj(status="in_progress", output=None, usage_pair=None):
        out = {
            "id": response_id,
            "object": "response",
            "created_at": int(time.time()),
            "status": status,
            "model": original_model,
            "output": output or [],
            "parallel_tool_calls": True,
        }
        if status == "completed" and usage_pair is not None:
            out["usage"] = {
                "input_tokens": usage_pair["input"],
                "output_tokens": usage_pair["output"],
                "total_tokens": usage_pair["input"] + usage_pair["output"],
            }
        return out

    def next_output_index(kind, ref=None):
        output_order.append((kind, ref))
        return len(output_order) - 1

    acc = _GoogleStreamAccumulator(conversion_context)

    sse("response.created", {"type": "response.created", "response": response_obj()})
    wfile.flush()

    def emit_reasoning(text):
        nonlocal reasoning_started
        if not reasoning_started:
            reasoning_started = True
            next_output_index("reasoning")
            sse(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": len(output_order) - 1,
                    "item": {"id": reasoning_item_id, "type": "reasoning", "summary": [], "status": "in_progress"},
                },
            )
        sse(
            "response.reasoning_summary_text.delta",
            {
                "type": "response.reasoning_summary_text.delta",
                "item_id": reasoning_item_id,
                "output_index": len(output_order) - 1,
                "summary_index": 0,
                "delta": text,
            },
        )

    def emit_text(text):
        nonlocal text_started
        if not text_started:
            text_started = True
            next_output_index("message")
            sse(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": len(output_order) - 1,
                    "item": {"id": message_item_id, "type": "message", "role": "assistant", "content": []},
                },
            )
            sse(
                "response.content_part.added",
                {
                    "type": "response.content_part.added",
                    "item_id": message_item_id,
                    "output_index": len(output_order) - 1,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""},
                },
            )
        sse(
            "response.output_text.delta",
            {
                "type": "response.output_text.delta",
                "item_id": message_item_id,
                "output_index": len(output_order) - 1,
                "content_index": 0,
                "delta": text,
            },
        )

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            data = sse_data_payload(line)
            if data is None or is_sse_done(data):
                continue
            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            for kind, text in acc.feed(chunk):
                if kind == "thought":
                    emit_reasoning(text)
                else:
                    emit_text(text)
            wfile.flush()
    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = _google_interrupted(type(e).__name__)
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            sse(
                "response.failed",
                {
                    "type": "response.failed",
                    "response": {
                        "id": response_id,
                        "object": "response",
                        "status": "failed",
                        "model": original_model,
                        "error": {"message": err_text},
                    },
                },
            )
            wfile.flush()
        except Exception:
            pass
        return None

    reasoning_index = output_order.index(("reasoning", None)) if ("reasoning", None) in output_order else None
    if reasoning_started and reasoning_index is not None:
        sse(
            "response.reasoning_summary_text.done",
            {
                "type": "response.reasoning_summary_text.done",
                "item_id": reasoning_item_id,
                "output_index": reasoning_index,
                "summary_index": 0,
                "text": acc.reasoning,
            },
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": reasoning_index,
                "item": {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": acc.reasoning}],
                },
            },
        )
    text_index = output_order.index(("message", None)) if ("message", None) in output_order else None
    if text_started and text_index is not None:
        sse(
            "response.output_text.done",
            {
                "type": "response.output_text.done",
                "item_id": message_item_id,
                "output_index": text_index,
                "content_index": 0,
                "text": acc.content,
            },
        )
        sse(
            "response.content_part.done",
            {
                "type": "response.content_part.done",
                "item_id": message_item_id,
                "output_index": text_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": acc.content},
            },
        )
        sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": text_index,
                "item": {
                    "id": message_item_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": acc.content}],
                    "status": "completed",
                },
            },
        )

    output_items = []
    try:
        for slot_index, slot in enumerate(acc.calls):
            state = tool_registry.get(slot_index)
            state.update(call_id=slot.call_id or "", name=slot.name or "")
            args = slot.merged_arguments()
            state.arguments = args
            state.validate_arguments()
            item_id = slot.call_id or f"call_{uuid.uuid4().hex[:24]}"
            output_index = next_output_index("tool", slot_index)
            item = state.responses_item(status="in_progress", item_id=item_id)
            if slot.signature:
                item["provider_specific_fields"] = {"thought_signature": slot.signature}
            sse(
                "response.output_item.added",
                {"type": "response.output_item.added", "output_index": output_index, "item": item},
            )
            sse(
                "response.function_call_arguments.delta",
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": item_id,
                    "output_index": output_index,
                    "delta": args,
                },
            )
            sse(
                "response.function_call_arguments.done",
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": item_id,
                    "output_index": output_index,
                    "arguments": args,
                },
            )
            done_item = state.responses_item(status="completed", item_id=item_id)
            if slot.signature:
                done_item["provider_specific_fields"] = {"thought_signature": slot.signature}
            sse(
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": output_index, "item": done_item},
            )
            output_items.append(done_item)
    except ConversionError as exc:
        _notify_conversion_error(on_conversion_error, exc)
        sse(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "failed",
                    "model": original_model,
                    "error": exc.as_dict(),
                },
            },
        )
        wfile.flush()
        return None

    output = []
    for kind, ref in output_order:
        if kind == "reasoning":
            output.append(
                {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": acc.reasoning}],
                }
            )
        elif kind == "message":
            output.append(
                {
                    "id": message_item_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": acc.content}],
                    "status": "completed",
                }
            )
        elif kind == "tool":
            output.append(output_items[ref])
    usage_pair = _google_usage_pair(acc.usage)
    status = "incomplete" if acc.finish == "MAX_TOKENS" else "completed"
    completed = response_obj(status=status, output=output, usage_pair=usage_pair)
    completed["output_text"] = acc.content
    if status == "incomplete":
        completed["incomplete_details"] = {"reason": "max_output_tokens"}
    acc.flush_to_context()
    _persist_streamed_response(conversion_context, completed)
    sse("response.completed", {"type": "response.completed", "response": completed})
    wfile.flush()
    return completed


def stream_google_sse_to_anthropic(
    upstream,
    wfile,
    original_model,
    first_byte_timeout_s: Optional[int] = None,
    read_timeout_s: Optional[int] = None,
    initial_lines: Optional[Iterable[bytes]] = None,
    conversion_context: Optional[ConversionContext] = None,
    on_conversion_error: Optional[Callable[[ConversionError], None]] = None,
):
    """Read upstream Google generateContent SSE and write Anthropic Messages SSE events."""
    wfile = _wrap_client_writer(wfile)
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    acc = _GoogleStreamAccumulator(conversion_context)
    block_idx = 0
    thinking_open = False
    text_open = False
    first_byte_received = False
    stream_start_time = time.monotonic()

    def sse(event, data):
        wfile.write(
            f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()
        )

    sse(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": original_model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )
    wfile.flush()

    def close_block(bidx):
        sse("content_block_stop", {"type": "content_block_stop", "index": bidx})

    def close_thinking():
        nonlocal block_idx, thinking_open
        if not thinking_open:
            return
        if acc.thought_signature:
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": block_idx,
                    "delta": {"type": "signature_delta", "signature": acc.thought_signature},
                },
            )
        close_block(block_idx)
        block_idx += 1
        thinking_open = False

    def close_text():
        nonlocal block_idx, text_open
        if not text_open:
            return
        close_block(block_idx)
        block_idx += 1
        text_open = False

    def close_all_blocks():
        close_thinking()
        close_text()

    try:
        def upstream_lines():
            for raw0 in initial_lines or []:
                yield raw0
            for raw0 in upstream:
                yield raw0

        for raw in upstream_lines():
            if first_byte_timeout_s and not first_byte_received:
                elapsed = time.monotonic() - stream_start_time
                if elapsed > first_byte_timeout_s:
                    raise socket.timeout(f"First byte timeout: {elapsed:.1f}s > {first_byte_timeout_s}s")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            data = sse_data_payload(line)
            if data is None or is_sse_done(data):
                continue
            if not first_byte_received:
                first_byte_received = True
                if read_timeout_s:
                    set_response_read_timeout(upstream, read_timeout_s)
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            for kind, text in acc.feed(chunk):
                if kind == "thought":
                    close_text()
                    if not thinking_open:
                        thinking_open = True
                        sse(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": block_idx,
                                "content_block": {"type": "thinking", "thinking": ""},
                            },
                        )
                    sse(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": block_idx,
                            "delta": {"type": "thinking_delta", "thinking": text},
                        },
                    )
                else:
                    close_thinking()
                    if not text_open:
                        text_open = True
                        sse(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": block_idx,
                                "content_block": {"type": "text", "text": ""},
                            },
                        )
                    sse(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": block_idx,
                            "delta": {"type": "text_delta", "text": text},
                        },
                    )
                wfile.flush()
    except ClientDisconnectError:
        raise
    except Exception as e:
        err_text = _google_interrupted(type(e).__name__)
        print(f"[proxy] {err_text}: {str(e)[:200]}", flush=True)
        try:
            close_all_blocks()
            sse("content_block_start", {"type": "content_block_start", "index": block_idx, "content_block": {"type": "text", "text": ""}})
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": block_idx,
                    "delta": {"type": "text_delta", "text": err_text},
                },
            )
            close_block(block_idx)
            sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            sse("message_stop", {"type": "message_stop"})
            wfile.flush()
        except Exception:
            pass
        return None

    close_all_blocks()

    tool_blocks = []
    try:
        for slot in acc.calls:
            input_value = json.loads(slot.merged_arguments())
            if not isinstance(input_value, dict):
                input_value = {"value": input_value}
            tool_blocks.append((slot, input_value))
    except (json.JSONDecodeError, TypeError) as exc:
        conv_exc = ConversionError(
            f"streamed tool arguments contain invalid JSON: {exc}",
            code="invalid_tool_arguments",
            field="stream.tool_calls",
            source_format="google_generate",
            target_format="anthropic_messages",
        )
        _notify_conversion_error(on_conversion_error, conv_exc)
        sse("error", {"type": "error", "error": {"type": "conversion_error", **conv_exc.as_dict()}})
        sse("message_stop", {"type": "message_stop"})
        wfile.flush()
        return None

    content_log = []
    if acc.reasoning:
        thinking_block = {"type": "thinking", "thinking": acc.reasoning}
        if acc.thought_signature:
            thinking_block["signature"] = acc.thought_signature
        content_log.append(thinking_block)
    if acc.content:
        content_log.append({"type": "text", "text": acc.content})

    stop_reason = _GOOGLE_FINISH_TO_ANTHROPIC.get(acc.finish, "end_turn")
    for slot, input_value in tool_blocks:
        call_id = slot.call_id or f"toolu_{uuid.uuid4().hex[:24]}"
        tool_name = acc.original_name(slot.name) or "unknown"
        sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": block_idx,
                "content_block": {"type": "tool_use", "id": call_id, "name": tool_name},
            },
        )
        args_json = json.dumps(input_value, ensure_ascii=False)
        sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": block_idx,
                "delta": {"type": "input_json_delta", "partial_json": args_json},
            },
        )
        close_block(block_idx)
        block_idx += 1
        content_log.append({"type": "tool_use", "id": call_id, "name": tool_name, "input": input_value})
    if tool_blocks:
        stop_reason = "tool_use"

    usage_pair = _google_usage_pair(acc.usage)
    sse(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"input_tokens": usage_pair["input"], "output_tokens": usage_pair["output"]},
        },
    )
    sse("message_stop", {"type": "message_stop"})
    wfile.flush()

    acc.flush_to_context()
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "content": content_log,
        "model": original_model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": usage_pair["input"], "output_tokens": usage_pair["output"]},
    }

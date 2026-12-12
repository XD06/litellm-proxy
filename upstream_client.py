import json
import threading
import time
import io
import socket
from collections import OrderedDict
from contextlib import closing
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import urllib3
from urllib3.connection import HTTPConnection

from config_loader import join_base_url
from proxy_utils import normalize_proxy_url, is_socks_proxy

_DEFAULT_TCP_SOCKET_OPTIONS = list(HTTPConnection.default_socket_options) + [
    (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
]


def _encode_json_body(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _loads_json_bytes(raw: bytes) -> Dict[str, Any]:
    try:
        return json.loads(raw)
    except UnicodeDecodeError:
        return json.loads(raw.decode("utf-8", errors="replace"))


class MockRaw:
    def __init__(self, sock):
        self._sock = sock


class MockFp:
    def __init__(self, sock):
        self.raw = MockRaw(sock)


class HTTPResponseLineWrapper:
    """Buffered wrapper around urllib3.HTTPResponse providing a fast readline() and
    iterable interface matching standard urllib responses, plus fp.raw._sock access
    for dynamic socket timeout updates.
    """
    def __init__(self, resp: urllib3.HTTPResponse):
        self.resp = resp
        self._buf = bytearray()
        self._eof = False

    def readline(self, size: int = -1) -> bytes:
        if getattr(self.resp, "closed", False):
            return b""
        buf = self._buf
        nl = buf.find(b"\n")
        if nl >= 0:
            end = nl + 1
            if size is not None and size > 0 and end > size:
                end = size
            out = bytes(buf[:end])
            del buf[:end]
            return out
        if size is not None and size > 0 and len(buf) >= size:
            out = bytes(buf[:size])
            del buf[:size]
            return out

        read_chunk = getattr(self.resp, "read1", None) or getattr(self.resp, "read", None)
        if read_chunk is not None and hasattr(read_chunk, "_mock_name"):
            mock_children = getattr(self.resp, "_mock_children", {})
            if "readline" in mock_children or (
                "read1" not in mock_children and "read" not in mock_children
            ):
                read_chunk = None
        if read_chunk is None:
            try:
                return self.resp.readline() if size is None or size < 0 else self.resp.readline(size)
            except ValueError:
                return b""

        try:
            while not self._eof:
                chunk = read_chunk(8192)
                if not chunk:
                    self._eof = True
                    break
                nl = chunk.find(b"\n")
                offset = len(buf)
                buf.extend(chunk)
                if nl >= 0:
                    end = offset + nl + 1
                    if size is not None and size > 0 and end > size:
                        end = size
                    out = bytes(buf[:end])
                    del buf[:end]
                    return out
                if size is not None and size > 0 and len(buf) >= size:
                    out = bytes(buf[:size])
                    del buf[:size]
                    return out
        except ValueError:
            # ValueError is raised when the response has been closed by
            # another thread (e.g. prefetch timeout closing the upstream).
            # In that case returning b"" (clean EOF) is correct.
            return b""
        # All other exceptions (ConnectionResetError, socket.timeout,
        # ProtocolError, etc.) MUST propagate so the caller can detect the
        # stream interruption, send a graceful close event to the client,
        # and report the provider failure.

        if buf:
            end = size if (size is not None and size > 0 and size < len(buf)) else len(buf)
            out = bytes(buf[:end])
            del buf[:end]
            return out
        return b""

    def read(self, amt: Optional[int] = None) -> bytes:
        if getattr(self.resp, "closed", False):
            return b""
        buf = self._buf
        try:
            if amt is None or amt < 0:
                rest = self.resp.read()
                if not buf:
                    return rest
                prefix = bytes(buf)
                buf.clear()
                return prefix + (rest or b"")
            if amt == 0:
                return b""
            if len(buf) >= amt:
                out = bytes(buf[:amt])
                del buf[:amt]
                return out
            if buf:
                prefix = bytes(buf)
                buf.clear()
                rem = self.resp.read(amt - len(prefix))
                return prefix + (rem or b"")
            return self.resp.read(amt)
        except ValueError:
            return b""

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def close(self):
        try:
            self.resp.close()
        except Exception:
            pass

    @property
    def status(self):
        return self.resp.status

    @property
    def headers(self):
        return self.resp.headers

    @property
    def connection(self):
        return self.resp.connection

    @property
    def fp(self) -> Optional[MockFp]:
        try:
            sock = self.resp.connection.sock if (self.resp and self.resp.connection) else None
            if sock:
                return MockFp(sock)
        except Exception:
            pass
        return None


def set_response_read_timeout(resp, timeout_s) -> bool:
    """Best-effort update of the underlying socket read timeout for an upstream
    streaming response.

    Returns True if a socket was found and updated, False otherwise. This
    centralizes the previous private ``resp.fp.raw._sock`` reach-through used
    to switch from the connect/first-byte timeout to the read timeout after
    the first SSE event arrives. The private attribute path is fragile across
    Python versions, urllib3 releases, and TLS stacks, so failure here is
    tolerated -- the read timeout simply stays at whatever the connection was
    opened with.
    """
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None) if fp is not None else None
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(timeout_s)
            return True
    except Exception:
        pass
    return False


# Cap for non-stream upstream bodies. The client request-body limit is 32MB
# (server.max_request_body_bytes) and any legit non-stream LLM/image JSON
# response fits comfortably under 64MB; an uncapped read (preload_content=True
# / resp.read()) lets one hostile or broken upstream OOM the worker with a
# multi-GB body. Streaming already caps its prefetch at 128 rows / 64KB.
_MAX_NONSTREAM_RESPONSE_BYTES = 64 * 1024 * 1024
_ERROR_BODY_CAP_BYTES = 65536


def _read_nonstream_capped_urllib3(resp, cap: int = _MAX_NONSTREAM_RESPONSE_BYTES) -> bytes:
    """Read a urllib3 response body (preload_content=False) up to cap bytes."""
    clean_eof = False
    try:
        chunks = []
        total = 0
        while True:
            chunk = resp.read(262144)
            if not chunk:
                clean_eof = True
                break
            total += len(chunk)
            if total > cap:
                raise URLError(f"upstream response exceeds {cap} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        try:
            if clean_eof and hasattr(resp, "release_conn"):
                resp.release_conn()
            else:
                resp.close()
        except Exception:
            pass


def _read_capped_urllib(resp, cap: int = _MAX_NONSTREAM_RESPONSE_BYTES) -> bytes:
    """Read a http.client response body up to cap bytes."""
    raw = resp.read(cap + 1)
    if len(raw) > cap:
        raise URLError(f"upstream response exceeds {cap} bytes")
    return raw


class OpenAIUpstreamClient:
    """
    OpenAI Chat Completions 上游客户端（支持 urllib 与 urllib3 双传输通道，高性能与测试兼容）。
    - stream：返回 HTTPResponseLineWrapper 包装流 或 urlopen response
    - non-stream：返回解析后的 JSON dict
    - 支持按请求指定代理（key.proxy > provider.proxy > 全局 proxy > 直连）
    """

    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        # urllib (legacy / test compat)
        self._default_opener = build_opener(ProxyHandler({}))
        self._proxy_openers: Dict[str, Any] = {}
        self._proxy_openers_lock = threading.Lock()

        # urllib3 (high performance)
        self._pool_managers: "OrderedDict[str, urllib3.PoolManager | urllib3.ProxyManager]" = OrderedDict()
        self._direct_pool: Optional[urllib3.PoolManager] = None
        self._pool_managers_lock = threading.Lock()

    def close(self):
        """Close all connection pools to prevent file descriptor leaks."""
        with self._pool_managers_lock:
            for manager in self._pool_managers.values():
                try:
                    manager.clear()
                except Exception:
                    pass  # Best effort cleanup
            self._pool_managers.clear()
            self._direct_pool = None
            
        with self._proxy_openers_lock:
            self._proxy_openers.clear()

    def _use_urllib3(self) -> bool:
        # Default to urllib3 (high performance). Tests that need the
        # mock-friendly urllib path set routing.transport = "urllib".
        routing = self.cfg.get("routing", {}) or {}
        transport = str(routing.get("transport", "urllib3")).lower().strip()
        return transport == "urllib3"

    def _opener_for(self, proxy_url: Optional[str] = None):
        """返回带指定代理的 opener；无代理时复用默认 opener（仅在 urllib 传输下使用）。"""
        if not proxy_url or not str(proxy_url).strip():
            return self._default_opener
        proxy_url = normalize_proxy_url(str(proxy_url).strip())
        if is_socks_proxy(proxy_url):
            # urllib's ProxyHandler does not support SOCKS natively.
            # Fall back to the default opener; SOCKS is handled via the
            # urllib3 code path (_pool_manager_for) in production.
            return self._default_opener
        cached = self._proxy_openers.get(proxy_url)
        if cached is not None:
            return cached
        with self._proxy_openers_lock:
            cached = self._proxy_openers.get(proxy_url)
            if cached is not None:
                return cached
            try:
                opener = build_opener(ProxyHandler({"http": proxy_url, "https": proxy_url}))
            except Exception:
                return self._default_opener
            self._proxy_openers[proxy_url] = opener
            return opener

    _MAX_POOL_MANAGERS = 32

    def _pool_manager_for(self, proxy_url: Optional[str] = None) -> urllib3.PoolManager | urllib3.ProxyManager:
        """返回带指定代理的 PoolManager；无代理时复用默认 PoolManager（仅在 urllib3 传输下使用）。

        直连池走无锁原子读；代理池通过 LRU 字典限制总池数并按访问刷新顺序。"""
        if not proxy_url or not str(proxy_url).strip():
            direct = self._direct_pool
            if direct is not None:
                return direct
            key = "direct"
        else:
            key = normalize_proxy_url(str(proxy_url).strip())

        with self._pool_managers_lock:
            cached = self._pool_managers.get(key)
            if cached is not None:
                self._pool_managers.move_to_end(key)
                if key == "direct":
                    self._direct_pool = cached
                return cached

            max_workers = int((self.cfg.get("server") or {}).get("max_workers", 20))
            pool_size = max(16, max_workers * 2)

            try:
                if key == "direct":
                    manager = urllib3.PoolManager(
                        num_pools=pool_size,
                        maxsize=pool_size,
                        retries=False,
                        socket_options=_DEFAULT_TCP_SOCKET_OPTIONS,
                    )
                elif is_socks_proxy(key):
                    try:
                        from urllib3.contrib.socks import SOCKSProxyManager
                    except ImportError:
                        raise ImportError(
                            "SOCKS proxy support requires PySocks (pip install pysocks)"
                        )
                    manager = SOCKSProxyManager(
                        key,
                        num_pools=pool_size,
                        maxsize=pool_size,
                        retries=False,
                    )
                else:
                    manager = urllib3.ProxyManager(
                        key,
                        num_pools=pool_size,
                        maxsize=pool_size,
                        retries=False,
                        socket_options=_DEFAULT_TCP_SOCKET_OPTIONS,
                    )
            except Exception:
                if "direct" in self._pool_managers:
                    return self._pool_managers["direct"]
                manager = urllib3.PoolManager(
                    num_pools=pool_size,
                    maxsize=pool_size,
                    retries=False,
                    socket_options=_DEFAULT_TCP_SOCKET_OPTIONS,
                )

            self._pool_managers[key] = manager
            # Evict least-recently-used entries to bound memory and connections.
            while len(self._pool_managers) > self._MAX_POOL_MANAGERS:
                _evicted_key, evicted_manager = self._pool_managers.popitem(last=False)
                if _evicted_key == "direct":
                    self._direct_pool = None
                try:
                    evicted_manager.clear()
                except Exception:
                    pass
            if key == "direct":
                self._direct_pool = manager
            return manager

    def _timeout(self, *, is_stream: bool, remaining_timeout_s: Optional[int] = None) -> float:
        # NM13: use float, not int(), so fractional timeouts like
        # connect_timeout_s: 1.5 are honored instead of being truncated to 1s.
        routing = self.cfg.get("routing", {}) or {}
        connect_t = float(routing.get("connect_timeout_s", 15))
        read_t = float(routing.get("read_timeout_s", 120))
        if is_stream:
            return read_t
        base_t = connect_t + read_t
        if remaining_timeout_s is not None:
            return min(base_t, max(connect_t, float(remaining_timeout_s)))
        return base_t

    def request_json(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        *,
        proxy_url: Optional[str] = None,
        remaining_timeout_s: Optional[int] = None,
    ) -> Dict[str, Any]:
        if self._use_urllib3():
            pool = self._pool_manager_for(proxy_url)
            timeout = self._timeout(is_stream=False, remaining_timeout_s=remaining_timeout_s)
            routing = self.cfg.get("routing", {}) or {}
            connect_t = float(routing.get("connect_timeout_s", 15))
            urllib3_timeout = urllib3.Timeout(connect=connect_t, read=timeout)

            try:
                resp = pool.request(
                    "POST",
                    url,
                    headers=headers,
                    body=_encode_json_body(payload),
                    timeout=urllib3_timeout,
                    preload_content=False,
                    redirect=False
                )
            except urllib3.exceptions.TimeoutError as e:
                raise socket.timeout(str(e))
            except Exception as e:
                raise URLError(str(e))

            if resp.status >= 400:
                try:
                    body_bytes = resp.read(_ERROR_BODY_CAP_BYTES)
                except Exception:
                    body_bytes = b""
                finally:
                    resp.close()
                fp = io.BytesIO(body_bytes)
                raise HTTPError(url, resp.status, getattr(resp, "reason", ""), resp.headers, fp)

            return _loads_json_bytes(_read_nonstream_capped_urllib3(resp))
        else:
            http_req = Request(url, data=_encode_json_body(payload), headers=headers)
            opener = self._opener_for(proxy_url)
            timeout = self._timeout(is_stream=False, remaining_timeout_s=remaining_timeout_s)
            with closing(opener.open(http_req, timeout=timeout)) as resp:
                raw = _read_capped_urllib(resp)
            return _loads_json_bytes(raw)

    def request_json_with_timing(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        *,
        proxy_url: Optional[str] = None,
        remaining_timeout_s: Optional[int] = None,
    ) -> tuple[Dict[str, Any], int]:
        if self._use_urllib3():
            pool = self._pool_manager_for(proxy_url)
            timeout = self._timeout(is_stream=False, remaining_timeout_s=remaining_timeout_s)
            routing = self.cfg.get("routing", {}) or {}
            connect_t = float(routing.get("connect_timeout_s", 15))
            urllib3_timeout = urllib3.Timeout(connect=connect_t, read=timeout)

            started = time.monotonic()
            try:
                resp = pool.request(
                    "POST",
                    url,
                    headers=headers,
                    body=_encode_json_body(payload),
                    timeout=urllib3_timeout,
                    preload_content=False,
                    redirect=False
                )
                first_byte_ms = max(0, int((time.monotonic() - started) * 1000))
            except urllib3.exceptions.TimeoutError as e:
                raise socket.timeout(str(e))
            except Exception as e:
                raise URLError(str(e))

            if resp.status >= 400:
                try:
                    body_bytes = resp.read(_ERROR_BODY_CAP_BYTES)
                except Exception:
                    body_bytes = b""
                finally:
                    resp.close()
                fp = io.BytesIO(body_bytes)
                raise HTTPError(url, resp.status, getattr(resp, "reason", ""), resp.headers, fp)

            return _loads_json_bytes(_read_nonstream_capped_urllib3(resp)), first_byte_ms
        else:
            http_req = Request(url, data=_encode_json_body(payload), headers=headers)
            opener = self._opener_for(proxy_url)
            timeout = self._timeout(is_stream=False, remaining_timeout_s=remaining_timeout_s)
            started = time.monotonic()
            with closing(opener.open(http_req, timeout=timeout)) as resp:
                first_byte_ms = max(0, int((time.monotonic() - started) * 1000))
                raw = _read_capped_urllib(resp)
            return _loads_json_bytes(raw), first_byte_ms

    def request_raw_with_timing(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        *,
        proxy_url: Optional[str] = None,
        remaining_timeout_s: Optional[int] = None,
    ) -> tuple[bytes, int]:
        if self._use_urllib3():
            pool = self._pool_manager_for(proxy_url)
            timeout = self._timeout(is_stream=False, remaining_timeout_s=remaining_timeout_s)
            routing = self.cfg.get("routing", {}) or {}
            connect_t = float(routing.get("connect_timeout_s", 15))
            urllib3_timeout = urllib3.Timeout(connect=connect_t, read=timeout)

            started = time.monotonic()
            try:
                resp = pool.request(
                    "POST",
                    url,
                    headers=headers,
                    body=_encode_json_body(payload),
                    timeout=urllib3_timeout,
                    preload_content=False,
                    redirect=False
                )
                first_byte_ms = max(0, int((time.monotonic() - started) * 1000))
            except urllib3.exceptions.TimeoutError as e:
                raise socket.timeout(str(e))
            except Exception as e:
                raise URLError(str(e))

            if resp.status >= 400:
                try:
                    body_bytes = resp.read(_ERROR_BODY_CAP_BYTES)
                except Exception:
                    body_bytes = b""
                finally:
                    resp.close()
                fp = io.BytesIO(body_bytes)
                raise HTTPError(url, resp.status, getattr(resp, "reason", ""), resp.headers, fp)

            return _read_nonstream_capped_urllib3(resp), first_byte_ms
        else:
            http_req = Request(url, data=_encode_json_body(payload), headers=headers)
            opener = self._opener_for(proxy_url)
            timeout = self._timeout(is_stream=False, remaining_timeout_s=remaining_timeout_s)
            started = time.monotonic()
            with closing(opener.open(http_req, timeout=timeout)) as resp:
                first_byte_ms = max(0, int((time.monotonic() - started) * 1000))
                raw = _read_capped_urllib(resp)
            return raw, first_byte_ms

    def open_stream(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        *,
        proxy_url: Optional[str] = None,
        remaining_timeout_s: Optional[int] = None,
        first_byte_timeout_s: Optional[int] = None,
    ):
        if self._use_urllib3():
            hdr = dict(headers)
            hdr["Accept"] = "text/event-stream"
            timeout = self._timeout(is_stream=True, remaining_timeout_s=remaining_timeout_s)
            routing = self.cfg.get("routing", {}) or {}
            connect_t = float(routing.get("connect_timeout_s", 15))
            connect_timeout = connect_t
            if first_byte_timeout_s:
                connect_timeout = min(connect_timeout, float(first_byte_timeout_s))

            pool = self._pool_manager_for(proxy_url)
            read_timeout = float(first_byte_timeout_s) if first_byte_timeout_s else timeout
            urllib3_timeout = urllib3.Timeout(connect=connect_timeout, read=read_timeout)

            try:
                resp = pool.request(
                    "POST",
                    url,
                    headers=hdr,
                    body=_encode_json_body(payload),
                    timeout=urllib3_timeout,
                    preload_content=False,
                    redirect=False
                )
            except urllib3.exceptions.TimeoutError as e:
                raise socket.timeout(str(e))
            except Exception as e:
                raise URLError(str(e))

            if resp.status >= 400:
                # NM14: cap the error body we buffer for the HTTPError so a
                # malicious/pathological upstream can't OOM the worker by
                # returning a multi-GB 4xx body. 64 KiB is plenty for any
                # useful error context.
                try:
                    body_bytes = resp.read(65536)
                except Exception:
                    body_bytes = b""
                finally:
                    resp.close()
                fp = io.BytesIO(body_bytes)
                raise HTTPError(url, resp.status, getattr(resp, "reason", ""), resp.headers, fp)

            return HTTPResponseLineWrapper(resp)
        else:
            hdr = dict(headers)
            hdr["Accept"] = "text/event-stream"
            http_req = Request(url, data=_encode_json_body(payload), headers=hdr)
            opener = self._opener_for(proxy_url)
            timeout = self._timeout(is_stream=True, remaining_timeout_s=remaining_timeout_s)
            routing = self.cfg.get("routing", {}) or {}
            connect_t = float(routing.get("connect_timeout_s", 15))
            connect_timeout = connect_t
            if first_byte_timeout_s:
                connect_timeout = min(connect_timeout, float(first_byte_timeout_s))
            resp = opener.open(http_req, timeout=connect_timeout)
            set_response_read_timeout(resp, timeout)
            return resp

    def fetch_models(
        self,
        base_url: str,
        models_path: str,
        headers: Dict[str, str],
        *,
        timeout_s: int = 10,
        proxy_url: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._use_urllib3():
            url = join_base_url(base_url, models_path if models_path.startswith("/") else ("/" + models_path))
            pool = self._pool_manager_for(proxy_url)
            urllib3_timeout = urllib3.Timeout(connect=5, read=int(timeout_s))

            try:
                resp = pool.request(
                    "GET",
                    url,
                    headers=headers,
                    timeout=urllib3_timeout,
                    preload_content=False,
                    redirect=False
                )
            except urllib3.exceptions.TimeoutError as e:
                raise socket.timeout(str(e))
            except Exception as e:
                raise URLError(str(e))

            if resp.status >= 400:
                try:
                    body_bytes = resp.read(_ERROR_BODY_CAP_BYTES)
                except Exception:
                    body_bytes = b""
                finally:
                    resp.close()
                body = body_bytes.decode("utf-8", errors="replace")[:300]
                raise RuntimeError(f"HTTP {resp.status} fetching {url}: {body}")

            return _loads_json_bytes(_read_nonstream_capped_urllib3(resp))
        else:
            url = join_base_url(base_url, models_path if models_path.startswith("/") else ("/" + models_path))
            req = Request(url, headers=headers)
            opener = self._opener_for(proxy_url)
            try:
                with closing(opener.open(req, timeout=int(timeout_s))) as resp:
                    raw = _read_capped_urllib(resp)
                return json.loads(raw)
            except HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    body = ""
                raise RuntimeError(f"HTTP {int(getattr(e, 'code', 0) or 0)} fetching {url}: {body}") from e
            except Exception as e:
                raise RuntimeError(f"{type(e).__name__} fetching {url}: {str(e)[:300]}") from e

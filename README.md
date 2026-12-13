<div align="center">

# 🚀 LiteLLM Proxy

### Format-Aware LLM API Proxy · Smart Routing · Web Dashboard

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-3776AB.svg?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![CI](https://github.com/XD06/litellm-proxy/actions/workflows/ci.yml/badge.svg?style=flat-square)](https://github.com/XD06/litellm-proxy/actions/workflows/ci.yml)
[![Docker Pulls](https://img.shields.io/docker/pulls/dsk3/litellm-proxy.svg?style=flat-square&logo=docker&logoColor=white)](https://hub.docker.com/r/dsk3/litellm-proxy)
[![Tests](https://img.shields.io/badge/tests-1053%20collected-brightgreen.svg?style=flat-square)](https://github.com/XD06/litellm-proxy/actions/workflows/ci.yml)
[![PRs Welcome](https://img.shields.io/badge/PRs-Welcome-ff69b4.svg?style=flat-square)](https://github.com/XD06/litellm-proxy/pulls)

[![Platforms](https://img.shields.io/badge/platforms-linux%20%7C%20macOS%20%7C%20Windows-blue.svg?style=flat-square)]()
[![Docker Arch](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-blueviolet.svg?style=flat-square)]()
[![Code Style](https://img.shields.io/badge/code%20style-PEP%208-orange.svg?style=flat-square)]()
[![Last Commit](https://img.shields.io/github/last-commit/XD06/litellm-proxy?style=flat-square)](https://github.com/XD06/litellm-proxy)
[![Repo Size](https://img.shields.io/github/repo-size/XD06/litellm-proxy?style=flat-square)](https://github.com/XD06/litellm-proxy)

**English** · [中文](docs/README_CN.md) · [Architecture](ARCHITECTURE.md) · [Contributing](docs/CONTRIBUTING.md)

</div>

---

> A Python-based **format-aware LLM API proxy** that sits between LLM clients (Cherry Studio, Claude Code, OpenAI SDK, etc.) and multiple upstream LLM providers. It accepts three API formats — **OpenAI Chat Completions**, **OpenAI Responses**, and **Anthropic Messages** — and can convert between any pair when the best available provider uses a different format than the client requested. Providers may additionally speak **Google's native Gemini format** (`generateContent`) as an upstream-only format: the proxy renders requests into it and converts responses and SSE streams back to the three client formats, with full `thought_signature` fidelity for agent tool loops.

<table>
  <tr>
    <td width="50%" align="center"><img src="assets/overview-1.png" alt="Overview Dashboard" /></td>
    <td width="50%" align="center"><img src="assets/provider-1.png" alt="Provider Detail" /></td>
  </tr>
  <tr>
    <td width="50%" align="center"><img src="assets/request-1.png" alt="Request History" /></td>
    <td width="50%" align="center"><img src="assets/playground-1.png" alt="Playground" /></td>
  </tr>
</table>

---

## 📑 Table of Contents

- [✨ Features](#-features)
- [⚡ Quick Start](#-quick-start)
- [🐳 Docker / VPS](#-docker--vps)
- [📊 Dashboard](#-dashboard)
- [🏗️ Architecture](#-architecture)
- [🔌 Client Endpoints](#-client-endpoints)
- [⚙️ Configuration](#-configuration)
- [🗺️ Project Map](#-project-map)
- [🛠️ Development](#-development)
- [🔒 Security](#-security)
- [🤝 Contributing](#-contributing)
- [📄 License](#-license)

---

## ✨ Features

| Icon | Feature | Description |
|:---:|---|---|
| 🔄 | **Three-Format Conversion** | Bidirectional conversion between `chat_completions` ↔ `responses` ↔ `anthropic_messages`, including streaming SSE with text, reasoning/thinking blocks, and tool calls |
| 🌐 | **Google Gemini Upstream** | Native `generateContent` as an **upstream-only** provider format (non-streaming + SSE): tools with parallel calls, thinking parts, `thinkingBudget`/`thinkingLevel` across 2.5/3.x generations, and `thought_signature` replay (psf round-trip → bounded store → dummy fallback) so multi-turn agent loops never break |
| 🧠 | **Smart Routing** | 5 routing modes (`priority_failover`, `round_robin`, `weighted_rr`, `random`, and **`auto`**) with O(1) inline EWMA latency/failure priority adjustment and health scoring |
| 🛡️ | **Failover & Cooldown** | Per-key and per-provider cooldown, fail-fast timeout failover, client disconnect cancellation (`499` without key penalty), and parallel health patrol |
| 📈 | **Observability** | SQLite-persisted request history, per-attempt latency attribution, routing explainability, token/cost estimation |
| 🖥️ | **Web Dashboard** | Provider health cards with latency charts, request traces, routing config, model catalog (variant groups / static / renames / discovery), built-in Playground, audit logs |
| ⚡ | **Runtime Config** | Three-layer overlay (`config.json → runtime_config.json → env vars`) with tombstone-based deletion; all mutations `RLock`-serialized |
| 🔒 | **Concurrency Safety** | `RuntimeContext` snapshots ensure consistent state during hot-swaps; stream adapters handle client disconnections gracefully |
| 🐳 | **Docker Ready** | One-command `docker compose up` with health checks, multi-arch (amd64 + arm64), Nginx/Caddy guidance |
| 🔐 | **Security-First** | Keys always masked; `hmac.compare_digest` admin auth; `admin_key` stripped from URL after login |

---

## ⚡ Quick Start

### 🌱 Zero-Config (Environment Variables)

No config file needed — just set API keys as environment variables:

```bash
export OPENAI_API_KEY=sk-...
export DEEPSEEK_API_KEY=sk-...
export GEMINI_API_KEY=AIza-...   # optional: Google native generateContent upstream
python sse2json.py
# Proxy auto-detects providers from env vars and starts immediately
```

> [!WARNING]
> Zero-config mode binds `0.0.0.0` with an **empty admin key and no client
> keys** — every proxy endpoint is open to whoever can reach the port, and
> they spend *your* upstream provider quota. On anything other than a
> personal machine, set `PROXY_ADMIN_KEY` (or create `config.json` with a
> `server.admin_key` / client keys) before starting; the proxy prints an
> `OPEN PROXY` warning at startup when this combination is live.

### 📦 Via pip (PyPI)

```bash
pip install litellm-proxy
litellm-proxy                              # Start with auto-config
litellm-proxy --init                       # Create config.json from template
litellm-proxy --config my.json --port 8080 # Custom config & port
```

### 🔧 From Source

<details>
<summary><b>Windows</b></summary>

```powershell
copy config.example.jsonc config.json
# Edit config.json and fill providers.*.keys
python sse2json.py
```
</details>

<details>
<summary><b>Linux / macOS</b></summary>

```bash
cp config.example.jsonc config.json
# Edit config.json and fill providers.*.keys
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python sse2json.py
```
</details>

### 📍 Default URLs

| URL | Description |
| --- | --- |
| `http://127.0.0.1:4894` | 🖥️ Dashboard |
| `http://127.0.0.1:4894/v1/chat/completions` | 💬 Chat Completions endpoint |
| `http://127.0.0.1:4894/v1/responses` | 📨 OpenAI Responses endpoint |
| `http://127.0.0.1:4894/anthropic/v1/messages` | 🤖 Anthropic Messages endpoint |
| `http://127.0.0.1:4894/health` | ❤️ Health check |
| `http://127.0.0.1:4894/v1/models` | 📋 Model list |

> Use the `server.admin_key` from `config.json` to log in to the dashboard.

---

## 🐳 Docker / VPS

### Pull from Docker Hub

```bash
docker pull dsk3/litellm-proxy:latest

docker run -d --name litellm-proxy \
  -p 4894:4894 \
  -v ./config.json:/app/config.json:ro \
  -v ./runtime_config.json:/app/runtime_config.json \
  -v ./tmp:/app/tmp \
  -v ./proxy_logs:/app/proxy_logs \
  -v ./data:/app/data \
  dsk3/litellm-proxy:latest
```

### Build from Source

```bash
git clone https://github.com/XD06/litellm-proxy.git
cd litellm-proxy

mkdir -p tmp proxy_logs data
touch runtime_config.json
docker compose up -d --build
docker compose logs -f
```

### Health Checks

```bash
curl http://127.0.0.1:4894/health
curl http://127.0.0.1:4894/v1/models
```

> `docker-compose.yml` binds to `127.0.0.1:4894` by default. Put Nginx/Caddy in front for HTTPS.
>
> Full migration notes: [docs/VPS_MIGRATION.md](docs/VPS_MIGRATION.md)

---

## 📊 Dashboard

The dashboard is static HTML/CSS/JS served by the proxy:

| Feature | Description |
| --- | --- |
| 🏥 **Provider Health** | Real-time health cards with latency charts and cooldown state |
| 🔧 **Provider Management** | Add/edit providers, keys, proxy settings, upstream formats |
| 🧭 **Routing Config** | Edit routing mode, retry policies, failure strategy, model routes |
| 📋 **Request History** | Per-attempt traces, latency breakdown, token usage, cost estimation |
| 🎮 **Playground** | Built-in API tester supporting all three formats |
| 🔑 **Client Keys & Settings** | Issue virtual client keys (quota / RPM / model scope) with live usage, per-model pricing overrides, runtime ops, and admin-key rotation. The model scope is picked from a live provider/model catalog and also scopes `GET /v1/models` to the allowed models; a `provider:model` entry (written by each independent picker checkbox) pins requests to that provider — if it has no available key the request fails directly instead of failing over. Search a model id and use Select all to allow it across providers; keys can be paused and resumed in place with a switch |
| 📦 **Runtime Overlay** | Export, validate, or clear the runtime overlay |
| 📝 **Audit Log** | Admin mutation records with sensitive field sanitization |

> All dashboard writes go to `runtime_config.json` — `config.json` is **never** modified.

---

### Key groups and optional model aliases

In **Providers → Keys → Key groups**, assign each key to a group. Choose priority (highest first) or a traffic split. Weights normalize automatically per model across only the groups that support, enable, and have available keys for that model (e.g. if 4 groups have weight 25 each, a model only supported by 2 groups splits 50%/50%). Adding a second key to a group does not multiply its share. Groups can also configure batch `alias_prefix` / `alias_suffix` rules (such as `-fast`), per-group disabled models, and group-scoped static models.

The provider catalog keeps one row per model. Under **Models → Edit model mapping**, toggle per-group availability, leave alias fields blank to use the group's batch rule (or keep one client name), or set a per-model override like `gemini-4-carbon-fast`. Existing name collisions are skipped safely. Uncheck **Default name** (or enable **Alias only** on a group / **Hide default name** at the provider level) to expose only group aliases for this provider. Clients with a model allowlist need explicit access to each alias, for example `alpha:gemini-4-carbon-fast`.

## 🏗️ Architecture

### System Overview

```mermaid
graph TB
    Client["🤖 LLM Client<br/>(Cherry Studio / Claude Code / OpenAI SDK)"]

    subgraph Proxy["LiteLLM Proxy"]
        RC["request_routes.py<br/>Path → Format Classification"]
        SJ["sse2json.py<br/>Request Normalization & Dispatch"]
        RT["router.py<br/>Provider + Key Selection<br/>(5 routing modes, failover, cooldown)"]
        UC["upstream_client.py<br/>HTTP Client (urllib3, streaming)"]
        SA["stream_adapters.py<br/>9 SSE Stream Converters"]
        PA["protocol_adapters.py<br/>Non-Streaming Conversion"]
        OB["observability.py<br/>history_store.py<br/>Metrics + SQLite History"]
    end

    subgraph Providers["Upstream Providers"]
        P1["OpenAI<br/>(chat_completions + responses)"]
        P2["DeepSeek<br/>(chat_completions)"]
        P3["Anthropic<br/>(anthropic_messages)"]
        P4["Other Providers<br/>(any format)"]
        P5["Google Gemini<br/>(google_generate, upstream-only)"]
    end

    Client -->|"POST /v1/chat/completions<br/>POST /v1/responses<br/>POST /anthropic/v1/messages"| RC
    RC --> SJ
    SJ -->|"RuntimeContext snapshot"| RT
    RT -->|"Attempt: url + key + format"| UC
    UC -->|"streaming / non-streaming"| P1
    UC -->|"streaming / non-streaming"| P2
    UC -->|"streaming / non-streaming"| P3
    UC -->|"streaming / non-streaming"| P4
    UC -->|"generateContent"| P5
    P1 -->|"SSE / JSON"| SA
    P2 -->|"SSE / JSON"| SA
    P3 -->|"SSE / JSON"| SA
    P5 -->|"SSE / JSON"| SA
    P1 -->|"JSON"| PA
    P2 -->|"JSON"| PA
    P3 -->|"JSON"| PA
    P5 -->|"JSON"| PA
    SA -->|"converted SSE"| Client
    PA -->|"converted JSON"| Client
    SJ -->|"masked metadata"| OB

    style Proxy fill:#1a1a2e,stroke:#16213e,color:#e0e0e0
    style Providers fill:#0f3460,stroke:#16213e,color:#e0e0e0
    style Client fill:#533483,stroke:#16213e,color:#e0e0e0
```

### Request Flow

```mermaid
sequenceDiagram
    participant C as 🤖 Client
    participant P as 🏗️ Proxy
    participant R as 🧭 Router
    participant U as ☁️ Upstream

    C->>P: POST /v1/chat/completions<br/>(Anthropic format request)
    P->>P: request_routes.py → classify format
    P->>P: _request_runtime() → capture snapshot
    P->>R: select(model, client_format)
    
    alt Same-format provider available
        R-->>P: Attempt(provider_A, key_1, anthropic_messages)
        P->>U: Stream request (same format)
        U-->>P: SSE stream (anthropic_messages)
        P->>P: relay_sse_stream() → pass-through
    else Cross-format fallback needed
        R-->>P: Attempt(provider_B, key_2, chat_completions)
        P->>U: Stream request (converted)
        U-->>P: SSE stream (chat_completions)
        P->>P: stream_chat_to_anthropic() → convert
    end
    
    P->>P: observability → record (masked)
    P-->>C: SSE stream (anthropic_messages format)
```

### Key Design Decisions

| Decision | Rationale |
| --- | --- |
| **RuntimeContext snapshot** | A single immutable bundle (`config` + `router` + `upstream_client` + `observability` + `audit`) is swapped atomically on config reload. Request threads capture it once and see a consistent view. |
| **RLock-serialized overlay** | All config mutations go through `_locked_overlay()` which deep-copies → mutates → prunes → persists → swaps under a reentrant lock, preventing lost updates. |
| **Tombstone-based deletion** | Overlay stores `null` tombstones to "delete" base-config entries. Tombstones are pruned when the base-config entry is also removed, preventing resurrection. |
| **Same-format pass-through** | When client format equals upstream format, the proxy skips JSON conversion and relays raw bytes (streaming) or validates-then-forwards (non-streaming) for maximum throughput. |
| **Pre-header retry only** | Transparent retry happens only before any bytes are sent to the client. Once SSE headers are written, the stream is committed and interruptions produce graceful error events. |
| **Thread-per-request** | Python's `ThreadingMixIn` handles each request in a dedicated thread. Streaming connections occupy a thread for their full duration. |

### Routing Modes

| Mode | Behavior |
| --- | --- |
| `priority_failover` | Prefer higher priority providers; fail over on retryable errors **(default)** |
| `round_robin` | Rotate providers evenly |
| `weighted_rr` | Rotate using route weights |
| `random` | Randomized provider order per request |
| `auto` | Health-score-based dynamic priority adjustment (every 15s) |

---

## 🔌 Client Endpoints

| Endpoint | Client Format |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions |
| `POST /v1/responses` | OpenAI Responses |
| `POST /openai/v1/responses` | OpenAI Responses alias |
| `POST /anthropic/v1/messages` | Anthropic Messages |
| `POST /anthropic/v1/messages/count_tokens` | Anthropic token estimate |
| `POST /v1/messages` | Legacy Anthropic alias |
| `GET /v1/models` | Model list |
| `GET /health` | Health check |
| `GET /` or `GET /-/dashboard` | Web dashboard |

> Admin endpoints live under `/-/admin/*` and require the admin key via `X-Admin-Key` header, `Authorization: Bearer` header, or `?admin_key=` query parameter. Authentication uses `hmac.compare_digest` for timing-safe comparison.

---

## ⚙️ Configuration

### Config Files

| File | Purpose | Commit? |
| --- | --- | --- |
| `config.example.jsonc` | Commented reference config (Chinese comments) | ✅ Yes |
| `config.example.json` | Minimal JSON example | ✅ Yes |
| `config.json` | Real base config with provider keys | ❌ No |
| `runtime_config.json` | Dashboard/Admin API runtime overlay | ❌ No |

> **Config precedence:** `config.json → runtime_config.json → environment variables`

<details>
<summary><b>🌍 Environment Variables</b></summary>

| Variable | Effect |
| --- | --- |
| `PROXY_CONFIG_PATH` | Path to base config |
| `PROXY_RUNTIME_CONFIG_PATH` | Path to runtime overlay |
| `PROXY_PORT` | Override `server.port` |
| `PROXY_MAX_WORKERS` | Override `server.max_workers` |
| `PROXY_LOG_DIR` | Override log directory |
| `PROXY_ADMIN_KEY` | Override admin key (while set, console-side rotation is rejected) |
| `PROXY_PROVIDER_KEYS__name` | Override provider keys (JSON array) |
| `OPENAI_API_KEY` | Auto-detected provider key (zero-config mode) |
| `DEEPSEEK_API_KEY` | Auto-detected provider key (zero-config mode) |
| `GEMINI_API_KEY` | Auto-detected provider key (zero-config mode) — registers the Google native `google_generate` upstream (`https://generativelanguage.googleapis.com`) |

</details>

<details>
<summary><b>📋 Example Provider Config</b></summary>

```jsonc
{
  "providers": {
    "deepseek": {
      "base_url": "https://api.deepseek.com",
      "formats": {
        "chat_completions": { "enabled": true, "path": "/v1/chat/completions" },
        "responses": { "enabled": false, "path": "/v1/responses" },
        "anthropic_messages": { "enabled": false, "path": "/v1/messages" }
      },
      "keys": [
        "sk-your-key",
        { "key": "sk-another-key", "proxy": "http://127.0.0.1:9000" }
      ],
      "enabled": true,
      "priority": 90
    },
    // Google native upstream: requests are rendered to Gemini's generateContent
    // body; responses/SSE convert back to the three client formats. Auth is the
    // x-goog-api-key header (no Bearer). {model} in the path is replaced per attempt.
    "gemini": {
      "base_url": "https://generativelanguage.googleapis.com",
      "formats": {
        "google_generate": { "enabled": true, "path": "/v1beta/models/{model}:generateContent" }
      },
      "models_path": "/v1beta/models",
      "keys": ["AIza-your-google-api-key"],
      "enabled": true,
      "priority": 70
    }
  }
}
```

Proxy priority: `key proxy → provider proxy → global proxy → direct connection`

Internal targets always bypass the proxy (NO_PROXY convention): docker service/container names (single-label hosts like `http://opencode2api-1:9090`), private/loopback IP literals, `localhost`, and `.local`/`.internal`/`.lan`/`.docker.internal` suffixes go direct even when a proxy is configured — a public-egress proxy cannot resolve docker-embedded DNS and would only return 502.

</details>

> See [config.example.jsonc](config.example.jsonc) for the full annotated configuration reference.

#### Background network yielding (QoS)

Instant requests always come first. While a real request is in flight — or within `background.quiet_window_s` (default 120s) after the last one finished — background network tasks (model discovery, Artificial Analysis price fetches, the optional startup AA prefetch) automatically defer and retry on a short cadence until the network is idle. Health probes already had their own in-flight avoidance. User-triggered actions (manual model refresh, test buttons) bypass the window entirely. A task deferred continuously beyond `background.max_defer_s` (default 1800s) runs anyway so 24/7 traffic cannot starve it.

```jsonc
"background": {
  "quiet_window_s": 120,
  "max_defer_s": 1800
}
```

---

## 🗺️ Project Map

| Area | Files | Description |
| --- | --- | --- |
| 🌐 HTTP server & dispatch | `sse2json.py`, `request_routes.py`, `request_dispatcher.py` | Threaded HTTP server, path classification, request handling |
| 🔑 Admin API | `admin_routes.py`, `config_manager.py` | Authenticated admin endpoints, runtime overlay with `RLock`-serialized commits |
| 🧭 Routing & retry | `router.py`, `scheduler_policy.py`, `model_registry.py` | Provider/key selection, cooldown, failover, health scores, model discovery |
| ☁️ Upstream HTTP | `upstream_client.py` | urllib3-based HTTP client with streaming support, timeout management |
| 🔄 Non-streaming conversion | `format_adapters.py`, `protocol_adapters.py`, `chat.py`, `responses.py` | Bidirectional request/response format conversion (+ upstream-only Google `generateContent` codec with thought-signature store) |
| 📡 Streaming conversion | `stream_adapters.py` | 9 SSE stream adapters (6 between the three client formats + 3 google→X) + `relay_sse_stream` pass-through + `BufferedSSEWriter` |
| 📈 Observability | `observability.py`, `history_store.py`, `audit_store.py`, `routing_explain.py`, `usage_accounting.py` | SQLite history, metrics, audit log, cost estimation |
| 🖥️ Dashboard runtime | `dashboard/` | Built static assets served by the proxy |
| 🎨 Dashboard source | `dashboard_src/` | Vite + vanilla JS source with i18n, morphdom |
| 🐳 Deployment | `Dockerfile`, `docker-compose.yml`, `deploy/` | Docker, systemd, Nginx reverse proxy configs |
| 🧪 Tests | `tests/` (58 files, 1053 tests) + `dashboard_src/tests/` (37 Node tests via `npm test`) | pytest covering routing, conversion, config, streaming, admin API, Google native format (codec/stream/signature/handler E2E); Node tests for dashboard UI |

> **For a restrained system overview, see [ARCHITECTURE.md](ARCHITECTURE.md); for a deep module-by-module walkthrough, see [docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md).**

---

## 🛠️ Development

```bash
# Run tests (1053 tests, 58 files)
python -m pytest tests/ -q

# Compile-check core files
python -m py_compile sse2json.py config_loader.py config_manager.py router.py \
  upstream_client.py stream_adapters.py

# Check dashboard bundle syntax
node --check dashboard/app.js

# Build dashboard from source
cd dashboard_src && npm install && npm run build

# Run dashboard dev server with HMR
cd dashboard_src && npm run dev
```

### CI/CD

| Workflow | File | Trigger | What it does |
| --- | --- | --- | --- |
| **CI** | `.github/workflows/ci.yml` | push/PR to `main` | Python 3.10–3.13 matrix tests, compile-check, dashboard syntax check, Docker build + smoke test |
| **Docker Publish** | `.github/workflows/docker-publish.yml` | push to `main`, tags `v*` | Multi-arch build (amd64 + arm64), push to Docker Hub, smoke test on latest |

---

## 🔒 Security

- 🔑 Replace the example `server.admin_key` before exposing the service
- 🌐 Prefer HTTPS through a reverse proxy on VPS
- 🔒 Keep port `4894` bound to localhost unless you intentionally expose it
- 🚫 Never commit `config.json`, `runtime_config.json`, logs, caches, or SQLite data
- 🎭 Admin API responses and history records always keep provider keys masked
- 🧹 `admin_key` is stripped from the URL via `history.replaceState` after successful login
- ⏱️ Admin authentication uses `hmac.compare_digest` (timing-safe)

---

## 📚 Related Documents

| Document | Description |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Restrained architecture overview: module boundaries, core data flows, tradeoffs |
| [docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md) | Deep-dive architecture & onboarding guide |
| [CHANGELOG.md](CHANGELOG.md) | Version history |
| [docs/API_REFERENCE.md](docs/API_REFERENCE.md) | Client endpoints & Admin API reference |
| [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) | Development environment, code style, PR process |
| [AGENTS.md](AGENTS.md) | AI agent working rules (local only, not tracked by git) |

---

## 🤝 Contributing

Contributions are welcome! See [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) for setup, code style, and PR process.

---

## 📄 License

[MIT](LICENSE) © 2026 [XD06](https://github.com/XD06)

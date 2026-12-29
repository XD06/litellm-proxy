import morphdom from "morphdom";
import { state } from "./state.js";
import { timeRanges, REQUEST_PAGE_SIZE, PROVIDERS_PAGE_SIZE, CONFIG_PROVIDERS_PAGE_SIZE, MODEL_ROUTES_PAGE_SIZE, PROVIDER_MODEL_MAP_PAGE_SIZE, AUDIT_PAGE_SIZE, MODEL_USAGE_PAGE_SIZE, USAGE_STATISTICS_BREAKDOWN_PAGE_SIZE, SETTINGS_PRICING_PAGE_SIZE, OVERVIEW_PROVIDER_LIMIT, OVERVIEW_FAILURE_LIMIT, USAGE_MODEL_LIMIT, PROVIDER_MODEL_LIST_LIMIT, views } from "./constants.js";
import { adminQuery, withAdmin, apiGet, apiPost, apiPatch, readJson, errorMessage } from "./api.js";
import { t, getLang, setLang, applyI18n, initLang, onLangChange } from "./i18n.js";
import { PROVIDER_CALL_BAR_SLOTS, recentProviderActivityEvents } from "./provider-activity-window.mjs";
import { OptimisticConfigStore, appendPendingKey, appendPendingProvider } from "./optimistic-config.mjs";
import { createMutationBusySetter, liveElementLocator, MutationBusyTracker } from "./mutation-ui.mjs";
import { bindTrafficModeControls } from "./traffic-mode.mjs";
import { chartScaleMax, niceChartMax, positiveChartPoints } from "./traffic-chart-scale.mjs";
import { ConfigRefreshCoordinator, InFlightActionRegistry } from "./operation-guard.mjs";
import { groupRoutingTrace, routingTraceIdentity, routingTraceTone, summarizeFormatTraceStep } from "./routing-trace-view.mjs";
import { shouldAcceptModelCapabilitySnapshot } from "./model-capability-order.mjs";
import { keyModelsPatchValue } from "./key-models.mjs";
import {
  keyModelPickerGroups,
  mergeKeyModelSelection,
  parseScopedKeySelection,
  selectionKey,
  selectionScopedIds,
} from "./key-model-picker.mjs";
import { keySwitchState } from "./key-enable-switch.mjs";
import { mergedProviderKeys } from "./provider-key-view.mjs";
import { bindPanelPaginationDelegated, changePanelPage } from "./panel-pagination.mjs";
import { requestPageTarget, requestPayloadMatchesPage, requestNavigationPayloadMatchesPage } from "./request-pagination.mjs";
import { compareProviderViews } from "./provider-sort.mjs";
import { modelBrandIconMarkup, providerBrandIconMarkup } from "./model-brand-icons.js";
import {
  clearLiveFormField,
  collectProviderStaticModels,
  computeModelGroupSummary,
  groupSupportsCatalogModel,
  isModelDisabledInGroup,
  mergeProviderModelCatalogItems,
  mergeStaticModelIds,
  normalizeStaticModelIds,
  normalizeVariantEntries,
  normalizeVariantGroups,
  planCatalogEntries,
  planStaticModelSave,
  planVariantGroupSave,
  prepareModelGroupContext,
  providerModelMappingOldId,
  providerModelSourceId,
  resetLiveForm,
  variantChainLabel,
} from "./provider-model-config.mjs";

  const el = (id) => document.getElementById(id);
  const qsa = (selector) => Array.from(document.querySelectorAll(selector));

  document.addEventListener("error", (event) => {
    const image = event.target;
    if (!(image instanceof HTMLImageElement) || !image.classList.contains("model-brand-icon")) return;
    image.hidden = true;
    image.closest(".model-brand-mark")?.classList.add("is-broken");
  }, true);

  // === PERF TRACE (temporary debugging) ===
  // Enable from the browser console:  localStorage.setItem("perfTrace","1")
  // Disable: localStorage.removeItem("perfTrace")
  // Reload the page. Switch tabs / reproduce the freeze, then read the
  // console.table output (aggregated per function: calls / total / avg / max ms).
  window.__perf = { enabled: false, records: [] };
  try { window.__perf.enabled = localStorage.getItem("perfTrace") === "1"; } catch (_e) {}
  window.__perfMark = function (name, dtMs) {
    if (!window.__perf.enabled) return;
    window.__perf.records.push({ fn: name, dt: Math.round(dtMs * 100) / 100 });
    if (window.__perf.records.length >= 40) {
      const batch = window.__perf.records.splice(0, window.__perf.records.length);
      const byName = {};
      for (const r of batch) {
        if (!byName[r.fn]) byName[r.fn] = { calls: 0, total: 0, max: 0 };
        byName[r.fn].calls++; byName[r.fn].total += r.dt; byName[r.fn].max = Math.max(byName[r.fn].max, r.dt);
      }
      const rows = Object.entries(byName).map(([fn, s]) => ({
        fn, calls: s.calls, total_ms: Math.round(s.total), avg_ms: Math.round(s.total / s.calls * 100) / 100, max_ms: Math.round(s.max * 100) / 100,
      })).sort((a, b) => b.total_ms - a.total_ms);
      console.table(rows);
    }
  };
  // === END PERF TRACE ===

  // Pricing is decorative enrichment, but it must eventually observe newly
  // written AA cache files. Keep a short expiry instead of treating an
  // unresolved first response as permanent.
  let _lastPricingKey = "";
  let _lastPricingFetchedAt = 0;
  let _pricingFetchInFlight = false;
  let pricingFetchSequence = 0;
  const MODEL_PRICING_BATCH_SIZE = 80;
  const MODEL_PRICING_REFRESH_MS = 30_000;

  // Track whether a follow-up refresh for pending model capabilities is
  // already scheduled, so we don't stack multiple timers.
  let _capabilityFollowUpTimer = null;

  // Last-seen models_version from the backend. When this changes, it means
  // provider_model_capabilities were updated (discovery success/failure,
  // pending mark, config edit) and the frontend should re-fetch
  // /-/admin/models/capabilities to pick up the new data without requiring
  // a manual refresh.
  let _lastModelsVersion = null;

  // Re-entrancy guard for refreshAll: while a refresh (fetch + renderAll) is in
  // flight, additional refreshAll calls are coalesced into a single trailing
  // refresh rather than running concurrently. This prevents tab-switch bursts
  // and the 5s timer from stacking multiple full data fetches + sync renders,
  // which was the direct cause of the multi-second UI freeze.
  let _refreshInFlight = false;
  let _refreshWanted = false;
  let _refreshWantedArgs = null;
  let _backgroundRefreshTimer = null;
  let _backgroundRefreshArgs = null;
  // Runtime polling returns a few time-varying fields (uptime, countdowns,
  // elapsed active-request duration) on every response. Those fields should
  // update lightweight status text, but must not cause the whole view to be
  // reconciled every five seconds. Keep signatures of the render-relevant
  // payloads so an unchanged poll is a no-op for the DOM.
  let _lastRuntimeCoreSignature = "";
  let _lastRuntimeViewSignature = "";
  let _lastRenderedConfigObject = null;
  let _lastRenderedOverlayObject = null;
  let _lastRenderedModelUsageObject = null;
  let _lastRenderedUsageStatisticsObject = null;
  let _deferredRenderAllPending = false;
  let _deferredDrawerRenderPending = false;
  let _lastRenderedDrawerCapStatus = "";

  // Shared async resource loader primitive: enforces monotonic sequence IDs,
  // AbortController cancellation for superseded fetches, and explicit
  // idle/loading/ready/error status tracking across drawers & on-demand panels.
  function createResourceLoader({ initialStatus = "idle" } = {}) {
    return {
      status: initialStatus,
      seq: 0,
      controller: null,
      error: "",
      start() {
        if (this.controller) {
          try { this.controller.abort(); } catch (_err) {}
        }
        this.controller = typeof AbortController === "function" ? new AbortController() : null;
        this.seq += 1;
        this.status = "loading";
        this.error = "";
        return { seq: this.seq, signal: this.controller ? this.controller.signal : undefined };
      },
      isCurrent(seq) {
        return seq === this.seq;
      },
      succeed(seq) {
        if (seq !== this.seq) return false;
        this.status = "ready";
        this.error = "";
        this.controller = null;
        return true;
      },
      fail(seq, err) {
        if (seq !== this.seq) return false;
        if (err && err.name === "AbortError") return false;
        this.status = "error";
        this.error = errorMessageFrom(err);
        this.controller = null;
        return true;
      },
      reset() {
        if (this.controller) {
          try { this.controller.abort(); } catch (_err) {}
        }
        this.controller = null;
        this.seq += 1;
        this.status = "idle";
        this.error = "";
      },
    };
  }

  function errorMessageFrom(err) {
    if (!err) return "";
    return String(err.message || err);
  }
  let _lastRenderedConversionDiagnosticsObject = null;
  let _lastRenderedConfigLocale = "";
  const _renderedHtmlByTarget = new WeakMap();
  const pendingRuntimeMutations = new Set();
  const optimisticConfigStore = new OptimisticConfigStore();
  const setMutationBusy = createMutationBusySetter();
  const mutationBusyTracker = new MutationBusyTracker(setMutationBusy);
  const configRefreshCoordinator = new ConfigRefreshCoordinator();
  const uiActionRegistry = new InFlightActionRegistry();
  const STATIC_CONFIG_DOMAINS = new Set(["routing", "config", "overlay"]);
  // Static-admin domains worth refreshing right after an optimistic config
  // mutation. The mutation response already carried the authoritative merged
  // config (applied synchronously via confirmOptimisticConfigMutation), so the
  // follow-up skips re-fetching the large /-/admin/config payload it just
  // delivered and only pulls the side-effect domains. Keep in sync with the
  // entries built in refreshStaticAdminData().
  const POST_CONFIG_MUTATION_DOMAINS = ["status", "models", "routing", "overlay", "audit", "conversionDiagnostics"];

  const RUNTIME_SIGNATURE_IGNORED_FIELDS = new Set([
    "uptime_s", "idle_seconds", "last_run_ago_s", "next_probe_in_s", "next_run_in_s",
    "nearest_recovery_s", "computed_at", "duration_ms", "disabled_remaining_s",
  ]);
  const RUNTIME_SIGNATURE_BUCKETED_FIELDS = new Set([
    "cooldown_remaining_s", "provider_cooldown_remaining_s",
  ]);

  function runtimeSignature(value) {
    try {
      return JSON.stringify(value, (key, current) => {
        if (RUNTIME_SIGNATURE_IGNORED_FIELDS.has(key)) return undefined;
        if (RUNTIME_SIGNATURE_BUCKETED_FIELDS.has(key)) {
          const numeric = Number(current);
          return Number.isFinite(numeric) ? Math.ceil(Math.max(0, numeric) / 5) : current;
        }
        return current;
      });
    } catch (_err) {
      return "";
    }
  }

  function acceptConfirmedConfig(config) {
    const effective = optimisticConfigStore.acceptConfirmed(config || {});
    state.data.config = effective;
    state.staticDataState = "ready";
    return effective;
  }

  function applyStatusPayload(status) {
    const existingModels = state.data.status?.models;
    state.data.status = status && typeof status === "object" ? status : {};
    if (
      existingModels
      && (
        !state.data.status.models
        || !shouldAcceptModelCapabilitySnapshot(existingModels, state.data.status.models)
      )
    ) {
      state.data.status.models = existingModels;
    }
    return state.data.status;
  }

  function acceptModelCapabilities(capabilities) {
    const current = state.data.status?.models;
    if (!shouldAcceptModelCapabilitySnapshot(current, capabilities)) return false;
    state.data.status = { ...(state.data.status || {}), models: capabilities };
    if (capabilities.models_version !== undefined) {
      _lastModelsVersion = capabilities.models_version;
    }
    state.data.modelsVersion = Number(state.data.modelsVersion || 0) + 1;
    return true;
  }

  function publishEffectiveConfig(config, { drawer = true } = {}) {
    state.data.config = config || {};
    state.data.version = Number(state.data.version || 0) + 1;
    state.forceConfigRender = true;
    state.forceModelRoutesRender = true;
    state.forceProvidersRender = true;
    state.forceModelCapsRender = true;
    state.forcePolicyRender = true;
    state.forceFailurePoliciesRender = true;
    renderAll({ force: true });
    if (drawer && state.providerDrawerName) renderProviderDrawer({ force: true });
  }

  function beginOptimisticConfigMutation(resourceKey, apply, options = {}) {
    const mutation = optimisticConfigStore.begin(resourceKey, apply);
    if (!mutation) {
      setNotice("This setting is already being saved. Wait for the current request to finish.", "warn");
      return null;
    }
    publishEffectiveConfig(mutation.config, options);
    return mutation;
  }

  function confirmOptimisticConfigMutation(mutation, serverConfig, options = {}) {
    if (!mutation || serverConfig === undefined) return false;
    const effective = optimisticConfigStore.confirm(mutation.id, serverConfig);
    if (effective === null) return false;
    if (options.render === false) state.data.config = effective;
    else publishEffectiveConfig(effective, options);
    return true;
  }

  function rejectOptimisticConfigMutation(mutation, options = {}) {
    if (!mutation) return;
    publishEffectiveConfig(optimisticConfigStore.reject(mutation.id), options);
  }

  function captureFormState(form) {
    const values = [];
    Array.from(form?.elements || []).forEach((control) => {
      if (!control.name) return;
      values.push({
        name: control.name,
        type: control.type || "",
        value: control.value,
        checked: Boolean(control.checked),
      });
    });
    const active = document.activeElement && form?.contains(document.activeElement)
      ? document.activeElement.name || ""
      : "";
    return { values, active };
  }

  function restoreFormState(form, snapshot) {
    if (!form || !snapshot) return;
    for (const saved of snapshot.values || []) {
      const control = Array.from(form.elements || []).find((entry) => entry.name === saved.name);
      if (!control) continue;
      if (saved.type === "checkbox" || saved.type === "radio") control.checked = saved.checked;
      else control.value = saved.value;
    }
    const focusTarget = Array.from(form.elements || []).find((entry) => entry.name === snapshot.active)
      || form.querySelector("button[type='submit']");
    focusTarget?.focus?.();
  }

  function formLocator(form) {
    if (!form) return () => null;
    if (form.id) return () => document.getElementById(form.id);
    const provider = form.dataset?.provider || "";
    const keyIndex = form.dataset?.keyIndex || "";
    const className = Array.from(form.classList || [])[0] || "";
    return () => {
      if (form.isConnected) return form;
      if (!className) return null;
      return Array.from(document.querySelectorAll(`.${CSS.escape(className)}`)).find((candidate) => (
        (!provider || candidate.dataset?.provider === provider)
        && (!keyIndex || candidate.dataset?.keyIndex === keyIndex)
      )) || null;
    };
  }

  function hasProtectedConfigInteraction() {
    if (configRefreshCoordinator.mutationDepth > 0) return true;
    return _trackedFormSelectors.some((selector) => shouldPreserveContainer(selector));
  }

  async function runExclusiveUiAction(key, operation, { duplicateNotice = "" } = {}) {
    const finish = uiActionRegistry.begin(key);
    if (!finish) {
      if (duplicateNotice) {
        setNotice(duplicateNotice, "info", { key: `busy:${key}`, duration: 1800 });
      }
      return false;
    }
    try {
      return await operation();
    } finally {
      finish();
    }
  }

  async function runOptimisticConfigAction(root, operation, optimistic, callbacks = {}) {
    const mutationScope = configRefreshCoordinator.beginMutation();
    const locateRoot = callbacks.locateRoot || (() => root?.isConnected ? root : null);
    const mutation = beginOptimisticConfigMutation(
      optimistic.resourceKey,
      optimistic.apply,
      { drawer: callbacks.drawer !== false },
    );
    if (!mutation) {
      mutationScope.finish();
      return false;
    }
    const finishBusy = mutationBusyTracker.start(locateRoot);
    try {
      const result = await operation();
      if (result?.config !== undefined) {
        if (!confirmOptimisticConfigMutation(mutation, result.config, { render: false })) return false;
      } else {
        rejectOptimisticConfigMutation(mutation, { drawer: callbacks.drawer !== false });
      }
      applyMutationResult(result, {
        drawer: callbacks.drawer !== false,
        skipConfig: result?.config !== undefined,
      });
      callbacks.onSuccess?.(result);
      // The mutation already returned and applied the authoritative merged
      // config, so this follow-up refreshes only the side-effect domains and
      // skips re-downloading /-/admin/config.
      scheduleBackgroundRefresh({ quiet: true, preserveNotice: true, staticData: true, staticDomains: POST_CONFIG_MUTATION_DOMAINS });
      return true;
    } catch (err) {
      rejectOptimisticConfigMutation(mutation, { drawer: callbacks.drawer !== false });
      if (callbacks.onError) callbacks.onError(err);
      else setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
      return false;
    } finally {
      mutationScope.finish();
      finishBusy();
      // Optimistic toggle actions should not leave their host container marked
      // dirty in _dirtyContainers and stall subsequent capability/status updates.
      clearDirty("#providerDrawer");
      clearDirty("#providersTable");
    }
  }

  function mergeRefreshArgs(previous, next) {
    if (!previous) return { ...(next || {}) };
    next = next || {};
    const prevDomains = previous.staticDomains || [];
    const nextDomains = next.staticDomains || [];
    // A static refresh requested without explicit domains means "all domains".
    // When it coalesces with a narrower request the broad one must win: a plain
    // union treats "all" as an empty contribution and would silently drop the
    // domains only the broad refresh wanted. Falling back to [] (=all) is the
    // safe direction -- it can only fetch more, never miss a changed domain.
    const prevWantsAll = Boolean(previous.staticData) && prevDomains.length === 0;
    const nextWantsAll = Boolean(next.staticData) && nextDomains.length === 0;
    return {
      quiet: Boolean(previous.quiet && next.quiet),
      preserveNotice: Boolean(previous.preserveNotice || next.preserveNotice),
      staticData: Boolean(previous.staticData || next.staticData),
      staticDomains: (prevWantsAll || nextWantsAll)
        ? []
        : Array.from(new Set([...prevDomains, ...nextDomains])),
    };
  }

  function scheduleBackgroundRefresh(args = {}, delayMs = 120) {
    _backgroundRefreshArgs = mergeRefreshArgs(_backgroundRefreshArgs, {
      quiet: true,
      preserveNotice: true,
      ...args,
    });
    if (_backgroundRefreshTimer) return;
    _backgroundRefreshTimer = window.setTimeout(() => {
      const refreshArgs = _backgroundRefreshArgs || { quiet: true, preserveNotice: true };
      _backgroundRefreshTimer = null;
      _backgroundRefreshArgs = null;
      const task = refreshArgs.staticData
        ? refreshStaticAdminData({
          preserveNotice: refreshArgs.preserveNotice,
          domains: refreshArgs.staticDomains?.length ? refreshArgs.staticDomains : null,
        })
        : refreshRuntimeData();
      Promise.resolve(task).catch(() => {});
    }, delayMs);
  }

  function applyMutationResult(result, { render = true, drawer = false, skipConfig = false } = {}) {
    if (!state.adminKey) return false;
    if (!result || typeof result !== "object") return false;
    let changed = false;
    if (result.config !== undefined) {
      if (!skipConfig) acceptConfirmedConfig(result.config);
      changed = true;
    }
    if (result.routing !== undefined) {
      state.data.routing = result.routing;
      changed = true;
    }
    if (result.status !== undefined) {
      applyStatusPayload(result.status);
      changed = true;
    }
    if (result.models !== undefined) {
      if (acceptModelCapabilities(result.models)) changed = true;
    }
    if (result.router !== undefined) {
      state.data.status = { ...(state.data.status || {}), router: result.router };
      changed = true;
    }
    if (result.policy !== undefined) {
      state.data.routing = { ...(state.data.routing || {}), policy: result.policy };
      changed = true;
    }
    if (!changed) return false;
    state.data.version = Number(state.data.version || 0) + 1;
    if (result.config !== undefined) {
      state.forceConfigRender = true;
      state.forceModelRoutesRender = true;
      state.forceProvidersRender = true;
      state.forceModelCapsRender = true;
    }
    if (result.routing !== undefined || result.policy !== undefined) {
      state.forcePolicyRender = true;
      state.forceFailurePoliciesRender = true;
    }
    if (result.status !== undefined || result.router !== undefined) {
      state.forceProvidersRender = true;
    }
    if (render) renderAll({ force: true });
    if (drawer) renderProviderDrawer({ force: true });
    return true;
  }

  function updateDOM(target, htmlString) {
    if (!target) return;
    const nextHtml = String(htmlString ?? "");
    // Most polling cycles produce byte-for-byte identical markup. Avoid even
    // parsing that markup or asking morphdom to walk the subtree in that case.
    // WeakMap keeps this cache tied to the DOM node and prevents detached
    // views from retaining their last render string.
    if (_renderedHtmlByTarget.get(target) === nextHtml) return;
    const __t0 = performance.now();
    if (!target.firstChild) {
      target.innerHTML = nextHtml;
      _renderedHtmlByTarget.set(target, nextHtml);
      scheduleTooltipReconcile();
      window.__perfMark && window.__perfMark("updateDOM.innerHTML[" + (target.id || target.className || "?") + "]", performance.now() - __t0);
      return;
    }
    const wrapper = target.cloneNode(false);
    wrapper.innerHTML = nextHtml;
    const __t1 = performance.now();
    morphdom(target, wrapper, {
      childrenOnly: true,
      onBeforeElUpdated(from, to) {
        // Most SVG marks and hit targets survive a one-bucket update.
        return target.id !== "trafficChart" || !from.isEqualNode(to);
      },
      // Keep rows/cards and their descendants alive across polling. The
      // default morphdom key is only `id`, which means a reordered provider or
      // request list can discard focused controls, tooltip anchors, and image
      // loading state even when the record itself is unchanged.
      getNodeKey(node) {
        if (!node || node.nodeType !== 1) return undefined;
        if (node.id) return `id:${node.id}`;
        for (const attr of [
          "data-provider-card",
          "data-provider-row",
          "data-request-row",
          "data-model-usage-row",
          "data-provider-activity-list",
          "data-provider-probe-list",
        ]) {
          const value = node.getAttribute(attr);
          if (value) return `${attr}:${value}`;
        }
        return undefined;
      },
    });
    _renderedHtmlByTarget.set(target, nextHtml);
    scheduleTooltipReconcile();
    const __t2 = performance.now();
    window.__perfMark && window.__perfMark("updateDOM.build[" + (target.id || target.className || "?") + "]", __t1 - __t0);
    window.__perfMark && window.__perfMark("updateDOM.morphdom[" + (target.id || target.className || "?") + "]", __t2 - __t1);
  }

  const mobileSettings = {
    query: "(max-width: 760px)",
    media: null,
    anchors: {},
  };

  const keywordRules = [
    { tone: "danger", words: ["key_invalid", "invalid", "unauthorized", "forbidden", "401", "403", "auth"] },
    { tone: "warn", words: ["quota_or_balance", "rate_limited", "rate limit", "retry_after", "quota", "balance", "429", "402", "cooldown"] },
    { tone: "danger", words: ["server_error", "failed", "failure", "error", "timeout", "502", "503", "504", "500"] },
    { tone: "info", words: ["network_error", "network", "connect", "connection", "transport"] },
    { tone: "compat", words: ["provider_compat", "tool_choice", "unsupported", "compat", "empty_visible_output", "reasoning", "thinking", "length"] },
    { tone: "success", words: ["success", "available", "enabled", "ok", "200"] },
    { tone: "neutral", words: ["chat_completions", "responses", "anthropic_messages", "google_generate", "client_error", "400", "404", "422"] },
  ];

  const keywordRegex = new RegExp(
    keywordRules
      .flatMap((rule) => rule.words)
      .sort((a, b) => b.length - a.length)
      .map(escapeRegExp)
      .join("|"),
    "gi",
  );

  function escapeRegExp(value) {
    return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  const numberFormats = new Map();
  function formatDecimal(value, min, max) {
    const locale = getLang() === "zh" ? "zh-CN" : "en-US";
    const key = `${locale}:${min}:${max}`;
    if (!numberFormats.has(key)) {
      numberFormats.set(key, new Intl.NumberFormat(locale, {
        minimumFractionDigits: min, maximumFractionDigits: max,
      }));
    }
    return numberFormats.get(key).format(value);
  }

  function fmtInt(value) {
    const n = Number(value || 0);
    return Number.isFinite(n) ? formatDecimal(n, 0, 3) : "0";
  }

  function fmtTokenCount(value) {
    const n = Number(value || 0);
    if (!Number.isFinite(n)) return "0";
    const abs = Math.abs(n);
    const compact = (divisor, suffix) => {
      const scaled = n / divisor;
      const maxDigits = Math.abs(scaled) < 10 ? 1 : 0;
      return `${formatDecimal(scaled, 0, maxDigits)}${suffix}`;
    };
    if (abs >= 1_000_000_000_000) return compact(1_000_000_000_000, "T");
    if (abs >= 1_000_000_000) return compact(1_000_000_000, "B");
    if (abs >= 1_000_000) return compact(1_000_000, "M");
    if (abs >= 1_000) return compact(1_000, "K");
    return fmtInt(n);
  }

  function fmtPct(value) {
    const n = Number(value || 0);
    return `${Math.round(n * 1000) / 10}%`;
  }

  function fmtMs(value) {
    const n = Math.max(0, Number(value || 0));
    return `${formatDecimal(Math.round(n), 0, 3)}ms`;
  }

  function fmtCompactMs(value) {
    const n = Math.max(0, Number(value || 0));
    if (n >= 1000) {
      const seconds = n / 1000;
      const rounded = seconds >= 10 ? Math.round(seconds) : Math.round(seconds * 10) / 10;
      return `${rounded.toLocaleString(getLang() === "zh" ? "zh-CN" : "en-US")}s`;
    }
    return `${Math.round(n)}ms`;
  }

  function firstByteMsFromRequest(request) {
    const value = Number(request?.first_byte_ms || 0);
    return Number.isFinite(value) && value > 0 ? value : 0;
  }

  function firstByteAvgFromBucket(bucket) {
    const value = Number(bucket?.first_byte_ms_avg || 0);
    return Number.isFinite(value) && value > 0 ? value : 0;
  }

  function firstByteMaxFromBucket(bucket) {
    const value = Number(bucket?.first_byte_ms_max || 0);
    return Number.isFinite(value) && value > 0 ? value : firstByteAvgFromBucket(bucket);
  }

  function fmtCost(value) {
    const n = Number(value || 0);
    if (!Number.isFinite(n) || n <= 0) return "$0";
    if (n < 0.000001) return "<$0.000001";
    if (n < 0.0001) return `$${n.toFixed(6)}`;
    return `$${formatDecimal(n, 2, 6)}`;
  }

  function fmtCost3(value) {
    // Aggregate known-cost display (usage summary / breakdown totals): at the
    // dollars scale three decimals are enough; tiny totals keep fmtCost's
    // high-precision branches instead of collapsing to "$0.00".
    const n = Number(value || 0);
    if (!Number.isFinite(n) || n <= 0) return "$0";
    if (n < 0.0001) return fmtCost(n);
    return `$${formatDecimal(n, 2, 3)}`;
  }

  function fmtPricing(value) {
    return value === null || value === undefined || value === "" ? "-" : fmtCost(value);
  }

  function costState(value) {
    const status = String(value?.cost_status || "legacy");
    const labels = {
      priced: t("cost.priced"),
      estimated: t("cost.estimated"),
      pending: t("cost.pending"),
      unpriced: t("cost.unpriced"),
      legacy: t("cost.legacy"),
    };
    const icons = { priced: "check", estimated: "info", pending: "clock", unpriced: "alert", legacy: "info" };
    const display = status === "pending" || status === "unpriced" ? labels[status] : fmtCost(value?.cost_usd);
    return { status, label: labels[status] || status, icon: icons[status] || "info", display };
  }

  function renderCost(value, { compact = false } = {}) {
    const stateInfo = costState(value);
    const source = value?.pricing_source ? ` · ${value.pricing_source}` : "";
    const tip = `${stateInfo.label}${source}`;
    return `<span class="cost-state cost-${escapeHtml(stateInfo.status)}" data-tip="${escapeHtml(tip)}" tabindex="0" aria-label="${escapeHtml(tip)}">${iconSvg(stateInfo.icon)}<strong>${escapeHtml(stateInfo.display)}</strong>${compact ? "" : `<small>${escapeHtml(stateInfo.label)}</small>`}</span>`;
  }

  function proxyText(value) {
    if (!value) return "";
    if (typeof value === "string") return value.trim();
    if (typeof value === "object") {
      return String(value.https || value.http || value.url || value.all || "").trim();
    }
    return "";
  }

  function proxyLabel(value, fallback = "direct") {
    const text = proxyText(value);
    return text || fallback;
  }

  function proxyTestButton(title = t("action.test_proxy")) {
    return `<button class="button secondary icon-action proxy-test-button" type="button" data-proxy-test title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}">${iconSvg("activity")}</button>`;
  }

  function proxyControlInput(name, value = "", placeholder = "http://host:port · socks5://host:port · host:port", attrs = "") {
    return `
      <div class="proxy-control-row">
        <input class="control" name="${escapeHtml(name)}" value="${escapeHtml(value)}" placeholder="${escapeHtml(placeholder)}" ${attrs} />
        ${proxyTestButton()}
      </div>
    `;
  }

  function usageFrom(value) {
    const usage = value?.usage && typeof value.usage === "object" ? value.usage : value || {};
    const inputTokens = Number(usage.input_tokens || value?.input_tokens || 0);
    const outputTokens = Number(usage.output_tokens || value?.output_tokens || 0);
    const totalTokens = Number(usage.total_tokens || value?.total_tokens || 0);
    const cachedInputTokens = Number(usage.cached_input_tokens || value?.cached_input_tokens || 0);
    const cacheWriteTokens = Number(usage.cache_write_tokens || value?.cache_write_tokens || 0);
    const uncachedInputTokens = Number(
      usage.uncached_input_tokens ?? value?.uncached_input_tokens ?? Math.max(0, inputTokens - cachedInputTokens - cacheWriteTokens)
    );
    const reasoningTokens = Number(usage.reasoning_tokens || value?.reasoning_tokens || 0);
    return {
      input_tokens: inputTokens,
      uncached_input_tokens: uncachedInputTokens,
      cached_input_tokens: cachedInputTokens,
      cache_write_tokens: cacheWriteTokens,
      output_tokens: outputTokens,
      reasoning_tokens: reasoningTokens,
      total_tokens: Math.max(totalTokens, inputTokens + outputTokens),
      cost_usd: Number(value?.cost_usd || usage.cost_usd || 0),
    };
  }

  function addUsage(target, source) {
    const usage = usageFrom(source);
    target.input_tokens += usage.input_tokens;
    target.uncached_input_tokens += usage.uncached_input_tokens;
    target.cached_input_tokens += usage.cached_input_tokens;
    target.cache_write_tokens += usage.cache_write_tokens;
    target.output_tokens += usage.output_tokens;
    target.reasoning_tokens += usage.reasoning_tokens;
    target.total_tokens += usage.total_tokens;
    target.cost_usd += usage.cost_usd;
  }

  function resolveUsageTotal(windowUsage, counters) {
    return Number(windowUsage?.total_tokens || 0) > 0
      ? windowUsage
      : usageFrom((counters || {}).usage || {});
  }

  function timeseriesUsageTotal() {
    const series = state.data.timeseries || {};
    const buckets = Array.isArray(series.buckets) ? series.buckets : [];
    const usage = emptyUsageTotal();
    buckets.forEach((bucket) => addUsage(usage, bucket.usage || {}));
    return usage;
  }

  function currentUsageTotal(counters) {
    return resolveUsageTotal(timeseriesUsageTotal(), counters || {});
  }

  function timeseriesTrafficTotal() {
    const series = state.data.timeseries || {};
    const buckets = Array.isArray(series.buckets) ? series.buckets : [];
    const totals = { requests: 0, success: 0, failed: 0, attempts: 0, failedAttempts: 0 };
    buckets.forEach((bucket) => {
      totals.requests += Number(bucket.requests || 0);
      totals.success += Number(bucket.success || 0);
      totals.failed += Number(bucket.failed || 0);
      Object.values(bucket.by_provider || {}).forEach((provider) => {
        totals.attempts += Number(provider?.attempts || 0);
        totals.failedAttempts += Number(provider?.failed || 0);
      });
    });
    return totals;
  }

  function currentTrafficTotal(counters) {
    const windowTotals = timeseriesTrafficTotal();
    if (windowTotals.requests > 0 || windowTotals.attempts > 0) return windowTotals;
    return {
      requests: Number(counters?.requests_total || 0),
      success: Number(counters?.requests_success || 0),
      failed: Number(counters?.requests_failed || 0),
      attempts: Number(counters?.attempts_total || 0),
      failedAttempts: Number(counters?.attempts_failed || 0),
    };
  }

  function fmtDate(ts) {
    const n = Number(ts || 0);
    if (!n) return "-";
    return new Date(n * 1000).toLocaleString();
  }

  const requestDateFormats = new Map();
  function fmtRequestDateParts(ts) {
    const n = Number(ts || 0);
    if (!n) return { date: "-", time: "-", iso: "" };
    const value = new Date(n * 1000);
    const locale = getLang() === "zh" ? "zh-CN" : "en-US";
    if (!requestDateFormats.has(locale)) {
      requestDateFormats.set(locale, {
        date: new Intl.DateTimeFormat(locale, { month: "2-digit", day: "2-digit" }),
        time: new Intl.DateTimeFormat(locale, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }),
      });
    }
    const formats = requestDateFormats.get(locale);
    return {
      date: formats.date.format(value),
      time: formats.time.format(value),
      iso: value.toISOString(),
    };
  }

  function joinList(items) {
    const arr = Array.isArray(items) ? items.filter(Boolean) : [];
    return arr.length ? arr.join(", ") : "-";
  }

  function joinNumberList(items) {
    const arr = Array.isArray(items) ? items.map((item) => Number(item)).filter((item) => Number.isFinite(item)) : [];
    return arr.length ? arr.join(", ") : "";
  }

  function parseNumberList(value) {
    return String(value || "")
      .split(",")
      .map((item) => Number(item.trim()))
      .filter((item) => Number.isFinite(item));
  }

  function interactiveElementHasFocus(root) {
    // Returns true ONLY when the user is actively interacting with an editable
    // form control, so auto-refresh skips re-rendering to preserve in-progress
    // typing without letting focused buttons/tabs/switches freeze loading UI.
    const active = document.activeElement;
    if (!active) return false;
    if (root && !(active.closest && active.closest(root))) return false;
    if (active.matches?.("[data-refresh-safe-control]")) return false;
    const tag = (active.tagName || "").toLowerCase();
    if (tag === "textarea" || tag === "select") return true;
    if (tag === "input") {
      const inputType = String(active.type || "text").toLowerCase();
      return !["button", "submit", "reset", "checkbox", "radio", "search"].includes(inputType);
    }
    // contentEditable elements also count as in-progress input.
    if (active.isContentEditable) return true;
    return false;
  }

  // ── Dirty form tracking ────────────────────────────────────────────
  // When the user types into a form input (text, password, number, etc.)
  // within a tracked container, we mark that container as "dirty".
  // Auto-refresh skips re-rendering dirty containers to preserve unsaved
  // input even after the user moves focus away from the field.
  // The flag is cleared on form submit, drawer close, or forced re-render.
  const _dirtyContainers = new Set();
  const _trackedFormSelectors = [
    "#globalProxyForm",
    "#configProviders",
    "#providerDrawer",
    "#modelRoutesPanel",
    "#providersTable",
    "#modelCapabilities",
    "#settingsOpsGrid",
    "#settingsPricingCatalog",
    "#keyDrawerBody",
  ];

  function _markContainerDirty(e) {
    const target = e.target;
    if (!target) return;
    const tag = (target.tagName || "").toLowerCase();
    if (tag !== "input" && tag !== "textarea" && tag !== "select") return;
    // Skip search/filter/button/checkbox/radio inputs — they either control
    // local view state or immediately fire an instant PATCH toggle.
    if (["search", "button", "submit", "reset", "checkbox", "radio"].includes(target.type)) return;
    if (target.matches?.("[data-refresh-safe-control]")) return;
    for (const sel of _trackedFormSelectors) {
      if (target.closest(sel)) {
        _dirtyContainers.add(sel);
        configRefreshCoordinator.markInteraction();
        return;
      }
    }
  }

  function _clearContainerDirtyOnSubmit(e) {
    const form = e.target;
    if (!form) return;
    for (const sel of _trackedFormSelectors) {
      if (form.closest(sel)) {
        _dirtyContainers.add(sel);
        configRefreshCoordinator.markInteraction();
        return;
      }
    }
  }

  function clearDirty(selector) {
    _dirtyContainers.delete(selector);
    configRefreshCoordinator.markInteraction();
  }

  function clearAllDirty() {
    _dirtyContainers.clear();
    configRefreshCoordinator.markInteraction();
  }

  function isContainerDirty(selector) {
    return _dirtyContainers.has(selector);
  }

  // Returns true if the container should be protected from auto-refresh
  // re-rendering (either because it has focused input or unsaved dirty input).
  function shouldPreserveContainer(selector) {
    return interactiveElementHasFocus(selector) || isContainerDirty(selector);
  }

  function toneForText(value) {
    const text = String(value || "").toLowerCase();
    if (!text || text === "-") return "muted";
    for (const rule of keywordRules) {
      if (rule.words.some((word) => text.includes(word))) return rule.tone;
    }
    if (/^2\d\d$/.test(text)) return "success";
    if (/^4\d\d$/.test(text)) return text === "429" ? "warn" : "danger";
    if (/^5\d\d$/.test(text)) return "danger";
    return "neutral";
  }

  function highlightKeywords(value) {
    const text = String(value ?? "");
    if (!text) return "";
    let last = 0;
    let out = "";
    for (const match of text.matchAll(keywordRegex)) {
      out += escapeHtml(text.slice(last, match.index));
      const word = match[0];
      out += `<span class="keyword ${toneForText(word)}">${escapeHtml(word)}</span>`;
      last = match.index + word.length;
    }
    out += escapeHtml(text.slice(last));
    return out;
  }

  function messageMarkup(value) {
    const tone = toneForText(value);
    return `<span class="message-text ${tone}">${highlightKeywords(value || "-")}</span>`;
  }

  function chip(label, tone) {
    return `<span class="message-chip ${tone || toneForText(label)}">${escapeHtml(label || "-")}</span>`;
  }

  function chipList(items, fallback = "-") {
    const arr = Array.isArray(items) ? items.filter(Boolean) : String(items || "").split(",").map((x) => x.trim()).filter(Boolean);
    if (!arr.length) return escapeHtml(fallback);
    return `<span class="chip-list">${arr.map((item) => chip(item)).join("")}</span>`;
  }

  function badge(label, tone = "") {
    const safeTone = tone ? ` ${tone}` : "";
    return `<span class="badge${safeTone}">${escapeHtml(label)}</span>`;
  }

  function priorityBadgeTone(priority) {
    const p = Number(priority) || 0;
    if (p < 5) return "prio-0";
    if (p < 10) return "prio-1";
    if (p < 15) return "prio-2";
    return "prio-3";
  }

  function statusBadge(status, statusCode) {
    const code = Number(statusCode || 0);
    if (status === "success" || (code > 0 && code < 400)) return badge("success", "ok");
    if (code === 429) return badge("rate limited", "warn");
    if (code >= 500) return badge("server error", "bad");
    return badge("failed", "bad");
  }

  const toasts = { byKey: new Map(), seq: 0 };

  function dismissToast(node) {
    if (!node || !node.parentNode) return;
    if (node.dataset.toastKey) toasts.byKey.delete(node.dataset.toastKey);
    if (node._hideTimer) window.clearTimeout(node._hideTimer);
    node.classList.add("toast-leaving");
    window.setTimeout(() => {
      if (node.parentNode) node.parentNode.removeChild(node);
    }, 220);
  }

  function toastDuration(tone) {
    if (tone === "bad") return 6500;
    if (tone === "warn") return 5000;
    if (tone === "info") return 4000;
    return 3200;
  }

  // setNotice spawns a floating toast (top-right) instead of an in-flow banner,
  // so showing/hiding it never shifts page layout. opts.key lets a follow-up call
  // replace an earlier toast (for example, testing -> result) instead of stacking.
  function setNotice(message, tone = "bad", opts = {}) {
    const stack = el("toastStack");
    if (!stack) return;
    const explicitKey = opts && opts.key ? String(opts.key) : "";
    const dedupeKey = explicitKey || `msg:${tone}:${message}`;
    
    if (!message) {
      if (explicitKey && toasts.byKey.has(explicitKey)) dismissToast(toasts.byKey.get(explicitKey));
      return;
    }
    let node = toasts.byKey.get(dedupeKey);
    if (!node) {
      node = document.createElement("div");
      node.className = "toast";
      node.dataset.toastKey = dedupeKey;
      toasts.byKey.set(dedupeKey, node);
      stack.appendChild(node);
      requestAnimationFrame(() => node.classList.add("toast-in"));
    }
    node.dataset.tone = tone;
    node.textContent = message;
    if (node._hideTimer) window.clearTimeout(node._hideTimer);
    const sticky = opts && opts.sticky;
    if (!sticky) {
      node._hideTimer = window.setTimeout(() => dismissToast(node), opts.duration || toastDuration(tone));
    }
  }

  function setConnection(ok, text) {
    const dot = el("connectionDot");
    dot.classList.toggle("ok", Boolean(ok));
    dot.classList.toggle("bad", ok === false);
    el("connectionText").textContent = text;
  }

  function setLoginError(message = "") {
    const node = el("loginError");
    if (!node) return;
    node.textContent = message;
  }

  function stopTimer() {
    if (state.timer) {
      window.clearInterval(state.timer);
      state.timer = null;
    }
  }

  function setLoginBusy(busy, label = "Enter console") {
    const button = el("loginButton");
    const input = el("loginAdminKeyInput");
    if (button) {
      button.disabled = Boolean(busy);
      button.textContent = label;
    }
    if (input) input.disabled = Boolean(busy);
  }

  function showAuthChecking(message = "Checking console access.") {
    stopTimer();
    el("app")?.setAttribute("hidden", "");
    el("loginGate")?.setAttribute("hidden", "");
    el("authChecking")?.removeAttribute("hidden");
    const text = el("authCheckingText");
    if (text) text.textContent = message;
    document.body.classList.add("is-auth-checking");
    document.body.classList.remove("is-login-mode");
  }

  function showLogin(message = "") {
    stopTimer();
    el("app")?.setAttribute("hidden", "");
    el("authChecking")?.setAttribute("hidden", "");
    el("loginGate")?.removeAttribute("hidden");
    document.body.classList.add("is-login-mode");
    document.body.classList.remove("is-auth-checking");
    setLoginBusy(false);
    setLoginError(message);
    window.requestAnimationFrame(() => el("loginAdminKeyInput")?.focus());
  }

  function showConsole() {
    el("authChecking")?.setAttribute("hidden", "");
    el("loginGate")?.setAttribute("hidden", "");
    el("app")?.removeAttribute("hidden");
    document.body.classList.remove("is-login-mode");
    document.body.classList.remove("is-auth-checking");
    setLoginError("");
  }

  function isAuthError(err) {
    return /admin auth required|HTTP 401|HTTP 403|unauthorized|forbidden/i.test(err?.message || "");
  }

  function clearStoredAdminKey() {
    try {
      localStorage.removeItem("proxyConsoleAdminKey");
    } catch (_err) {
      // Ignore storage failures; the in-memory key is still cleared.
    }
    optimisticConfigStore.clear();
    uiActionRegistry.clear();
    state.data.config = null;
    state.staticDataState = "idle";
  }

  async function validateAdminKey(key) {
    state.adminKey = String(key || "").trim();
    if (!state.adminKey) throw new Error("Admin key is required.");
    return apiGet("/-/admin/status");
  }

  async function openConsoleWithKey(key, { persist = false, checkingMessage = "Checking console access." } = {}) {
    showAuthChecking(checkingMessage);
    try {
      const status = await validateAdminKey(key);
      applyStatusPayload(status);
      state.staticDataState = state.data.config ? "ready" : "loading";
      if (persist) {
        try {
          localStorage.setItem("proxyConsoleAdminKey", state.adminKey);
        } catch (_err) {
          // Ignore storage failures; the current session can still proceed.
        }
      }
      showConsole();
      // Strip admin_key from the URL so it doesn't linger in browser history
      // or Referer headers. Only do this when the key came from the query string.
      if (persist) {
        try {
          const url = new URL(window.location.href);
          url.searchParams.delete("admin_key");
          window.history.replaceState(null, "", url.toString());
        } catch (_err) {
          // Ignore URL update failures; the session can still proceed.
        }
      }
      setView(loadSavedView(), { skipFetch: true });
      renderAll();
      await refreshAll({ quiet: true });
      startTimer();
    } catch (err) {
      clearStoredAdminKey();
      state.adminKey = "";
      el("loginAdminKeyInput").value = "";
      showLogin(isAuthError(err) ? "Admin key was rejected. Enter the current key to continue." : err.message);
    }
  }

  function openConfirmDialog({ title, message, acceptLabel = "Delete" }) {
    const dialog = el("confirmDialog");
    const backdrop = el("confirmBackdrop");
    const titleEl = el("confirmTitle");
    const messageEl = el("confirmMessage");
    const acceptButton = el("confirmAcceptButton");
    if (!dialog || !backdrop || !titleEl || !messageEl || !acceptButton) {
      setNotice(t("notice.confirm_unavailable"));
      return Promise.resolve(false);
    }
    if (state.confirmResolve) {
      state.confirmResolve(false);
      state.confirmResolve = null;
    }
    state.confirmLastFocus = document.activeElement;
    titleEl.textContent = title || t("confirm.title_default");
    messageEl.textContent = message || t("confirm.message_default");
    acceptButton.textContent = acceptLabel;
    backdrop.hidden = false;
    dialog.classList.add("is-open");
    dialog.setAttribute("aria-hidden", "false");
    acceptButton.focus();
    return new Promise((resolve) => {
      state.confirmResolve = resolve;
    });
  }

  function closeConfirmDialog(accepted) {
    const dialog = el("confirmDialog");
    const backdrop = el("confirmBackdrop");
    if (dialog) {
      dialog.classList.remove("is-open");
      dialog.setAttribute("aria-hidden", "true");
    }
    if (backdrop) backdrop.hidden = true;
    const resolve = state.confirmResolve;
    state.confirmResolve = null;
    if (resolve) resolve(Boolean(accepted));
    if (state.confirmLastFocus && typeof state.confirmLastFocus.focus === "function") {
      state.confirmLastFocus.focus();
    }
    state.confirmLastFocus = null;
  }

  // ---- Generic form modal ------------------------------------------------
  // Renders arbitrary HTML body into a centered modal dialog. Returns nothing;
  // callers wire up their own submit handling inside the injected body. Closes
  // on backdrop click, Escape, or close button. Focus is restored on close.
  function openFormModal({ title, subtitle = "", bodyHtml = "" }) {
    const dialog = el("formModal");
    const backdrop = el("formModalBackdrop");
    const body = el("formModalBody");
    if (!dialog || !backdrop || !body) return;
    state.formModalLastFocus = document.activeElement;
    el("formModalTitle").textContent = title || "";
    el("formModalSubtitle").textContent = subtitle || "";
    // Modal forms attach direct event handlers which close over the current
    // model/provider. Reusing their nodes through morphdom retains those old
    // handlers, so every open must start with a fresh body subtree.
    body.replaceChildren();
    _renderedHtmlByTarget.delete(body);
    updateDOM(body, bodyHtml);
    backdrop.hidden = false;
    dialog.classList.add("is-open");
    dialog.setAttribute("aria-hidden", "false");
    // Inject the close icon (iconSvg is defined in render scope; inline SVG to
    // avoid ordering dependency).
    const closeBtn = el("formModalClose");
    if (closeBtn && !closeBtn.innerHTML.trim()) {
      updateDOM(closeBtn, `<svg class="icon-svg" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M6 6l12 12"></path><path d="M18 6L6 18"></path></svg>`);
    }
    // Focus first focusable element (input or button).
    const focusable = dialog.querySelector("input, select, textarea, button");
    if (focusable) focusable.focus();
  }

  function closeFormModal() {
    const dialog = el("formModal");
    const backdrop = el("formModalBackdrop");
    if (dialog) {
      dialog.classList.remove("is-open");
      dialog.classList.remove("is-model-map-modal");
      dialog.classList.remove("is-format-path-modal");
      dialog.setAttribute("aria-hidden", "true");
    }
    if (backdrop) backdrop.hidden = true;
    if (state.formModalLastFocus && typeof state.formModalLastFocus.focus === "function") {
      state.formModalLastFocus.focus();
    }
    state.formModalLastFocus = null;
  }

  // Provider preset templates for the Add Provider modal.
  const PROVIDER_PRESETS = [
    { name: "openai", base_url: "https://api.openai.com", format: "chat_completions", label: "OpenAI", env_var: "OPENAI_API_KEY", priority: 10 },
    { name: "anthropic", base_url: "https://api.anthropic.com", format: "anthropic_messages", label: "Anthropic", env_var: "ANTHROPIC_API_KEY", priority: 10 },
    { name: "google", base_url: "https://generativelanguage.googleapis.com", format: "google_generate", label: "Gemini (Google AI)", env_var: "GEMINI_API_KEY", priority: 8 },
    { name: "deepseek", base_url: "https://api.deepseek.com", format: "chat_completions", label: "DeepSeek", env_var: "DEEPSEEK_API_KEY", priority: 8 },
    { name: "groq", base_url: "https://api.groq.com/openai", format: "chat_completions", label: "Groq", env_var: "GROQ_API_KEY", priority: 7 },
    { name: "openrouter", base_url: "https://openrouter.ai/api", format: "chat_completions", label: "OpenRouter", env_var: "OPENROUTER_API_KEY", priority: 6 },
    { name: "xai", base_url: "https://api.x.ai", format: "chat_completions", label: "xAI", env_var: "XAI_API_KEY", priority: 7 },
    { name: "mistral", base_url: "https://api.mistral.ai", format: "chat_completions", label: "Mistral", env_var: "MISTRAL_API_KEY", priority: 7 },
    { name: "siliconflow", base_url: "https://api.siliconflow.cn", format: "chat_completions", label: "SiliconFlow", env_var: "SILICONFLOW_API_KEY", priority: 6 },
    { name: "moonshot", base_url: "https://api.moonshot.cn", format: "chat_completions", label: "Moonshot", env_var: "MOONSHOT_API_KEY", priority: 6 },
    { name: "together", base_url: "https://api.together.xyz", format: "chat_completions", label: "Together", env_var: "TOGETHER_AI_API_KEY", priority: 6 },
  ];

  function addProviderModalBody() {
    const presetsHtml = PROVIDER_PRESETS.map((p) =>
      `<button type="button" class="provider-preset-chip" data-preset='${JSON.stringify(p)}' title="Fill from ${escapeHtml(p.label)} preset">${escapeHtml(p.label)}</button>`
    ).join("");
    return `
      <form id="addProviderModalForm" class="provider-create-form">
        <div class="provider-preset-section">
          <span class="provider-preset-label">Quick fill:</span>
          <div class="provider-preset-chips">${presetsHtml}</div>
          <button type="button" class="provider-preset-chip" id="addProviderPasteBtn" title="Read clipboard and auto-fill URL & key">📋 Paste & Auto-fill</button>
        </div>
        <label class="field form-field-inline">
          <span>Provider name</span>
          <input class="control" name="name" required placeholder="my-provider" autocomplete="off" />
        </label>
        <div class="form-row-2 provider-main-fields">
          <label class="field form-field-inline">
            <span>Base URL</span>
            <input class="control" name="base_url" required placeholder="https://api.example.com/v1" autocomplete="off" />
          </label>
          <label class="field form-field-inline">
            <span>API key</span>
            <input class="control" name="key" type="password" required placeholder="sk-..." autocomplete="off" />
          </label>
        </div>
        <label class="field form-field-inline">
          <span>${escapeHtml(t("form.site_url"))}<span class="help-tip" data-tip="${escapeHtml(t("form.site_url_tip"))}">?</span></span>
          <input class="control" name="site_url" type="url" placeholder="https://provider.example.com" autocomplete="off" />
        </label>
        <div class="form-row-2">
          <label class="field form-field-inline">
            <span>Upstream format</span>
            <select class="control" name="format">
              <option value="auto">Auto detect</option>
              <option value="chat_completions" selected>Chat Completions</option>
              <option value="responses">Responses</option>
              <option value="anthropic_messages">Anthropic Messages</option>
              <option value="google_generate">Google Gemini (generateContent)</option>
            </select>
          </label>
          <label class="field form-field-inline">
            <span>Priority <small class="muted">(auto: place first)</small></span>
            <input class="control" name="priority" type="number" value="0" />
          </label>
        </div>
        <details>
          <summary>Advanced options</summary>
          <div class="form-field-inline" style="margin-top:10px;display:grid;gap:10px">
            <label class="field form-field-inline">
              <span>Provider proxy <small class="muted">(optional)</small></span>
              ${proxyControlInput("proxy", "", "http://host:port · socks5://host:port · host:port", "autocomplete=\"off\"")}
            </label>
            <label class="field form-field-inline">
              <span>Initial key proxy <small class="muted">(optional)</small></span>
              ${proxyControlInput("key_proxy", "", "http://host:port · socks5://host:port · host:port", "autocomplete=\"off\"")}
            </label>
          </div>
        </details>
        <div class="form-actions">
          <button class="button secondary" type="button" id="addProviderModalCancel">Cancel</button>
          <button class="button primary" type="submit">Add Provider</button>
        </div>
      </form>
    `;
  }

  function openAddProviderModal() {
    openFormModal({
      title: t("form.add_provider_title"),
      subtitle: t("form.add_provider_sub"),
      bodyHtml: addProviderModalBody(),
    });
    const form = document.getElementById("addProviderModalForm");
    if (form) {
      // --- Clipboard paste detection ---
      // Detect URL and API key from pasted text, including JSON config snippets.
      function detectProviderFields(text) {
        const result = { base_url: null, key: null, name: null };
        if (!text) return result;

        // 1. JSON field extraction — handles partial JSON config snippets like:
        //    "base_url": "https://...",  "keys": ["sk-..."]
        const baseUrlJson = text.match(/"base_url"\s*:\s*"([^"]+)"/i);
        if (baseUrlJson) result.base_url = baseUrlJson[1].replace(/\/+$/, "");

        // "keys": ["...", ...]  or  "keys": "..."
        const keysJson = text.match(/"keys"\s*:\s*\[?\s*"([^"]+)"/i);
        if (keysJson) result.key = keysJson[1];

        // "key": "..."
        if (!result.key) {
          const keyJson = text.match(/"key"\s*:\s*"([^"]+)"/i);
          if (keyJson) result.key = keyJson[1];
        }

        // "name": "..."
        const nameJson = text.match(/"name"\s*:\s*"([^"]+)"/i);
        if (nameJson) result.name = nameJson[1];

        // 2. Try full JSON parsing for nested provider configs
        //    {"providers": {"myprov": {"base_url": ..., "keys": [...]}}}
        if (!result.base_url && !result.key) {
          try {
            let jsonStr = text.trim();
            if (!jsonStr.startsWith("{") && /"\w+"\s*:/.test(jsonStr)) {
              jsonStr = "{" + jsonStr + "}";
            }
            jsonStr = jsonStr.replace(/,\s*([}\]])/g, "$1");
            const parsed = JSON.parse(jsonStr);
            if (parsed && typeof parsed === "object" && parsed.providers) {
              for (const [pname, cfg] of Object.entries(parsed.providers)) {
                if (cfg && cfg.base_url) {
                  result.base_url = String(cfg.base_url).replace(/\/+$/, "");
                  if (!result.name) result.name = pname;
                }
                if (cfg && Array.isArray(cfg.keys) && cfg.keys.length > 0) {
                  const k = cfg.keys[0];
                  result.key = typeof k === "object" ? (k.key || "") : String(k);
                }
                break;
              }
            }
          } catch (_e) { /* not valid JSON, fall through */ }
        }

        // 3. Regex fallback for plain text (non-JSON)
        // URL: https://... or http://...  (stop at quotes, whitespace, brackets)
        if (!result.base_url) {
          const urlMatch = text.match(/https?:\/\/[^\s"'<>},\])]+/i);
          if (urlMatch) result.base_url = urlMatch[0].replace(/\/+$/, "");
        }

        if (!result.key) {
          // a) Quoted string with known key prefix (handles base64 chars: +, /, =)
          const quotedKey = text.match(/"((?:sk-|key-|pk-|rqsty-|rk-|cos-|tencent-|AKID)[^"]{16,})"/i);
          if (quotedKey && quotedKey[1] !== result.base_url) {
            result.key = quotedKey[1];
          }
          // b) Any long quoted string that is not a URL (32+ chars, base64-safe charset)
          if (!result.key) {
            const quotedAny = text.match(/"([a-zA-Z0-9+\/_=+-]{32,})"/);
            if (quotedAny && quotedAny[1] !== result.base_url) {
              result.key = quotedAny[1];
            }
          }
          // c) Unquoted token with known prefix (base64-safe charset)
          if (!result.key) {
            const prefixes = ["sk-", "key-", "pk-", "rqsty-", "rk-", "cos-", "tencent-", "AKID"];
            for (const prefix of prefixes) {
              const escaped = prefix.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
              const re = new RegExp("(" + escaped + "[a-zA-Z0-9+\/_=+-]{16,})");
              const m = text.match(re);
              if (m && m[1] && m[1] !== result.base_url) {
                result.key = m[1];
                break;
              }
            }
          }
        }

        return result;
      }

      function autoFillFromText(text, overwrite) {
        if (!text) return false;
        const detected = detectProviderFields(text);
        let filled = false;
        if (detected.base_url) {
          const urlField = form.querySelector('[name="base_url"]');
          if (urlField && (overwrite || !urlField.value.trim())) {
            urlField.value = detected.base_url;
            filled = true;
          }
        }
        if (detected.key) {
          const keyField = form.querySelector('[name="key"]');
          if (keyField && (overwrite || !keyField.value.trim())) {
            keyField.value = detected.key;
            filled = true;
          }
        }
        if (detected.name) {
          const nameField = form.querySelector('[name="name"]');
          if (nameField && (overwrite || !nameField.value.trim())) {
            nameField.value = detected.name;
            filled = true;
          }
        }
        return filled;
      }

      // Listen for paste events on the entire form
      form.addEventListener("paste", (event) => {
        const pastedText = event.clipboardData?.getData("text") || "";
        if (!pastedText) return;
        const detected = detectProviderFields(pastedText);
        // Only auto-fill if we detected something AND the paste target
        // is one of the relevant fields (base_url or key)
        const target = event.target;
        const targetName = target?.name || "";
        if (!detected.base_url && !detected.key) return;
        // If pasting into base_url field and we also detected a key, fill key
        if (targetName === "base_url" && detected.key) {
          const keyField = form.querySelector('[name="key"]');
          if (keyField && !keyField.value.trim()) {
            keyField.value = detected.key;
            setNotice("Auto-filled API key from pasted content", "ok");
          }
        }
        // If pasting into key field and we also detected a URL, fill URL
        if (targetName === "key" && detected.base_url) {
          const urlField = form.querySelector('[name="base_url"]');
          if (urlField && !urlField.value.trim()) {
            urlField.value = detected.base_url;
            setNotice("Auto-filled Base URL from pasted content", "ok");
          }
        }
        // If pasting into name field or elsewhere, fill both
        if (targetName === "name" || targetName === "" || targetName === "priority") {
          event.preventDefault();
          autoFillFromText(pastedText);
          if (detected.base_url || detected.key) {
            setNotice("Auto-filled from clipboard content", "ok");
          }
        }
      });

      // Add a "Paste & Auto-fill" button handler
      const pasteBtn = document.getElementById("addProviderPasteBtn");
      if (pasteBtn) {
        pasteBtn.addEventListener("click", async () => {
          try {
            const text = await navigator.clipboard.readText();
            if (text) {
              const filled = autoFillFromText(text, true);
              setNotice(filled ? "Auto-filled from clipboard" : "No URL or API key found in clipboard", filled ? "ok" : "");
            } else {
              setNotice("Clipboard is empty");
            }
          } catch (_e) {
            setNotice("Clipboard access denied. Try pasting into a field instead.");
          }
        });
      }

      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const data = new FormData(form);
        const format = String(data.get("format") || "chat_completions");
        const proxy = String(data.get("proxy") || "").trim();
        const key = String(data.get("key") || "").trim();
        const keyProxy = String(data.get("key_proxy") || "").trim();
        const siteUrl = String(data.get("site_url") || "").trim();
        const priority = Number(data.get("priority") || 0);
        const payload = {
          name: String(data.get("name") || "").trim(),
          base_url: String(data.get("base_url") || "").trim(),
          keys: [keyProxy ? { key, proxy: keyProxy } : key],
        };
        if (siteUrl) payload.site_url = siteUrl;
        // Only send priority if user explicitly set a non-zero value.
        // When omitted, the backend auto-assigns the highest priority.
        if (priority !== 0) payload.priority = priority;
        if (proxy) payload.proxy = proxy;
        if (format !== "auto") {
          payload.formats = {
            chat_completions: { enabled: format === "chat_completions", path: "/v1/chat/completions" },
            responses: { enabled: format === "responses", path: "/v1/responses" },
            anthropic_messages: { enabled: format === "anthropic_messages", path: "/v1/messages" },
            google_generate: { enabled: format === "google_generate", path: "/v1beta/models/{model}:generateContent" },
          };
        }
        const saved = await runConfigMutation(form, async () => {
          const result = await apiPost("/-/admin/providers", payload);
          setNotice(t("notice.provider_added", { name: payload.name }), "ok");
          return result;
        }, {
          resourceKey: `provider:${payload.name}`,
          apply: (config) => appendPendingProvider(config, payload),
          drawer: false,
        });
        if (saved) closeFormModal();
      });
    }
    const cancel = document.getElementById("addProviderModalCancel");
    if (cancel) cancel.addEventListener("click", closeFormModal);
    // Bind preset chips: fill form fields from the selected preset.
    document.querySelectorAll(".provider-preset-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        try {
          const preset = JSON.parse(chip.getAttribute("data-preset") || "{}");
          const nameField = form.querySelector('[name="name"]');
          const urlField = form.querySelector('[name="base_url"]');
          const formatField = form.querySelector('[name="format"]');
          const priorityField = form.querySelector('[name="priority"]');
          if (preset.name && nameField) nameField.value = preset.name;
          if (preset.base_url && urlField) urlField.value = preset.base_url;
          if (preset.format && formatField) formatField.value = preset.format;
          if (preset.priority != null && priorityField) priorityField.value = preset.priority;
        } catch (_e) { /* ignore */ }
      });
    });
  }

  function collectModelNames(status, config) {
    const names = new Set();
    // PRIORITIZE names that actually appear as pill labels: per-provider
    // canonical_map and models come first so they survive the slice(0,N) used
    // when building the pricing request URL.
    const caps = status?.models?.providers || {};
    Object.values(caps).forEach((entry) => {
      if (!entry || typeof entry !== "object") return;
      (entry.models || []).forEach((m) => m && names.add(String(m)));
      Object.entries(entry.canonical_map || {}).forEach(([k, v]) => {
        if (k) names.add(String(k));
        if (v) names.add(String(v));
      });
    });
    // Manually configured maps.
    const maps = config?.models?.provider_model_map || {};
    Object.values(maps).forEach((map) => {
      if (map && typeof map === "object") {
        Object.entries(map).forEach(([k, v]) => {
          if (k) names.add(String(k));
          if (v) names.add(String(v));
        });
      }
    });
    (config?.models?.routes && Object.keys(config.models.routes) || []).forEach((m) => m && names.add(String(m)));
    // Union ids (may carry vendor prefixes); appended last so they only fill
    // remaining URL budget after the display labels are covered.
    (status?.models?.union_model_ids || []).forEach((m) => m && names.add(String(m)));
    return Array.from(names).filter(Boolean).sort();
  }

  // Render a small info icon with a hover tooltip showing input/output price
  // per 1M tokens for a model. Returns empty string when no pricing data is
  // available, so the UI stays clean. Data comes from state.data.pricing, which
  // is a batch read-only lookup against the local AA cache (no network).
  function lookupPricing(modelName) {
    const pricing = state.data.pricing || {};
    if (!modelName) return null;
    // Direct hit on the display label (most cases).
    let entry = pricing[modelName];
    if (entry && entry.available) return entry;
    // Try lowercased label.
    entry = pricing[String(modelName).toLowerCase()];
    if (entry && entry.available) return entry;
    // Union ids sometimes carry vendor prefixes (e.g. "Pro/Qwen/Qwen3-32B").
    // The display label is usually the last path segment ("Qwen3-32B"); try
    // that, then the AA slug form ("qwen3-32b").
    const parts = String(modelName).split(/[/\s]+/);
    if (parts.length > 1) {
      const last = parts[parts.length - 1];
      entry = pricing[last];
      if (entry && entry.available) return entry;
      entry = pricing[last.toLowerCase()];
      if (entry && entry.available) return entry;
    }
    // Normalized form: lowercase, separators -> dash.
    const norm = String(modelName).toLowerCase().replace(/[.\s/]/g, "-").replace(/[^a-z0-9-]/g, "");
    entry = pricing[norm];
    if (entry && entry.available) return entry;
    return null;
  }

  function modelPriceTooltip(modelName) {
    const entry = lookupPricing(modelName);
    if (!entry) return "";
    const input = entry.input;
    const output = entry.output;
    const cacheRead = entry.cache_read_per_million ?? entry.cache_hit;
    const cacheWrite = entry.cache_write_per_million;
    const lines = [
      `${t("pricing.input")} ${fmtCost(input)}/M`,
      `${t("pricing.output")} ${fmtCost(output)}/M`,
    ];
    if (cacheRead !== null && cacheRead !== undefined && cacheRead !== "") {
      lines.push(`${t("pricing.cache_read")} ${fmtCost(cacheRead)}/M`);
    }
    if (cacheWrite !== null && cacheWrite !== undefined && cacheWrite !== "") {
      lines.push(`${t("pricing.cache_write")} ${fmtCost(cacheWrite)}/M`);
    } else if (entry.cache_write_estimated && input !== null && input !== undefined && input !== "") {
      lines.push(`${t("pricing.cache_write_estimated")} ${fmtCost(input)}/M`);
    }
    if (entry.blended_per_million !== null && entry.blended_per_million !== undefined) {
      lines.push(`${t("pricing.blended")} ${fmtCost(entry.blended_per_million)}/M`);
    }
    const tip = lines.join(" · ");
    return `<span class="model-price-tip" data-tip="${escapeHtml(tip)}" tabindex="0" aria-label="${escapeHtml(t("misc.pricing_for", { model: modelName }))}">${iconSvg("info")}</span>`;
  }

  async function refreshModelPricing() {
    const sequence = ++pricingFetchSequence;
    const response = await apiGet("/-/admin/model-pricing");
    if (sequence !== pricingFetchSequence) return;
    const merged = response?.pricing || {};
    const nextSignature = runtimeSignature(merged);
    const previousSignature = runtimeSignature(state.data.pricing || {});
    state.data.pricing = merged;
    if (nextSignature !== previousSignature) {
      try { renderAll(); } catch (_e) { /* enrichment must not interrupt the dashboard */ }
    }
  }

  function ensureModelPricingLoaded() {
    const pricingExpired = !_lastPricingFetchedAt || Date.now() - _lastPricingFetchedAt >= MODEL_PRICING_REFRESH_MS;
    if (!pricingExpired || _pricingFetchInFlight) return;
    _lastPricingFetchedAt = Date.now();
    _pricingFetchInFlight = true;
    refreshModelPricing()
      .catch(() => {
        // A failed enrichment request must be retryable on the next refresh;
        // preserve the last known prices while doing so.
        _lastPricingFetchedAt = 0;
      })
      .finally(() => { _pricingFetchInFlight = false; });
  }

  let _conversionDiagRecordsInFlight = false;
  async function ensureConversionDiagRecords({ force = false } = {}) {
    if (!state.adminKey) return;
    if (!force && (state.data.conversionDiagRecords || _conversionDiagRecordsInFlight)) return;
    _conversionDiagRecordsInFlight = true;
    try {
      const payload = await apiGet("/-/admin/conversion-diagnostics/records?limit=20", { cache: true });
      state.data.conversionDiagRecords = payload;
      renderConversionDiagRecords();
    } catch (_err) {
      // Best-effort diagnostics list; summary status stays visible.
    } finally {
      _conversionDiagRecordsInFlight = false;
    }
  }

  let _staticRefreshInFlight = false;
  let _staticRefreshWanted = false;

  async function refreshStaticAdminData({ preserveNotice = true, domains = null } = {}) {
    if (!state.adminKey || document.hidden) return false;
    if (_staticRefreshInFlight) {
      _staticRefreshWanted = true;
      return false;
    }
    _staticRefreshInFlight = true;
    const includesConfig = !domains || domains.includes("config");
    if (includesConfig && !state.data.config) state.staticDataState = "loading";
    const refreshSnapshot = configRefreshCoordinator.snapshot();
    const protectedAtStart = hasProtectedConfigInteraction();
    try {
      const entries = [
        ["status", () => apiGet("/-/admin/status")],
        ["models", () => apiGet("/-/admin/models/capabilities", { cache: true })],
        ["routing", () => apiGet("/-/admin/routing", { cache: true })],
        ["config", () => apiGet("/-/admin/config", { cache: true })],
        ["overlay", () => apiGet("/-/admin/config/overlay", { cache: true })],
        ["audit", () => apiGet("/-/admin/audit?limit=12", { cache: true })],
        ["conversionDiagnostics", () => apiGet("/-/admin/conversion-diagnostics")],
        ["conversionDiagRecords", () => apiGet("/-/admin/conversion-diagnostics/records?limit=20", { cache: true })],
      ];
      const includeDiagRecords = Array.isArray(domains)
        ? domains.includes("conversionDiagRecords")
        : state.view === "config" && state.configTab === "advanced";
      const selectedEntries = (domains ? entries.filter(([name]) => domains.includes(name)) : entries)
        .filter(([name]) => (name !== "conversionDiagRecords" || includeDiagRecords))
        .filter(([name]) => !(protectedAtStart && STATIC_CONFIG_DOMAINS.has(name)));
      if (!selectedEntries.length) {
        setConnection(true, `Updated ${new Date().toLocaleTimeString()}`);
        return false;
      }
      const settled = await Promise.allSettled(selectedEntries.map(([, load]) => load()));
      const result = {};
      settled.forEach((entry, index) => {
        if (entry.status === "fulfilled") result[selectedEntries[index][0]] = entry.value;
      });
      const allowConfigApply = !configRefreshCoordinator.shouldDefer(
        refreshSnapshot,
        hasProtectedConfigInteraction(),
      );
      if (result.status !== undefined) applyStatusPayload(result.status);
      if (result.models !== undefined) {
        acceptModelCapabilities(result.models);
      }
      if (allowConfigApply && result.routing !== undefined) state.data.routing = result.routing;
      if (allowConfigApply && result.config !== undefined) acceptConfirmedConfig(result.config);
      else if (includesConfig && !state.data.config) state.staticDataState = "error";
      if (allowConfigApply && result.overlay !== undefined) state.data.overlay = result.overlay;
      if (result.audit !== undefined) state.data.audit = result.audit;
      if (result.conversionDiagnostics !== undefined) state.data.conversionDiagnostics = result.conversionDiagnostics;
      if (result.conversionDiagRecords !== undefined) state.data.conversionDiagRecords = result.conversionDiagRecords;
      state.data.version = Number(state.data.version || 0) + 1;
      if (allowConfigApply) {
        state.forceConfigRender = true;
        state.forcePolicyRender = true;
        state.forceFailurePoliciesRender = true;
        state.forceModelRoutesRender = true;
        state.forceProvidersRender = true;
        state.forceModelCapsRender = true;
      }
      const canRenderConfigViews = allowConfigApply && !hasProtectedConfigInteraction();
      if (canRenderConfigViews && (["providers", "policy", "config"].includes(state.view) || state.providerDrawerName)) {
        renderAll();
        if (state.providerDrawerName) renderProviderDrawer({ force: true });
      } else if (
        state.providerDrawerName
        && (result.models !== undefined || result.status !== undefined)
        && !shouldPreserveContainer("#providerDrawer")
      ) {
        renderProviderDrawer();
      }
      if (!preserveNotice) setNotice("");
      setConnection(true, `Updated ${new Date().toLocaleTimeString()}`);
      _maybeScheduleCapabilityFollowUp();
      return true;
    } catch (err) {
      if (!state.data.config) state.staticDataState = "error";
      setConnection(false, t("conn.connection_error"));
      return false;
    } finally {
      _staticRefreshInFlight = false;
      if (_staticRefreshWanted) {
        _staticRefreshWanted = false;
        Promise.resolve().then(() => refreshStaticAdminData({ preserveNotice: true }));
      }
    }
  }

  let _runtimeRefreshInFlight = false;
  let _runtimeRefreshWanted = false;
  let _runtimeRefreshWantedForceViewData = false;
  let _runtimeRefreshGeneration = 0;
  let _runtimeViewAbortController = null;
  let _requestPageNavigation = null;
  let _lastMetricsFullAt = 0;
  const RUNTIME_VIEW_REFRESH_MS = 15000;
  const _lastRuntimeViewRefreshAt = { overview: 0, requests: 0 };

  function mergeProviderActivitySnapshot(incomingActivity) {
    const incoming = incomingActivity?.providers || incomingActivity || {};
    const prev = state.data.providerActivity || {};
    const drawerName = state.providerDrawerName;
    if (!drawerName || !prev[drawerName]) return incoming;
    const prevEntry = prev[drawerName];
    const nextEntry = incoming[drawerName];
    if (!nextEntry || typeof nextEntry !== "object") return incoming;
    const mergedEntry = { ...nextEntry };
    if (!Array.isArray(nextEntry.events) && Array.isArray(prevEntry.events)) {
      mergedEntry.events = prevEntry.events;
    }
    if (Array.isArray(prevEntry.probeEvents)) {
      const incomingProbes = Array.isArray(nextEntry.probeEvents) ? nextEntry.probeEvents : [];
      if (prevEntry.probeEvents.length > incomingProbes.length) {
        mergedEntry.probeEvents = prevEntry.probeEvents;
      }
    }
    return { ...incoming, [drawerName]: mergedEntry };
  }

  function applyRuntimeCore(result) {
    const signature = runtimeSignature({
      metrics: result.metrics,
      providerActivity: result.providerActivity,
      healthScores: result.healthScores,
      routerSnapshot: result.routerSnapshot,
    });
    if (signature && signature === _lastRuntimeCoreSignature) return false;
    _lastRuntimeCoreSignature = signature;
    if (result.metrics !== undefined) state.data.metrics = result.metrics;
    if (result.providerActivity !== undefined) {
      state.data.providerActivity = mergeProviderActivitySnapshot(result.providerActivity);
    }
    if (result.healthScores !== undefined) state.data.healthScores = result.healthScores;
    if (result.routerSnapshot?.providers) {
      state.data.status = { ...(state.data.status || {}), router: result.routerSnapshot };
    }
    state.data.runtimeVersion = Number(state.data.runtimeVersion || 0) + 1;
    return true;
  }

  function applyRuntimeViewData(result, view) {
    // An unchanged response is still fresh. A partial response only
    // advances the clock for the resource that actually succeeded.
    const now = Date.now();
    if (result.metricsFull !== undefined) _lastMetricsFullAt = now;
    if (result.timeseries !== undefined) _lastRuntimeViewRefreshAt.overview = now;
    if (result.requests !== undefined) _lastRuntimeViewRefreshAt.requests = now;
    const signature = runtimeSignature({ view, ...result });
    if (signature && signature === _lastRuntimeViewSignature) return false;
    _lastRuntimeViewSignature = signature;
    if (result.metricsFull !== undefined) state.data.metricsFull = result.metricsFull;
    if (result.timeseries !== undefined) state.data.timeseries = result.timeseries;
    if (result.requests !== undefined) state.data.requests = result.requests;
    state.data.runtimeVersion = Number(state.data.runtimeVersion || 0) + 1;
    return true;
  }

  async function refreshRuntimeData({ forceViewData = false } = {}) {
    if (!state.adminKey || document.hidden) return;
    if (_runtimeRefreshInFlight) {
      _runtimeRefreshWanted = true;
      _runtimeRefreshWantedForceViewData ||= forceViewData;
      return;
    }
    _runtimeRefreshInFlight = true;
    const generation = ++_runtimeRefreshGeneration;
    const requestedView = state.view || "overview";
    const requestedRequestPage = requestedView === "requests" ? Math.max(0, Number(state.requestsPage) || 0) : null;
    let viewController = null;
    try {
      const coreEntries = [
        ["metrics", apiGet("/-/admin/metrics")],
        ["providerActivity", apiGet(`/-/admin/provider-activity?limit=60&include_events=${requestedView === "providers" ? "1" : "0"}`, { cache: true })],
        ["healthScores", apiGet("/-/admin/health/scores")],
        ["routerSnapshot", apiGet("/-/admin/router/snapshot")],
      ];
      _runtimeViewAbortController?.abort();
      viewController = new AbortController();
      _runtimeViewAbortController = viewController;
      const viewEntries = [];
      const now = Date.now();
      const viewRefreshDue =
        forceViewData ||
        now - Number(_lastRuntimeViewRefreshAt[requestedView] || 0) >= RUNTIME_VIEW_REFRESH_MS;
      if (requestedView === "overview") {
        const forceTimeseriesFetch = Boolean(state.forceTimeseriesFetch);
        if (viewRefreshDue || forceTimeseriesFetch) {
          viewEntries.push(["timeseries", apiGet(timeseriesPath(), { signal: viewController.signal })]);
          state.forceTimeseriesFetch = false;
        }
        const recentRingStale = now - _lastMetricsFullAt >= 30000;
        if (forceViewData || !state.data.metricsFull || recentRingStale) {
          viewEntries.push(["metricsFull", apiGet("/-/admin/metrics/full", { signal: viewController.signal })]);
        }
      } else if (requestedView === "requests") {
        const forceRequestsFetch = Boolean(state.forceRequestsFetch);
        if (viewRefreshDue || forceRequestsFetch) {
          viewEntries.push(["requests", apiGet(requestsPath(), { signal: viewController.signal })]);
          state.forceRequestsFetch = false;
        }
      }

      const toResult = (entries, settled) => {
        const result = {};
        settled.forEach((entry, index) => {
          if (entry.status === "fulfilled") result[entries[index][0]] = entry.value;
        });
        return result;
      };
      const viewPromise = Promise.allSettled(viewEntries.map(([, promise]) => promise));
      const coreSettled = await Promise.allSettled(coreEntries.map(([, promise]) => promise));
      if (generation !== _runtimeRefreshGeneration || requestedView !== state.view) return;

      const coreResult = toResult(coreEntries, coreSettled);
      const coreChanged = applyRuntimeCore(coreResult);
      const metricsVersion = coreResult.metrics?.models_version;
      if (metricsVersion !== undefined && metricsVersion !== _lastModelsVersion) {
        const firstSync = _lastModelsVersion === null;
        _lastModelsVersion = metricsVersion;
        if (!firstSync) refreshCapabilitiesOnly();
      }
      // The core and view requests are independent. If the view payload is
      // already fresh, render the core change immediately; otherwise the view
      // result below gets one consolidated render after it arrives.
      if (coreChanged && !viewEntries.length) renderAll();
      setConnection(true, `Updated ${new Date().toLocaleTimeString()}`);

      const viewSettled = await viewPromise;
      if (generation !== _runtimeRefreshGeneration || requestedView !== state.view) return;
      const viewResult = toResult(viewEntries, viewSettled);
      const requestsPayload = requestedView === "requests" ? viewResult.requests : undefined;
      const requestNavigationPending = requestedView === "requests" && _requestPageNavigation?.to === requestedRequestPage;
      const requestViewEntryIndex = viewEntries.findIndex(([key]) => key === "requests");
      const requestViewWasRequested = requestViewEntryIndex >= 0;
      const requestViewSettled = requestViewWasRequested ? viewSettled[requestViewEntryIndex] : null;
      const requestViewAborted = requestViewSettled?.status === "rejected" && requestViewSettled.reason?.name === "AbortError";
      const requestViewRejected = requestViewSettled?.status === "rejected";
      const requestViewMatches = requestedView !== "requests" || (
        Number(state.requestsPage) === requestedRequestPage &&
        (requestNavigationPending
          ? requestNavigationPayloadMatchesPage(requestsPayload, requestedRequestPage, REQUEST_PAGE_SIZE)
          : requestPayloadMatchesPage(requestsPayload, requestedRequestPage, REQUEST_PAGE_SIZE))
      );
      if (!requestViewMatches) {
        _runtimeRefreshWanted = true;
        _runtimeRefreshWantedForceViewData = true;
      }
      const viewChanged = requestViewMatches && Object.keys(viewResult).length
        ? applyRuntimeViewData(viewResult, requestedView)
        : false;
      if (requestNavigationPending) {
        if (requestNavigationPayloadMatchesPage(requestsPayload, requestedRequestPage, REQUEST_PAGE_SIZE) && requestViewMatches) {
          _requestPageNavigation = null;
        } else if (!requestViewRejected || requestViewAborted) {
          // An aborted or omitted view request is inconclusive. Keep the page
          // the user selected and force a trailing fetch instead of rolling it
          // back to stale data from the previous page.
          _runtimeRefreshWanted = true;
          _runtimeRefreshWantedForceViewData = true;
        } else {
          // A non-abort request error is a genuine navigation failure. Restore
          // the last committed page so the rows and page indicator stay aligned.
          state.requestsPage = _requestPageNavigation.from;
          _requestPageNavigation = null;
          renderAll();
        }
      }
      if (viewChanged || (coreChanged && viewEntries.length && requestViewMatches)) renderAll();
    } catch (err) {
      setConnection(false, t("conn.connection_error"));
    } finally {
      if (_runtimeViewAbortController === viewController) _runtimeViewAbortController = null;
      if (generation === _runtimeRefreshGeneration) _runtimeRefreshInFlight = false;
      if (_runtimeRefreshWanted && !_runtimeRefreshInFlight) {
        const trailingForceViewData = _runtimeRefreshWantedForceViewData;
        _runtimeRefreshWanted = false;
        _runtimeRefreshWantedForceViewData = false;
        Promise.resolve().then(() => refreshRuntimeData({ forceViewData: trailingForceViewData }));
      }
    }
  }

  async function refreshAll({ quiet = false, preserveNotice = false, staticData = false } = {}) {
    if (!state.adminKey) {
      setConnection(false, t("conn.admin_required"));
      showLogin(quiet ? "" : "Admin key is required to load console data.");
      return;
    }
    // Re-entrancy guard: a refresh in flight absorbs subsequent calls instead
    // of starting parallel fetch+render passes. Without this, a tab-switch burst
    // (which calls refreshAll) layered onto the 5s timer piled up multiple
    // concurrent full-data fetches and renderAll passes, each of which is sync
    // on the main thread, producing multi-second freezes.
    if (_refreshInFlight) {
      // Remember that another refresh is wanted (e.g. user switched tab while we
      // were fetching); we will run one more after the current finishes.
      _refreshWanted = true;
      const previous = _refreshWantedArgs;
      _refreshWantedArgs = mergeRefreshArgs(previous, { quiet, preserveNotice, staticData });
      return;
    }
    _refreshInFlight = true;
    try {

    try {
      setConnection(null, t("conn.reconnecting"));
      // Polling cost is dominated by the metrics payload when recent_requests
      // is large (hundreds of KB carrying the full per-attempt chain). To keep
      // the 5s background poll cheap on every view:
      //   - /-/admin/metrics returns the lightweight snapshot (counters +
      //     failure_summary + active, no recent_requests).
      //   - /-/admin/provider-activity returns the pre-aggregated per-provider
      //     stats so the client no longer rescans recent_requests per provider.
      //   - /-/admin/metrics/full (the heavy recent_requests ring) is only
      //     pulled on the overview view, where recent failures need the raw
      //     attempts, mirroring the existing view-aware timeseries/requests rule.
      const view = state.view || "overview";
      const needTimeseries = !quiet || view === "overview" || state.forceTimeseriesFetch;
      const needRequests = !quiet || view === "requests" || state.forceRequestsFetch;
      // The full recent-request ring is large. Fetch it only on the overview
      // view on first load, manual refresh, or explicit invalidation.
      const needRecentRing = view === "overview" && (!quiet || !state.data.metricsFull || state.forceRequestsFetch);
      const needStaticAdminData = staticData || !quiet || !state.data.status || !state.data.config;
      if (needStaticAdminData && !state.data.config) state.staticDataState = "loading";
      state.forceTimeseriesFetch = false;
      state.forceRequestsFetch = false;

      const providerActivityPath = `/-/admin/provider-activity?limit=60&include_events=${view === "providers" ? "1" : "0"}`;
      const fetches = {
        metrics: apiGet("/-/admin/metrics"),
        providerActivity: apiGet(providerActivityPath, { cache: true }),
        healthScores: apiGet("/-/admin/health/scores"),
      };
      if (needStaticAdminData) {
        fetches.status = apiGet("/-/admin/status");
        fetches.models = apiGet("/-/admin/models/capabilities", { cache: true });
        fetches.routing = apiGet("/-/admin/routing", { cache: true });
        fetches.config = apiGet("/-/admin/config", { cache: true });
        fetches.overlay = apiGet("/-/admin/config/overlay", { cache: true });
        fetches.audit = apiGet("/-/admin/audit?limit=12", { cache: true });
        fetches.conversionDiagnostics = apiGet("/-/admin/conversion-diagnostics");
        if (view === "config" && state.configTab === "advanced") {
          fetches.conversionDiagRecords = apiGet("/-/admin/conversion-diagnostics/records?limit=20", { cache: true });
        }
      }
      if (needRecentRing) fetches.metricsFull = apiGet("/-/admin/metrics/full");
      if (needTimeseries) fetches.timeseries = apiGet(timeseriesPath());
      if (needRequests) fetches.requests = apiGet(requestsPath());

      const entries = Object.entries(fetches);
      const keys = entries.map(([k]) => k);
      const values = await Promise.all(entries.map(([, v]) => v));
      const result = {};
      keys.forEach((k, i) => { result[k] = values[i]; });

      if (result.metrics !== undefined) state.data.metrics = result.metrics;
      if (result.metricsFull !== undefined) {
        state.data.metricsFull = result.metricsFull;
        _lastMetricsFullAt = Date.now();
      }
      if (result.providerActivity !== undefined) {
        state.data.providerActivity = mergeProviderActivitySnapshot(result.providerActivity);
      }
      if (result.healthScores !== undefined) state.data.healthScores = result.healthScores;
      if (result.timeseries !== undefined) state.data.timeseries = result.timeseries;
      if (result.status !== undefined) applyStatusPayload(result.status);
      if (result.models !== undefined) {
        acceptModelCapabilities(result.models);
      }
      if (result.requests !== undefined) state.data.requests = result.requests;
      if (result.routing !== undefined) state.data.routing = result.routing;
      if (result.config !== undefined) acceptConfirmedConfig(result.config);
      if (result.overlay !== undefined) state.data.overlay = result.overlay;
      if (result.audit !== undefined) state.data.audit = result.audit;
      if (result.conversionDiagnostics !== undefined) state.data.conversionDiagnostics = result.conversionDiagnostics;
      if (result.conversionDiagRecords !== undefined) state.data.conversionDiagRecords = result.conversionDiagRecords;

      // Check models_version from the metrics or status payload. When the
      // backend bumps this counter, provider_model_capabilities changed
      // (e.g. background discovery finished for a provider). If we did NOT
      // already fetch capabilities in this cycle (needStaticAdminData was
      // false), fetch them now so the dashboard reflects the update without
      // a manual refresh.
      //
      // This is a lightweight conditional fetch: in steady state (no model
      // changes) the version stays the same and this is a no-op.
      const statusVersion = result.status?.models_version;
      const metricsVersion = result.metrics?.models_version ?? statusVersion;
      if (metricsVersion !== undefined && metricsVersion !== _lastModelsVersion) {
        const isFirstSync = _lastModelsVersion === null;
        _lastModelsVersion = metricsVersion;
        // On the very first sync we already fetched capabilities via
        // needStaticAdminData, so skip the extra fetch.
        if (!isFirstSync && !result.models) {
          try {
            const caps = await apiGet("/-/admin/models/capabilities", { cache: true });
            if (acceptModelCapabilities(caps)) {
              state.data.version = Number(state.data.version || 0) + 1;
            }
          } catch (_e) { /* best-effort; next poll will retry */ }
        }
      }
      // Bump the data version so derived caches (model capability memo, etc.)
      // invalidate together instead of deep-comparing payloads on each render.
      state.data.version = Number(state.data.version || 0) + 1;

      // Batch-fetch cached pricing only when the providers view is active.
      // This is read-only enrichment backed by a single local catalog request.
      if (view === "providers") {
        try {
          ensureModelPricingLoaded();
        } catch (e) {
          // Pricing is best-effort enrichment; never block the dashboard on it.
          state.data.pricing = state.data.pricing || {};
          _lastPricingFetchedAt = 0;
        }
      }

      renderAll();
      if (!preserveNotice) setNotice("");
      setConnection(true, `Updated ${new Date().toLocaleTimeString()}`);

      // If any provider's model capability is still "pending" (background
      // discovery in progress), schedule a follow-up staticData refresh so
      // the dashboard eventually picks up the resolved status without
      // requiring a manual page reload.
      _maybeScheduleCapabilityFollowUp();
    } catch (err) {
      if (!state.data.config) state.staticDataState = "error";
      setConnection(false, t("conn.connection_error"));
      if (isAuthError(err)) {
        clearStoredAdminKey();
        state.adminKey = "";
        showLogin(t("auth.invalid"));
      } else {
        setNotice(t("notice.refresh_failed", { error: err.message }));
      }
    } finally {
      // Release the re-entrancy lock and, if another refresh was requested
      // while this one ran (coalesced), run exactly one trailing refresh.
      _refreshInFlight = false;
      if (_refreshWanted) {
        const args = _refreshWantedArgs || {};
        _refreshWanted = false;
        _refreshWantedArgs = null;
        // Schedule off the current call stack so the lock is fully released first.
        Promise.resolve().then(() => refreshAll(args));
      }
    }
    } catch (_outerErr) {
      // Defensive: never leave the re-entrancy lock held.
      _refreshInFlight = false;
    }
  }

  function _hasPendingModelCapabilities() {
    const providers = state.data?.status?.models?.providers;
    if (!providers || typeof providers !== "object") return false;
    // "pending" = background discovery in progress.
    // "error" = last discovery failed; the queue will retry in ~2 min.
    // "stale" = config changed since last fetch; needs re-discovery.
    // All three states mean the data is not yet final and a follow-up
    // refresh should be scheduled so the dashboard eventually shows the
    // resolved status without a manual page reload.
    return Object.values(providers).some(
      (cap) => cap && typeof cap === "object" &&
        (cap.status === "pending" || cap.status === "error" || cap.status === "stale")
    );
  }

  function capabilityFollowUpDelayMs() {
    const providers = state.data?.status?.models?.providers || {};
    const statuses = Object.values(providers)
      .filter((cap) => cap && typeof cap === "object")
      .map((cap) => cap.status);
    if (statuses.includes("pending")) return 3000;
    if (statuses.includes("stale")) return 8000;
    if (statuses.includes("error")) return 120000;
    return 0;
  }

  async function refreshCapabilitiesOnly() {
    if (!state.adminKey || document.hidden) return false;
    try {
      const caps = await apiGet("/-/admin/models/capabilities", { cache: true });
      const changed = acceptModelCapabilities(caps);
      if (changed && state.view === "providers") {
        state.forceModelCapsRender = true;
        renderModelCapabilities();
        renderProviderDrawer();
      } else if (changed && state.providerDrawerName) {
        renderProviderDrawer();
      }
      _maybeScheduleCapabilityFollowUp();
      return true;
    } catch (_err) {
      _maybeScheduleCapabilityFollowUp();
      return false;
    }
  }

  function _maybeScheduleCapabilityFollowUp() {
    const delayMs = capabilityFollowUpDelayMs();
    if (!delayMs || document.hidden) {
      if (_capabilityFollowUpTimer) {
        clearTimeout(_capabilityFollowUpTimer);
        _capabilityFollowUpTimer = null;
      }
      return;
    }
    if (_capabilityFollowUpTimer) return;
    _capabilityFollowUpTimer = setTimeout(() => {
      _capabilityFollowUpTimer = null;
      refreshCapabilitiesOnly();
    }, delayMs);
  }

  async function refreshProviderConfigView({ preserveNotice = true } = {}) {
    if (!state.adminKey) return false;
    try {
      const [status, config] = await Promise.all([
        apiGet("/-/admin/status"),
        apiGet("/-/admin/config"),
      ]);
      applyStatusPayload(status);
      acceptConfirmedConfig(config);
      state.data.version = Number(state.data.version || 0) + 1;
      state.forceConfigRender = true;
      state.forceProvidersRender = true;
      state.forceModelCapsRender = true;
      renderAll();
      renderProviderDrawer({ force: true });
      if (!preserveNotice) setNotice("");
      setConnection(true, `Updated ${new Date().toLocaleTimeString()}`);
      return true;
    } catch (err) {
      setConnection(false, t("conn.connection_error"));
      setNotice(t("notice.config_refresh_failed", { error: err.message }), "bad");
      return false;
    }
  }

  function currentTimeRange() {
    return timeRanges[state.timeRange] || timeRanges["30m"];
  }

  function timeseriesPath() {
    const range = currentTimeRange();
    return `/-/admin/metrics/timeseries?bucket_s=${range.bucket_s}&buckets=${range.buckets}`;
  }

  function requestsPath() {
    const params = new URLSearchParams();
    params.set("limit", String(REQUEST_PAGE_SIZE));
    params.set("offset", String(Math.max(0, state.requestsPage) * REQUEST_PAGE_SIZE));
    Object.entries(currentRequestFilters()).forEach(([key, value]) => {
      const v = String(value || "").trim();
      if (v) params.set(key, v);
    });
    return `/-/admin/requests?${params.toString()}`;
  }

  function currentRequestFilters() {
    return {
      model: el("filterModel")?.value,
      provider: el("filterProvider")?.value,
      status: state.requestFilters.status,
      error_type: el("filterErrorType")?.value,
      failure_reason: el("filterReason")?.value,
      http_status: el("filterHttpStatus")?.value,
      client_ip: el("filterClientIp")?.value,
      stream: el("filterStream")?.value,
      client_format: el("filterClientFormat")?.value,
      upstream_format: el("filterUpstreamFormat")?.value,
      cost_status: el("filterCostStatus")?.value,
    };
  }

  function activeRequestFilters() {
    const out = {};
    Object.entries(currentRequestFilters()).forEach(([key, value]) => {
      const text = String(value || "").trim();
      if (text) out[key] = text;
    });
    return out;
  }

  function isUserReadingTooltip() {
    try {
      const hovered = Array.from(document.querySelectorAll(":hover"));
      for (let el of hovered) {
        let current = el;
        while (current && current.nodeType === 1) {
          try {
            if (
              current.hasAttribute("title") ||
              current.hasAttribute("data-tip") ||
              current.classList.contains("tooltip") ||
              current.classList.contains("has-tooltip") ||
              current.hasAttribute("aria-label")
            ) {
              return true;
            }
          } catch (e) {}
          current = current.parentElement;
        }
      }
    } catch (_err) {}
    return false;
  }

  // True while the pointer rests over any open drawer. Poll-driven renderAll
  // passes are deferred in that state: every render pass is synchronous main
  // thread work, and running one under the cursor freezes hover/click
  // hit-testing for its whole duration — the "drawer close button sometimes
  // ignores the mouse" symptom. The skip self-heals: the next poll after the
  // pointer leaves renders from current state (force flags survive).
  function pointerOverOpenDrawer() {
    if (document.hidden) return false;
    return Boolean(
      document.querySelector(".drawer.is-open:hover, .mobile-settings-drawer.is-open:hover"),
    );
  }

  function renderAll({ force = false } = {}) {
    if (!force && pointerOverOpenDrawer()) {
      _deferredRenderAllPending = true;
      return;
    }
    _deferredRenderAllPending = false;
    const __t0 = performance.now();
    renderTimeRangeControl();
    const view = state.view || "overview";
    let __ta = __t0;
    const __mark = (label) => {
      const t = performance.now();
      window.__perfMark && window.__perfMark("renderAll." + label, t - __ta);
      __ta = t;
    };
    if (view === "overview") {
      renderOnboardingBanner(); __mark("onboarding");
      renderMetrics(); __mark("metrics");
      renderOverviewVisuals(); __mark("visuals");
      renderTrafficChart(); __mark("traffic");
      renderUsageChart(); __mark("usage");
      renderProviderHealth(); __mark("providerHealth");
      renderHealthOverview(); __mark("healthOverview");
      renderRecentFailures(); __mark("recentFailures");
    } else if (view === "requests") {
      renderRequestsTable(); __mark("requestsTable");
    } else if (view === "providers") {
      renderProvidersTable(); __mark("providersTable");
      renderModelCapabilities(); __mark("modelCapabilities");
    } else if (view === "policy") {
      renderPolicy(); __mark("policy");
    } else if (view === "config") {
      renderConfig(); __mark("config");
    } else if (view === "playground") {
      renderPlayground(); __mark("playground");
    } else if (view === "settings") {
      renderSettings(); __mark("settings");
    }
    renderProviderDrawer(); __mark("providerDrawer");
    bindViewTargetButtons();
    bindConfigTabs();
    bindSettingsTabs();
    bindProxyTestButtons();
    mutationBusyTracker.refresh();
    window.__perfMark && window.__perfMark("renderAll.total", performance.now() - __t0);
  }

  const boundViewButtons = new WeakSet();
  function bindViewTargetButtons() {
    qsa("[data-view-target]").forEach((button) => {
      if (boundViewButtons.has(button)) return;
      boundViewButtons.add(button);
      button.addEventListener("click", () => {
        setView(button.dataset.viewTarget || "overview");
        if (button.hasAttribute("data-open-usage")) {
          switchStatisticsView("usage");
          if (state.configTab !== "models") switchConfigTab("models");
        }
      });
    });
  }

  // Merged config tabs (方案D 全宽统一): each visible tab maps onto one or more
  // legacy panel wrappers. The wrapper keys (routes/map/runtime/proxy/health)
  // are kept verbatim in index.html so panel containers, renderers and bindings
  // stay untouched.
  const CONFIG_TAB_PANELS = {
    models: ["models"],
    routing: ["routes", "map"],
    providers: ["providers"],
    runtime_ops: ["runtime", "proxy", "health"],
    advanced: ["advanced"],
  };
  // Old persisted tab values (localStorage `proxyConsoleConfigTab`) map onto
  // the merged tab that now owns their panels.
  const CONFIG_TAB_ALIASES = {
    routes: "routing",
    map: "routing",
    proxy: "runtime_ops",
    health: "runtime_ops",
  };

  function switchConfigTab(tabName) {
    const tabNav = el("configTabNav");
    const normalized = CONFIG_TAB_ALIASES[tabName] || tabName;
    const visiblePanels = CONFIG_TAB_PANELS[normalized];
    if (!tabNav || !visiblePanels) return;
    tabNav.querySelectorAll("button").forEach((button) => {
      const active = button.dataset.configTab === normalized;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
      button.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll("[data-config-tab-panel]").forEach((panel) => {
      panel.hidden = !visiblePanels.includes(panel.dataset.configTabPanel);
    });
    state.configTab = normalized;
    el("configView")?.classList.toggle("is-model-data", normalized === "models");
    if (normalized === "models") {
      if (state.statisticsView === "models") loadModelUsage();
      else loadUsageStatistics();
    } else if (normalized === "advanced") {
      ensureConversionDiagRecords();
    }
    try {
      localStorage.setItem("proxyConsoleConfigTab", normalized);
    } catch (_e) {}
  }

  function bindConfigTabs() {
    const tabNav = el("configTabNav");
    if (!tabNav) return;
    tabNav.querySelectorAll("[data-config-tab]").forEach((button) => {
      if (button.dataset.boundConfigTab) return;
      button.dataset.boundConfigTab = "1";
      button.addEventListener("click", () => switchConfigTab(button.dataset.configTab || ""));
    });
    if (tabNav.dataset.restoredConfigTab) return;
    tabNav.dataset.restoredConfigTab = "1";
    try {
      const saved = localStorage.getItem("proxyConsoleConfigTab");
      switchConfigTab(saved || state.configTab || "models");
    } catch (_e) {}
    bindUsageStatisticsControls();
  }

  function switchStatisticsView(viewName, { persist = true } = {}) {
    const allowed = new Set(["usage", "models"]);
    if (!allowed.has(viewName)) return;
    const tabs = el("statisticsViewTabs");
    tabs?.querySelectorAll("[data-statistics-view]").forEach((button) => {
      const active = button.dataset.statisticsView === viewName;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
      button.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll("[data-statistics-view-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.statisticsViewPanel !== viewName;
    });
    state.statisticsView = viewName;
    const toolbar = el("statisticsToolbar");
    if (toolbar) toolbar.dataset.view = viewName;
    if (persist) {
      try { localStorage.setItem("proxyConsoleStatisticsView", viewName); } catch (_e) {}
    }
    if (state.configTab !== "models") return;
    if (viewName === "models") loadModelUsage();
    else loadUsageStatistics();
  }

  // ---- Settings view: client keys / model pricing / system operations ----

  const _clientKeysLoader = createResourceLoader();
  const _settingsPricingLoader = createResourceLoader();
  const _modelUsageLoader = createResourceLoader();
  const _requestDetailLoader = createResourceLoader();
  const _modelDrawerLoader = createResourceLoader();
  const _usageModelDrawerLoader = createResourceLoader();

  const SETTINGS_TABS = new Set(["keys", "pricing", "ops"]);
  let _settingsPricingLoadInFlight = false;
  let _clientKeysLoadInFlight = false;

  function switchSettingsTab(tabName, { persist = true } = {}) {
    if (!SETTINGS_TABS.has(tabName)) return;
    const nav = el("settingsTabNav");
    nav?.querySelectorAll("[data-settings-tab]").forEach((button) => {
      const active = button.dataset.settingsTab === tabName;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
      button.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll("[data-settings-tab-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.settingsTabPanel !== tabName;
    });
    state.settingsTab = tabName;
    if (persist) {
      try { localStorage.setItem("proxyConsoleSettingsTab", tabName); } catch (_e) {}
    }
    loadSettingsTabData(tabName);
  }

  function bindSettingsTabs() {
    const nav = el("settingsTabNav");
    if (!nav) return;
    nav.querySelectorAll("[data-settings-tab]").forEach((button) => {
      if (button.dataset.boundSettingsTab) return;
      button.dataset.boundSettingsTab = "1";
      button.addEventListener("click", () => switchSettingsTab(button.dataset.settingsTab || "keys"));
    });
    const createButton = el("settingsCreateKeyButton");
    if (createButton && !createButton.dataset.boundSettingsCreateKey) {
      createButton.dataset.boundSettingsCreateKey = "1";
      createButton.addEventListener("click", () => openKeyDrawer("new"));
    }
    const closeButton = el("closeKeyDrawerButton");
    if (closeButton && !closeButton.dataset.boundSettingsKeyDrawerClose) {
      closeButton.dataset.boundSettingsKeyDrawerClose = "1";
      closeButton.addEventListener("click", closeKeyDrawer);
    }
    const refreshButton = el("settingsPricingRefresh");
    if (refreshButton && !refreshButton.dataset.boundSettingsPricingRefresh) {
      refreshButton.dataset.boundSettingsPricingRefresh = "1";
      refreshButton.addEventListener("click", () => {
        state.data.pricingCatalog = null;
        state.settingsPricingPage = 0;
        loadSettingsPricingCatalog();
      });
    }
    const fetchButton = el("settingsPricingFetch");
    if (fetchButton && !fetchButton.dataset.boundSettingsPricingFetch) {
      fetchButton.dataset.boundSettingsPricingFetch = "1";
      fetchButton.addEventListener("click", () => fetchSettingsPricingModel());
    }
    const fetchInput = el("settingsPricingFetchModel");
    if (fetchInput && !fetchInput.dataset.boundSettingsPricingFetchInput) {
      fetchInput.dataset.boundSettingsPricingFetchInput = "1";
      fetchInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          fetchSettingsPricingModel();
        }
      });
    }
    const queryInput = el("settingsPricingQuery");
    if (queryInput && !queryInput.dataset.boundSettingsPricingQuery) {
      queryInput.dataset.boundSettingsPricingQuery = "1";
      queryInput.addEventListener("input", () => {
        state.settingsPricingQuery = String(queryInput.value || "").trim().toLowerCase();
        state.settingsPricingPage = 0;
        renderSettingsPricingCatalog();
      });
    }
    if (nav.dataset.restoredSettingsTab) return;
    // Tab restore triggers data loads; running it pre-auth would 401 and latch
    // empty results. The render pass calls bindSettingsTabs again after auth.
    if (!state.adminKey) return;
    nav.dataset.restoredSettingsTab = "1";
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && el("keyDrawer")?.classList.contains("is-open")) closeKeyDrawer();
    });
    let restored = state.settingsTab || "keys";
    try { restored = localStorage.getItem("proxyConsoleSettingsTab") || restored; } catch (_e) {}
    switchSettingsTab(restored, { persist: false });
  }

  function loadSettingsTabData(tabName) {
    if (tabName === "keys") loadClientKeys();
    else if (tabName === "pricing") loadSettingsPricingCatalog();
  }

  function renderSettings() {
    // Usage counters (requests/tokens/cost) move with traffic; piggyback a
    // staleness-bounded refetch on every settings render pass (5s poll).
    loadClientKeys();
    renderSettingsKeys();
    renderSettingsPricing();
    renderSettingsOps();
    renderKeyDrawer();
  }

  const CLIENT_KEYS_REFRESH_MS = 5000;
  let _clientKeysLoadedAt = 0;
  let _clientKeysLoadPromise = null;

  async function loadClientKeys({ force = false } = {}) {
    if (!force && _clientKeysLoadInFlight) return _clientKeysLoadPromise || Promise.resolve();
    if (
      !force
      && state.clientKeysAvailable === true
      && Date.now() - _clientKeysLoadedAt < CLIENT_KEYS_REFRESH_MS
    ) return Promise.resolve();
    const { seq, signal } = _clientKeysLoader.start();
    _clientKeysLoadInFlight = true;
    state.clientKeysStatus = "loading";
    const promise = (async () => {
      try {
        const data = await apiGet("/-/admin/client-keys", { signal });
        if (!_clientKeysLoader.isCurrent(seq)) return;
        state.data.clientKeys = Array.isArray(data?.keys) ? data.keys : [];
        state.clientKeysAvailable = true;
        state.clientKeysStatus = "ready";
        _clientKeysLoadedAt = Date.now();
        _clientKeysLoader.succeed(seq);
      } catch (err) {
        if (!_clientKeysLoader.fail(seq, err)) return;
        state.data.clientKeys = [];
        state.clientKeysAvailable = false;
        state.clientKeysStatus = "error";
        setNotice(`client-keys load failed: ${err && err.message ? err.message : err}`, "bad", { key: "settings:keys-load", sticky: true });
      } finally {
        if (_clientKeysLoader.isCurrent(seq)) {
          _clientKeysLoadInFlight = false;
          if (state.view === "settings") renderSettingsKeys();
        }
      }
    })();
    _clientKeysLoadPromise = promise;
    return promise;
  }

  /**
   * Force a fresh client-key list and return it. Used by the request detail
   * "jump to client key" path, which needs the record (id → quota/models) that
   * only the list endpoint carries, and must not race the 5s staleness budget
   * or a fire-and-forget load already in flight.
   */
  async function ensureClientKeysFresh() {
    _clientKeysLoadedAt = 0;
    await loadClientKeys({ force: true });
    return Array.isArray(state.data.clientKeys) ? state.data.clientKeys : [];
  }

  async function refreshClientKeys() {
    _clientKeysLoadedAt = 0;
    state.data.clientKeys = null;
    state.clientKeysAvailable = null;
    state.clientKeysStatus = "idle";
    return loadClientKeys({ force: true });
  }

  function renderSettingsKeys() {
    const target = el("settingsKeysTable");
    if (!target) return;
    const countBadge = el("settingsKeysCountBadge");
    if (countBadge) {
      const showCount = state.clientKeysAvailable === true;
      countBadge.hidden = !showCount;
      countBadge.textContent = showCount
        ? t("settings.keys.count_badge", { count: (state.data.clientKeys || []).length })
        : "";
    }
    if (state.clientKeysAvailable === null) {
      updateDOM(target, `<div class="empty pad">${escapeHtml(t("model_usage.loading"))}</div>`);
      return;
    }
    if (state.clientKeysAvailable === false) {
      updateDOM(target, `
        <div class="usage-statistics-empty-state">
          ${iconSvg("key-round")}
          <span>
            <strong>${escapeHtml(t("settings.keys.pending_title"))}</strong>
            <small>${escapeHtml(t("settings.keys.pending_hint"))}</small>
          </span>
        </div>`);
      return;
    }
    const keys = state.data.clientKeys || [];
    if (!keys.length) {
      updateDOM(target, `
        <div class="usage-statistics-empty-state">
          ${iconSvg("key")}
          <span>
            <strong>${escapeHtml(t("settings.keys.empty_title"))}</strong>
            <small>${escapeHtml(t("settings.keys.empty_hint"))}</small>
          </span>
        </div>`);
      return;
    }
    updateDOM(target, `
      <table class="data-table settings-keys-table">
        <thead><tr>
          <th>${escapeHtml(t("settings.keys.col_name"))}</th>
          <th>${escapeHtml(t("settings.keys.col_key"))}</th>
          <th>${escapeHtml(t("settings.keys.col_quota"))}</th>
          <th>${escapeHtml(t("settings.keys.col_models"))}</th>
          <th>${escapeHtml(t("settings.keys.col_rpm"))}</th>
          <th>${escapeHtml(t("settings.keys.col_status"))}</th>
          <th></th>
        </tr></thead>
        <tbody>${keys.map(settingsKeyRow).join("")}</tbody>
      </table>`);
    bindSettingsKeyRows(target);
  }

  function settingsKeyRow(key) {
    const entry = key || {};
    const name = entry.name || entry.label || `#${entry.id ?? "-"}`;
    const masked = entry.masked || "-";
    const quota = Number(entry.quota_tokens || 0);
    const consumed = Number(entry.consumed_tokens || 0);
    const quotaText = quota > 0
      ? `${fmtTokenCount(consumed)} / ${fmtTokenCount(quota)} (${Math.min(100, Math.round((consumed / quota) * 100))}%)`
      : `${fmtTokenCount(consumed)} / ∞`;
    const quotaPct = quota > 0 ? Math.min(100, (consumed / quota) * 100) : 0;
    const quotaTone = quota > 0 && quotaPct >= 100 ? "is-bad" : quota > 0 && quotaPct >= 80 ? "is-warn" : "";
    const rpm = entry.rpm;
    const modelEntries = entry.models === "*" || !entry.models
      ? []
      : (Array.isArray(entry.models)
        ? entry.models
        : String(entry.models).split(/[\n,;]+/).map((id) => id.trim()).filter(Boolean));
    const allModels = modelEntries.length === 0;
    const modelsFull = allModels ? t("settings.keys.f_models_all") : modelEntries.join(", ");
    // A long allowlist used to wrap the cell and stretch the whole row. Show
    // a compact count instead; the full list stays reachable via the cell
    // tooltip / accessible name and the row's edit button.
    const modelsSummary = allModels
      ? t("settings.keys.f_models_all")
      : t("settings.keys.models_count", { count: modelEntries.length });
    const modelsTipAttrs = allModels
      ? ""
      : ` title="${escapeHtml(modelsFull)}" aria-label="${escapeHtml(modelsFull)}"`;
    const switchState = keySwitchState(entry);
    const switchLabel = switchState.disabled
      ? t("settings.keys.switch_expired_tip")
      : switchState.checked
        ? t("settings.keys.switch_pause_tip", { name })
        : t("settings.keys.switch_resume_tip", { name });
    // One neutral badge in every state; the switch carries the state color.
    const statusKey = switchState.state === "paused"
      ? "settings.keys.status_disabled"
      : switchState.state === "expired"
        ? "settings.keys.status_expired"
        : "settings.keys.status_active";
    const status = `<span class="badge">${escapeHtml(t(statusKey))}</span>`;
    const hasFullKey = Boolean(entry.full_key);
    const copyAttrs = hasFullKey
      ? `data-copy-key="${escapeHtml(entry.full_key)}"`
      : `data-copy-masked-key="1"`;
    const copyTip = hasFullKey ? t("settings.keys.copy") : t("settings.keys.copy_masked_tip");
    return `
      <tr>
        <td>
          <span class="settings-model-identity"><span class="settings-key-glyph">${iconSvg("key-round")}</span><strong>${escapeHtml(name)}</strong></span>
          <div class="settings-key-meta mono">${escapeHtml(String(entry.requests_total ?? 0))} req · ${escapeHtml(fmtCost(entry.cost_usd || 0))}</div>
        </td>
        <td>
          <span class="key-snippet-box mono">${escapeHtml(masked)}
            <button class="key-snippet-btn" type="button" ${copyAttrs} title="${escapeHtml(copyTip)}" aria-label="${escapeHtml(copyTip)}">${iconSvg("copy")}</button>
          </span>
        </td>
        <td style="min-width: 170px;">
          <div style="display:flex; justify-content:space-between; font-size:11.5px; font-family:var(--mono);">
            <strong>${escapeHtml(quotaText.split(" (")[0])}</strong>${quota > 0 ? `<span style="color:var(--muted);">(${escapeHtml(quotaText.match(/\((\d+%)\)$/)?.[1] || "")})</span>` : ""}
          </div>
          <div class="settings-quota-track">
            <div class="settings-quota-fill ${quotaTone}" style="width:${quota > 0 ? quotaPct : 0}%;"></div>
          </div>
        </td>
        <td class="settings-key-models"${modelsTipAttrs}>
          <span class="settings-key-models-summary">${escapeHtml(modelsSummary)}</span>
        </td>
        <td class="mono">${rpm ? `${escapeHtml(String(rpm))} RPM` : "—"}</td>
        <td>
          <div class="settings-key-status">
            <button class="key-switch${switchState.checked ? " is-on" : ""}" type="button" role="switch" aria-checked="${switchState.checked}" data-toggle-key-id="${escapeHtml(String(entry.id ?? ""))}" title="${escapeHtml(switchLabel)}" aria-label="${escapeHtml(switchLabel)}" ${switchState.disabled ? "disabled" : ""}>
              <span class="key-switch-thumb" aria-hidden="true"></span>
            </button>
            ${status}
          </div>
        </td>
        <td class="cell-actions">
          <button class="button secondary icon-action" type="button" data-edit-key-id="${escapeHtml(String(entry.id ?? ""))}" title="${escapeHtml(t("settings.keys.edit"))}" aria-label="${escapeHtml(t("settings.keys.edit"))}">${iconSvg("pencil")}</button>
          <button class="button secondary icon-action" type="button" data-reset-key-id="${escapeHtml(String(entry.id ?? ""))}" title="${escapeHtml(t("settings.keys.reset_usage"))}" aria-label="${escapeHtml(t("settings.keys.reset_usage"))}">${iconSvg("rotate")}</button>
          <button class="button secondary icon-action settings-danger-btn" type="button" data-delete-key-id="${escapeHtml(String(entry.id ?? ""))}" title="${escapeHtml(t("settings.keys.delete"))}" aria-label="${escapeHtml(t("settings.keys.delete"))}">${iconSvg("trash")}</button>
        </td>
      </tr>`;
  }

  function bindSettingsKeyRows(target) {
    // Pause / resume is reversible and destructive of nothing, so it is an
    // inline switch with instant feedback — no confirmation dialog. Deletion
    // stays the separate, confirmed action for permanently removing a key.
    target.querySelectorAll("[data-toggle-key-id]").forEach((button) => {
      if (button.dataset.boundSettingsKeyToggle) return;
      button.dataset.boundSettingsKeyToggle = "1";
      button.addEventListener("click", async () => {
        // A disabled button loses keyboard focus, so the busy state is a
        // dataset flag + aria-busy rather than the disabled attribute.
        if (button.disabled || button.dataset.busy === "1") return;
        const id = button.dataset.toggleKeyId;
        const record = (state.data.clientKeys || []).find((item) => String(item.id) === id);
        if (!record || Boolean(record.expired)) return;
        const next = record.enabled === false;
        const label = record.name || `#${id}`;
        const clearBusy = () => {
          delete button.dataset.busy;
          button.classList.remove("is-busy");
          button.removeAttribute("aria-busy");
        };
        button.dataset.busy = "1";
        button.classList.add("is-busy");
        button.setAttribute("aria-busy", "true");
        try {
          await apiPatch(`/-/admin/client-keys/${encodeURIComponent(id)}`, { enabled: next });
          // Patch only this row in place. Re-rendering the whole table (and
          // re-focusing afterwards) made the row jump under the pointer; the
          // next poll reconciles identical markup with zero DOM changes.
          record.enabled = next;
          button.classList.toggle("is-on", next);
          button.setAttribute("aria-checked", String(next));
          const tip = next
            ? t("settings.keys.switch_pause_tip", { name: label })
            : t("settings.keys.switch_resume_tip", { name: label });
          button.title = tip;
          button.setAttribute("aria-label", tip);
          const badge = button.closest(".settings-key-status")?.querySelector(".badge");
          if (badge) {
            // Neutral badge in both states: only the label changes, so the row
            // never reflows and no accent color flips on toggle.
            badge.textContent = t(next ? "settings.keys.status_active" : "settings.keys.status_disabled");
          }
          clearBusy();
          setNotice(
            t(next ? "settings.keys.switch_resumed_notice" : "settings.keys.switch_paused_notice", { name: label }),
            next ? "ok" : "info",
          );
        } catch (err) {
          clearBusy();
          setNotice(t("settings.keys.switch_failed", { error: errorMessage(err) }), "bad");
        }
      });
    });
    target.querySelectorAll("[data-copy-masked-key]").forEach((button) => {
      if (button.dataset.boundSettingsCopyMaskedKey) return;
      button.dataset.boundSettingsCopyMaskedKey = "1";
      button.addEventListener("click", () => {
        // The list endpoint only returns a masked preview; copying it hands the
        // client a key that can never authenticate.
        setNotice(t("settings.keys.copy_masked_notice"), "info");
      });
    });
    target.querySelectorAll("[data-copy-key]").forEach((button) => {
      if (button.dataset.boundSettingsCopyKey) return;
      button.dataset.boundSettingsCopyKey = "1";
      button.addEventListener("click", async () => {
        const value = button.dataset.copyKey || "";
        try {
          await navigator.clipboard.writeText(value);
          setNotice(t("settings.keys.copied"), "ok");
        } catch (_e) {
          setNotice(value, "info");
        }
      });
    });
    target.querySelectorAll("[data-edit-key-id]").forEach((button) => {
      if (button.dataset.boundSettingsEditKey) return;
      button.dataset.boundSettingsEditKey = "1";
      button.addEventListener("click", () => {
        const record = (state.data.clientKeys || []).find((item) => String(item.id) === button.dataset.editKeyId);
        openKeyDrawer("edit", record);
      });
    });
    target.querySelectorAll("[data-reset-key-id]").forEach((button) => {
      if (button.dataset.boundSettingsResetKey) return;
      button.dataset.boundSettingsResetKey = "1";
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await apiPost(`/-/admin/client-keys/${encodeURIComponent(button.dataset.resetKeyId)}/reset-usage`);
          setNotice(t("settings.keys.reset_done"), "ok");
          refreshClientKeys();
        } catch (err) {
          button.disabled = false;
          setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
        }
      });
    });
    target.querySelectorAll("[data-delete-key-id]").forEach((button) => {
      if (button.dataset.boundSettingsDeleteKey) return;
      button.dataset.boundSettingsDeleteKey = "1";
      button.addEventListener("click", async () => {
        const record = (state.data.clientKeys || []).find((item) => String(item.id) === button.dataset.deleteKeyId);
        const accepted = await openConfirmDialog({
          title: t("settings.keys.delete_confirm_title"),
          message: t("settings.keys.delete_confirm_msg", { name: record?.name || `#${button.dataset.deleteKeyId}` }),
          acceptLabel: t("settings.keys.delete"),
        });
        if (!accepted) return;
        button.disabled = true;
        try {
          await apiPost(`/-/admin/client-keys/${encodeURIComponent(button.dataset.deleteKeyId)}/delete`);
          setNotice(t("settings.keys.deleted"), "ok");
          refreshClientKeys();
        } catch (err) {
          button.disabled = false;
          setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
        }
      });
    });
  }

  async function loadSettingsPricingCatalog({ force = false } = {}) {
    if (!force && _settingsPricingLoadInFlight) return;
    if (!force && state.data.pricingCatalog) {
      state.settingsPricingStatus = "ready";
      renderSettingsPricingCatalog();
      return;
    }
    const { seq, signal } = _settingsPricingLoader.start();
    _settingsPricingLoadInFlight = true;
    state.settingsPricingLoading = true;
    state.settingsPricingStatus = "loading";
    state.settingsPricingError = "";
    renderSettingsPricingCatalog();
    try {
      const data = await apiGet("/-/admin/model-pricing", { signal });
      if (!_settingsPricingLoader.isCurrent(seq)) return;
      const pricing = (data || {}).pricing || {};
      state.data.pricingCatalog = Object.entries(pricing)
        .filter(([, value]) => value && value.available)
        .map(([name, value]) => ({
          name,
          input: value.input,
          output: value.output,
          cache_hit: value.cache_hit ?? value.cache_read_per_million,
        }))
        .sort((a, b) => String(a.name).localeCompare(String(b.name)));
      state.settingsPricingStatus = "ready";
      _settingsPricingLoader.succeed(seq);
    } catch (err) {
      if (!_settingsPricingLoader.fail(seq, err)) return;
      state.settingsPricingStatus = "error";
      state.settingsPricingError = errorMessageFrom(err);
    } finally {
      if (_settingsPricingLoader.isCurrent(seq)) {
        state.settingsPricingLoading = false;
        _settingsPricingLoadInFlight = false;
        if (state.view === "settings") renderSettingsPricingCatalog();
      }
    }
  }

  function settingsPricingOverrides() {
    const overrides = ((state.data.config || {}).models || {}).pricing_overrides || {};
    return overrides;
  }

  function renderSettingsPricing() {
    renderSettingsPricingCatalog();
  }

  function settingsPriceText(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return "—";
    return String(Number(num.toFixed(4)));
  }

  async function saveSettingsPricingOverride(model, button) {
    const inputs = document.querySelectorAll(
      `[data-override-model="${CSS.escape(model)}"]`,
    );
    const patch = { model };
    let hasRate = false;
    inputs.forEach((input) => {
      const field = input.dataset.overrideField;
      const raw = String(input.value || "").trim();
      if (raw === "") return;
      const value = Number(raw);
      if (!Number.isFinite(value) || value < 0) return;
      patch[field] = value;
      hasRate = true;
    });
    if (!hasRate) {
      setNotice(t("settings.pricing.override_empty"), "bad");
      return;
    }
    button.disabled = true;
    try {
      const result = await apiPatch("/-/admin/models/pricing", patch);
      applyMutationResult(result);
      setNotice(t("settings.pricing.override_saved", { model }), "ok");
      scheduleBackgroundRefresh({ quiet: true, preserveNotice: true, staticData: true });
    } catch (err) {
      setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
    } finally {
      button.disabled = false;
    }
  }

  async function clearSettingsPricingOverride(model, button) {
    button.disabled = true;
    try {
      const result = await apiPost("/-/admin/models/pricing/delete", { model });
      applyMutationResult(result);
      setNotice(t("settings.pricing.override_cleared", { model }), "ok");
      scheduleBackgroundRefresh({ quiet: true, preserveNotice: true, staticData: true });
    } catch (err) {
      setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
    } finally {
      button.disabled = false;
    }
  }

  async function fetchSettingsPricingModel() {
    const input = el("settingsPricingFetchModel");
    const button = el("settingsPricingFetch");
    const model = String(input?.value || "").trim();
    if (!model) {
      input?.focus();
      return;
    }
    button.disabled = true;
    const label = button.textContent;
    button.textContent = t("settings.pricing.fetching");
    try {
      const response = await apiGet(`/-/admin/model-summary/${encodeURIComponent(model)}?refresh=true`);
      const pricing = response?.summary?.pricing || response?.pricing || {};
      const resolvedName = String(response?.model || response?.summary?.name || model);
      if (pricing.input != null || pricing.output != null) {
        setNotice(t("settings.pricing.fetched", {
          model: resolvedName,
          input: settingsPriceText(pricing.input),
          output: settingsPriceText(pricing.output),
        }), "ok");
      } else {
        setNotice(t("settings.pricing.fetched_no_price", { model: resolvedName }), "bad");
      }
      state.data.pricingCatalog = null;
      state.settingsPricingPage = 0;
      state.settingsPricingQuery = resolvedName.toLowerCase();
      const filterInput = el("settingsPricingQuery");
      if (filterInput) filterInput.value = resolvedName;
      await loadSettingsPricingCatalog();
    } catch (err) {
      setNotice(t("settings.pricing.fetch_failed", { model, error: err.message }), "bad");
    } finally {
      button.disabled = false;
      button.textContent = label;
    }
  }

  function renderSettingsPricingCatalog() {
    const target = el("settingsPricingCatalog");
    const paginationTarget = el("settingsPricingPagination");
    if (!target) return;
    bindSettingsPricingPagination(paginationTarget);
    if (state.settingsPricingLoading) {
      updateDOM(target, `<div class="empty pad">${escapeHtml(t("model_usage.loading"))}</div>`);
      updateDOM(paginationTarget, "");
      return;
    }
    if (state.settingsPricingStatus === "error" && state.data.pricingCatalog === null) {
      updateDOM(target, `<div class="notice danger pad">${escapeHtml(state.settingsPricingError || t("settings.pricing.catalog_empty"))}</div>`);
      updateDOM(paginationTarget, "");
      return;
    }
    if (state.data.pricingCatalog === null) {
      updateDOM(target, `<div class="empty pad">${escapeHtml(t("model_usage.loading"))}</div>`);
      updateDOM(paginationTarget, "");
      return;
    }
    const catalog = [...(state.data.pricingCatalog || [])];
    const overrides = settingsPricingOverrides();
    // Manual overrides that are not in the cached catalog still deserve a row.
    const catalogNames = new Set(catalog.map((item) => String(item.name).toLowerCase()));
    Object.keys(overrides).forEach((model) => {
      if (overrides[model] && typeof overrides[model] === "object" && !catalogNames.has(String(model).toLowerCase())) {
        catalog.push({ name: model, input: null, output: null, cache_hit: null, manualOnly: true });
      }
    });
    const query = state.settingsPricingQuery;
    if (!catalog.length) {
      updateDOM(target, `
        <div class="usage-statistics-empty-state">
          ${iconSvg("dollar")}
          <span><strong>${escapeHtml(t("settings.pricing.catalog_empty"))}</strong></span>
        </div>`);
      updateDOM(paginationTarget, "");
      return;
    }
    const filtered = query
      ? catalog.filter((item) => String(item.name).toLowerCase().includes(query))
      : catalog;
    const total = filtered.length;
    const pages = Math.max(1, Math.ceil(total / SETTINGS_PRICING_PAGE_SIZE));
    const page = Math.min(pages, Math.max(1, Number(state.settingsPricingPage || 0) + 1));
    state.settingsPricingPage = page - 1;
    const offset = (page - 1) * SETTINGS_PRICING_PAGE_SIZE;
    const rows = filtered.slice(offset, offset + SETTINGS_PRICING_PAGE_SIZE);
    const pagination = pages <= 1 ? "" : `
      <div class="request-pagination" aria-label="${escapeHtml(t("req.request_pages"))}">
        <button class="button secondary icon-action" type="button" data-settings-pricing-page="${page - 2}" data-tip="${escapeHtml(t("req.previous_page"))}" aria-label="${escapeHtml(t("req.previous_page"))}" ${page <= 1 ? "disabled" : ""}>${iconSvg("arrow-left")}</button>
        <span class="request-page-indicator">${escapeHtml(t("usage_stats.page_of", { page: fmtInt(page), total: fmtInt(pages) }))}</span>
        <button class="button secondary icon-action" type="button" data-settings-pricing-page="${page}" data-tip="${escapeHtml(t("req.next_page"))}" aria-label="${escapeHtml(t("req.next_page"))}" ${page >= pages ? "disabled" : ""}>${iconSvg("arrow-right")}</button>
      </div>`;
    const overrideFor = (name) => {
      const lowered = String(name).toLowerCase();
      return Object.entries(overrides).find(([key]) => String(key).toLowerCase() === lowered)?.[1] || null;
    };
    updateDOM(target, `
      <table class="data-table settings-pricing-table">
        <thead><tr>
          <th>${escapeHtml(t("settings.pricing.col_model"))}</th>
          <th class="num">${escapeHtml(t("settings.pricing.col_input"))}</th>
          <th class="num">${escapeHtml(t("settings.pricing.col_output"))}</th>
          <th class="num">${escapeHtml(t("settings.pricing.col_cache_read"))}</th>
          <th class="num">${escapeHtml(t("settings.pricing.col_override_in"))}</th>
          <th class="num">${escapeHtml(t("settings.pricing.col_override_out"))}</th>
          <th></th>
        </tr></thead>
        <tbody>
          ${rows.map((item) => {
            const ov = overrideFor(item.name) || {};
            const hasOverride = !!overrideFor(item.name);
            return `
            <tr class="${hasOverride ? "settings-pricing-overridden" : ""}">
              <td class="mono"><span class="settings-model-identity">${modelBrandIconMarkup(item.name, iconSvg("boxes"))}<strong>${escapeHtml(item.name)}</strong>${hasOverride ? badge(t("settings.pricing.override_badge"), "info") : ""}${item.manualOnly ? badge(t("settings.pricing.manual_only"), "warn") : ""}</span></td>
              <td class="num mono">${escapeHtml(settingsPriceText(item.input))}</td>
              <td class="num mono">${escapeHtml(settingsPriceText(item.output))}</td>
              <td class="num mono">${escapeHtml(settingsPriceText(item.cache_hit))}</td>
              <td class="num"><input class="settings-price-input mono" type="number" step="any" min="0" value="${ov.input ?? ""}" data-override-model="${escapeHtml(item.name)}" data-override-field="input" aria-label="${escapeHtml(item.name)} override input" placeholder="—" /></td>
              <td class="num"><input class="settings-price-input mono" type="number" step="any" min="0" value="${ov.output ?? ""}" data-override-model="${escapeHtml(item.name)}" data-override-field="output" aria-label="${escapeHtml(item.name)} override output" placeholder="—" /></td>
              <td class="cell-actions">
                <button class="button secondary compact-action" type="button" data-override-save="${escapeHtml(item.name)}">${escapeHtml(t("settings.pricing.save"))}</button>
                ${hasOverride ? `<button class="button danger compact-action" type="button" data-override-clear="${escapeHtml(item.name)}">${escapeHtml(t("settings.pricing.clear"))}</button>` : ""}
              </td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>`);
    updateDOM(paginationTarget, pagination);
    target.querySelectorAll("[data-override-save]").forEach((button) => {
      if (button.dataset.boundOverrideSave) return;
      button.dataset.boundOverrideSave = "1";
      button.addEventListener("click", () => saveSettingsPricingOverride(button.dataset.overrideSave || "", button));
    });
    target.querySelectorAll("[data-override-clear]").forEach((button) => {
      if (button.dataset.boundOverrideClear) return;
      button.dataset.boundOverrideClear = "1";
      button.addEventListener("click", () => clearSettingsPricingOverride(button.dataset.overrideClear || "", button));
    });
  }

  function bindSettingsPricingPagination(target) {
    if (!target || target.dataset.boundSettingsPricingPagination) return;
    target.dataset.boundSettingsPricingPagination = "1";
    target.addEventListener("click", (event) => {
      const button = event.target.closest?.("[data-settings-pricing-page]");
      if (!button || !target.contains(button) || button.disabled) return;
      state.settingsPricingPage = Math.max(0, Number(button.dataset.settingsPricingPage || 0));
      renderSettingsPricingCatalog();
    });
  }

  function settingsProxyToString(proxy) {
    if (!proxy) return "";
    if (typeof proxy === "string") return proxy;
    return proxy.http || proxy.https || "";
  }

  function renderSettingsOps() {
    const target = el("settingsOpsGrid");
    if (!target) return;
    if (shouldPreserveContainer("#settingsOpsGrid")) return;
    const config = state.data.config || {};
    updateDOM(target, `
      ${settingsOpsProxyCard(config.proxy)}
      ${settingsOpsRuntimeCard(config.routing, config.server)}
      ${settingsOpsOverlayCard(config)}
      ${settingsOpsSecurityCard(config.server)}
    `);
    bindSettingsOpsForms(target);
  }

  function settingsOpsCardShell(titleKey, icon, descKey, body, modifier) {
    return `
      <section class="panel settings-ops-card settings-ops-card--${modifier}">
        <div class="panel-head">
          <div>
            <h3>${iconSvg(icon)}<span>${escapeHtml(t(titleKey))}</span></h3>
            <p>${escapeHtml(t(descKey))}</p>
          </div>
        </div>
        <div class="settings-ops-body">${body}</div>
      </section>`;
  }

  function settingsOpsProxyCard(proxy) {
    return settingsOpsCardShell("settings.ops.proxy_title", "radar", "settings.ops.proxy_desc", `
      <form id="settingsOpsProxyForm" class="settings-ops-form">
        <label class="field">
          <span>${escapeHtml(t("settings.ops.proxy_field"))}</span>
          <input class="control mono" name="proxy" type="text" value="${escapeHtml(settingsProxyToString(proxy))}" placeholder="http://127.0.0.1:10808" />
          <small>${escapeHtml(t("settings.ops.proxy_hint"))}</small>
        </label>
        <div class="settings-ops-form-actions">
          <button class="button primary" type="submit">${escapeHtml(t("settings.ops.save"))}</button>
        </div>
      </form>`, "proxy");
  }

  function settingsOpsRuntimeCard(routing, server) {
    routing = routing || {};
    const numberField = (name, labelKey, value) => `
      <label class="field">
        <span>${escapeHtml(t(labelKey))}</span>
        <input class="control mono" name="${name}" type="number" min="0" step="1" value="${escapeHtml(String(value ?? 0))}" />
      </label>`;
    return settingsOpsCardShell("settings.ops.runtime_title", "zap", "settings.ops.runtime_desc", `
      <div class="settings-kv-list">
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.max_workers"))}</span><strong class="mono">${escapeHtml(String((server || {}).max_workers ?? "—"))}</strong></div>
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.stream_mode"))}</span><strong class="mono">${escapeHtml(String(routing.native_stream_mode || "—"))}</strong></div>
      </div>
      <form id="settingsOpsRuntimeForm" class="settings-ops-form">
        <div class="settings-ops-field-grid">
          ${numberField("max_attempts", "settings.ops.max_attempts", routing.max_attempts)}
          ${numberField("connect_timeout_s", "settings.ops.connect_timeout", routing.connect_timeout_s)}
          ${numberField("read_timeout_s", "settings.ops.read_timeout", routing.read_timeout_s)}
          ${numberField("first_token_timeout_s", "settings.ops.first_token_timeout", routing.first_token_timeout_s)}
          ${numberField("agent_first_event_timeout_s", "settings.ops.agent_timeout", routing.agent_first_event_timeout_s)}
        </div>
        <div class="settings-ops-form-actions">
          <button class="button primary" type="submit">${escapeHtml(t("settings.ops.save"))}</button>
        </div>
      </form>`, "runtime");
  }

  function settingsOpsOverlayCard(config) {
    const revision = Number(config.revision ?? 0);
    const epoch = Number(config.revision_epoch_ms || 0);
    const epochText = epoch ? new Date(epoch).toLocaleString() : "—";
    return settingsOpsCardShell("settings.ops.overlay_title", "layers", "settings.ops.overlay_desc", `
      <div class="settings-kv-list">
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.overlay_revision"))}</span><strong class="mono">#${fmtInt(revision)} · ${escapeHtml(epochText)}</strong></div>
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.overlay_state"))}</span><strong>${config.has_overlay ? escapeHtml(t("settings.ops.overlay_active")) : escapeHtml(t("settings.ops.overlay_empty"))}</strong></div>
      </div>
      <div class="settings-ops-actions">
        <button class="button secondary" type="button" data-settings-export>${escapeHtml(t("settings.ops.export"))}</button>
        <button class="button secondary settings-danger-btn" type="button" data-settings-reset>${escapeHtml(t("settings.ops.reset"))}</button>
      </div>`, "overlay");
  }

  function settingsOpsSecurityCard(server) {
    server = server || {};
    const cidrs = Array.isArray(server.trusted_proxy_cidrs) ? server.trusted_proxy_cidrs.join(", ") : "";
    const headers = Array.isArray(server.trusted_proxy_headers) ? server.trusted_proxy_headers.join(", ") : "";
    return settingsOpsCardShell("settings.ops.security_title", "shield", "settings.ops.security_desc", `
      <div class="settings-kv-list">
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.security_admin_key"))}</span><strong class="mono">${escapeHtml(server.admin_key || "—")}</strong></div>
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.security_trusted"))}</span><strong class="mono">${escapeHtml(cidrs || t("settings.ops.not_set"))}</strong></div>
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.security_headers"))}</span><strong class="mono">${escapeHtml(headers || t("settings.ops.not_set"))}</strong></div>
        <div class="settings-kv"><span>${escapeHtml(t("settings.ops.security_query_key"))}</span><strong>${server.allow_query_admin_key ? "On" : "Off"}</strong></div>
      </div>
      <form id="settingsOpsAdminKeyForm" class="settings-ops-form">
        <label class="field">
          <span>${escapeHtml(t("settings.ops.security_new_key"))}</span>
          <input class="control mono" name="admin_key" type="password" autocomplete="new-password" placeholder="••••••••" />
        </label>
        <label class="field">
          <span>${escapeHtml(t("settings.ops.security_confirm_key"))}</span>
          <input class="control mono" name="admin_key_confirm" type="password" autocomplete="new-password" placeholder="••••••••" />
          <small>${escapeHtml(t("settings.ops.security_new_key_hint"))}</small>
        </label>
        <div class="settings-ops-form-actions">
          <button class="button primary" type="submit">${escapeHtml(t("settings.ops.security_change"))}</button>
        </div>
      </form>
      <p class="settings-ops-note">${escapeHtml(t("settings.ops.security_admin_key_hint"))}</p>`, "security");
  }

  function bindSettingsOpsForms(target) {
    const proxyForm = target.querySelector("#settingsOpsProxyForm");
    if (proxyForm && !proxyForm.dataset.boundSettingsOpsProxy) {
      proxyForm.dataset.boundSettingsOpsProxy = "1";
      proxyForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const proxy = String(proxyForm.elements.proxy.value || "").trim();
        await runConfigMutation(proxyForm, async () => {
          const result = await apiPatch("/-/admin/proxy", { proxy });
          setNotice(t("notice.global_proxy_updated"), "ok");
          return result;
        }, {
          resourceKey: "global-proxy",
          apply: (config) => { config.proxy = proxy; },
          drawer: false,
        });
      });
    }
    const runtimeForm = target.querySelector("#settingsOpsRuntimeForm");
    if (runtimeForm && !runtimeForm.dataset.boundSettingsOpsRuntime) {
      runtimeForm.dataset.boundSettingsOpsRuntime = "1";
      runtimeForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const payload = {
          max_attempts: Number(runtimeForm.elements.max_attempts.value || 0),
          connect_timeout_s: Number(runtimeForm.elements.connect_timeout_s.value || 0),
          read_timeout_s: Number(runtimeForm.elements.read_timeout_s.value || 0),
          first_token_timeout_s: Number(runtimeForm.elements.first_token_timeout_s.value || 0),
          agent_first_event_timeout_s: Number(runtimeForm.elements.agent_first_event_timeout_s.value || 0),
        };
        await runConfigMutation(runtimeForm, async () => {
          const result = await apiPatch("/-/admin/routing", payload);
          setNotice(t("notice.routing_updated"), "ok");
          return result;
        }, {
          resourceKey: "routing",
          apply: (config) => { Object.assign((config.routing = config.routing || {}), payload); },
          drawer: false,
        });
      });
    }
    const adminKeyForm = target.querySelector("#settingsOpsAdminKeyForm");
    if (adminKeyForm && !adminKeyForm.dataset.boundSettingsOpsAdminKey) {
      adminKeyForm.dataset.boundSettingsOpsAdminKey = "1";
      adminKeyForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const newKey = String(adminKeyForm.elements.admin_key.value || "").trim();
        const confirmKey = String(adminKeyForm.elements.admin_key_confirm.value || "").trim();
        if (!newKey) {
          adminKeyForm.elements.admin_key?.focus();
          return;
        }
        if (newKey !== confirmKey) {
          setNotice(t("settings.ops.security_key_mismatch"), "bad");
          adminKeyForm.elements.admin_key_confirm?.focus();
          return;
        }
        const accepted = await openConfirmDialog({
          title: t("settings.ops.security_key_confirm_title"),
          message: t("settings.ops.security_key_confirm_msg"),
          acceptLabel: t("settings.ops.security_change"),
        });
        if (!accepted) return;
        const rotated = await runConfigMutation(adminKeyForm, async () => {
          const result = await apiPatch("/-/admin/server/admin-key", { admin_key: newKey });
          // Rotate the locally stored key BEFORE any follow-up poll fires:
          // every apiGet sends X-Admin-Key from state.adminKey, so keeping the
          // old value would 401 the next refresh and log this session out.
          state.adminKey = newKey;
          try {
            localStorage.setItem("proxyConsoleAdminKey", newKey);
          } catch (_err) {
            // In-memory key is already rotated; only persistence failed.
          }
          adminKeyForm.reset();
          return result;
        }, null);
        // runConfigMutation ends with the generic "saved" notice; replace it
        // with the rotation-specific one so the operator knows the session
        // switched keys (and other sessions were logged out).
        if (rotated) {
          setNotice(t("settings.ops.security_key_changed"), "ok", { key: "mutation:config" });
        }
      });
    }
    target.querySelectorAll("[data-settings-export]").forEach((button) => {
      if (button.dataset.boundSettingsExport) return;
      button.dataset.boundSettingsExport = "1";
      button.addEventListener("click", exportSettingsConfig);
    });
    target.querySelectorAll("[data-settings-reset]").forEach((button) => {
      if (button.dataset.boundSettingsReset) return;
      button.dataset.boundSettingsReset = "1";
      button.addEventListener("click", () => resetSettingsOverlay(button));
    });
  }

  function exportSettingsConfig() {
    const config = state.data.config;
    if (!config) return;
    try {
      const blob = new Blob([JSON.stringify(config, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `proxy-config-rev${config.revision ?? 0}-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      setNotice(t("settings.ops.export_done"), "ok");
    } catch (_err) {
      setNotice(t("notice.config_update_failed", { error: "export failed" }), "bad");
    }
  }

  async function resetSettingsOverlay(button) {
    const accepted = await openConfirmDialog({
      title: t("settings.ops.reset_confirm_title"),
      message: t("settings.ops.reset_confirm_msg"),
      acceptLabel: t("settings.ops.reset"),
    });
    if (!accepted) return;
    button.disabled = true;
    try {
      const result = await apiPost("/-/admin/config/overlay/clear", { confirm: "clear_runtime_overlay" });
      applyMutationResult(result);
      setNotice(t("settings.ops.reset_done"), "ok");
      renderAll();
      scheduleBackgroundRefresh({ quiet: true, preserveNotice: true, staticData: true });
    } catch (err) {
      setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
    } finally {
      button.disabled = false;
    }
  }

  function openKeyDrawer(mode, record = null) {
    state.settingsKeyDrawerMode = mode === "edit" ? "edit" : "new";
    state.settingsKeyEditId = mode === "edit" ? String(record?.id ?? "") : "";
    state.settingsKeyEditRecord = mode === "edit" ? record : null;
    state.settingsKeyCreated = null;
    clearDirty("#keyDrawerBody");
    const drawer = el("keyDrawer");
    drawer?.classList.add("is-open");
    drawer?.setAttribute("aria-hidden", "false");
    // Render only after the drawer is marked open: renderKeyDrawer early-returns
    // while closed, and leaving the body to the next polling re-render kept the
    // drawer blank (or stuck on the previous "key created" panel) for seconds.
    renderKeyDrawer({ force: true });
  }

  function closeKeyDrawer() {
    const drawer = el("keyDrawer");
    if (!drawer) return;
    drawer.classList.remove("is-open");
    drawer.setAttribute("aria-hidden", "true");
    state.settingsKeyDrawerMode = "";
    state.settingsKeyEditId = "";
    state.settingsKeyEditRecord = null;
    state.settingsKeyCreated = null;
    // Drop the dirty flag so the next open renders a fresh form instead of
    // being permanently blocked by shouldPreserveContainer.
    clearDirty("#keyDrawerBody");
    clearDrawerReturn("keyDrawer");
  }

  function renderKeyDrawer({ force = false } = {}) {
    const drawer = el("keyDrawer");
    if (!drawer || !drawer.classList.contains("is-open")) return;
    const title = el("keyDrawerTitle");
    if (title) {
      title.textContent = state.settingsKeyDrawerMode === "edit"
        ? t("settings.keys.drawer_title_edit")
        : t("settings.keys.drawer_title_new");
    }
    const body = el("keyDrawerBody");
    if (!body) return;
    if (state.settingsKeyCreated) {
      const created = state.settingsKeyCreated;
      updateDOM(body, `
        <div class="settings-key-created">
          <div class="settings-key-created-head">
            <span class="settings-key-created-glyph">${iconSvg("check-circle")}</span>
            <div>
              <strong>${escapeHtml(t("settings.keys.created_title"))}</strong>
              <p class="settings-ops-desc">${escapeHtml(t("settings.keys.created_hint"))}</p>
            </div>
          </div>
          <div class="settings-created-key-box">
            <span class="mono">${escapeHtml(created.full_key)}</span>
            <button class="button secondary icon-action" type="button" data-copy-created-key="${escapeHtml(created.full_key)}" title="${escapeHtml(t("settings.keys.copy"))}" aria-label="${escapeHtml(t("settings.keys.copy"))}">${iconSvg("copy")}</button>
          </div>
          <p class="settings-ops-note">${escapeHtml(t("settings.keys.created_once_note"))}</p>
          <div class="drawer-actions">
            <button class="button secondary" type="button" data-key-drawer-create-another>${escapeHtml(t("settings.keys.created_close_note"))}</button>
            <button class="button primary" type="button" data-key-drawer-done>${escapeHtml(t("confirm.close"))}</button>
          </div>
        </div>`);
      const copyBtn = body.querySelector("[data-copy-created-key]");
      copyBtn?.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(created.full_key);
          setNotice(t("settings.keys.copied"), "ok");
        } catch (_e) {
          setNotice(created.full_key, "info");
        }
      });
      body.querySelector("[data-key-drawer-create-another]")?.addEventListener("click", () => {
        state.settingsKeyCreated = null;
        clearDirty("#keyDrawerBody");
        renderKeyDrawer({ force: true });
      });
      body.querySelector("[data-key-drawer-done]")?.addEventListener("click", () => {
        closeKeyDrawer();
        refreshClientKeys();
      });
      return;
    }
    if (!force && shouldPreserveContainer("#keyDrawerBody")) return;
    const editing = state.settingsKeyEditRecord || {};
    const modelsValue = editing.models === "*" || !editing.models
      ? ""
      : (Array.isArray(editing.models) ? editing.models.join(", ") : String(editing.models));
    // Editing must not silently reset the expiry: the select only offers
    // never/30d/90d, so a key with a live expiry gets a "keep current"
    // option (preselected) and the field is omitted from the patch unless
    // the user actively picks a new lifetime.
    const editingExpiresDays = state.settingsKeyDrawerMode === "edit" && Number(editing.expires_at || 0) > 0
      ? Math.max(1, Math.ceil((Number(editing.expires_at) * 1000 - Date.now()) / 86400000))
      : 0;
    const keepExpiryOption = editingExpiresDays
      ? `<option value="keep" selected>${escapeHtml(t("settings.keys.f_expires_keep", { days: editingExpiresDays }))}</option>`
      : "";
    updateDOM(body, `
      <form id="settingsKeyForm" class="settings-key-form">
        <label class="field">
          <span>${escapeHtml(t("settings.keys.f_name"))}</span>
          <input class="control" name="name" type="text" required value="${escapeHtml(editing.name || "")}" placeholder="${escapeHtml(t("settings.keys.f_name_ph"))}" />
        </label>
        <label class="field">
          <span>${escapeHtml(t("settings.keys.f_quota"))}</span>
          <input class="control mono" name="quota" type="text" value="${escapeHtml(editing.quota_tokens ? String(editing.quota_tokens) : "")}" placeholder="100M / 1.5B / 500000" />
          <small>${escapeHtml(t("settings.keys.f_quota_hint"))}</small>
        </label>
        <label class="field">
          <span>${escapeHtml(t("settings.keys.f_rpm"))}</span>
          <input class="control mono" name="rpm" type="number" min="0" value="${escapeHtml(String(editing.rpm ?? 60))}" />
        </label>
        <label class="field">
          <span>${escapeHtml(t("settings.keys.f_models"))}</span>
          <div class="key-model-scope-row">
            <input class="control mono" name="models" type="text" value="${escapeHtml(modelsValue)}" placeholder="${escapeHtml(t("settings.keys.f_models_ph"))}" />
            <button class="button secondary key-model-pick-button" type="button" data-key-model-picker-open title="${escapeHtml(t("settings.keys.f_models_pick"))}" aria-label="${escapeHtml(t("settings.keys.f_models_pick"))}">${iconSvg("list")}<span>${escapeHtml(t("settings.keys.f_models_pick"))}</span></button>
          </div>
          <small>${escapeHtml(t("settings.keys.f_models_hint"))}</small>
        </label>
        <label class="field">
          <span>${escapeHtml(t("settings.keys.f_expires"))}</span>
          <select class="control" name="expires">
            ${keepExpiryOption}
            <option value="never" ${keepExpiryOption ? "" : "selected"}>${escapeHtml(t("settings.keys.f_expires_never"))}</option>
            <option value="30d">${escapeHtml(t("settings.keys.f_expires_30d"))}</option>
            <option value="90d">${escapeHtml(t("settings.keys.f_expires_90d"))}</option>
          </select>
        </label>
        <div class="drawer-actions">
          <button class="button secondary" type="button" data-key-drawer-cancel>${escapeHtml(t("settings.keys.cancel"))}</button>
          <button class="button primary" type="submit">${escapeHtml(state.settingsKeyDrawerMode === "edit" ? t("settings.ops.save") : t("settings.keys.submit"))}</button>
        </div>
      </form>`);
    const form = el("settingsKeyForm");
    if (form && !form.dataset.boundSettingsKeyForm) {
      form.dataset.boundSettingsKeyForm = "1";
      // Delegation survives morphdom re-renders of the drawer form nodes.
      form.addEventListener("click", (event) => {
        if (event.target.closest("[data-key-model-picker-open]")) {
          event.preventDefault();
          openKeyModelPicker(form);
        }
      });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        // Re-entrancy guard: implicit submissions (e.g. held Enter) and any
        // future listener stacking must never fire the create POST twice —
        // duplicates are real keys and only surfaced after the fact.
        if (state.settingsKeySubmitting) return;
        const modelsRaw = String(form.elements.models.value || "").trim();
        const expiresChoice = String(form.elements.expires.value || "never");
        const payload = {
          name: String(form.elements.name.value || "").trim(),
          quota: String(form.elements.quota.value || "").trim(),
          rpm: Number(form.elements.rpm.value || 0),
          models: modelsRaw ? modelsRaw : "*",
          // "keep" = leave the existing expires_at untouched (edit mode only).
          ...(expiresChoice === "keep" ? {} : { expires: expiresChoice }),
        };
        if (!payload.name) return;
        const submitButton = form.querySelector('button[type="submit"]');
        if (submitButton) submitButton.disabled = true;
        state.settingsKeySubmitting = true;
        try {
          if (state.settingsKeyDrawerMode === "edit" && state.settingsKeyEditId) {
            await apiPatch(`/-/admin/client-keys/${encodeURIComponent(state.settingsKeyEditId)}`, payload);
            setNotice(t("notice.saved"), "ok");
            closeKeyDrawer();
            refreshClientKeys();
          } else {
            const data = await apiPost("/-/admin/client-keys", payload);
            state.settingsKeyCreated = { full_key: String(data?.full_key || "") };
            setNotice(t("settings.keys.created_title"), "ok");
            // Typing in the form marked this container dirty; force past
            // shouldPreserveContainer so the once-only full key shows at once.
            clearDirty("#keyDrawerBody");
            renderKeyDrawer({ force: true });
            refreshClientKeys();
          }
        } catch (err) {
          setNotice(t("notice.config_update_failed", { error: err.message }), "bad");
          if (submitButton) submitButton.disabled = false;
        } finally {
          state.settingsKeySubmitting = false;
        }
      });
    }
    const cancelButton = body.querySelector("[data-key-drawer-cancel]");
    if (cancelButton && !cancelButton.dataset.boundSettingsKeyCancel) {
      cancelButton.dataset.boundSettingsKeyCancel = "1";
      cancelButton.addEventListener("click", closeKeyDrawer);
    }
  }

  // Client-key model scope picker: reads the live provider/model catalog from
  // the admin API and writes a comma-separated allowlist back to the drawer.
  async function openKeyModelPicker(form) {
    let catalog;
    try {
      catalog = await apiGet("/-/admin/client-keys/catalog");
    } catch (err) {
      setNotice(t("settings.keys.picker_load_failed", { error: errorMessage(err) }), "bad");
      return;
    }
    const groups = keyModelPickerGroups(catalog);
    const currentText = String(form.elements.models?.value || "");
    // Every checkbox is an independent (provider, model id) choice: a saved
    // `provider:model` entry restores exactly that one box, never the same id
    // in other providers. Plain / unknown entries are kept verbatim.
    const parsed = parseScopedKeySelection(currentText, catalog);
    const selected = new Set(parsed.keys);
    const custom = parsed.custom;
    openFormModal({
      title: t("settings.keys.picker_title"),
      subtitle: t("settings.keys.picker_subtitle"),
      bodyHtml: `
        <div class="key-model-picker" data-key-model-picker>
          <div class="key-model-picker-toolbar">
            <input class="control mono" type="search" data-key-model-search placeholder="${escapeHtml(t("settings.keys.picker_search_ph"))}" autocomplete="off" aria-label="${escapeHtml(t("settings.keys.picker_search_ph"))}" />
            <span class="key-model-picker-count mono" data-key-model-count aria-live="polite"></span>
          </div>
          <div class="key-model-picker-actions">
            <button class="button secondary" type="button" data-key-model-select-all>${escapeHtml(t("settings.keys.picker_select_all"))}</button>
            <button class="button secondary" type="button" data-key-model-clear>${escapeHtml(t("settings.keys.picker_clear"))}</button>
            <small>${escapeHtml(t("settings.keys.picker_empty_hint"))}</small>
          </div>
          <div class="key-model-picker-groups" data-key-model-groups></div>
          <div class="empty pad" data-key-model-no-results hidden>${escapeHtml(t("settings.keys.picker_no_results"))}</div>
          <div class="form-actions">
            <button class="button secondary" type="button" data-key-model-cancel>${escapeHtml(t("settings.keys.picker_cancel"))}</button>
            <button class="button primary" type="button" data-key-model-apply>${escapeHtml(t("settings.keys.picker_apply"))}</button>
          </div>
        </div>`,
    });
    const root = el("formModalBody")?.querySelector("[data-key-model-picker]");
    if (!root) return;
    const groupsEl = root.querySelector("[data-key-model-groups]");
    const searchEl = root.querySelector("[data-key-model-search]");
    const countEl = root.querySelector("[data-key-model-count]");
    const noResultsEl = root.querySelector("[data-key-model-no-results]");
    const updateCount = () => {
      if (countEl) countEl.textContent = t("settings.keys.picker_selected", {
        count: selected.size,
      });
    };
    // The catalog can hold thousands of ids: build the DOM ONCE, then only
    // flip `checked` / `hidden`. Rebuilding innerHTML on every click was the
    // source of the visible lag.
    const syncChecks = (onlyId = null) => {
      groupsEl.querySelectorAll("[data-key-model-id]").forEach((box) => {
        const id = box.dataset.keyModelId;
        if (onlyId !== null && id !== onlyId) return;
        const wanted = selected.has(selectionKey(box.dataset.keyModelOwner, id));
        if (box.checked !== wanted) box.checked = wanted;
      });
      groupsEl.querySelectorAll("[data-key-model-group]").forEach((box) => {
        const group = groups.find((item) => item.name === box.dataset.keyModelGroup);
        if (!group) return;
        if (onlyId !== null && !group.models.includes(onlyId)) return;
        const wanted = group.models.every((id) => selected.has(selectionKey(group.name, id)));
        if (box.checked !== wanted) box.checked = wanted;
      });
      updateCount();
    };
    // "Select all" acts on the current search result, not the whole catalog:
    // searching a model id then hitting Select all is how one model is
    // allowed across several providers without any implicit linkage.
    let visibleKeys = new Set();
    const applyFilter = () => {
      const needle = String(searchEl?.value || "").trim().toLowerCase();
      let anyVisible = false;
      visibleKeys = new Set();
      groupsEl.querySelectorAll(".key-model-picker-group").forEach((section) => {
        const groupName = section.dataset.keyModelGroupName || "";
        let groupVisible = false;
        section.querySelectorAll("[data-key-model-id]").forEach((box) => {
          const id = box.dataset.keyModelId || "";
          const show = !needle
            || groupName.toLowerCase().includes(needle)
            || id.toLowerCase().includes(needle);
          const label = box.closest(".key-model-picker-model");
          if (label) label.hidden = !show;
          if (show) {
            groupVisible = true;
            visibleKeys.add(selectionKey(groupName, id));
          }
        });
        section.hidden = !groupVisible;
        if (groupVisible) anyVisible = true;
      });
      if (noResultsEl) noResultsEl.hidden = anyVisible;
    };
    groupsEl.innerHTML = groups.length
      ? groups.map((group) => {
        const label = group.name === "*" ? t("settings.keys.picker_other") : group.name;
        const allChecked = group.models.every((id) => selected.has(selectionKey(group.name, id)));
        return `
            <section class="key-model-picker-group" data-key-model-group-name="${escapeHtml(group.name)}">
              <div class="key-model-picker-group-head">
                <label class="key-model-picker-group-label">
                  <input type="checkbox" data-key-model-group="${escapeHtml(group.name)}" ${allChecked ? "checked" : ""} />
                  <strong>${escapeHtml(label)}</strong>
                  ${group.enabled ? "" : `<span class="badge">${escapeHtml(t("settings.keys.picker_disabled"))}</span>`}
                </label>
                <div class="key-model-picker-group-actions">
                  <span class="mono">${group.models.length}</span>
                </div>
              </div>
              <div class="key-model-picker-models">
                ${group.models.map((id) => `
                  <label class="key-model-picker-model">
                    <input type="checkbox" data-key-model-id="${escapeHtml(id)}" data-key-model-owner="${escapeHtml(group.name)}" ${selected.has(selectionKey(group.name, id)) ? "checked" : ""} />
                    <span class="mono">${escapeHtml(id)}</span>
                  </label>`).join("")}
              </div>
            </section>`;
      }).join("")
      : "";
    updateCount();
    applyFilter();
    searchEl?.addEventListener("input", applyFilter);
    // Delegated change: `selected` is the single source of truth; no DOM is
    // rebuilt, so keyboard focus and scroll position stay put. Every click
    // touches exactly one (provider, model) key — no same-name linkage.
    groupsEl.addEventListener("change", (event) => {
      const target = event.target;
      const groupName = target.getAttribute("data-key-model-group");
      if (groupName !== null) {
        const group = groups.find((item) => item.name === groupName);
        (group?.models || []).forEach((id) => {
          const key = selectionKey(groupName, id);
          if (target.checked) selected.add(key);
          else selected.delete(key);
        });
        syncChecks();
        return;
      }
      const modelId = target.getAttribute("data-key-model-id");
      if (modelId !== null) {
        const key = selectionKey(target.dataset.keyModelOwner, modelId);
        if (target.checked) selected.add(key);
        else selected.delete(key);
        syncChecks(modelId);
      }
    });
    root.querySelector("[data-key-model-select-all]")?.addEventListener("click", () => {
      visibleKeys.forEach((key) => selected.add(key));
      syncChecks();
    });
    root.querySelector("[data-key-model-clear]")?.addEventListener("click", () => {
      selected.clear();
      syncChecks();
    });
    root.querySelector("[data-key-model-cancel]")?.addEventListener("click", closeFormModal);
    root.querySelector("[data-key-model-apply]")?.addEventListener("click", () => {
      const input = form.elements.models;
      if (input) {
        input.value = mergeKeyModelSelection(selectionScopedIds(selected), custom);
        // Mark the drawer dirty so the next 5s poll cannot re-render the form
        // from the stored record and silently drop the new selection.
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
      closeFormModal();
    });
  }

  // 弹层用 fixed 定位贴着「自定义」按钮：工具条是 nowrap+overflow 容器，
  // absolute 子元素会被裁剪，fixed 则不受影响（祖先无 transform/filter）。
  function positionCustomRangePopover(popId, anchorSelector) {
    const pop = el(popId);
    const anchor = document.querySelector(anchorSelector);
    if (!pop || !anchor) return;
    pop.hidden = false;
    const rect = anchor.getBoundingClientRect();
    const width = pop.offsetWidth || 380;
    const height = pop.offsetHeight || 80;
    const left = Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12));
    const top = Math.min(rect.bottom + 8, window.innerHeight - height - 12);
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(Math.max(12, top))}px`;
  }

  function hideCustomRangePopover(popId) {
    const pop = el(popId);
    if (pop && !pop.hidden) pop.hidden = true;
  }

  function positionUsageStatisticsCustomRange() {
    positionCustomRangePopover("usageStatisticsCustomRange", '[data-usage-statistics-range="custom"]');
  }

  function hideUsageStatisticsCustomRange() {
    hideCustomRangePopover("usageStatisticsCustomRange");
  }

  function positionModelUsageCustomRange() {
    positionCustomRangePopover("modelUsageCustomRange", '[data-model-usage-range="custom"]');
  }

  function hideModelUsageCustomRange() {
    hideCustomRangePopover("modelUsageCustomRange");
  }

  function usageStatisticsCustomTimestamp(value, endOfDay = false) {
    const match = String(value || "").match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!match) return 0;
    const date = new Date(
      Number(match[1]),
      Number(match[2]) - 1,
      Number(match[3]),
      endOfDay ? 23 : 0,
      endOfDay ? 59 : 0,
      endOfDay ? 59 : 0,
      endOfDay ? 999 : 0,
    );
    const timestamp = Math.floor(date.getTime() / 1000);
    return Number.isFinite(timestamp) ? timestamp : 0;
  }

  function bindHorizontalSelectorKeys(root, selector) {
    if (!root || root.dataset.boundHorizontalSelectorKeys) return;
    root.dataset.boundHorizontalSelectorKeys = "1";
    root.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const buttons = Array.from(root.querySelectorAll(selector)).filter((button) => !button.disabled);
      const current = buttons.indexOf(document.activeElement);
      if (!buttons.length || current < 0) return;
      event.preventDefault();
      let next = current;
      if (event.key === "Home") next = 0;
      else if (event.key === "End") next = buttons.length - 1;
      else if (event.key === "ArrowRight") next = (current + 1) % buttons.length;
      else next = (current - 1 + buttons.length) % buttons.length;
      buttons[next].focus();
      buttons[next].click();
    });
  }

  function bindUsageStatisticsControls() {
    const tabs = el("statisticsViewTabs");
    bindHorizontalSelectorKeys(tabs, "[data-statistics-view]");
    tabs?.querySelectorAll("[data-statistics-view]").forEach((button) => {
      if (button.dataset.boundStatisticsView) return;
      button.dataset.boundStatisticsView = "1";
      button.addEventListener("click", () => switchStatisticsView(button.dataset.statisticsView || "usage"));
    });
    if (!window.__usageChartResizeBound) {
      window.__usageChartResizeBound = true;
      let resizeTimer = 0;
      window.addEventListener("resize", () => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          if (state.configTab === "models" && state.statisticsView === "usage") renderUsageStatisticsChart();
        }, 180);
      });
    }
    if (tabs && !tabs.dataset.restoredStatisticsView) {
      tabs.dataset.restoredStatisticsView = "1";
      let saved = state.statisticsView || "usage";
      try { saved = localStorage.getItem("proxyConsoleStatisticsView") || saved; } catch (_e) {}
      switchStatisticsView(saved, { persist: false });
    }

    const range = el("usageStatisticsRange");
    bindHorizontalSelectorKeys(range, "[data-usage-statistics-range]");
    if (range && !range.dataset.boundUsageStatisticsRange) {
      range.dataset.boundUsageStatisticsRange = "1";
      range.addEventListener("click", (event) => {
        const button = event.target.closest("[data-usage-statistics-range]");
        if (!button) return;
        state.usageStatisticsRange = button.dataset.usageStatisticsRange || "all";
        state.usageStatisticsBreakdownPage = 0;
        range.querySelectorAll("[data-usage-statistics-range]").forEach((item) => {
          const active = item === button;
          item.classList.toggle("is-active", active);
          item.setAttribute("aria-pressed", active ? "true" : "false");
        });
        const custom = el("usageStatisticsCustomRange");
        if (state.usageStatisticsRange === "custom") {
          // 自定义不直接拉数据：首次点开弹层，再次点击收起，应用后才加载。
          if (custom && custom.hidden) positionUsageStatisticsCustomRange();
          else if (custom) custom.hidden = true;
          return;
        }
        if (custom) custom.hidden = true;
        loadUsageStatistics({ force: true });
      });
    }
    if (!document.body.dataset.boundUsageStatisticsCustomDismiss) {
      document.body.dataset.boundUsageStatisticsCustomDismiss = "1";
      document.addEventListener("pointerdown", (event) => {
        const pop = el("usageStatisticsCustomRange");
        if (!pop || pop.hidden) return;
        if (pop.contains(event.target) || event.target.closest?.('[data-usage-statistics-range="custom"]')) return;
        pop.hidden = true;
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") hideUsageStatisticsCustomRange();
      });
      window.addEventListener("resize", hideUsageStatisticsCustomRange);
      window.addEventListener("scroll", hideUsageStatisticsCustomRange, { passive: true, capture: true });
    }

    const metric = el("usageStatisticsMetric");
    bindHorizontalSelectorKeys(metric, "[data-usage-statistics-metric]");
    if (metric && !metric.dataset.boundUsageStatisticsMetric) {
      metric.dataset.boundUsageStatisticsMetric = "1";
      metric.addEventListener("click", (event) => {
        const button = event.target.closest("[data-usage-statistics-metric]");
        if (!button) return;
        state.usageStatisticsMetric = button.dataset.usageStatisticsMetric || "tokens";
        state.usageStatisticsBreakdownSort = state.usageStatisticsMetric === "requests"
          ? "requests"
          : state.usageStatisticsMetric === "latency" ? "latency" : state.usageStatisticsMetric;
        state.usageStatisticsBreakdownPage = 0;
        metric.querySelectorAll("[data-usage-statistics-metric]").forEach((item) => {
          const active = item === button;
          item.classList.toggle("is-active", active);
          item.setAttribute("aria-pressed", active ? "true" : "false");
        });
        loadUsageStatistics({ force: true });
      });
    }

    const breakdown = el("usageStatisticsBreakdownMode");
    bindHorizontalSelectorKeys(breakdown, "[data-usage-statistics-breakdown]");
    if (breakdown && !breakdown.dataset.boundUsageStatisticsBreakdown) {
      breakdown.dataset.boundUsageStatisticsBreakdown = "1";
      breakdown.addEventListener("click", (event) => {
        const button = event.target.closest("[data-usage-statistics-breakdown]");
        if (!button) return;
        state.usageStatisticsBreakdown = button.dataset.usageStatisticsBreakdown || "model";
        state.usageStatisticsBreakdownPage = 0;
        breakdown.querySelectorAll("[data-usage-statistics-breakdown]").forEach((item) => {
          const active = item === button;
          item.classList.toggle("is-active", active);
          item.setAttribute("aria-pressed", active ? "true" : "false");
        });
        loadUsageStatistics({ force: true });
      });
    }

    document.querySelectorAll("[data-usage-statistics-filter]").forEach((select) => {
      if (select.dataset.boundUsageStatisticsFilter) return;
      select.dataset.boundUsageStatisticsFilter = "1";
      select.addEventListener("change", () => {
        const key = select.dataset.usageStatisticsFilter;
        if (!key) return;
        state.usageStatisticsFilters[key] = select.value || "";
        state.usageStatisticsBreakdownPage = 0;
        loadUsageStatistics({ force: true });
      });
    });

    const refresh = el("usageStatisticsRefresh");
    if (refresh && !refresh.dataset.boundUsageStatisticsRefresh) {
      refresh.dataset.boundUsageStatisticsRefresh = "1";
      refresh.addEventListener("click", () => {
        // 刷新按钮在两个子视图共用：模型数据视图刷新模型用量，其余刷新使用统计。
        if (state.statisticsView === "models") loadModelUsage({ force: true });
        else loadUsageStatistics({ force: true, includeDimensions: true });
      });
    }

    const applyCustom = el("usageStatisticsApplyCustom");
    if (applyCustom && !applyCustom.dataset.boundUsageStatisticsCustom) {
      applyCustom.dataset.boundUsageStatisticsCustom = "1";
      applyCustom.addEventListener("click", () => {
        const startValue = el("usageStatisticsStart")?.value || "";
        const endValue = el("usageStatisticsEnd")?.value || "";
        const start = usageStatisticsCustomTimestamp(startValue);
        const end = usageStatisticsCustomTimestamp(endValue, true);
        if (!start || !end || start >= end) {
          setNotice(t("usage_stats.invalid_custom_range"), "bad");
          return;
        }
        state.usageStatisticsCustomStart = startValue;
        state.usageStatisticsCustomEnd = endValue;
        state.usageStatisticsBreakdownPage = 0;
        hideUsageStatisticsCustomRange();
        loadUsageStatistics({ force: true });
      });
    }

    const clear = el("usageStatisticsClear");
    if (clear && !clear.dataset.boundUsageStatisticsClear) {
      clear.dataset.boundUsageStatisticsClear = "1";
      clear.addEventListener("click", async () => {
        const confirmed = await openConfirmDialog({
          title: t("usage_stats.clear_confirm_title"),
          message: t("usage_stats.clear_confirm_message"),
          acceptLabel: t("confirm.clear"),
        });
        if (!confirmed) return;
        clear.disabled = true;
        try {
          await apiPost("/-/admin/usage-statistics/clear", { confirm: "clear_usage_statistics" });
          state.data.usageStatistics = null;
          state.data.usageStatisticsDimensions = null;
          state.usageStatisticsBreakdownPage = 0;
          setNotice(t("usage_stats.clear_done"), "ok");
          await loadUsageStatistics({ force: true, includeDimensions: true });
        } catch (err) {
          setNotice(t("usage_stats.clear_failed", { error: err.message }), "bad");
        } finally {
          clear.disabled = false;
        }
      });
    }
  }

  async function handleProxyTestRequest(button) {
    // Clicks are handled via a single delegated document-level listener (see
    // installEvents), not per-button listeners: drawer/key-card re-renders
    // swap in fresh button nodes between renderAll passes, and a click on an
    // unbound replacement node used to silently no-op until the next bind.
    if (state.staticDataState !== "ready") {
      setNotice(t("notice.config_loading"), "info");
      return;
    }
    const row = button.closest(".proxy-control-row") || button.parentElement;
    const input = row?.querySelector?.("input[name='proxy'], input[name='key_proxy']");
    const proxy = String(input?.value || "").trim();
    if (!proxy) {
      button.classList.remove("is-ok", "is-bad", "is-testing");
      setNotice(t("notice.proxy_empty"), "info");
      return;
    }
    await runExclusiveUiAction(`proxy-test:${proxy}`, async () => {
      button.disabled = true;
      button.classList.remove("is-ok", "is-bad");
      button.classList.add("is-testing");
      updateDOM(button, refreshSpinner());
      try {
        const resp = await apiPost("/-/admin/proxy/test", { proxy });
        const result = resp.result || {};
        button.classList.toggle("is-ok", Boolean(result.ok));
        button.classList.toggle("is-bad", !result.ok);
        updateDOM(button, iconSvg(result.ok ? "check" : "alert"));
        if (result.ok) {
          setNotice(t("notice.proxy_connected", { latency: fmtCompactMs(result.elapsed_ms || 0) }), "ok");
        } else {
          setNotice(t("notice.proxy_failed", { detail: result.error || `HTTP ${result.status || "-"}` }));
        }
      } catch (err) {
        button.classList.add("is-bad");
        updateDOM(button, iconSvg("alert"));
        setNotice(t("notice.proxy_failed", { detail: err.message }));
      } finally {
        button.classList.remove("is-testing");
        button.disabled = false;
      }
    }, { duplicateNotice: t("notice.action_already_running") });
  }

  function bindProxyTestButtons(root = document) {
    root.querySelectorAll("[data-proxy-test]").forEach((button) => {
      if (!button.innerHTML.trim()) updateDOM(button, iconSvg("activity"));
      // Static config loads lazily; until it arrives the proxy inputs render
      // empty and a test click would silently no-op. Grey the buttons out
      // instead. bindProxyTestButtons runs on every renderAll, so once the
      // config lands the next render re-enables the button.
      const configReady = state.staticDataState === "ready";
      button.disabled = !configReady;
      button.classList.toggle("is-waiting-config", !configReady);
    });
    const modelUsageRange = el("modelUsageRange");
    bindHorizontalSelectorKeys(modelUsageRange, "[data-model-usage-range]");
    if (modelUsageRange && !modelUsageRange.dataset.boundModelUsageRange) {
      modelUsageRange.dataset.boundModelUsageRange = "1";
      modelUsageRange.addEventListener("click", (event) => {
        const button = event.target.closest("[data-model-usage-range]");
        if (!button) return;
        state.modelUsageRange = button.dataset.modelUsageRange || "7d";
        state.modelUsagePage = 0;
        modelUsageRange.querySelectorAll("[data-model-usage-range]").forEach((item) => {
          const active = item === button;
          item.classList.toggle("is-active", active);
          item.setAttribute("aria-pressed", active ? "true" : "false");
        });
        const custom = el("modelUsageCustomRange");
        if (state.modelUsageRange === "custom") {
          // 自定义不直接拉数据：首次点开弹层，再次点击收起，应用后才加载。
          if (custom && custom.hidden) positionModelUsageCustomRange();
          else if (custom) custom.hidden = true;
          return;
        }
        if (custom) custom.hidden = true;
        loadModelUsage({ force: true });
      });
    }
    if (!document.body.dataset.boundModelUsageCustomDismiss) {
      document.body.dataset.boundModelUsageCustomDismiss = "1";
      document.addEventListener("pointerdown", (event) => {
        const pop = el("modelUsageCustomRange");
        if (!pop || pop.hidden) return;
        if (pop.contains(event.target) || event.target.closest?.('[data-model-usage-range="custom"]')) return;
        pop.hidden = true;
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") hideModelUsageCustomRange();
      });
      window.addEventListener("resize", hideModelUsageCustomRange);
      window.addEventListener("scroll", hideModelUsageCustomRange, { passive: true, capture: true });
    }
    const modelUsageApplyCustom = el("modelUsageApplyCustom");
    if (modelUsageApplyCustom && !modelUsageApplyCustom.dataset.boundModelUsageCustom) {
      modelUsageApplyCustom.dataset.boundModelUsageCustom = "1";
      modelUsageApplyCustom.addEventListener("click", () => {
        const startValue = el("modelUsageStart")?.value || "";
        const endValue = el("modelUsageEnd")?.value || "";
        const start = usageStatisticsCustomTimestamp(startValue);
        const end = usageStatisticsCustomTimestamp(endValue, true);
        if (!start || !end || start >= end) {
          setNotice(t("usage_stats.invalid_custom_range"), "bad");
          return;
        }
        state.modelUsageCustomStart = startValue;
        state.modelUsageCustomEnd = endValue;
        state.modelUsagePage = 0;
        hideModelUsageCustomRange();
        loadModelUsage({ force: true });
      });
    }
    document.querySelectorAll("[data-model-usage-filter]").forEach((select) => {
      if (select.dataset.boundModelUsageFilter) return;
      select.dataset.boundModelUsageFilter = "1";
      select.addEventListener("change", () => {
        const key = select.dataset.modelUsageFilter;
        if (!key) return;
        if (key === "provider") state.modelUsageProvider = select.value || "";
        else if (key === "client_format") state.modelUsageFormat = select.value || "";
        state.modelUsagePage = 0;
        loadModelUsage({ force: true });
      });
    });
    const modelUsageApply = el("modelUsageApply");
    if (modelUsageApply && !modelUsageApply.dataset.boundModelUsageApply) {
      modelUsageApply.dataset.boundModelUsageApply = "1";
      modelUsageApply.addEventListener("click", () => {
        state.modelUsageQuery = el("modelUsageQuery")?.value || "";
        state.modelUsageSort = el("modelUsageSort")?.value || "calls";
        state.modelUsagePage = 0;
        loadModelUsage({ force: true });
      });
    }
    const modelUsageQuery = el("modelUsageQuery");
    if (modelUsageQuery && !modelUsageQuery.dataset.boundModelUsageQuery) {
      modelUsageQuery.dataset.boundModelUsageQuery = "1";
      modelUsageQuery.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        state.modelUsageQuery = event.currentTarget.value || "";
        state.modelUsageSort = el("modelUsageSort")?.value || "calls";
        state.modelUsagePage = 0;
        loadModelUsage({ force: true });
      });
    }
  }

  function renderTimeRangeControl() {
    const range = currentTimeRange();
    const label = el("timeRangeLabel");
    if (label) label.textContent = range.label;
    qsa("[data-time-range]").forEach((button) => {
      const active = button.dataset.timeRange === state.timeRange;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function renderMetrics() {
    const metrics = state.data.metrics || {};
    const status = state.data.status || {};
    const counters = metrics.counters || {};
    const providers = status.router?.providers || {};
    const providerValues = Object.values(providers);
    const available = providerValues.filter((p) => p.available && p.enabled).length;
    const traffic = currentTrafficTotal(counters);
    const displaySuccess = traffic.requests > 0 ? Math.min(traffic.success, traffic.requests) : traffic.success;
    const successRate = traffic.requests > 0 ? Math.min(1, traffic.success / traffic.requests) : 1;
    const attemptFailureRate = traffic.attempts > 0 ? traffic.failedAttempts / traffic.attempts : 0;
    const windowLabel = `${state.timeRange} window`;

    el("metricRequests").textContent = fmtInt(traffic.requests);
    el("metricRequestsSub").textContent = `${windowLabel} / ${fmtInt(counters.requests_in_flight)} live`;
    el("metricSuccessRate").textContent = fmtPct(successRate);
    el("metricSuccessSub").textContent = `${fmtInt(displaySuccess)} success in ${state.timeRange}`;
    el("metricAttemptFailureRate").textContent = fmtPct(attemptFailureRate);
    el("metricAttemptSub").textContent = `${fmtInt(traffic.failedAttempts)}/${fmtInt(traffic.attempts)} failed attempts`;
    el("metricProviders").textContent = `${available}/${providerValues.length}`;
    el("metricProvidersSub").textContent = "available";
    const usage = currentUsageTotal(counters);
    el("metricTokens").textContent = fmtTokenCount(usage.total_tokens);
    el("metricTokens").title = `${fmtInt(usage.total_tokens)} tokens`;
    el("metricTokensSub").textContent = `${fmtTokenCount(usage.input_tokens)} input / ${fmtTokenCount(usage.output_tokens)} output`;
    el("metricTokensSub").title = `${fmtInt(usage.input_tokens)} input / ${fmtInt(usage.output_tokens)} output`;
    el("metricCost").textContent = fmtCost(usage.cost_usd);
    el("metricCostSub").textContent = usage.cost_usd > 0 ? "estimated from configured pricing" : "pricing not configured";
    setMetricProgress("metricRequests", traffic.requests > 0 ? 1 : 0);
    setMetricProgress("metricSuccessRate", successRate);
    setMetricProgress("metricAttemptFailureRate", attemptFailureRate);
    setMetricProgress("metricProviders", providerValues.length ? available / providerValues.length : 0);
    setMetricProgress("metricTokens", usage.total_tokens > 0 ? Math.max(0.08, usage.output_tokens / usage.total_tokens) : 0);
    setMetricProgress("metricCost", usage.cost_usd > 0 ? 1 : 0);
  }

  function setMetricProgress(valueId, value) {
    const node = el(valueId);
    const card = node?.closest(".metric");
    if (!card) return;
    const pct = Math.max(0, Math.min(100, Number(value || 0) * 100));
    card.style.setProperty("--metric-progress", `${pct}%`);
  }

  function renderOverviewVisuals() {
    const target = el("overviewVisuals");
    if (!target) return;
    const metrics = state.data.metrics || {};
    const counters = metrics.counters || {};
    const status = state.data.status || {};
    const providers = Object.values(status.router?.providers || {});
    const traffic = currentTrafficTotal(counters);
    const usage = currentUsageTotal(counters);
    const displaySuccess = traffic.requests > 0 ? Math.min(traffic.success, traffic.requests) : traffic.success;
    const displayFailed = traffic.requests > 0 ? Math.max(0, traffic.requests - displaySuccess) : traffic.failed;
    const successRate = traffic.requests > 0 ? Math.min(1, traffic.success / traffic.requests) : 1;
    const providerCount = providers.length;
    const providerAvailable = providers.filter((p) => p.available && p.enabled).length;
    let keyTotal = 0;
    let keyUsable = 0;
    providers.forEach((provider) => {
      const keys = Array.isArray(provider.keys) ? provider.keys : [];
      keyTotal += keys.length;
      keyUsable += keys.filter((key) => key.available && key.runtime_enabled).length;
    });
    const recent = Array.isArray(state.data.metricsFull?.recent_requests) ? state.data.metricsFull.recent_requests : [];
    const latencySamples = recent
      .map(firstByteMsFromRequest)
      .filter((value) => value > 0)
      .slice(-60);
    const latestLatency = latencySamples.length ? latencySamples[latencySamples.length - 1] : null;
    const avgLatency = latencySamples.length
      ? Math.round(latencySamples.reduce((sum, value) => sum + value, 0) / latencySamples.length)
      : null;
    const maxLatency = latencySamples.length ? Math.max(...latencySamples) : null;
    const providerPct = providerCount ? providerAvailable / providerCount : 0;
    const keyPct = keyTotal ? keyUsable / keyTotal : 0;
    const healthTone =
      providerPct >= 0.9 && keyPct >= 0.9
        ? "ok"
        : providerPct >= 0.5 && keyPct >= 0.5
        ? "warn"
        : providerPct > 0 && keyPct > 0
        ? "soft"
        : "bad";
    const tsBuckets = Array.isArray(state.data.timeseries?.buckets) ? state.data.timeseries.buckets : [];
    const sparkTokens = kettuMiniSparklineSvg(tsBuckets.map((b) => Number(b.total_tokens || b.usage?.total_tokens || 0)));
    const sparkReqs = kettuMiniSparklineSvg(tsBuckets.map((b) => Number(b.requests || 0)));
    const sparkLat = kettuMiniSparklineSvg(
      latencySamples.length
        ? latencySamples
        : tsBuckets.map((b) => Number(b.avg_first_event_ms || b.avg_latency_ms || 0)),
    );
    const keyBarHtml = keyTotal > 0
      ? `<span class="kettu-kpi-bar" aria-hidden="true"><i class="tone-${escapeHtml(healthTone === "bad" ? "danger" : healthTone === "soft" ? "warning" : healthTone === "warn" ? "info" : "success")}" style="width:${svgNum(keyPct * 100)}%"></i></span>`
      : "";
    updateDOM(target, `
      ${overviewMetricCard(
        t("traffic.total_tokens"),
        fmtTokenCount(usage.total_tokens),
        `${fmtTokenCount(usage.input_tokens)} ${t("traffic.input")} · ${fmtTokenCount(usage.output_tokens)} ${t("traffic.output")}`,
        "compat",
        "layers",
        `${fmtInt(usage.total_tokens)} ${t("traffic.tokens")}`,
        `${fmtInt(usage.input_tokens)} ${t("traffic.input")} · ${fmtInt(usage.output_tokens)} ${t("traffic.output")}`,
        "token",
        "token",
        sparkTokens,
      )}
      ${overviewMetricCard(t("kpi.success_rate"), fmtPct(successRate), `${fmtInt(displaySuccess)} ${t("metric.success")} / ${fmtInt(displayFailed)} ${t("traffic.failed")}`, successRate >= 0.98 ? "success" : successRate >= 0.95 ? "info" : successRate >= 0.85 ? "warning" : "danger", "check-circle", "", "", "percent", "success", sparkReqs)}
      ${overviewMetricCard(t("kpi.first_byte"), latestLatency === null ? "-" : fmtMs(latestLatency), avgLatency === null ? t("kpi.no_samples") : `avg ${fmtMs(avgLatency)} / max ${fmtMs(maxLatency)}`, toneForLatency(avgLatency || latestLatency || 0), "zap", "", "", "latency", "plain", sparkLat)}
      ${overviewMetricCard(t("kpi.active_keys"), `${fmtInt(keyUsable)}/${fmtInt(keyTotal)}`, `${fmtInt(providerAvailable)}/${fmtInt(providerCount)} ${t("metric.providers")}`, healthTone === "bad" ? "danger" : healthTone === "soft" ? "warning" : healthTone === "warn" ? "info" : "success", "key-round", "", "", "ratio", "key", keyBarHtml)}
    `);
  }

  function overviewMetricCard(label, value, hint, tone, icon, valueTitle = "", hintTitle = "", valueKind = "plain", hintKind = "plain", extraVisual = "") {
    const safeTone = ["compat", "success", "warning", "danger", "info"].includes(tone) ? tone : "info";
    return `
      <button type="button" class="visual-card accent-${escapeHtml(safeTone)}"
        ${valueKind === "token" ? "data-open-usage" : ""}
        data-view-target="${valueKind === "ratio" ? "providers" : valueKind === "token" ? "config" : "requests"}">
        <span class="metric-jump">${iconSvg("arrow-up-right")}</span>
        <span class="metric-header">
          <span class="metric-label">${escapeHtml(label)}</span>
          <span class="metric-icon tone-${escapeHtml(safeTone)}">${iconSvg(icon || "activity")}</span>
        </span>
        <span class="metric-val-row">
          <strong class="metric-val metric-val-${escapeHtml(valueKind)}"${valueTitle ? ` title="${escapeHtml(valueTitle)}"` : ""}>${overviewMetricValue(value, valueKind)}</strong>
          ${extraVisual || ""}
        </span>
        <small class="metric-sub metric-sub-${escapeHtml(hintKind)}"${hintTitle ? ` title="${escapeHtml(hintTitle)}"` : ""}>${overviewMetricHint(hint, safeTone, hintKind)}</small>
      </button>
    `;
  }

  function overviewMetricValue(value, kind) {
    const text = String(value ?? "-");
    if (kind === "ratio" && text.includes("/")) {
      const [primary, ...rest] = text.split("/");
      return `<span class="metric-val-main">${escapeHtml(primary.trim())}</span><span class="metric-val-secondary">/ ${escapeHtml(rest.join("/").trim())}</span>`;
    }
    const suffixPattern = kind === "percent"
      ? /^(.*?)(%)$/
      : kind === "latency"
        ? /^(.*?)(ms|s)$/i
        : kind === "token"
          ? /^(.*?)([kmbt])$/i
          : null;
    const match = suffixPattern ? text.match(suffixPattern) : null;
    if (!match) return `<span class="metric-val-main">${escapeHtml(text)}</span>`;
    return `<span class="metric-val-main">${escapeHtml(match[1])}</span><span class="metric-val-unit">${escapeHtml(match[2])}</span>`;
  }

  function overviewMetricHint(hint, tone, kind) {
    const text = String(hint ?? "");
    if (kind === "success") {
      const [positive, ...rest] = text.split(" / ");
      const failure = rest.join(" / ");
      return `<span class="metric-sub-positive">${escapeHtml(positive)}</span>${failure ? `<span class="metric-sub-divider">/</span><span>${escapeHtml(failure)}</span>` : ""}`;
    }
    if (kind === "token") return `${metricDot("success")}<span>${escapeHtml(text)}</span>`;
    if (kind === "key") {
      const match = text.match(/^(\S+)\s+(.*)$/);
      if (match) return `<span class="metric-sub-positive">${escapeHtml(match[1])}</span><span>${escapeHtml(match[2])}</span>`;
    }
    return `<span>${escapeHtml(text)}</span>`;
  }

  function metricDot(tone) {
    const safeTone = ["compat", "danger", "warning", "success"].includes(tone) ? tone : "info";
    return `<span class="metric-dot ${safeTone}"></span>`;
  }

  function visualProgressCard(label, value, hint, ratio, tone, icon) {
    const pct = Math.max(0, Math.min(100, Number(ratio || 0) * 100));
    return `
      <article class="visual-card visual-progress-card tone-${escapeHtml(tone || "neutral")}">
        <div class="visual-card-icon tone-${escapeHtml(tone === "ok" ? "success" : tone === "warn" ? "warning" : tone === "bad" ? "danger" : tone || "neutral")}">${iconSvg(icon || "activity")}</div>
        <div>
          <span>${escapeHtml(label)}</span>
          <strong>${escapeHtml(value)}</strong>
          <small>${escapeHtml(hint)}</small>
          <div class="visual-progress" style="--progress:${svgNum(pct)}%"></div>
        </div>
      </article>
    `;
  }

  let lastTrafficInputs;
  function renderTrafficChart() {
    const series = state.data.timeseries || {};
    const buckets = Array.isArray(series.buckets) ? series.buckets : [];
    const recent = Array.isArray(state.data.metricsFull?.recent_requests) ? state.data.metricsFull.recent_requests : [];
    const target = el("trafficChart");
    if (!target) return;
    // Polls replace snapshots. Only reuse a chart with a fixed, populated
    // window; fallback charts also depend on live counters and wall time.
    const inputs = [target, series, state.timeRange, state.trafficChartMode, getLang()];
    if (lastTrafficInputs && inputs.every((value, i) => value === lastTrafficInputs[i])) return;
    lastTrafficInputs = null;
    const chartWindow = el("chartWindow");
    const bucketS = Number(series.bucket_s || 60);
    const sourceLabel = series.source === "sqlite" ? "sqlite history" : "memory";

    let chartBuckets = buckets.map((bucket) => {
      const start = Number(bucket.start || 0);
      const end = Number(bucket.end || (start ? start + bucketS : 0));
      const usage = usageFrom(bucket.usage || {});
      const success = Number(bucket.success || 0);
      const failed = Number(bucket.failed || 0);
      const requests = Number(bucket.requests || success + failed || 0);
      return {
        ts: start + Math.max(0, end - start) / 2,
        start,
        end,
        requests,
        success,
        failed,
        input: usage.input_tokens,
        output: usage.output_tokens,
        total_tokens: usage.total_tokens,
        cost_usd: usage.cost_usd,
        first_byte_ms_avg: Number(bucket.first_byte_ms_avg || 0),
      };
    });

    const hasUsage = chartBuckets.some((bucket) => bucket.total_tokens > 0);
    const recentSorted = hasUsage ? [] : recent
      .filter((request) => Number(request.finished_at || 0) > 0)
      .sort((a, b) => Number(a.finished_at || 0) - Number(b.finished_at || 0));
    const bucketHasSignal = chartBuckets.some((bucket) =>
      Number(bucket.requests || 0) ||
      Number(bucket.success || 0) ||
      Number(bucket.failed || 0) ||
      Number(bucket.input || 0) ||
      Number(bucket.output || 0) ||
      Number(bucket.total_tokens || 0)
    );
    const range = currentTimeRange();
    const nowTs = Date.now() / 1000;
    const windowFirstTs = Number(chartBuckets[0]?.start || (nowTs - range.bucket_s * range.buckets));
    const windowLastTs = Number(chartBuckets[chartBuckets.length - 1]?.end || nowTs);
    const recentInWindow = recentSorted.filter((request) => {
      const ts = Number(request.finished_at || 0);
      return ts >= windowFirstTs && ts <= windowLastTs;
    });
    const useRecentSamples = !bucketHasSignal && recentInWindow.length > 0;

    if (useRecentSamples) {
      chartBuckets = recentInWindow.slice(-72).map((request) => {
        const ts = Number(request.finished_at || 0);
        const usage = usageFrom(request);
        const statusCode = Number(request.status_code || 0);
        const failed = request.status === "success" || (statusCode > 0 && statusCode < 400) ? 0 : 1;
        return {
          ts,
          start: ts,
          end: ts,
          requests: 1,
          success: failed ? 0 : 1,
          failed,
          input: usage.input_tokens,
          output: usage.output_tokens,
          total_tokens: usage.total_tokens,
          cost_usd: usage.cost_usd,
          first_byte_ms_avg: Number(request.first_byte_ms || 0),
        };
      });
    }

    if (chartBuckets.length && !chartBuckets.some((bucket) => Number(bucket.total_tokens || 0) > 0)) {
      const firstTs = Number(chartBuckets[0]?.start || chartBuckets[0]?.ts || 0);
      const lastTs = Number(chartBuckets[chartBuckets.length - 1]?.end || chartBuckets[chartBuckets.length - 1]?.ts || firstTs);
      const bucketTimes = chartBuckets.map((bucket) => Number(bucket.ts || 0));
      const nearestBucket = (timestamp) => {
        let low = 0;
        let high = bucketTimes.length;
        while (low < high) {
          const middle = (low + high) >> 1;
          if (bucketTimes[middle] < timestamp) low = middle + 1;
          else high = middle;
        }
        if (low <= 0) return chartBuckets[0];
        if (low >= bucketTimes.length) return chartBuckets[chartBuckets.length - 1];
        return timestamp - bucketTimes[low - 1] <= bucketTimes[low] - timestamp
          ? chartBuckets[low - 1]
          : chartBuckets[low];
      };
      recentSorted
        .filter((request) => Number(request.finished_at || 0) >= firstTs && Number(request.finished_at || 0) <= lastTs)
        .forEach((request) => {
          const ts = Number(request.finished_at || 0);
          const usage = usageFrom(request);
          if (!ts || !usage.total_tokens) return;
          const bucket = nearestBucket(ts);
          if (!bucket) return;
          bucket.input += usage.input_tokens;
          bucket.output += usage.output_tokens;
          bucket.total_tokens += usage.total_tokens;
          bucket.cost_usd += usage.cost_usd;
        });
    }

    if (!chartBuckets.length) {
      if (chartWindow) chartWindow.textContent = `${currentTimeRange().label} / no samples`;
      updateDOM(target, `
        <div class="traffic-chart-shell traffic-workspace-empty">
          <strong>No traffic in this window</strong>
          <span>Choose a wider time range or wait for the next completed request.</span>
        </div>
      `);
      return;
    }

    const totals = chartBuckets.reduce((memo, bucket) => {
      memo.requests += Number(bucket.requests || 0);
      memo.success += Number(bucket.success || 0);
      memo.failed += Number(bucket.failed || 0);
      memo.input += Number(bucket.input || 0);
      memo.output += Number(bucket.output || 0);
      memo.total_tokens += Number(bucket.total_tokens || 0);
      memo.cost_usd += Number(bucket.cost_usd || 0);
      return memo;
    }, { requests: 0, success: 0, failed: 0, input: 0, output: 0, total_tokens: 0, cost_usd: 0 });
    totals.total_tokens = Math.max(totals.total_tokens, totals.input + totals.output);
    const windowUsage = {
      input_tokens: totals.input,
      output_tokens: totals.output,
      total_tokens: totals.total_tokens,
      cost_usd: totals.cost_usd,
    };
    const displayUsage = windowUsage.total_tokens > 0 ? windowUsage : currentUsageTotal(state.data.metrics?.counters || {});
    const successRate = totals.requests ? Math.min(1, totals.success / totals.requests) : 1;
    const latencySamples = chartBuckets.filter((bucket) => Number(bucket.requests || 0) > 0 && Number(bucket.first_byte_ms_avg || 0) > 0);
    const latencyRequests = latencySamples.reduce((sum, bucket) => sum + Number(bucket.requests || 0), 0);
    const avgLatency = latencyRequests
      ? latencySamples.reduce((sum, bucket) => sum + Number(bucket.first_byte_ms_avg || 0) * Number(bucket.requests || 0), 0) / latencyRequests
      : 0;
    const firstTs = Number(chartBuckets[0]?.start || chartBuckets[0]?.ts || 0);
    const lastTs = Number(chartBuckets[chartBuckets.length - 1]?.end || chartBuckets[chartBuckets.length - 1]?.ts || firstTs);
    if (chartWindow) {
      chartWindow.textContent = useRecentSamples
        ? `${currentTimeRange().label} / recent requests`
        : `${currentTimeRange().label} / ${sourceLabel}`;
    }

    updateDOM(target, renderTrafficComboChart({
      buckets: chartBuckets,
      firstTs,
      lastTs,
      width: 1120,
      height: 360,
      pad: { top: 24, right: 96, bottom: 32, left: 72 },
      sourceLabel: useRecentSamples ? "recent requests" : sourceLabel,
      windowLabel: currentTimeRange().label,
      summary: {
        requests: totals.requests,
        success: totals.success,
        failed: totals.failed,
        successRate,
        avgLatency,
        input: displayUsage.input_tokens,
        output: displayUsage.output_tokens,
        totalTokens: displayUsage.total_tokens,
        costUsd: displayUsage.cost_usd,
      },
    }));

    bindTrafficModeControls(target, {
      getMode: () => state.trafficChartMode,
      setMode: (mode) => {
        state.trafficChartMode = mode;
        renderTrafficChart();
      },
    });
    bindTrafficChartInspection(target);
    if (hasUsage) {
      lastTrafficInputs = inputs;
    }
  }

  const inspectedCharts = new WeakSet();
  function bindTrafficChartInspection(target) {
    const shell = target?.querySelector(".traffic-chart-shell");
    const tooltip = shell?.querySelector("[data-traffic-tooltip]");
    const guide = shell?.querySelector("[data-traffic-guide]");
    if (!shell || !tooltip || !guide || inspectedCharts.has(shell)) return;
    inspectedCharts.add(shell);
    const time = tooltip.querySelector("[data-traffic-tooltip-time]");
    const rows = Array.from(tooltip.querySelectorAll("[data-traffic-tooltip-row]"));

    const hide = () => {
      tooltip.hidden = true;
      guide.classList.remove("is-visible");
    };
    const show = (bucket) => {
      if (!bucket) return;
      const x = Number(bucket.dataset.trafficBucketX || 0);
      shell.style.setProperty("--traffic-inspect-x", `${Math.max(0, Math.min(100, x))}%`);
      guide.setAttribute("x1", bucket.dataset.trafficBucketSvgX || "0");
      guide.setAttribute("x2", bucket.dataset.trafficBucketSvgX || "0");
      guide.classList.add("is-visible");
      if (time) time.textContent = bucket.dataset.trafficBucketTime || "-";
      const values = shell.dataset.trafficCurrentMode === "tokens"
        ? [
            ["Total tokens", bucket.dataset.trafficBucketTokens || "0"],
            ["Input", bucket.dataset.trafficBucketInput || "0"],
            ["Output", bucket.dataset.trafficBucketOutput || "0"],
            ["Est. cost", bucket.dataset.trafficBucketCost || "$0"],
          ]
        : [
            ["Requests", bucket.dataset.trafficBucketRequests || "0"],
            ["Successful", bucket.dataset.trafficBucketSuccess || "0"],
            ["Failed", bucket.dataset.trafficBucketFailed || "0"],
            ["Avg latency", bucket.dataset.trafficBucketLatency || "-"],
          ];
      rows.forEach((row, index) => {
        const [label, value] = values[index] || ["", ""];
        const labelNode = row.querySelector("span");
        const valueNode = row.querySelector("strong");
        if (labelNode) labelNode.textContent = label;
        if (valueNode) valueNode.textContent = value;
      });
      tooltip.hidden = false;
    };

    // SVG buckets change on refresh. Delegate once to the surviving shell.
    const inspect = (event) => show(event.target.closest("[data-traffic-bucket]"));
    shell.addEventListener("pointerover", inspect);
    shell.addEventListener("focusin", inspect);
    shell.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && event.target.matches("[data-traffic-bucket]")) {
        hide();
        event.target.blur();
      }
    });
    shell.addEventListener("pointerleave", hide);
    shell.addEventListener("focusout", (event) => {
      if (!shell.contains(event.relatedTarget)) hide();
    });
  }

  function svgNum(value) {
    return Number(value || 0).toFixed(2).replace(/\.?0+$/, "");
  }

  function smoothSvgPath(points, minY, maxY, curveFactor = 1 / 6) {
    if (!points.length) return "";
    if (points.length === 1) return `M ${svgNum(points[0].x)} ${svgNum(points[0].y)}`;
    const clampY = (value) => Math.max(minY, Math.min(maxY, Number(value || 0)));
    let path = `M ${svgNum(points[0].x)} ${svgNum(points[0].y)}`;
    for (let i = 0; i < points.length - 1; i += 1) {
      const p0 = points[i - 1] || points[i];
      const p1 = points[i];
      const p2 = points[i + 1];
      const p3 = points[i + 2] || p2;
      const cp1x = p1.x + (p2.x - p0.x) * curveFactor;
      const cp1y = clampY(p1.y + (p2.y - p0.y) * curveFactor);
      const cp2x = p2.x - (p3.x - p1.x) * curveFactor;
      const cp2y = clampY(p2.y - (p3.y - p1.y) * curveFactor);
      path += ` C ${svgNum(cp1x)} ${svgNum(cp1y)}, ${svgNum(cp2x)} ${svgNum(cp2y)}, ${svgNum(p2.x)} ${svgNum(p2.y)}`;
    }
    return path;
  }

  function trafficDisplayBuckets(buckets) {
    const source = Array.isArray(buckets) ? buckets : [];
    if (state.timeRange !== "7d" || source.length <= 8) return source;

    const groups = Array.from({ length: 8 }, () => []);
    source.forEach((bucket, index) => {
      const groupIndex = Math.round((index * (groups.length - 1)) / Math.max(1, source.length - 1));
      groups[groupIndex].push(bucket);
    });

    return groups.map((group, groupIndex) => {
      const representativeIndex = Math.round((groupIndex * (source.length - 1)) / (groups.length - 1));
      const representative = source[representativeIndex] || group[0] || {};
      const totals = group.reduce((memo, bucket) => {
        const requests = Number(bucket.requests || 0);
        const latency = Number(bucket.first_byte_ms_avg || 0);
        memo.requests += requests;
        memo.success += Number(bucket.success || 0);
        memo.failed += Number(bucket.failed || 0);
        memo.input += Number(bucket.input || 0);
        memo.output += Number(bucket.output || 0);
        memo.total_tokens += Number(bucket.total_tokens || 0);
        memo.cost_usd += Number(bucket.cost_usd || 0);
        if (requests > 0 && latency > 0) {
          memo.latencyTotal += latency * requests;
          memo.latencyRequests += requests;
        }
        return memo;
      }, {
        requests: 0,
        success: 0,
        failed: 0,
        input: 0,
        output: 0,
        total_tokens: 0,
        cost_usd: 0,
        latencyTotal: 0,
        latencyRequests: 0,
      });
      return {
        ts: Number(representative.ts || representative.start || 0),
        start: Number(representative.start || representative.ts || 0),
        end: Number(representative.end || representative.ts || 0),
        requests: totals.requests,
        success: totals.success,
        failed: totals.failed,
        input: totals.input,
        output: totals.output,
        total_tokens: totals.total_tokens,
        cost_usd: totals.cost_usd,
        first_byte_ms_avg: totals.latencyRequests ? totals.latencyTotal / totals.latencyRequests : 0,
        displayBucket: true,
      };
    });
  }

  function renderTrafficComboChart(options) {
    const width = Number(options.width || 1120);
    const height = Number(options.height || 360);
    const pad = options.pad || { top: 32, right: 72, bottom: 48, left: 72 };
    const firstTs = Number(options.firstTs || 0);
    const lastTs = Number(options.lastTs || firstTs);
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;
    const buckets = trafficDisplayBuckets(options.buckets);
    const summary = options.summary || {};
    const requestMode = state.trafficChartMode === "requests";
    const workspaceTitle = requestMode ? t("traffic.request_volume") : t("traffic.token_usage");
    const workspaceSubtitle = `${options.windowLabel || currentTimeRange().label} / ${options.sourceLabel || "history"}`;
    const workspaceMetrics = requestMode
      ? [
          { label: t("traffic.requests"), value: fmtInt(summary.requests), hint: t("traffic.total"), icon: "activity", tone: "tone-info" },
          { label: t("traffic.success"), value: fmtInt(summary.success), hint: fmtPct(summary.successRate), icon: "check", tone: "tone-success" },
          { label: t("traffic.failed"), value: fmtInt(summary.failed), hint: fmtPct(1 - Number(summary.successRate || 0)), icon: "alert", tone: "tone-danger" },
          { label: t("traffic.avg_latency"), value: fmtMs(summary.avgLatency), hint: t("traffic.first_byte"), icon: "clock", tone: "tone-warning" },
        ]
      : [
          { label: t("traffic.total_tokens"), value: fmtTokenCount(summary.totalTokens), hint: fmtInt(summary.totalTokens), icon: "bolt", tone: "tone-compat" },
          { label: t("traffic.input"), value: fmtTokenCount(summary.input), hint: t("traffic.tokens"), icon: "arrow-down", tone: "tone-info" },
          { label: t("traffic.output"), value: fmtTokenCount(summary.output), hint: t("traffic.tokens"), icon: "arrow-up", tone: "tone-compat" },
          { label: t("traffic.estimated_cost"), value: fmtCost(summary.costUsd), hint: t("traffic.window"), icon: "dollar", tone: "tone-success" },
        ];

    const xFor = (bucket, index, total) => {
      const ts = Number(bucket.ts || 0);
      if (bucket.displayBucket) return pad.left + (total > 1 ? (index / (total - 1)) * plotW : plotW / 2);
      if (lastTs > firstTs && ts) return pad.left + ((ts - firstTs) / (lastTs - firstTs)) * plotW;
      return pad.left + (total > 1 ? (index / (total - 1)) * plotW : plotW / 2);
    };

    const enriched = buckets.map((bucket, index) => ({
      ...bucket,
      x: xFor(bucket, index, buckets.length),
    }));
    const inspectableBuckets = enriched.filter((bucket) => (
      requestMode
        ? Number(bucket.requests || 0) > 0 || Number(bucket.first_byte_ms_avg || 0) > 0
        : Number(bucket.total_tokens || 0) > 0
          || Number(bucket.input || 0) > 0
          || Number(bucket.output || 0) > 0
          || Number(bucket.cost_usd || 0) > 0
    ));
    const inspectionSlot = buckets.length ? plotW / buckets.length : plotW;
    const inspectionWidth = Math.max(3, inspectionSlot);
    const inspectionTargets = inspectableBuckets.map((bucket) => {
      const time = fmtDate(bucket.start || bucket.ts);
      const requestLabel = `${time}, ${fmtInt(bucket.requests)} requests, ${fmtInt(bucket.success)} successful, ${fmtInt(bucket.failed)} failed, ${fmtMs(bucket.first_byte_ms_avg)} average latency`;
      const tokenLabel = `${time}, ${fmtInt(bucket.total_tokens)} total tokens, ${fmtInt(bucket.input)} input, ${fmtInt(bucket.output)} output, ${fmtCost(bucket.cost_usd)} estimated cost`;
      return `
        <rect class="traffic-inspection-target"
          x="${svgNum(bucket.x - inspectionWidth / 2)}" y="${svgNum(pad.top)}"
          width="${svgNum(inspectionWidth)}" height="${svgNum(plotH)}"
          fill="transparent" tabindex="0" role="button"
          aria-label="${escapeHtml(requestMode ? requestLabel : tokenLabel)}"
          data-traffic-bucket
          data-traffic-bucket-x="${svgNum((bucket.x / width) * 100)}"
          data-traffic-bucket-svg-x="${svgNum(bucket.x)}"
          data-traffic-bucket-time="${escapeHtml(time)}"
          data-traffic-bucket-requests="${escapeHtml(fmtInt(bucket.requests))}"
          data-traffic-bucket-success="${escapeHtml(fmtInt(bucket.success))}"
          data-traffic-bucket-failed="${escapeHtml(fmtInt(bucket.failed))}"
          data-traffic-bucket-latency="${escapeHtml(bucket.first_byte_ms_avg ? fmtMs(bucket.first_byte_ms_avg) : "-")}"
          data-traffic-bucket-tokens="${escapeHtml(fmtInt(bucket.total_tokens))}"
          data-traffic-bucket-input="${escapeHtml(fmtInt(bucket.input))}"
          data-traffic-bucket-output="${escapeHtml(fmtInt(bucket.output))}"
          data-traffic-bucket-cost="${escapeHtml(fmtCost(bucket.cost_usd))}"></rect>
      `;
    }).join("");

    const safeMax = (values, fallback = 1) => Math.max(fallback, ...values.map((value) => Number(value || 0)));
    const barBaseline = height - pad.bottom;
    const demoCurveFactor = 0.1;

    let svgContent = "";
    let legendItems = [];

    if (state.trafficChartMode === "requests") {
      const requestMax = niceChartMax(Math.max(4, safeMax(buckets.map((b) => b.requests), 1) * 1.15));
      const latencyMax = chartScaleMax(buckets.map((bucket) => bucket.first_byte_ms_avg), { fallback: 1000, nice: true });

      const yBar = (value) => barBaseline - (Number(value || 0) / Math.max(1, requestMax)) * plotH;
      const yLatency = (value) => barBaseline - (Number(value || 0) / Math.max(1, latencyMax)) * plotH;

      const requestLabels = Array.from({ length: 6 }, (_, index) => (requestMax * index) / 5);

      // Draw grid lines and left Y axis labels (Requests)
      const gridAndLabels = requestLabels.map((label) => `
        <line class="axis traffic-grid-line" x1="${pad.left}" y1="${yBar(label)}" x2="${width - pad.right}" y2="${yBar(label)}"></line>
        <text class="traffic-axis-label" x="${pad.left - 14}" y="${yBar(label) + 4}" text-anchor="end">${escapeHtml(fmtInt(label))}</text>
      `).join("");

      // Trend lines stay legible across sparse multi-day windows where bars
      // otherwise collapse into isolated pixels.
      const successPoints = enriched.map((bucket) => ({
        x: bucket.x,
        y: yBar(Math.max(0, Number(bucket.requests || 0) - Number(bucket.failed || 0))),
        value: Math.max(0, Number(bucket.requests || 0) - Number(bucket.failed || 0)),
        start: bucket.start,
        ts: bucket.ts,
      }));
      const failurePoints = enriched.map((bucket) => ({
        x: bucket.x,
        y: yBar(Math.min(Number(bucket.requests || 0), Number(bucket.failed || 0))),
        value: Math.min(Number(bucket.requests || 0), Number(bucket.failed || 0)),
        start: bucket.start,
        ts: bucket.ts,
      }));
      const successPath = smoothSvgPath(successPoints, pad.top, barBaseline, demoCurveFactor);
      const failurePath = smoothSvgPath(failurePoints, pad.top, barBaseline, demoCurveFactor);
      const hasFailures = failurePoints.some((point) => point.value > 0);
      const successAreaPath = successPath && successPoints.length > 1
        ? `${successPath} L ${svgNum(successPoints[successPoints.length - 1].x)} ${svgNum(barBaseline)} L ${svgNum(successPoints[0].x)} ${svgNum(barBaseline)} Z`
        : "";
      const requestTrends = `
        ${successAreaPath ? `<path class="traffic-success-area" d="${successAreaPath}"></path>` : ""}
        ${successPath ? `<path class="traffic-success-line" d="${successPath}"></path>` : ""}
        ${hasFailures && failurePath ? `<path class="traffic-failure-line" d="${failurePath}"></path>` : ""}
        ${successPoints.length <= 64 ? successPoints.filter((point) => point.value > 0).map((point) => `<circle class="traffic-trend-dot traffic-success-dot" cx="${svgNum(point.x)}" cy="${svgNum(point.y)}" r="3"></circle>`).join("") : ""}
        ${hasFailures && failurePoints.length <= 64 ? failurePoints.filter((point) => point.value > 0).map((point) => `<circle class="traffic-trend-dot traffic-failure-dot" cx="${svgNum(point.x)}" cy="${svgNum(point.y)}" r="3"></circle>`).join("") : ""}
      `;

      // Draw latency line & area
      const latencyPoints = enriched.map((bucket) => {
        const value = Number(bucket.requests || 0) > 0
          ? Math.max(0, Number(bucket.first_byte_ms_avg || 0))
          : 0;
        return {
          x: bucket.x,
          y: yLatency(value),
          value,
          start: bucket.start,
          ts: bucket.ts,
        };
      });
      const latencyPath = smoothSvgPath(latencyPoints, pad.top, barBaseline, demoCurveFactor);
      const latencyAreaPath = latencyPath && latencyPoints.length > 1
        ? `${latencyPath} L ${svgNum(latencyPoints[latencyPoints.length - 1].x)} ${svgNum(barBaseline)} L ${svgNum(latencyPoints[0].x)} ${svgNum(barBaseline)} Z`
        : "";
      const latencyArea = latencyAreaPath
        ? `<path class="traffic-latency-region" d="${latencyAreaPath}"></path>`
        : "";
      const latencyLine = latencyPath
        ? `<path class="traffic-latency-line" d="${latencyPath}"></path>`
        : "";
      const latencyDots = latencyPoints.length <= 64
        ? latencyPoints.filter((point) => point.value > 0).map((point) => `
            <circle class="traffic-trend-dot traffic-latency-dot" cx="${svgNum(point.x)}" cy="${svgNum(point.y)}" r="3">
              <title>${escapeHtml(`${fmtDate(point.start || point.ts)} Avg Latency: ${fmtMs(point.value)}`)}</title>
            </circle>
          `).join("")
        : "";
      const latencyLabels = [0, latencyMax / 2, latencyMax].map((label) => `
        <text class="traffic-axis-label traffic-axis-label-info" x="${width - pad.right + 14}" y="${yLatency(label) + 4}">${escapeHtml(fmtMs(label))}</text>
      `).join("");

      svgContent = `
        ${gridAndLabels}
        ${latencyLabels}
        ${latencyArea}
        ${requestTrends}
        ${latencyLine}
        ${latencyDots}
      `;

      legendItems = [
        { dotClass: "traffic-success-legend", label: t("traffic.success_requests") },
        ...(hasFailures ? [{ dotClass: "traffic-failure-legend", label: t("traffic.failures") }] : []),
        { dotClass: "traffic-latency-legend", label: t("traffic.avg_latency") },
      ];
    } else {
      // Tokens & Usage mode
      const tokenMax = chartScaleMax(buckets.flatMap((bucket) => [
        bucket.total_tokens,
        bucket.input,
        bucket.output,
      ]), { fallback: 1000, nice: true });
      const costMax = chartScaleMax(buckets.map((bucket) => bucket.cost_usd), { fallback: 0.01 });

      const yToken = (value) => barBaseline - (Number(value || 0) / Math.max(1, tokenMax)) * plotH;
      const yCost = (value) => barBaseline - (Number(value || 0) / Math.max(0.000001, costMax)) * plotH;

      const tokenLabels = Array.from({ length: 5 }, (_, index) => (tokenMax * index) / 4);
      const costLabels = [0, costMax / 2, costMax];

      // Draw grid lines and left Y axis labels (Tokens)
      const gridAndLabels = tokenLabels.map((label) => `
        <line class="axis traffic-grid-line" x1="${pad.left}" y1="${yToken(label)}" x2="${width - pad.right}" y2="${yToken(label)}"></line>
        <text class="traffic-axis-label" x="${pad.left - 14}" y="${yToken(label) + 4}" text-anchor="end">${escapeHtml(fmtTokenCount(label))}</text>
      `).join("");

      // Draw right Y axis labels (Cost)
      const rightLabels = costLabels.map((label) => `
        <text class="traffic-axis-label traffic-axis-label-info" x="${width - pad.right + 14}" y="${yCost(label) + 4}">${escapeHtml(fmtCost(label))}</text>
      `).join("");

      // Draw total tokens path and area
      const totalPoints = enriched.map((bucket) => ({
        x: bucket.x,
        y: yToken(bucket.total_tokens),
        value: bucket.total_tokens,
        start: bucket.start,
        ts: bucket.ts,
      }));
      const totalPath = smoothSvgPath(totalPoints, pad.top, barBaseline, demoCurveFactor);
      const totalAreaPath = totalPath && totalPoints.length > 1
        ? `${totalPath} L ${svgNum(totalPoints[totalPoints.length - 1].x)} ${svgNum(barBaseline)} L ${svgNum(totalPoints[0].x)} ${svgNum(barBaseline)} Z`
        : "";

      const totalArea = totalAreaPath ? `<path class="traffic-token-area" d="${totalAreaPath}"></path>` : "";
      const totalLine = totalPath ? `<path class="traffic-total-line" d="${totalPath}"></path>` : "";

      // Draw input/output token lines
      const inputPoints = enriched.map((bucket) => ({
        x: bucket.x,
        y: yToken(bucket.input),
        value: bucket.input,
        start: bucket.start,
        ts: bucket.ts,
      }));
      const inputPath = smoothSvgPath(inputPoints, pad.top, barBaseline, demoCurveFactor);
      const inputLine = inputPath ? `<path class="traffic-input-line" d="${inputPath}"></path>` : "";

      const outputPoints = enriched.map((bucket) => ({
        x: bucket.x,
        y: yToken(bucket.output),
        value: bucket.output,
        start: bucket.start,
        ts: bucket.ts,
      }));
      const outputPath = smoothSvgPath(outputPoints, pad.top, barBaseline, demoCurveFactor);
      const outputLine = outputPath ? `<path class="traffic-output-line" d="${outputPath}"></path>` : "";

      // Draw cost line
      const costPoints = enriched.map((bucket) => ({
        x: bucket.x,
        y: yCost(bucket.cost_usd),
        value: bucket.cost_usd,
        start: bucket.start,
        ts: bucket.ts,
      }));
      const costPath = smoothSvgPath(costPoints, pad.top, barBaseline, demoCurveFactor);
      const costAreaPath = costPath && costPoints.length > 1
        ? `${costPath} L ${svgNum(costPoints[costPoints.length - 1].x)} ${svgNum(barBaseline)} L ${svgNum(costPoints[0].x)} ${svgNum(barBaseline)} Z`
        : "";
      const costArea = costAreaPath ? `<path class="traffic-cost-region" d="${costAreaPath}"></path>` : "";
      const costLine = costPath ? `<path class="traffic-cost-line" d="${costPath}"></path>` : "";

      // Draw dots for total tokens
      const totalDots = totalPoints.length <= 64
        ? positiveChartPoints(totalPoints).map((point) => `
            <circle class="traffic-trend-dot traffic-total-dot" cx="${svgNum(point.x)}" cy="${svgNum(point.y)}" r="3.6">
              <title>${escapeHtml(`${fmtDate(point.start || point.ts)} Total Tokens: ${fmtTokenCount(point.value)}`)}</title>
            </circle>
          `).join("")
        : "";

      // Draw dots for cost
      const costDots = costPoints.length <= 64 && costPath
        ? positiveChartPoints(costPoints).map((point) => `
            <circle class="traffic-trend-dot traffic-cost-dot" cx="${svgNum(point.x)}" cy="${svgNum(point.y)}" r="3.2">
              <title>${escapeHtml(`${fmtDate(point.start || point.ts)} Est. Cost: ${fmtCost(point.value)}`)}</title>
            </circle>
          `).join("")
        : "";

      svgContent = `
        ${gridAndLabels}
        ${rightLabels}
        ${costArea}
        ${totalArea}
        ${totalLine}
        ${inputLine}
        ${outputLine}
        ${costLine}
        ${totalDots}
        ${costDots}
        <text class="traffic-axis-title" x="${pad.left}" y="${pad.top - 8}">tokens</text>
        <text class="traffic-axis-title traffic-axis-label-info" x="${width - pad.right}" y="${pad.top - 8}" text-anchor="end">cost</text>
      `;

      legendItems = [
        { dotClass: "traffic-total-dot", label: t("traffic.total_tokens") },
        { dotClass: "traffic-input-dot", label: t("traffic.input") },
        { dotClass: "traffic-output-dot", label: t("traffic.output") },
        { dotClass: "traffic-cost-legend", label: t("traffic.estimated_cost") },
      ];
    }

    // Common elements: baseline, X ticks, and wrapping structure.
    const rangeTickCounts = { "30m": 7, "2h": 5, "24h": 7, "7d": 8 };
    const desiredTickCount = rangeTickCounts[state.timeRange] || 8;
    const tickCount = Math.min(desiredTickCount, enriched.length);
    const xTicks = tickCount > 1
      ? Array.from({ length: tickCount }, (_, index) => enriched[Math.round((index * (enriched.length - 1)) / (tickCount - 1))])
      : enriched;

    const tickFormat = new Intl.DateTimeFormat(undefined, currentTimeRange() === timeRanges["7d"]
      ? { month: "2-digit", day: "2-digit" }
      : { hour: "2-digit", minute: "2-digit" });
    const shortDate = (ts) => {
      const n = Number(ts || 0);
      if (!n) return "-";
      return tickFormat.format(n * 1000);
    };

    const xTicksHtml = xTicks.map((point) => `
      <text class="traffic-axis-label" x="${svgNum(point.x)}" y="${height - 18}" text-anchor="middle">${escapeHtml(shortDate(point.start || point.ts))}</text>
    `).join("");

    const legend = legendItems.map((item) => `
      <span class="traffic-trend-legend-item ${item.dotClass}">
        <i></i>${escapeHtml(item.label)}
      </span>
    `).join("");

    return `
      <div class="traffic-chart-shell" data-traffic-current-mode="${escapeHtml(state.trafficChartMode)}">
        <div class="traffic-workspace-header">
          <div class="traffic-workspace-title">
            <strong>${escapeHtml(workspaceTitle)}</strong>
            <div class="traffic-workspace-subtitle-row">
              <small>${escapeHtml(workspaceSubtitle)}</small>
              <div class="traffic-mode-selectors" role="group" aria-label="${escapeHtml(t("traffic.mode"))}">
                <button type="button" class="button pill-toggle ${state.trafficChartMode === "requests" ? "is-active" : ""}" data-traffic-mode="requests" aria-pressed="${state.trafficChartMode === "requests" ? "true" : "false"}">${escapeHtml(t("traffic.requests"))}</button>
                <button type="button" class="button pill-toggle ${state.trafficChartMode === "tokens" ? "is-active" : ""}" data-traffic-mode="tokens" aria-pressed="${state.trafficChartMode === "tokens" ? "true" : "false"}">${escapeHtml(t("traffic.tokens"))}</button>
              </div>
            </div>
          </div>
          <div class="traffic-workspace-metrics">
            ${workspaceMetrics.map((metric) => `
              <div class="traffic-workspace-metric ${metric.tone}">
                <span class="traffic-workspace-metric-icon">${iconSvg(metric.icon)}</span>
                <span class="traffic-workspace-metric-copy">
                  <span class="traffic-workspace-metric-label">${escapeHtml(metric.label)}</span>
                  <span class="traffic-workspace-metric-value"><strong>${escapeHtml(metric.value)}</strong><small>${escapeHtml(metric.hint)}</small></span>
                </span>
              </div>
            `).join("")}
          </div>
          <div class="traffic-workspace-actions">
            <div class="traffic-trend-legend">${legend}</div>
          </div>
        </div>
        <div class="traffic-chart-header">
          <span class="traffic-chart-unit">${escapeHtml(t(state.trafficChartMode === "requests" ? "traffic.requests_per_minute" : "traffic.tokens_per_minute"))}</span>
        </div>
        <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="group" aria-label="${escapeHtml(t("traffic.chart_aria"))}">
          <defs>
            <linearGradient id="trafficTokenArea" x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" stop-color="#7b55d6" stop-opacity="0.16"></stop>
              <stop offset="55%" stop-color="#7b55d6" stop-opacity="0.055"></stop>
              <stop offset="100%" stop-color="#7b55d6" stop-opacity="0"></stop>
            </linearGradient>
            <linearGradient id="trafficLatencyArea" x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" stop-color="#f59e0b" stop-opacity="0.10"></stop>
              <stop offset="58%" stop-color="#f59e0b" stop-opacity="0.03"></stop>
              <stop offset="100%" stop-color="#f59e0b" stop-opacity="0"></stop>
            </linearGradient>
            <linearGradient id="trafficCostArea" x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" stop-color="#e49a24" stop-opacity="0.09"></stop>
              <stop offset="58%" stop-color="#e49a24" stop-opacity="0.025"></stop>
              <stop offset="100%" stop-color="#e49a24" stop-opacity="0"></stop>
            </linearGradient>
            <linearGradient id="trafficRequestArea" x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" stop-color="#10b981" stop-opacity="0.12"></stop>
              <stop offset="55%" stop-color="#10b981" stop-opacity="0.04"></stop>
              <stop offset="100%" stop-color="#10b981" stop-opacity="0"></stop>
            </linearGradient>
          </defs>
          <g aria-hidden="true">
            <rect class="traffic-plot-bg" x="${pad.left}" y="${pad.top}" width="${plotW}" height="${plotH}" rx="0"></rect>
            <line class="axis traffic-y-axis" x1="${pad.left}" y1="${pad.top}" x2="${pad.left}" y2="${barBaseline}"></line>
            ${svgContent}
            <line class="traffic-inspection-guide" data-traffic-guide x1="0" y1="${pad.top}" x2="0" y2="${barBaseline}"></line>
            <line class="axis traffic-baseline" x1="${pad.left}" y1="${barBaseline}" x2="${width - pad.right}" y2="${barBaseline}"></line>
            ${xTicksHtml}
          </g>
          ${inspectionTargets}
        </svg>
        <div class="traffic-inspection-tooltip" data-traffic-tooltip aria-live="polite" hidden>
          <strong data-traffic-tooltip-time>-</strong>
          ${Array.from({ length: 4 }, () => `<div data-traffic-tooltip-row><span></span><strong></strong></div>`).join("")}
        </div>
      </div>
    `;
  }

  function renderUsageChart() {
    const target = el("usageChart");
    if (!target) return;
    const metrics = state.data.metrics || {};
    const counters = metrics.counters || {};
    const series = state.data.timeseries || {};
    const buckets = Array.isArray(series.buckets) ? series.buckets : [];
    const windowUsage = { input_tokens: 0, output_tokens: 0, total_tokens: 0, cost_usd: 0 };
    const modelTotals = {};
    buckets.forEach((bucket) => {
      addUsage(windowUsage, bucket.usage || {});
      Object.entries(bucket.by_model || {}).forEach(([label, count]) => {
        const entry = modelTotals[label] || { usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0, cost_usd: 0 }, calls: 0 };
        entry.calls += Number(count || 0);
        modelTotals[label] = entry;
      });
      Object.entries(bucket.by_model_usage || {}).forEach(([label, usage]) => {
        const entry = modelTotals[label] || { usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0, cost_usd: 0 }, calls: 0 };
        addUsage(entry.usage, usage || {});
        modelTotals[label] = entry;
      });
    });
    const hasWindowModels = Object.values(modelTotals).some((entry) => Number(entry.calls || 0) > 0 || usageFrom(entry.usage).total_tokens > 0);
    const totalUsage = resolveUsageTotal(windowUsage, counters);
    const modelRows = hasWindowModels
      ? modelRankRows(modelTotals)
      : modelRankRowsFromCounters(counters);

    el("usageWindow").textContent = totalUsage.total_tokens
      ? `${currentTimeRange().label} / ${fmtTokenCount(totalUsage.total_tokens)} tokens / ${fmtCost(totalUsage.cost_usd)}`
      : "no token samples";

    if (!totalUsage.total_tokens && !modelRows.length) {
      updateDOM(target, `<div class="empty pad">No model usage recorded yet</div>`);
      return;
    }

    updateDOM(target, `
      <div class="usage-summary">
        ${miniMetric("Input", fmtTokenCount(totalUsage.input_tokens), "tokens")}
        ${miniMetric("Output", fmtTokenCount(totalUsage.output_tokens), "tokens")}
        ${miniMetric("Total", fmtTokenCount(totalUsage.total_tokens), "tokens")}
        ${miniMetric("Cost", fmtCost(totalUsage.cost_usd), "estimated")}
      </div>
      <div class="usage-columns usage-model-only">
        <section>
          <div class="usage-section-title">
            <h3>${iconSvg("boxes")} Top ${fmtInt(USAGE_MODEL_LIMIT)} models</h3>
            <span>${fmtTokenCount(totalUsage.total_tokens)} tokens</span>
          </div>
          ${usageRows(modelRows, "No model calls")}
        </section>
      </div>
    `);
  }

  function emptyUsageTotal() {
    return {
      input_tokens: 0,
      uncached_input_tokens: 0,
      cached_input_tokens: 0,
      cache_write_tokens: 0,
      output_tokens: 0,
      reasoning_tokens: 0,
      total_tokens: 0,
      cost_usd: 0,
    };
  }

  function modelRankRows(modelTotals) {
    return Object.entries(modelTotals || {})
      .map(([label, stats]) => ({
        label: label || "-",
        calls: Number(stats.calls || 0),
        usage: usageFrom(stats.usage || {}),
      }))
      .filter((row) => row.calls > 0 || row.usage.total_tokens > 0)
      .sort((a, b) => (b.calls - a.calls) || (b.usage.total_tokens - a.usage.total_tokens) || a.label.localeCompare(b.label))
      .slice(0, USAGE_MODEL_LIMIT)
      .map((row, index) => ({ ...row, rank: index + 1, hint: `${fmtInt(row.calls)} calls` }));
  }

  function modelRankRowsFromCounters(counters) {
    const counts = counters.by_model || {};
    const usage = counters.by_model_usage || {};
    const names = Array.from(new Set([...Object.keys(counts), ...Object.keys(usage)]));
    return modelRankRows(Object.fromEntries(names.map((name) => [
      name,
      {
        calls: Number(counts[name] || 0),
        usage: usageFrom(usage[name] || emptyUsageTotal()),
      },
    ])));
  }

  function usageRows(rows, emptyText) {
    if (!rows.length) return `<div class="empty pad-slim">${escapeHtml(emptyText)}</div>`;
    const max = Math.max(1, ...rows.map((row) => Number(row.calls || 0)));
    return `
      <div class="usage-bars">
        ${rows.map((row) => {
          const callPct = Math.max(3, (Number(row.calls || 0) / max) * 100);
          return `
            <div class="usage-row usage-model-row">
              <span class="usage-rank usage-rank-tile usage-rank-brand" title="#${fmtInt(row.rank || 0)} · ${escapeHtml(row.label)}">${modelBrandIconMarkup(row.label, iconSvg("boxes"))}</span>
              <div class="usage-row-head">
                <strong class="mono" title="${escapeHtml(row.label)}">
                  <span class="usage-model-name">${escapeHtml(row.label)}</span>
                </strong>
                <span class="usage-call-count">${escapeHtml(row.hint || "")}</span>
              </div>
              <div class="usage-track usage-track-calls" title="${escapeHtml(fmtInt(row.calls || 0))} calls">
                <span class="usage-fill calls" style="width:${callPct}%"></span>
              </div>
              <div class="usage-row-foot usage-model-foot">
                <span title="${escapeHtml(fmtCost(row.usage.cost_usd))} total cost">${iconSvg("activity")} <strong>${fmtCost(row.usage.cost_usd)}</strong></span>
                <span title="${escapeHtml(fmtInt(row.usage.input_tokens))} input tokens">${iconSvg("arrow-left")} ${fmtTokenCount(row.usage.input_tokens)}</span>
                <span title="${escapeHtml(fmtInt(row.usage.output_tokens))} output tokens">${iconSvg("arrow-right")} ${fmtTokenCount(row.usage.output_tokens)}</span>
              </div>
            </div>
          `;
        }).join("")}
      </div>
    `;
  }

  function toneForLatency(value) {
    const ms = Number(value || 0);
    if (ms >= 6000) return "danger";
    if (ms >= 2500) return "warning";
    if (ms >= 800) return "info";
    return "success";
  }

  function renderProviderHealth() {
    const providers = state.data.status?.router?.providers || {};
    const configProviders = state.data.config?.providers || {};
    const target = el("providerHealth");
    if (!target) return;
    const names = providerNames(providers, configProviders);
    if (!names.length) {
      target.classList.add("empty");
      updateDOM(target, "No providers");
      return;
    }
    target.classList.remove("empty");
    // Use the lightweight view for the overview tiles: sorting and the visible
    // row only consume runtimeState / keyStats / activity.lastError, all of
    // which the server-aggregated providerActivity already provides. This
    // avoids running the full providerViewModel (model sort + route scan) for
    // every provider just to show the top 5.
    const views = names
      .map((name) => providerLightView(name))
      .sort((a, b) => providerOverviewPriority(a) - providerOverviewPriority(b) || a.name.localeCompare(b.name));
    const visible = views.slice(0, OVERVIEW_PROVIDER_LIMIT);
    updateDOM(target, `
      <div class="overview-summary-meta">
        <span>${iconSvg("server")} ${fmtInt(visible.length)} priority / ${fmtInt(views.length)} total</span>
        ${views.length > visible.length ? `<button class="overview-jump-button" type="button" data-view-target="providers" title="Open Providers" aria-label="Open Providers">${iconSvg("arrow-right")}</button>` : ""}
      </div>
      <div class="overview-provider-list">
        ${visible.map((view) => {
          const stateLabel = view.runtimeState.label;
          const keyText = `${fmtInt(view.keyStats.usable)}/${fmtInt(view.keyStats.total)}`;
          const issue = view.activity.lastError?.reason || (view.keyStats.cooldown ? `${fmtInt(view.keyStats.cooldown)} key cooldown` : "");
          return `
            <button class="overview-provider-row tone-${escapeHtml(view.runtimeState.badge)}" type="button" data-view-target="providers" title="Open providers">
              ${stateIconBadge(view.runtimeState.badge === "ok" ? "server" : view.runtimeState.badge === "warn" ? "clock" : "alert", view.runtimeState.badge, "overview-provider-state-icon")}
              <span class="overview-provider-main">
                <strong class="mono">${escapeHtml(view.name)}</strong>
                <small>${issue ? highlightKeywords(issue) : escapeHtml(stateLabel)}</small>
              </span>
              <span class="overview-provider-kpi">
                <strong>${escapeHtml(keyText)}</strong>
                <small>keys</small>
              </span>
            </button>
          `;
        }).join("")}
      </div>
    `);
    bindViewTargetButtons();
  }

  function providerOverviewPriority(view) {
    if (view.runtimeState.id === "unavailable") return 0;
    if (view.runtimeState.id === "cooldown") return 1;
    if (view.runtimeState.id === "degraded") return 2;
    if (view.runtimeState.id === "disabled") return 3;
    if (view.activity.lastError) return 4;
    if (view.keyStats.cooldown > 0) return 5;
    return 10;
  }

  function renderOnboardingBanner() {
    const target = el("onboardingBanner");
    if (!target) return;
    if (state.staticDataState !== "ready") {
      updateDOM(target, "");
      target.style.display = "none";
      return;
    }
    const status = state.data.status || {};
    const config = state.data.config || {};
    const providers = config.providers || {};
    const providerNames = Object.keys(providers);
    const zeroConfig = !!status.zero_config;
    // Show banner when zero-config is active or no providers are configured.
    const hasProviders = providerNames.length > 0 && providerNames.some((name) => {
      const p = providers[name];
      return p && p.keys && Array.isArray(p.keys) && p.keys.length > 0;
    });
    if (!zeroConfig && hasProviders) {
      updateDOM(target, "");
      target.style.display = "none";
      return;
    }
    target.style.display = "";
    const presets = status.provider_presets || [];
    const presetChips = presets.length
      ? `<div class="onboarding-presets">
          <span class="onboarding-presets-label">${iconSvg("server")}</span>
          ${presets.slice(0, 6).map((p) => `<span class="onboarding-preset-chip" title="${escapeHtml(p.env_var)}">${escapeHtml(p.name)}</span>`).join("")}
        </div>`
      : "";
    updateDOM(target, `
      <div class="onboarding-banner">
        <div class="onboarding-banner-content">
          ${zeroConfig ? `<h3>${getLang() === "zh" ? "环境变量已接入" : "Environment connected"}</h3>` : ""}
          ${presetChips}
          <div class="onboarding-banner-actions">
            <button class="button primary" type="button" id="onboardingAddProvider" data-goto-modal="addProvider">${iconSvg("plus")}${escapeHtml(t("form.add_provider_title"))}</button>
            ${iconSvg("arrow-right")}
            <button class="button secondary" type="button" data-view-target="playground">${iconSvg("message")}${escapeHtml(t("nav.playground"))}</button>
            ${iconSvg("arrow-right")}
            <button class="button secondary" type="button" data-view-target="config">${iconSvg("settings")}${escapeHtml(t("nav.config"))}</button>
          </div>
        </div>
      </div>
    `);
    const addBtn = document.getElementById("onboardingAddProvider");
    if (addBtn) addBtn.addEventListener("click", openAddProviderModal);
    bindViewTargetButtons();
  }

  function renderHealthOverview() {
    const target = el("healthOverview");
    const summaryTarget = el("healthHeaderSummary");
    const subtitleTarget = el("healthPanelSubtitle");
    if (!target) return;
    const hs = state.data.healthScores;
    if (!hs || !hs.providers) {
      if (summaryTarget) updateDOM(summaryTarget, "");
      if (subtitleTarget) subtitleTarget.textContent = t("health.loading");
      updateDOM(target, `<div class="health-overview-loading">${iconSvg("rotate")}<span>${escapeHtml(t("health.loading"))}</span></div>`);
      return;
    }
    const overall = hs.overall || 0;
    const providers = hs.providers;
    const names = Object.keys(providers);
    if (!names.length) {
      if (summaryTarget) updateDOM(summaryTarget, "");
      if (subtitleTarget) subtitleTarget.textContent = t("health.no_data");
      updateDOM(target, `<div class="health-overview-empty">${escapeHtml(t("health.no_data"))}</div>`);
      return;
    }
    // Sort by score ascending (worst first) so problem providers are visible.
    names.sort((a, b) => (providers[a].score || 0) - (providers[b].score || 0));
    const overallGrade = overall >= 90 ? "excellent" : overall >= 75 ? "good" : overall >= 50 ? "fair" : overall >= 25 ? "poor" : "critical";
    const overallTone = overall >= 75 ? "success" : overall >= 50 ? "warning" : "danger";
    const visibleNames = names.slice(0, 9);
    const hiddenCount = Math.max(0, names.length - visibleNames.length);
    if (subtitleTarget) subtitleTarget.textContent = t("health.providers_count", { count: fmtInt(names.length) });
    if (summaryTarget) updateDOM(summaryTarget, `
      <span class="health-overview-score tone-${escapeHtml(overallTone)}">
        <span class="health-score-ring ${escapeHtml(overallGrade)}">
          <strong>${fmtInt(overall)}</strong>
          <small>/ 100</small>
        </span>
        <span class="health-score-label">${escapeHtml(t("health.grade." + overallGrade))}</span>
      </span>
    `);
    updateDOM(target, `
      <div class="health-overview-list">
        ${visibleNames.map((name) => {
          const p = providers[name];
          const tone = p.score >= 75 ? "ok" : p.score >= 50 ? "warn" : p.score >= 25 ? "soft" : "bad";
          const gradeLabel = String(p.grade || "unknown").toLowerCase();
          return `
            <div class="health-provider-row tone-${escapeHtml(tone)}" data-provider-card="${escapeHtml(name)}">
              <span class="health-provider-name mono">${escapeHtml(name)}</span>
              <div class="health-provider-bar">
                <div class="health-provider-bar-fill tone-${escapeHtml(tone)}" style="width:${Math.max(2, Math.min(100, p.score))}%"></div>
              </div>
              <span class="health-provider-grade grade-${escapeHtml(gradeLabel)}">${escapeHtml(t("health.grade." + gradeLabel))} <strong>${fmtInt(p.score)}</strong></span>
            </div>
          `;
        }).join("")}
        ${hiddenCount ? `<button class="health-overview-more" type="button" data-view-target="providers">${escapeHtml(t("health.more_providers", { count: fmtInt(hiddenCount) }))}</button>` : ""}
      </div>
    `);
    bindViewTargetButtons();
  }

  function enabledFormats(formats) {
    return Object.entries(formats || {})
      .filter(([_name, cfg]) => cfg && cfg.enabled)
      .map(([name]) => name);
  }

  function renderRecentFailures() {
    // Recent failures need the raw per-attempt chain, which lives in the full
    // metrics ring pulled only on the overview view (see refreshAll).
    const recent = state.data.metricsFull?.recent_requests || [];
    const failures = recent.filter((item) => {
      if (Number(item.status_code || 0) >= 400) return true;
      return (item.attempts || []).some((a) => a.outcome !== "success");
    });
    const rows = failures.slice(0, OVERVIEW_FAILURE_LIMIT);
    const target = el("recentFailures");
    if (!rows.length) {
      updateDOM(target, `<div class="empty pad">No recent failures</div>`);
      return;
    }
    updateDOM(target, `
      <div class="overview-summary-meta recent-failure-summary">
        <span>${iconSvg("alert")} latest ${fmtInt(rows.length)} / ${fmtInt(failures.length)}</span>
        <button class="overview-jump-button" type="button" data-view-target="requests" title="Open Requests" aria-label="Open Requests">${iconSvg("arrow-right")}</button>
      </div>
      <div class="recent-failure-list">
        ${rows.map((r) => {
          const failedAttempt = (r.attempts || []).find((a) => a.outcome !== "success") || {};
          const reason = failedAttempt.reason || failedAttempt.error_type || r.error || "-";
          const finalOk = r.status === "success" || r.status === "recovered" || (Number(r.status_code || 0) > 0 && Number(r.status_code || 0) < 400);
          const tone = finalOk ? "warning" : "danger";
          const firstByte = firstByteMsFromRequest(r);
          const latency = firstByte ? fmtMs(firstByte) : "-";
          return `
            <button class="recent-failure-row tone-${tone}" type="button" data-request-id="${escapeHtml(r.request_id || "")}">
              <span class="recent-failure-icon">${iconSvg(finalOk ? "undo" : "alert")}</span>
              <span class="recent-failure-main">
                <strong class="mono">${escapeHtml(r.model || "-")}</strong>
                <small>${iconSvg("clock")} ${escapeHtml(fmtDate(r.finished_at))}</small>
              </span>
              <span class="recent-failure-metrics">
                <span class="recent-failure-status">${statusBadge(r.status, r.status_code)}</span>
                <span class="recent-failure-latency">${iconSvg("bolt")} ${escapeHtml(latency)}</span>
              </span>
              <span class="recent-failure-reason ${escapeHtml(toneForText(reason))}" title="${escapeHtml(reason)}">${highlightKeywords(reason)}</span>
            </button>
          `;
        }).join("")}
      </div>
    `);
    target.querySelectorAll("[data-request-id]").forEach((row) => {
      if (row.dataset.bounddatarequestid) return;
      row.dataset.bounddatarequestid = "1";
      row.addEventListener("click", () => {
        if (row.dataset.requestId) openRequestDetail(row.dataset.requestId);
      });
    });
    bindViewTargetButtons();
  }

  let lastRequestRows;
  function renderRequestsTable() {
    const data = state.data.requests || {};
    const items = Array.isArray(data.items) ? data.items : [];
    const sourceLabel = data.source === "sqlite" ? t("req.source_sqlite") : t("req.source_memory");
    const total = Number(data.total || 0);
    const totalPages = Math.max(1, Math.ceil(total / REQUEST_PAGE_SIZE));
    if (total > 0 && state.requestsPage >= totalPages) {
      state.requestsPage = totalPages - 1;
      refreshRuntimeData({ forceViewData: true });
      return;
    }
    syncRequestFilterUi();
    const currentPage = Math.min(state.requestsPage + 1, totalPages);
    const start = total ? state.requestsPage * REQUEST_PAGE_SIZE + 1 : 0;
    const end = total ? Math.min(total, start + items.length - 1) : 0;
    el("requestCountLabel").textContent = total
      ? t("req.matching_count", { total: fmtInt(total), source: sourceLabel, start: fmtInt(start), end: fmtInt(end) })
      : t("req.no_matching_count", { source: sourceLabel });
    const target = el("requestsTable");
    const pageRoot = el("requestsView");
    const paginationTarget = el("requestToolbarPagination");
    const vitalsTarget = el("requestsPageVitals");
    const searchIcon = el("requestSearchIcon");
    if (searchIcon && !searchIcon.dataset.iconified) {
      updateDOM(searchIcon, iconSvg("search"));
      searchIcon.dataset.iconified = "1";
    }
    updateDOM(vitalsTarget, requestPageVisuals(items));
    updateDOM(paginationTarget, requestPagination(total, currentPage, totalPages, items));
    if (!items.length) {
      lastRequestRows = null;
      updateDOM(target, `<div class="empty pad">${escapeHtml(t("req.no_matching"))}</div>`);
      bindRequestPagination(paginationTarget, totalPages);
      updateRequestSelectionUi(pageRoot, items);
      return;
    }
    // Runtime ticks reuse the page snapshot. Pagination and filter controls
    // above still update while navigation waits for the next page.
    const lang = getLang();
    if (lastRequestRows?.items === items && lastRequestRows.lang === lang) {
      updateRequestSelectionUi(pageRoot, items);
      return;
    }
    const rows = items.map(requestSummaryRow).join("");
    updateDOM(target, `
      <div class="request-table-scroll">
        <table class="request-data-table${items.length === REQUEST_PAGE_SIZE ? " is-full-page" : ""}">
          <caption class="sr-only">${escapeHtml(t("req.table_label"))}</caption>
          <thead>
            <tr>
              <th scope="col">${escapeHtml(t("req.col_model_time"))}</th>
              <th scope="col">${escapeHtml(t("req.meta_ip"))}</th>
              <th scope="col">${escapeHtml(t("req.col_status"))}</th>
              <th scope="col">${escapeHtml(t("req.provider"))}</th>
              <th scope="col">${escapeHtml(t("req.col_route"))}</th>
              <th scope="col" class="request-numeric-column">${escapeHtml(t("req.col_tokens_detail"))}</th>
              <th scope="col" class="request-numeric-column">${escapeHtml(t("req.col_cost_estimate"))}</th>
              <th scope="col" class="request-numeric-column">${escapeHtml(t("req.col_latency_ttft"))}</th>
              <th scope="col" class="request-open-column"><span class="sr-only">${escapeHtml(t("req.open"))}</span></th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `);
    lastRequestRows = { items, lang };
    bindRequestRowInteractions(target);
    bindRequestPagination(paginationTarget, totalPages);
    updateRequestSelectionUi(pageRoot, items);
  }

  function requestPageVisuals(items) {
    const rows = Array.isArray(items) ? items : [];
    const success = rows.filter((r) => r.status === "success" || Number(r.status_code || 0) < 400).length;
    const failed = rows.length - success;
    const recovered = rows.filter((r) => r.routing_summary?.outcome === "recovered").length;
    const firstByteSamples = rows.map(firstByteMsFromRequest).filter((value) => value > 0);
    const avgFirstByte = firstByteSamples.length
      ? Math.round(firstByteSamples.reduce((sum, value) => sum + value, 0) / firstByteSamples.length)
      : null;
    const totalTokens = rows.reduce((sum, r) => sum + usageFrom(r).total_tokens, 0);
    return `
      ${requestVital(t("req.success_metric"), success, rows.length, "success")}
      ${requestVital(t("req.recovered_metric"), recovered, rows.length, "warning")}
      ${requestVital(t("req.failed_metric"), failed, rows.length, "danger")}
      <span class="request-vital request-vital-info">${iconSvg("clock")}<strong>${avgFirstByte === null ? "-" : escapeHtml(fmtMs(avgFirstByte))}</strong><small>${escapeHtml(t("req.first_event_metric"))}</small></span>
      <span class="request-vital request-vital-compat">${iconSvg("activity")}<strong>${escapeHtml(fmtTokenCount(totalTokens))}</strong><small>${escapeHtml(t("req.tokens_metric"))}</small></span>
    `;
  }

  function requestVital(label, value, total, tone) {
    const pct = total ? Math.max(0, Math.min(100, (Number(value || 0) / total) * 100)) : 0;
    return `
      <span class="request-vital request-vital-${escapeHtml(tone)}" style="--vital:${svgNum(pct)}%">
        ${iconSvg(tone === "success" ? "check" : tone === "danger" ? "alert" : "rotate")}
        <strong>${escapeHtml(fmtInt(value))}</strong>
        <small>${escapeHtml(label)}</small>
      </span>
    `;
  }

  function requestSummaryRow(r) {
    const usage = usageFrom(r);
    const statusTone = requestTone(r);
    const attempts = Array.isArray(r.attempts) ? r.attempts : [];
    const failedAttempts = attempts.filter((attempt) => attempt.outcome !== "success").length;
    const provider = primaryProvider(r);
    const route = r.routing_summary?.outcome || "unknown";
    const code = Number(r.status_code || 0);
    const firstByte = firstByteMsFromRequest(r);
    const requestId = String(r.request_id || "");
    const source = String(r.client_ip || "-");
    const sourceTip = r.client_ip_source
      ? `${source} · ${String(r.client_ip_source)}`
      : source;
    const requestTime = fmtRequestDateParts(r.finished_at);
    const tokenTip = [
      `${t("tokens.uncached")}: ${fmtInt(usage.uncached_input_tokens)}`,
      `${t("tokens.cached")}: ${fmtInt(usage.cached_input_tokens)}`,
      `${t("tokens.cache_write")}: ${fmtInt(usage.cache_write_tokens)}`,
      `${t("tokens.output")}: ${fmtInt(usage.output_tokens)}`,
      `${t("tokens.reasoning")}: ${fmtInt(usage.reasoning_tokens)}`,
      `${t("req.meta_effort")}: ${reasoningEffortLabel(r.reasoning_effort)}`,
    ].join(" · ");
    const recoveryText = failedAttempts > 0 && code < 400
      ? t("req.recovered_count", { count: fmtInt(failedAttempts) })
      : routeOutcomeLabel(route);
    const firstEventTone = firstByte >= 30000 ? "is-danger" : firstByte >= 15000 ? "is-warning" : "";
    const durationTone = Number(r.duration_ms || 0) >= 60000 ? "is-warning" : "";
    return `
      <tr class="request-data-row tone-${escapeHtml(statusTone)}" data-request-row="${escapeHtml(requestId)}">
        <td class="request-cell-request">
          <span class="request-model-mark" data-tip="${escapeHtml(r.model || "-")}" aria-hidden="true">${modelBrandIconMarkup(r.model, iconSvg("boxes"))}</span>
          <span class="request-identity">
            <strong class="mono" data-tip="${escapeHtml(r.model || "-")}">${escapeHtml(r.model || "-")}</strong>
            <small>
              <time datetime="${escapeHtml(requestTime.iso)}">${escapeHtml(requestTime.date)} ${escapeHtml(requestTime.time)}</time>
              ${requestFormatBadge(r)}
              ${r.stream ? `<span class="request-meta-chip request-stream-chip" data-tip="${escapeHtml(t("req.streaming"))}">${iconSvg("activity")}${escapeHtml(t("req.streaming"))}</span>` : ""}
              <span class="request-meta-chip request-reasoning-chip effort-${escapeHtml(reasoningEffortTone(r.reasoning_effort))}" data-tip="${escapeHtml(reasoningEffortTip(r.reasoning_effort))}">${iconSvg("bolt")}${escapeHtml(reasoningEffortLabel(r.reasoning_effort))}</span>
            </small>
          </span>
        </td>
        <td class="request-cell-client-ip"><span class="request-client-ip mono" data-tip="${escapeHtml(sourceTip)}">${escapeHtml(source)}</span></td>
        <td class="request-cell-result"><span>${statusBadge(r.status, r.status_code)}</span><small class="mono">${code || "-"}</small></td>
        <td class="request-cell-provider">
          <span class="request-provider-chip" data-tip="${escapeHtml(provider)}">${providerBrandIconMarkup(provider, iconSvg("server"))}<strong>${escapeHtml(provider)}</strong></span>
        </td>
        <td class="request-cell-route">
          <span class="request-route-chip tone-${escapeHtml(routeOutcomeTone(route))}">${iconSvg(routeOutcomeIcon(route))}${escapeHtml(recoveryText)}</span>
        </td>
        <td class="request-cell-usage" data-tip="${escapeHtml(tokenTip)}">
          <span class="request-token-block mono"><strong>${escapeHtml(fmtTokenCount(usage.total_tokens))}</strong><small>${escapeHtml(fmtTokenCount(usage.input_tokens))} / ${escapeHtml(fmtTokenCount(usage.output_tokens))}</small></span>
        </td>
        <td class="request-cell-cost">
          <span class="request-cost-chip">${renderCost({ ...r, cost_usd: usage.cost_usd }, { compact: true })}</span>
        </td>
        <td class="request-cell-performance mono"><span class="request-latency-chip"><strong class="${firstEventTone}">${firstByte ? escapeHtml(fmtCompactMs(firstByte)) : "-"}</strong><i aria-hidden="true">/</i><small class="${durationTone}">${escapeHtml(fmtCompactMs(r.duration_ms))}</small></span></td>
        <td class="request-row-open"><button class="icon-action request-row-open-button" type="button" data-request-open="${escapeHtml(requestId)}" aria-label="${escapeHtml(t("req.open_request", { id: requestId }))}">${iconSvg("chevron-right")}</button></td>
      </tr>
    `;
  }

  function requestFormatBadge(request) {
    const clientFormat = String(request?.client_format || request?.endpoint || "").trim();
    const finalUpstreamFormat = String(request?.routing_summary?.final_upstream_format || "").trim();
    const converted = Boolean(clientFormat && finalUpstreamFormat && clientFormat !== finalUpstreamFormat);
    const displayFormat = converted ? finalUpstreamFormat : clientFormat;
    const label = shortFormatLabel(displayFormat);
    const tip = converted
      ? `${formatLabel(clientFormat)} → ${formatLabel(finalUpstreamFormat)}`
      : formatLabel(clientFormat);
    const formatTone = displayFormat === "chat_completions"
      ? "chat"
      : displayFormat === "responses"
        ? "responses"
        : displayFormat === "anthropic_messages"
          ? "messages"
          : displayFormat === "google_generate"
            ? "google"
            : "neutral";
    return `<span class="request-meta-chip request-format-chip format-${escapeHtml(formatTone)}${converted ? " is-converted" : ""}" data-tip="${escapeHtml(tip)}" aria-label="${escapeHtml(tip)}">${converted ? iconSvg("arrow-right-left") : ""}${escapeHtml(label)}</span>`;
  }

  // Anthropic-style budget_tokens collapse into the named effort levels the
  // conversion codecs emit (minimal/low/medium/high/xhigh) so the request log
  // shows one consistent scale regardless of client format.
  const REASONING_EFFORT_BUDGET_STEPS = [[1024, "minimal"], [2048, "low"], [4096, "medium"], [8192, "high"], [16384, "xhigh"]];

  function reasoningEffortLabel(value) {
    const raw = String(value || "").trim().toLowerCase();
    if (!raw || raw === "on" || raw === "default") return "default";
    const budgetMatch = raw.match(/^budget:(\d+)$/);
    if (budgetMatch) {
      const budget = Number(budgetMatch[1]);
      for (const [limit, label] of REASONING_EFFORT_BUDGET_STEPS) {
        if (budget <= limit) return label;
      }
      return "xhigh";
    }
    return raw;
  }

  function reasoningEffortTone(value) {
    switch (reasoningEffortLabel(value)) {
      case "off": return "off";
      case "minimal": return "minimal";
      case "low": return "low";
      case "medium": return "medium";
      case "high": return "high";
      case "xhigh":
      case "max":
      case "extra_high": return "xhigh";
      default: return "default";
    }
  }

  function reasoningEffortTip(value) {
    const raw = String(value || "").trim().toLowerCase();
    const label = reasoningEffortLabel(raw);
    const base = t("req.meta_effort");
    return raw && raw !== label ? `${base}: ${raw}` : base;
  }

  function requestTone(request) {
    const code = Number(request?.status_code || 0);
    if (request?.status === "success" || (code > 0 && code < 400)) {
      return request?.routing_summary?.outcome === "recovered" ? "warning" : "success";
    }
    if (code === 429 || code === 402) return "warning";
    return "danger";
  }

  function primaryProvider(request) {
    const summaryProvider = request?.routing_summary?.final_provider;
    if (summaryProvider) return summaryProvider;
    const providers = Array.isArray(request?.providers) ? request.providers.filter(Boolean) : [];
    return providers[0] || "-";
  }

  function compactRoutingSummary(summary) {
    if (!summary || typeof summary !== "object") return badge("unknown", "neutral");
    return badge(routeOutcomeLabel(summary.outcome || "unknown"), routeOutcomeTone(summary.outcome || "unknown"));
  }

  function requestPagination(total, currentPage, totalPages, visibleItems) {
    const items = Array.isArray(visibleItems) ? visibleItems : [];
    const visibleCount = items.length;
    const start = total ? state.requestsPage * REQUEST_PAGE_SIZE + 1 : 0;
    const end = total ? Math.min(total, start + Number(visibleCount || 0) - 1) : 0;
    const navigationBusy = Boolean(_requestPageNavigation);
    return `
      <div class="request-page-summary">
        <span>${escapeHtml(t("req.range_of", { start: fmtInt(start), end: fmtInt(end), total: fmtInt(total) }))}</span>
      </div>
      <div class="request-pagination" aria-label="${escapeHtml(t("req.request_pages"))}" ${navigationBusy ? 'aria-busy="true"' : ""}>
        <button class="button secondary icon-action" type="button" data-request-page="prev" data-tip="${escapeHtml(t("req.previous_page"))}" aria-label="${escapeHtml(t("req.previous_page"))}" ${navigationBusy || currentPage <= 1 ? "disabled" : ""}>${iconSvg("arrow-left")}</button>
        <span class="request-page-indicator">${escapeHtml(t("req.page_of", { page: fmtInt(currentPage), total: fmtInt(totalPages) }))}</span>
        <button class="button secondary icon-action" type="button" data-request-page="next" data-tip="${escapeHtml(t("req.next_page"))}" aria-label="${escapeHtml(t("req.next_page"))}" ${navigationBusy || currentPage >= totalPages ? "disabled" : ""}>${iconSvg("arrow-right")}</button>
      </div>
    `;
  }

  function bindRequestRowInteractions(root) {
    if (root.dataset.requestRowsBound) return;
    root.dataset.requestRowsBound = "1";
    root.addEventListener("click", (event) => {
      const button = event.target.closest("[data-request-open]");
      if (!button && event.target.closest("input, button, a")) return;
      const requestId = button?.dataset.requestOpen || event.target.closest("[data-request-row]")?.dataset.requestRow;
      if (requestId) openRequestDetail(requestId);
    });
  }

  function updateRequestSelectionUi() {
    const deleteButton = el("deleteRequestsButton");
    if (deleteButton) {
      if (!deleteButton.dataset.iconified) {
        updateDOM(deleteButton, iconSvg("trash"));
        deleteButton.dataset.iconified = "1";
      }
      const filters = activeRequestFilters();
      const action = Object.keys(filters).length ? "Delete matching" : "Clear history";
      deleteButton.title = action;
      deleteButton.setAttribute("aria-label", action);
    }
  }

  function syncRequestFilterUi() {
    qsa("[data-request-status]").forEach((button) => {
      const active = (button.dataset.requestStatus || "") === (state.requestFilters.status || "");
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function bindRequestPagination(root, totalPages) {
    if (!root || root.dataset.requestPaginationBound) return;
    root.dataset.requestPaginationBound = "1";
    root.addEventListener("click", (event) => {
      const button = event.target?.closest?.("[data-request-page]");
      if (!button || !root.contains(button) || button.disabled || _requestPageNavigation) return;
      const direction = button.dataset.requestPage;
      const currentPage = Math.max(0, Number(state.requestsPage) || 0);
      const currentTotal = Number(state.data.requests?.total || 0);
      const availablePages = currentTotal > 0
        ? Math.max(1, Math.ceil(currentTotal / REQUEST_PAGE_SIZE))
        : totalPages;
      const targetPage = requestPageTarget(currentPage, availablePages, direction);
      if (targetPage === currentPage) return;
      _requestPageNavigation = { from: currentPage, to: targetPage };
      state.requestsPage = targetPage;
      root.querySelectorAll("[data-request-page]").forEach((control) => {
        control.disabled = true;
      });
      root.querySelector(".request-pagination")?.setAttribute("aria-busy", "true");
      state.forceRequestsFetch = true;
      refreshRuntimeData({ forceViewData: true });
    });
  }

  function paginate(items, pageKey, pageSize) {
    const list = Array.isArray(items) ? items : [];
    const total = list.length;
    const totalPages = Math.max(1, Math.ceil(total / pageSize));
    const current = Math.max(0, Math.min(Number(state[pageKey] || 0), totalPages - 1));
    if (current !== state[pageKey]) state[pageKey] = current;
    const start = total ? current * pageSize : 0;
    const end = Math.min(total, start + pageSize);
    return {
      items: list.slice(start, end),
      total,
      totalPages,
      currentPage: current + 1,
      start: total ? start + 1 : 0,
      end,
      pageSize,
    };
  }

  function panelPagination(pageKey, page, noun) {
    if (!page || page.total <= page.pageSize) return "";
    const rangeText = t("pagination.range", {
      a: fmtInt(page.start),
      b: fmtInt(page.end),
      total: fmtInt(page.total),
      noun: t(`pagination.noun_${String(noun || "items")}`),
    });
    return `
      <div class="panel-pagination" data-pagination-for="${escapeHtml(pageKey)}">
        <span>${escapeHtml(rangeText)}</span>
        <div class="panel-pagination-actions">
          <button class="button secondary icon-action" type="button" data-list-page-key="${escapeHtml(pageKey)}" data-list-page="prev" title="${escapeHtml(t("pagination.prev"))}" aria-label="${escapeHtml(t("pagination.prev"))}" ${page.currentPage <= 1 ? "disabled" : ""}>${iconSvg("arrow-left")}</button>
          <span class="request-page-indicator">${fmtInt(page.currentPage)} / ${fmtInt(page.totalPages)}</span>
          <button class="button secondary icon-action" type="button" data-list-page-key="${escapeHtml(pageKey)}" data-list-page="next" title="${escapeHtml(t("pagination.next"))}" aria-label="${escapeHtml(t("pagination.next"))}" ${page.currentPage >= page.totalPages ? "disabled" : ""}>${iconSvg("arrow-right")}</button>
          ${pageKey === "providersPage" ? `
          <button class="button secondary icon-action" type="button" data-providers-clear-filters="1"
            title="${escapeHtml(t("prov.pagination_clear"))}"
            aria-label="${escapeHtml(t("prov.pagination_clear"))}">${iconSvg("rotate-reset")}</button>` : ""}
        </div>
      </div>
    `;
  }

  function bindPanelPagination(root) {
    bindPanelPaginationDelegated(root, ({ pageKey, direction }) => {
      if (!changePanelPage(state, pageKey, direction)) return;
      if (pageKey === "providersPage") {
        state.forceProvidersRender = true;
        renderProvidersTable();
        return;
      }
      if (pageKey === "configProvidersPage") {
        state.forceConfigRender = true;
        renderConfigProviders(state.data.config || {});
        return;
      }
      if (pageKey === "modelRoutesPage") {
        state.forceModelRoutesRender = true;
        renderModelRoutes(state.data.config || {});
        return;
      }
      if (pageKey === "providerModelMapPage") {
        renderProviderModelMap(state.data.config || {});
        return;
      }
      if (pageKey === "auditPage") {
        renderAuditTrail();
        return;
      }
      renderAll();
    });
    if (root?.addEventListener && !root.dataset.boundProvidersClear) {
      root.dataset.boundProvidersClear = "1";
      root.addEventListener("click", (event) => {
        if (!event.target?.closest?.("[data-providers-clear-filters]")) return;
        clearProviderFilters();
      });
    }
  }

  function renderProvidersTable() {
    const providers = state.data.status?.router?.providers || {};
    const configProviders = state.data.config?.providers || {};
    const target = el("providersTable");
    if (!target) return;
    providerCompatibilityToolbar();
    // Skip auto-refresh re-render only while the user is actively typing into a
    // control inside this table (filters, pagination input, inline forms). A
    // plain focus on a non-input element (e.g. a card or button) still allows
    // the table to refresh so model/capability updates appear promptly.
    if (!state.forceProvidersRender && shouldPreserveContainer("#providersTable")) return;
    state.forceProvidersRender = false;

    // Filter / sort / paginate using the lightweight view (no per-provider
    // model sort, no route-table scan). Only the providers that survive onto
    // the visible page are upgraded to the full providerViewModel, so the
    // expensive modelItems/routeModels work is bounded by page size, not by
    // the total provider count.
    const allNames = providerNames(providers, configProviders);
    const filtered = allNames
      .map((name) => providerLightView(name))
      .filter(providerMatchesFiltersLight)
      .sort(compareProviderViews);

    if (!allNames.length) {
      updateDOM(target, `<div class="empty pad">No providers configured</div>`);
      return;
    }

    if (!filtered.length) {
      updateDOM(target, `<div class="empty pad">No providers match the current filters</div>`);
      return;
    }

    const page = paginate(filtered, "providersPage", PROVIDERS_PAGE_SIZE);
    const visibleCards = page.items.map((view) => providerViewModel(view.name));
    const listMarkup = state.providersViewMode === "table"
      ? providerRuntimeTable(visibleCards)
      : `<div class="provider-card-grid">${visibleCards.map(providerRuntimeCard).join("")}</div>`;
    updateDOM(target, `
      ${panelPagination("providersPage", page, "providers")}
      ${listMarkup}
    `);

    bindPanelPagination(target);
    bindActionButtons(target);
    bindProviderCards(target);
    if (state.providersViewMode === "table") bindProviderRows(target);
  }

  function providerCompatibilityToolbar() {
    const target = el("providerCompatibilityToolbar");
    if (!target) return;
    const circuits = state.data.status?.router?.compatibility_circuits || {};
    const active = Math.max(0, Number(circuits.active || 0));
    if (!active) {
      updateDOM(target, "");
      target.hidden = true;
      return;
    }
    target.hidden = false;
    updateDOM(target, `
      <span class="provider-compatibility-icon">${iconSvg("alert")}</span>
      <span class="provider-compatibility-copy">
        <strong>${escapeHtml(t("prov.compatibility_active", { count: fmtInt(active) }))}</strong>
        <small>${escapeHtml(t("prov.compatibility_recovery", { time: fmtNextProbe(Number(circuits.nearest_recovery_s || 0)) || "0s" }))}</small>
      </span>
      <button class="button provider-compatibility-clear" type="button" data-clear-compatibility="all">${iconSvg("rotate")}<span>${escapeHtml(t("prov.compatibility_clear_all"))}</span></button>
    `);
    bindCompatibilityClearButtons(target);
  }

  function bindCompatibilityClearButtons(root) {
    root?.querySelectorAll("[data-clear-compatibility]").forEach((button) => {
      if (button.dataset.boundClearCompatibility) return;
      button.dataset.boundClearCompatibility = "1";
      button.addEventListener("click", async () => {
        const scope = button.dataset.clearCompatibility || "all";
        const all = scope === "all";
        const label = all ? t("prov.compatibility_clear_all") : scope;
        const confirmed = await openConfirmDialog({
          title: t("confirm.clear_compatibility.title"),
          message: t("confirm.clear_compatibility.msg", { scope: label }),
          acceptLabel: t("confirm.clear"),
        });
        if (!confirmed) return;
        const path = all
          ? "/-/admin/compatibility/clear"
          : `/-/admin/providers/${encodeURIComponent(scope)}/compatibility/clear`;
        await runExclusiveUiAction(`compatibility:${scope}`, async () => {
          button.disabled = true;
          try {
            const result = await apiPost(path, {});
            applyMutationResult(result, { drawer: true });
            setNotice(t("notice.compatibility_cleared", { count: fmtInt(result.removed || 0) }), "ok");
            await refreshRuntimeData({ forceViewData: false });
          } catch (err) {
            setNotice(t("notice.action_failed", { error: err.message }), "bad");
          } finally {
            button.disabled = false;
          }
        });
      });
    });
  }

  function providerNames(runtimeProviders, configProviders) {
    return Array.from(new Set([
      ...Object.keys(runtimeProviders || {}),
      ...Object.keys(configProviders || {}),
    ])).filter((name) => !configProviders?.[name]?.pending_delete).sort();
  }

  function providerViewModel(name) {
    const __t0 = performance.now();
    const runtime = state.data.status?.router?.providers?.[name] || {};
    const config = state.data.config?.providers?.[name] || {};
    const capability = state.data.status?.models?.providers?.[name] || {};
    const formats = config.formats || runtime.formats || {};
    const runtimeKeys = Array.isArray(runtime.keys) ? runtime.keys : [];
    const configKeys = Array.isArray(config.keys) ? config.keys : null;
    const keys = mergedProviderKeys(runtimeKeys, configKeys);
    const keyStats = providerKeyStats(runtimeKeys, configKeys);
    const formatNames = enabledFormats(formats);
    const __t1 = performance.now();
    const routeModels = providerRouteModels(name);
    const __t2 = performance.now();
    const modelItems = providerModelItems(name, capability, routeModels);
    const __t3 = performance.now();
    const activity = providerActivity(name);
    const compatibilityCircuits = (state.data.status?.router?.compatibility_circuits?.entries || [])
      .filter((entry) => entry.provider === name);
    const runtimeState = providerRuntimeState(runtime, keyStats, config);
    const __t4 = performance.now();
    window.__perfMark && window.__perfMark("viewModel.modelItems[" + name + "]", __t3 - __t2);
    window.__perfMark && window.__perfMark("viewModel.routeModels[" + name + "]", __t2 - __t1);
    window.__perfMark && window.__perfMark("viewModel.total[" + name + "]", __t4 - __t0);
    return {
      name,
      runtime,
      config,
      priority: Number(runtime.priority ?? config.priority ?? 0),
      capability,
      formats,
      keys,
      configKeys: configKeys || [],
      keyStats,
      formatNames,
      modelItems,
      routeModels,
      activity,
      compatibilityCircuits,
      runtimeState,
    };
  }

  // Lightweight provider view used for filtering, sorting and pagination in
  // renderProvidersTable/renderProviderHealth. It computes everything the
  // filter/sort/pagination steps need WITHOUT calling providerModelItems (which
  // sorts the full model list per provider) or providerRouteModels (which scans
  // the whole route table twice). Only the providers that survive filtering and
  // land on the visible page pay for the full providerViewModel. Activity comes
  // from the server-aggregated providerActivity cache, so it is O(1) here too.
  function providerLightView(name) {
    const runtime = state.data.status?.router?.providers?.[name] || {};
    const config = state.data.config?.providers?.[name] || {};
    const formats = config.formats || runtime.formats || {};
    const runtimeKeys = Array.isArray(runtime.keys) ? runtime.keys : [];
    const configKeys = Array.isArray(config.keys) ? config.keys : null;
    const keyStats = providerKeyStats(runtimeKeys, configKeys);
    const formatNames = enabledFormats(formats);
    const activity = providerActivity(name);
    const runtimeState = providerRuntimeState(runtime, keyStats, config);
    // Cheap model count for the card badge without sorting the full list.
    const capability = state.data.status?.models?.providers?.[name] || {};
    const modelCountLite =
      (Array.isArray(capability.models) ? capability.models.length : 0) ||
      Object.keys(capability.canonical_map || {}).length;
    return {
      name,
      runtime,
      config,
      priority: Number(runtime.priority ?? config.priority ?? 0),
      capability,
      formats,
      keyStats,
      formatNames,
      activity,
      runtimeState,
      modelCountLite,
      isLight: true,
    };
  }

  function providerMatchesFiltersLight(view) {
    const filters = state.providerFilters || {};
    if (filters.format && !view.formatNames.includes(filters.format)) return false;
    if (filters.status && view.runtimeState.id !== filters.status) return false;
    if (filters.keys === "usable" && view.keyStats.usable <= 0) return false;
    if (filters.keys === "partial" && !(view.keyStats.usable > 0 && view.keyStats.usable < view.keyStats.total)) return false;
    if (filters.keys === "none" && view.keyStats.usable > 0) return false;
    if (filters.keys === "cooldown" && view.keyStats.cooldown <= 0) return false;
    const search = String(filters.search || "").trim().toLowerCase();
    if (!search) return true;
    // Search covers identity + format + the last error reason. Per-model search
    // is intentionally deferred to the provider drawer, where the full model
    // list is already rendered; matching it here would re-scan every model on
    // every provider just to filter the list.
    const haystack = [
      view.name,
      view.config.base_url,
      view.runtimeState.label,
      view.formatNames.join(" "),
      view.activity.lastError?.reason,
    ].join(" ").toLowerCase();
    return haystack.includes(search);
  }

  function providerKeyStats(runtimeKeys, configKeys) {
    const visibleKeys = mergedProviderKeys(runtimeKeys, configKeys);
    const total = visibleKeys.length;
    const usable = visibleKeys.filter((key) => key.available && key.runtime_enabled).length;
    const runtimeEnabled = visibleKeys.filter((key) => key.runtime_enabled).length;
    const cooldown = visibleKeys.filter((key) => Number(key.cooldown_remaining_s || key.disabled_remaining_s || 0) > 0).length;
    const fails = visibleKeys.reduce((sum, key) => sum + Number(key.fails || 0), 0);
    return { total, usable, runtimeEnabled, cooldown, fails };
  }

  function providerModelItemsCapability(provider) {
    // Single source of truth for the capability snapshot used by the drawer
    // catalog and the mapping clash guard (populated from
    // /-/admin/models/capabilities via acceptModelCapabilities).
    return state.data.status?.models?.providers?.[provider] || {};
  }

  function providerModelItems(name, capability, routeModels = providerRouteModels(name)) {
    // modelCapabilityItemsMemo returns a shared cached array; copy it before
    // appending the provider-specific provider_model_map / route entries so the
    // cache stays pristine for other callers (e.g. modelCapabilityCard).
    const base = modelCapabilityItemsMemo(
      name,
      Array.isArray(capability.models) ? capability.models : [],
      capability.canonical_map || {},
    );
    const configuredMap = state.data.config?.models?.provider_model_map?.[name] || {};
    const items = mergeProviderModelCatalogItems(base, configuredMap);
    const visibleLabels = new Set(items.map((item) => String(item.label || "").trim().toLowerCase()));
    // Discovered canonicals whose raw is claimed by a manual alias are legacy
    // names replaced by that alias. A route still referencing such a legacy
    // name must surface as a migration hint, NOT resurrect the old row —
    // resurrecting it was the root of "the original id still shows up after
    // renaming" and offered yet another row to mis-click.
    const claimedRaws = new Set(
      Object.values(configuredMap || {})
        .filter((raw) => String(raw || "").trim())
        .map((raw) => String(raw).trim().toLowerCase()),
    );
    const replacedLegacyNames = new Set();
    base.forEach((item) => {
      const raw = String(item?.raw || item?.label || "").trim().toLowerCase();
      const label = String(item?.label || "").trim().toLowerCase();
      if (raw && claimedRaws.has(raw) && !visibleLabels.has(label)) {
        replacedLegacyNames.add(String(item?.label || "").trim());
      }
    });
    const legacyRouteRefs = [];
    routeModels.forEach((model) => {
      const normalized = String(model || "").trim().toLowerCase();
      if (!normalized || visibleLabels.has(normalized)) return;
      if (replacedLegacyNames.has(String(model || "").trim())) {
        legacyRouteRefs.push(String(model || "").trim());
        return;
      }
      items.push({ label: model, raw: "", title: model, manual: false });
      visibleLabels.add(normalized);
    });
    const staticModelsSet = new Set(
      collectProviderStaticModels(state.data.config?.providers?.[name]).all
        .map((m) => m.toLowerCase())
    );
    const mappedItems = items.map((item) => {
      const sourceModel = providerModelSourceId(item);
      const isStatic = staticModelsSet.has(sourceModel.toLowerCase());
      return {
        ...item,
        sourceModel,
        disabled: isProviderModelDisabled(name, sourceModel),
        pending: Object.prototype.hasOwnProperty.call(providerModelDraft(name), sourceModel),
        static: isStatic,
      };
    });
    // Array#map drops custom properties — re-attach the legacy-route hint.
    mappedItems.legacyRouteRefs = legacyRouteRefs;
    return mappedItems;
  }

  function providerModelDisabledMap(provider) {
    const disabled = state.data.config?.models?.provider_model_disabled?.[provider] || {};
    return disabled && typeof disabled === "object" ? disabled : {};
  }

  function savedProviderModelDisabled(provider, model) {
    const disabled = providerModelDisabledMap(provider);
    const key = String(model || "");
    return Boolean(disabled[key] || disabled[key.toLowerCase()]);
  }

  function providerModelDraft(provider) {
    const drafts = state.providerModelDrafts || {};
    const draft = drafts[provider] || {};
    return draft && typeof draft === "object" ? draft : {};
  }

  function isProviderModelDisabled(provider, model) {
    const draft = providerModelDraft(provider);
    const key = String(model || "");
    if (Object.prototype.hasOwnProperty.call(draft, key)) return Boolean(draft[key]);
    return savedProviderModelDisabled(provider, model);
  }

  function setProviderModelDisabledDraft(provider, model, disabled) {
    if (!provider || !model) return;
    if (!state.providerModelDrafts) state.providerModelDrafts = {};
    const draft = { ...(state.providerModelDrafts[provider] || {}) };
    if (Boolean(disabled) === savedProviderModelDisabled(provider, model)) {
      delete draft[model];
    } else {
      draft[model] = Boolean(disabled);
    }
    if (Object.keys(draft).length) state.providerModelDrafts[provider] = draft;
    else delete state.providerModelDrafts[provider];
  }

  function setProviderModelsDisabledDraft(provider, modelStates) {
    if (!provider || !modelStates || typeof modelStates !== "object") return;
    if (!state.providerModelDrafts) state.providerModelDrafts = {};
    const draft = { ...(state.providerModelDrafts[provider] || {}) };
    Object.entries(modelStates).forEach(([model, disabled]) => {
      if (!model) return;
      if (Boolean(disabled) === savedProviderModelDisabled(provider, model)) {
        delete draft[model];
      } else {
        draft[model] = Boolean(disabled);
      }
    });
    if (Object.keys(draft).length) state.providerModelDrafts[provider] = draft;
    else delete state.providerModelDrafts[provider];
  }

  function providerModelDraftCount(provider) {
    return Object.keys(providerModelDraft(provider)).length;
  }

  function filteredProviderModelItems(items) {
    const filters = state.providerModelFilters || {};
    const search = String(filters.search || "").trim().toLowerCase();
    const status = String(filters.status || "");
    return (items || []).filter((item) => {
      if (status === "enabled" && item.disabled) return false;
      if (status === "disabled" && !item.disabled) return false;
      if (!search) return true;
      return [item.label, item.raw, item.title].join(" ").toLowerCase().includes(search);
    });
  }

  // Catalog rows for the drawer models list: every client-facing id the provider
  // answers to gets exactly one row, so the renderer and the bulk enable/disable
  // handler can never disagree about what is on screen. Discovered and renamed
  // models come from the (filtered) capability list; ids that exist only because
  // of configuration — variant groups and static declarations — are appended, so
  // an operator can finally see, and switch off, what the backend already
  // advertises. Variant groups lead the catalog because they override
  // resolution, static declarations follow, and discovery keeps its order.
  function providerDrawerCatalogItems(view, visibleItems) {
    const staticInfo = collectProviderStaticModels(view?.config);
    const plan = planCatalogEntries({
      items: view?.modelItems || [],
      staticIds: staticInfo.all,
      variantGroups: normalizeVariantGroups(
        state.data.config?.models?.provider_model_variants?.[view?.name] || {},
      ),
      disabledKeys: Object.keys(providerModelDisabledMap(view?.name)),
    });
    const visibleKeys = new Set(
      (visibleItems || []).map((item) => String(item.label || item.sourceModel || "").trim().toLowerCase()),
    );
    const keyGroups = view.config?.key_groups || [];
    const disabledKeyIds = new Set(
      (view.keys || [])
        .filter((k) => k && k.runtime_enabled === false && k.key_id)
        .map((k) => String(k.key_id)),
    );
    const providerRuntimeOff = view.runtime?.runtime_enabled === false || view.config?.enabled === false;
    const allKeysDisabled = (view.keyStats?.total || 0) > 0 && (view.keyStats?.runtimeEnabled || 0) === 0;
    const rawCatalogs = Array.isArray(view.capability?.keys) ? view.capability.keys : [];
    const byKey = new Map();
    const enabledByKey = new Map();
    rawCatalogs.forEach((k) => {
      if (!k || !k.key_id) return;
      if (k.status && k.status !== "ok" && k.status !== "stale") return;
      const set = new Set();
      [...(k.models || []), ...Object.values(k.canonical_map || {}), ...Object.keys(k.canonical_map || {})].forEach((m) => {
        const s = String(m || "").trim();
        if (s) {
          set.add(s);
          set.add(s.toLowerCase());
        }
      });
      const kid = String(k.key_id);
      byKey.set(kid, set);
      if (!disabledKeyIds.has(kid)) enabledByKey.set(kid, set);
    });
    const hasPartialKeyDisable = !providerRuntimeOff && !allKeysDisabled && disabledKeyIds.size > 0;
    const enabledKeyModelCheck = (item) => {
      if (!hasPartialKeyDisable || !byKey.size) return true;
      const candidates = [item.label, item.raw].map((v) => String(v || "").trim().toLowerCase()).filter(Boolean);
      if (!candidates.length) return true;
      const enabledKeys = (view.keys || []).filter((k) => k && k.runtime_enabled !== false);
      return enabledKeys.some((k) => {
        const kid = String(k.key_id || "");
        const set = enabledByKey.get(kid);
        if (!set) return true;
        return candidates.some((c) => set.has(c));
      });
    };
    const effectiveProviderConfig = hasPartialKeyDisable && keyGroups.length
      ? {
          ...view.config,
          key_groups: keyGroups.map((g) => ({
            ...g,
            key_ids: (g.key_ids || []).filter((kid) => !disabledKeyIds.has(String(kid))),
          })),
        }
      : view.config;
    let reservedNames = null;
    if (keyGroups.some((g) => String(g?.alias_prefix || "").trim() || String(g?.alias_suffix || "").trim())) {
      reservedNames = new Set();
      const cfg = state.data?.config || {};
      const modelsCfg = cfg.models || {};
      Object.keys(modelsCfg.routes || {}).forEach((k) => reservedNames.add(k));
      Object.keys(modelsCfg.client_model_map || {}).forEach((k) => reservedNames.add(k));
      Object.values(modelsCfg.provider_model_map || {}).forEach((m) => Object.keys(m || {}).forEach((k) => reservedNames.add(k)));
      Object.values(modelsCfg.provider_model_variants || {}).forEach((m) => Object.keys(m || {}).forEach((k) => reservedNames.add(k)));
      Object.values(cfg.providers || {}).forEach((p) => {
        collectProviderStaticModels(p).all.forEach((m) => reservedNames.add(m));
        (p?.group_aliases || []).forEach((row) => { if (row?.alias) reservedNames.add(row.alias); });
      });
      Object.values(state.data?.status?.models?.providers || {}).forEach((cap) => {
        Object.keys(cap?.canonical_map || {}).forEach((k) => reservedNames.add(k));
        (cap?.models || []).forEach((m) => reservedNames.add(m));
      });
    }
    const groupFilter = String(state.providerModelFilters?.group || "");
    const groupSummaryCtx = keyGroups.length ? prepareModelGroupContext(effectiveProviderConfig, reservedNames) : null;
    const items = [];
    for (const row of plan) {
      const item = providerCatalogRowItem(view, row);
      if (!visibleKeys.has(row.key)) {
        // Only configuration can keep an id the toolbar filtered out on screen,
        // and even then the search and status filters still apply to it.
        if (!row.variant && !row.static) continue;
        if (!filteredProviderModelItems([item]).length) continue;
      }
      if (providerRuntimeOff) {
        item.keyDisabled = true;
        item.keyDisabledReason = "provider";
      } else if (allKeysDisabled || !enabledKeyModelCheck(item)) {
        item.keyDisabled = true;
        item.keyDisabledReason = "key";
      } else {
        item.keyDisabled = false;
      }
      if (keyGroups.length) {
        const summary = computeModelGroupSummary(
          effectiveProviderConfig,
          item,
          hasPartialKeyDisable ? enabledByKey : byKey,
          hasPartialKeyDisable ? enabledByKey.size : rawCatalogs.length,
          reservedNames,
          groupSummaryCtx,
        );
        item.groupNames = summary.supportingGroups.map((g) => g.name);
        item.groupSummary = summary;
        if (groupFilter && !summary.groupRows.some((g) => g.id === groupFilter && g.supported)) continue;
      }
      if (item.static) {
        item.staticScope = staticInfo.scopeOf(item.label);
      }
      items.push(item);
    }
    return items;
  }

  // One catalog row → one render item. A variant group's switch writes the
  // canonical id, so the whole group toggles; every other row keeps the
  // historical upstream/raw key. The resolution chain and the conflict warnings
  // go into the row title, the only place the operator can read them.
  function providerCatalogRowItem(view, row) {
    const item = row.item || {};
    const sourceModel = row.variant ? row.id : row.raw || row.id;
    const chain = row.variant ? variantChainLabel(row.id, row.variants) : "";
    const tooltip = [row.variant ? chain : item.title || row.id];
    row.refs.forEach((groupId) => tooltip.push(t("prov.models.referenced_by", { model: groupId })));
    row.warnings.forEach((warning) => tooltip.push(providerCatalogWarningLabel(warning)));
    return {
      label: row.id,
      raw: row.raw,
      title: tooltip.filter(Boolean).join("\n"),
      sourceModel,
      disabled: isProviderModelDisabled(view.name, sourceModel),
      pending: Object.prototype.hasOwnProperty.call(providerModelDraft(view.name), sourceModel),
      // The row's main identity decides the marker: a variant group owns the
      // violet one, so the amber static and blue rename markers stand down.
      static: row.static && !row.variant,
      manual: Boolean(item.manual),
      manualOnly: false,
      variant: row.variant,
      variantCount: row.variants.length,
      variantWarnings: row.warnings.length,
      // The editor needs the row's identity, not only its marker: which source
      // owns the id, the members of a variant group, and the advisory warnings
      // the tooltip already shows.
      mainSource: row.mainSource,
      sources: row.sources.slice(),
      variants: row.variants.map((variant) => ({ model: variant.model, priority: variant.priority })),
      warnings: row.warnings.map((warning) => ({ code: warning.code, detail: { ...warning.detail } })),
      refs: row.refs,
    };
  }

  // Which editor a catalog row opens. The row's main identity decides: a variant
  // group is edited as a group, a static declaration as a list entry, and a
  // discovered or renamed model keeps the historical 1:1 mapping editor.
  function providerCatalogEditKind(item) {
    if (!item) return "discovered";
    if (item.variant) return "variant";
    if (item.mainSource) return item.mainSource;
    if (item.static) return "static";
    return item.manual ? "renamed" : "discovered";
  }

  // Resolve the same merged catalog row the drawer rendered, so the pencil never
  // opens an editor for a different id than the one the operator clicked.
  function providerCatalogEntry(provider, modelId) {
    const view = providerViewModel(provider);
    if (!view || !modelId) return null;
    const target = String(modelId).trim().toLowerCase();
    return providerDrawerCatalogItems(view, filteredProviderModelItems(view.modelItems))
      .find((entry) => String(entry.label || "").trim().toLowerCase() === target) || null;
  }

  // Client ids that already belong to someone else in this provider: renaming a
  // variant group onto one of them overwrites it (variant group) or is shadowed
  // by it (everything else), so the editor asks before writing.
  function providerCatalogTakenIds(provider, excludeModel = "") {
    const exclude = String(excludeModel).trim().toLowerCase();
    const taken = [];
    const add = (value, source) => {
      const id = String(value || "").trim();
      if (id && id.toLowerCase() !== exclude) taken.push({ id, source });
    };
    Object.keys(state.data.config?.models?.provider_model_variants?.[provider] || {}).forEach((id) => add(id, "variant"));
    Object.keys(state.data.config?.models?.provider_model_map?.[provider] || {}).forEach((id) => add(id, "renamed"));
    collectProviderStaticModels(state.data.config?.providers?.[provider]).all.forEach((id) => add(id, "static"));
    providerRouteModels(provider).forEach((id) => add(id, "route"));
    const capability = providerModelItemsCapability(provider);
    providerModelItems(provider, capability).forEach((entry) => {
      if (!entry.manual) add(entry.label, "discovered");
    });
    return taken;
  }

  // Warning codes come from the pure planner and are rendered here, so all prose
  // stays in i18n.
  function providerCatalogWarningLabel(warning) {
    const detail = warning?.detail || {};
    return t(`prov.models.warn_${warning.code}`, {
      model: detail.model || "",
      by: (detail.by || []).join(", "),
      ids: (detail.ids || []).join(", "),
      rename: detail.rename || "",
      raw: detail.raw || "",
      disabled: fmtInt(detail.disabled ?? 0),
      total: fmtInt(detail.total ?? 0),
    });
  }

  // Touch devices and screen readers never see the hover tooltip, so the row
  // switch repeats the variant wording and the warning count.
  function providerCatalogVariantAria(item) {
    if (!item?.variant) return "";
    return `, ${t("prov.models.variant_aria", { count: fmtInt(item.variantCount), warnings: fmtInt(item.variantWarnings) })}`;
  }

  let routeIndex;
  function providerRouteModels(name) {
    const routes = state.data.config?.models?.routes;
    if (!routes) return [];
    // A route can mention the same provider more than once with different
    // weights. Each provider should still list that model exactly once.
    if (routeIndex?.routes !== routes || routeIndex.version !== state.data.version) {
      const byProvider = new Map();
      for (const [model, route] of Object.entries(routes)) {
        for (const item of routeProviderItems(route?.providers)) {
          if (!byProvider.has(item.name)) byProvider.set(item.name, new Set());
          byProvider.get(item.name).add(model);
        }
      }
      routeIndex = { routes, version: state.data.version, byProvider };
    }
    return Array.from(routeIndex.byProvider.get(name) || []).sort((a, b) => a.localeCompare(b));
  }

  function providerActivity(name) {
    // Provider activity is now aggregated server-side by /-/admin/provider-activity
    // (one pass over recent_requests for all providers) instead of rescanning the
    // full recent_requests ring here for every provider on every render. Fall back
    // to an empty activity object when the aggregate has not loaded yet so callers
    // keep rendering neutral placeholders.
    const aggregate = (state.data.providerActivity || {})[name];
    if (aggregate) return aggregate;
    return {
      events: [],
      total: 0,
      ok: 0,
      warn: 0,
      bad: 0,
      successRate: null,
      latestLatency: 0,
      avgLatency: 0,
      lastError: null,
    };
  }

  function providerMatchesFilters(view) {
    const filters = state.providerFilters || {};
    if (filters.format && !view.formatNames.includes(filters.format)) return false;
    if (filters.status && view.runtimeState.id !== filters.status) return false;
    if (filters.keys === "usable" && view.keyStats.usable <= 0) return false;
    if (filters.keys === "partial" && !(view.keyStats.usable > 0 && view.keyStats.usable < view.keyStats.total)) return false;
    if (filters.keys === "none" && view.keyStats.usable > 0) return false;
    if (filters.keys === "cooldown" && view.keyStats.cooldown <= 0) return false;
    const search = String(filters.search || "").trim().toLowerCase();
    if (!search) return true;
    const haystack = [
      view.name,
      view.config.base_url,
      view.runtimeState.label,
      view.formatNames.join(" "),
      view.modelItems.map((item) => `${item.label} ${item.raw}`).join(" "),
    ].join(" ").toLowerCase();
    return haystack.includes(search);
  }

  // KPI card anatomy (matches the overview language): brand identity + single
  // health pill up top, three big-number stats, recent-call strip only when
  // data exists, quiet footer. The whole card opens the provider drawer; the
  // footer ops keep their own endpoints.
  function providerRuntimeCard(view) {
    const keyUsable = view.keyStats.usable;
    const keyTotal = view.keyStats.total;
    const keyTone = keyTotal === 0 ? "mute" : keyUsable === 0 ? "bad" : keyUsable < keyTotal ? "warn" : "ok";
    const successRate = view.activity.successRate;
    const successText = successRate === null ? "—" : fmtPct(successRate);
    const successTone = successRate === null ? "mute" : successRate >= 0.9 ? "ok" : successRate >= 0.5 ? "warn" : "bad";
    const latencyText = view.activity.latestLatency ? fmtCompactMs(view.activity.latestLatency) : "—";
    const latencyTone = view.activity.latestLatency
      ? (view.activity.latestLatency <= 1200 ? "ok" : view.activity.latestLatency <= 8000 ? "warn" : "bad")
      : "mute";
    const modelCount = view.modelItems.length;
    const sparkStats = providerSparklineStats(view.activity);
    const stripStats = providerSparklineStats(view.activity, PROVIDER_SPARK_SLOTS);
    const isDisabled = view.runtimeState.id === "disabled";
    const noActiveKeys = (view.keyStats?.total || 0) > 0 && (view.keyStats?.runtimeEnabled || 0) === 0;
    const modelText = view.capability.status === "pending"
      ? "…"
      : (isDisabled || noActiveKeys) && modelCount > 0
      ? `0/${fmtInt(modelCount)}`
      : fmtInt(modelCount);
    return `
      <article class="provider-kpi-card ${view.runtimeState.tone}${isDisabled ? " is-disabled" : ""}" data-provider-card="${escapeHtml(view.name)}" data-provider-open="${escapeHtml(view.name)}" tabindex="0" role="button" aria-label="${escapeHtml(t("prov.open_details", { name: view.name }))}">
        <div class="provider-kpi-head">
          ${providerBrandIconMarkup(view.name, iconSvg("server"))}
          <strong class="provider-kpi-name" title="${escapeHtml(view.name)}">${escapeHtml(view.name)}</strong>
          ${providerHealthPill(view)}
        </div>
        <div class="provider-kpi-meta">
          ${view.formatNames.length ? view.formatNames.map(formatChip).join("") : `<span class="provider-kpi-muted">${escapeHtml(t("prov.no_formats"))}</span>`}
          <span class="provider-kpi-sep">·</span>
          <span title="Priority ${view.priority}">P${view.priority}</span>${view.runtime.top_priority_active ? `<span class="provider-top-priority-tag">${escapeHtml(t("prov.routing.top_priority_short", { rank: fmtInt(view.runtime.top_priority_rank || 1) }))}</span>` : ""}
          <span class="provider-kpi-sep">·</span>
          <span>${escapeHtml(t("prov.meta_models", { count: modelText }))}</span>
          <span class="provider-kpi-sep">·</span>
          <span class="provider-kpi-key-stat ${keyTone}" title="${escapeHtml(t("prov.keys"))}">${escapeHtml(t("prov.meta_keys", { usable: fmtInt(keyUsable), total: fmtInt(keyTotal) }))}</span>
        </div>
        <div class="provider-kpi-stats">
          <div class="provider-kpi-cell"><b class="${successTone}">${escapeHtml(successText)}</b><small>${escapeHtml(t("prov.col_success"))}</small></div>
          <div class="provider-kpi-cell"><b class="${latencyTone}">${escapeHtml(latencyText)}</b><small>${escapeHtml(t("prov.stat_first_byte"))}</small></div>
          <div class="provider-kpi-cell"><b>${escapeHtml(fmtInt(sparkStats.calls))}</b><small>${escapeHtml(t("prov.col_calls"))}</small></div>
        </div>
        ${sparkStats.calls
          ? `<div class="provider-kpi-activity">
              ${providerSparkline(view.activity, view.name)}
              <div class="provider-kpi-activity-cap"><span>${escapeHtml(t("prov.col_calls"))}</span><b>${escapeHtml(t("prov.activity_summary", { avg: fmtCompactMs(stripStats.avg), failed: fmtInt(stripStats.failed) }))}</b></div>
            </div>`
          : `<div class="provider-kpi-empty">${escapeHtml(isDisabled ? t("prov.empty_disabled") : t("prov.empty_idle"))}</div>`}
        ${providerProbeSummary(view.activity, isDisabled)}
        <div class="provider-kpi-foot">
          <div class="provider-kpi-ops">
            <button class="provider-kpi-op${isDisabled ? "" : " danger"}" type="button" data-action-path="/providers/${encodeURIComponent(view.name)}/${isDisabled ? "enable" : "disable"}">${escapeHtml(t(isDisabled ? "prov.enable" : "prov.disable"))}</button>
            <button class="provider-kpi-op" type="button" data-action-path="/providers/${encodeURIComponent(view.name)}/cooldown/clear" data-tip="${escapeHtml(t("prov.restore_routing_tip"))}">${escapeHtml(t("prov.restore_routing"))}</button>
          </div>
          <span class="provider-kpi-detail" aria-hidden="true">${escapeHtml(t("prov.details_short"))} →</span>
        </div>
      </article>
    `;
  }

  // Health pill shared by the providers table rows: prefers the aggregated
  // health score (same source as the overview health list) and falls back to
  // the runtime state label when no score has been computed yet.
  function providerHealthPill(view) {
    if (view.runtimeState.id === "disabled") {
      return `<span class="provider-health-pill tone-disabled">${escapeHtml(t("prov.disabled"))}</span>`;
    }
    const entry = state.data.healthScores?.providers?.[view.name];
    const score = entry ? Number(entry.score) : NaN;
    if (Number.isFinite(score)) {
      const rounded = Math.max(0, Math.min(100, Math.round(score)));
      const tone = rounded >= 75 ? "ok" : rounded >= 50 ? "warn" : "bad";
      const grade = String(entry.grade || "").toLowerCase();
      const gradeKey = `health.grade.${grade}`;
      const gradeLabel = t(gradeKey) === gradeKey ? "" : t(gradeKey);
      return `<span class="provider-health-pill tone-${tone}" title="${escapeHtml(t("prov.health_score_title", { score: fmtInt(rounded) }))}">${gradeLabel ? `${escapeHtml(gradeLabel)} ` : ""}<b>${fmtInt(rounded)}</b></span>`;
    }
    const labelKey = `prov.${view.runtimeState.id}`;
    const label = t(labelKey) === labelKey ? view.runtimeState.label : t(labelKey);
    const tone = { ok: "ok", warn: "warn", bad: "bad" }[view.runtimeState.badge] || "muted";
    return `<span class="provider-health-pill tone-${tone}">${escapeHtml(label)}</span>`;
  }

  // Table presentation of the same providerViewModel objects the cards use —
  // identical fields, identical formatters, only the markup differs.
  function providerRuntimeTable(views) {
    return `
      <div class="provider-table-scroll">
        <table class="provider-list-table">
          <thead>
            <tr>
              <th scope="col">${escapeHtml(t("prov.col_provider"))}</th>
              <th scope="col">${escapeHtml(t("prov.status"))}</th>
              <th scope="col">${escapeHtml(t("prov.keys"))}</th>
              <th scope="col">${escapeHtml(t("prov.col_models"))}</th>
              <th scope="col">${escapeHtml(t("prov.col_success"))}</th>
              <th scope="col">${escapeHtml(t("prov.col_ttfb"))}</th>
              <th scope="col">${escapeHtml(t("prov.col_calls"))}</th>
              <th scope="col"><span class="sr-only">${escapeHtml(t("prov.col_actions"))}</span></th>
            </tr>
          </thead>
          <tbody>
            ${views.map(providerRuntimeRow).join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  function providerRuntimeRow(view) {
    const keyUsable = view.keyStats.usable;
    const keyTotal = view.keyStats.total;
    const keyTone = keyTotal === 0 ? "mute" : keyUsable === 0 ? "bad" : keyUsable < keyTotal ? "warn" : "ok";
    const successRate = view.activity.successRate;
    const successText = successRate === null ? "—" : fmtPct(successRate);
    const successTone = successRate === null ? "mute" : successRate >= 0.9 ? "ok" : successRate >= 0.5 ? "warn" : "bad";
    const latencyText = view.activity.latestLatency ? fmtCompactMs(view.activity.latestLatency) : "—";
    const latencyTone = view.activity.latestLatency
      ? (view.activity.latestLatency <= 1200 ? "ok" : view.activity.latestLatency <= 8000 ? "warn" : "bad")
      : "mute";
    const sparkStats = providerSparklineStats(view.activity);
    const modelCount = view.capability.status === "pending" ? "..." : fmtInt(view.modelItems.length);
    const callsText = sparkStats.calls
      ? escapeHtml(t("prov.calls_summary", { calls: fmtInt(sparkStats.calls), avg: fmtCompactMs(sparkStats.avg) }))
      : `<span class="provider-list-muted">—</span>`;
    const callsTitle = sparkStats.calls
      ? t("prov.calls_summary", { calls: fmtInt(sparkStats.calls), avg: fmtCompactMs(sparkStats.avg) })
      : t("prov.no_recent_calls");
    return `
      <tr class="provider-list-row ${view.runtimeState.tone}" data-provider-row="${escapeHtml(view.name)}" tabindex="0" aria-label="${escapeHtml(t("prov.open_details", { name: view.name }))}">
        <td class="provider-list-name">
          ${providerBrandIconMarkup(view.name, iconSvg("server"))}
          <div class="provider-list-name-text">
            <strong title="${escapeHtml(view.name)}">${escapeHtml(view.name)}</strong>
            <small>${view.formatNames.length ? view.formatNames.map(formatChip).join("") : `<span class="provider-list-muted">${escapeHtml(t("prov.no_formats"))}</span>`}<span class="priority-chip prio-${view.priority >= 10 ? "hi" : view.priority >= 5 ? "mid" : "lo"}" title="Priority ${view.priority}">P${view.priority}</span>${view.runtime.top_priority_active ? `<span class="provider-top-priority-tag">${escapeHtml(t("prov.routing.top_priority_short", { rank: fmtInt(view.runtime.top_priority_rank || 1) }))}</span>` : ""}</small>
          </div>
        </td>
        <td>${providerHealthPill(view)}</td>
        <td class="provider-list-num ${keyTone}">${fmtInt(keyUsable)}/${fmtInt(keyTotal)}</td>
        <td class="provider-list-num">${escapeHtml(modelCount)}</td>
        <td class="provider-list-num ${successTone}">${escapeHtml(successText)}</td>
        <td class="provider-list-num ${latencyTone}">${escapeHtml(latencyText)}</td>
        <td class="provider-list-num provider-list-calls" title="${escapeHtml(callsTitle)}">${callsText}</td>
        <td class="provider-list-actions">
          <button class="provider-row-link" type="button" data-provider-open="${escapeHtml(view.name)}" title="${escapeHtml(t("prov.row_details"))}" aria-label="${escapeHtml(t("prov.open_details", { name: view.name }))}">${escapeHtml(t("prov.details_short"))}</button>
          <button class="provider-row-link" type="button" data-action-path="/providers/${encodeURIComponent(view.name)}/cooldown/clear" data-tip="${escapeHtml(t("prov.restore_routing_tip"))}">${escapeHtml(t("prov.restore_routing"))}</button>
          <button class="provider-row-link${view.runtime.runtime_enabled !== false ? " is-danger" : ""}" type="button" data-action-path="/providers/${encodeURIComponent(view.name)}/${view.runtime.runtime_enabled !== false ? "disable" : "enable"}">${escapeHtml(t(view.runtime.runtime_enabled !== false ? "prov.disable" : "prov.enable"))}</button>
        </td>
      </tr>
    `;
  }

  // Rows open the same drawer as the cards; button clicks inside a row keep
  // their own action and must not bubble into the drawer open.
  const boundProviderRows = new WeakSet();
  function bindProviderRows(target) {
    target.querySelectorAll("[data-provider-row]").forEach((row) => {
      if (boundProviderRows.has(row)) return;
      boundProviderRows.add(row);
      const open = () => openProviderDrawer(row.dataset.providerRow || "");
      row.addEventListener("click", (event) => {
        if (event.target.closest("button, a, input, select, label")) return;
        open();
      });
      row.addEventListener("keydown", (event) => {
        if (event.target !== row) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          open();
        }
      });
    });
  }

  function providerSiteUrl(value) {
    const raw = String(value || "").trim();
    if (!raw) return "";
    try {
      const parsed = new URL(raw);
      return ["http:", "https:"].includes(parsed.protocol) ? parsed.href : "";
    } catch (_error) {
      return "";
    }
  }

  function providerServerIconMarkup(providerConfig, providerName) {
    const siteUrl = providerSiteUrl(providerConfig?.site_url);
    const label = t("prov.open_site", { name: providerName });
    if (!siteUrl) {
      return `<span class="provider-server-icon" aria-hidden="true">${iconSvg("server")}</span>`;
    }
    return `<a class="provider-server-icon" href="${escapeHtml(siteUrl)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}">${iconSvg("server")}</a>`;
  }

  function probeTone(probe = {}) {
    const outcome = String(probe.outcome || "");
    if (outcome === "success") return "ok";
    if (String(probe.action || "") === "observed_only") return "warn";
    if (outcome === "failed") return "bad";
    return "neutral";
  }

  const PROBE_REASON_KEYS = {
    "skip_patrol_probe": "prov.probe_reason.skip_patrol_probe",
    "skip_idle_probe": "prov.probe_reason.skip_patrol_probe",
    "provider disabled": "prov.probe_reason.provider_disabled",
    "no keys configured": "prov.probe_reason.no_keys",
    "no available key": "prov.probe_reason.no_available_key",
    "keys cooling down or disabled": "prov.probe_reason.keys_cooling",
    "no probe model": "prov.probe_reason.no_probe_model",
    "no probe model (fetch failed or empty)": "prov.probe_reason.no_probe_model_fetch",
    "request conversion failed": "prov.probe_reason.conversion_failed",
    "no supported format": "prov.probe_reason.no_format",
    "recent real success": "prov.probe_reason.recent_success",
    "probe coordinator busy": "prov.probe_reason.coordinator_busy",
    "fallback probe model rejected": "prov.probe_reason.fallback_rejected",
    "patrol model rejected": "prov.probe_reason.patrol_rejected",
    "idle stream opened but no data event": "prov.probe_reason.no_data",
    "patrol stream opened but no data event": "prov.probe_reason.no_data",
  };

  function probeReasonText(probe) {
    const reason = String((probe || {}).reason || "");
    const key = PROBE_REASON_KEYS[reason];
    return key ? t(key) : reason;
  }

  function probeActionText(action) {
    const map = {
      "none": "prov.probe_action.none",
      "observed_only": "prov.probe_action.observed_only",
      "reported_failure": "prov.probe_action.reported_failure",
      "reported_success": "prov.probe_action.reported_success",
    };
    const key = map[String(action || "")];
    return key ? t(key) : String(action || "");
  }

  function idleTierLabel(tier) {
    const labels = {
      cold_start: { text: t("prov.tier.cold_start"), title: t("prov.tier.cold_start_title"), tone: "neutral" },
      recent: { text: t("prov.tier.recent"), title: t("prov.tier.recent_title"), tone: "ok" },
      medium: { text: t("prov.tier.medium"), title: t("prov.tier.medium_title"), tone: "ok" },
      long: { text: t("prov.tier.long"), title: t("prov.tier.long_title"), tone: "warn" },
      deep: { text: t("prov.tier.deep"), title: t("prov.tier.deep_title"), tone: "soft" },
    };
    return labels[tier] || null;
  }

  function renderIdleStateBar() {
    const is = state.data.metrics?.idle_state;
    if (!is) return "";
    const tierInfo = idleTierLabel(is.tier);
    if (!tierInfo) return "";
    const idleDesc = is.idle_seconds >= 0
      ? t("prov.idle_idle", { time: fmtNextProbe(is.idle_seconds) })
      : t("prov.idle_no_requests");
    return `
      <div class="idle-state-bar" title="${escapeHtml(tierInfo.title)}">
        ${iconSvg("radar")}
        <span class="idle-state-tier tone-${escapeHtml(tierInfo.tone)}">${escapeHtml(tierInfo.text)}</span>
        <span class="idle-state-sep">·</span>
        <span class="idle-state-cadence">${escapeHtml(t("prov.idle_cadence", { time: fmtNextProbe(is.next_probe_in_s) }))}</span>
        <span class="idle-state-sep">·</span>
        <span class="idle-state-idle">${escapeHtml(idleDesc)}</span>
      </div>
    `;
  }

  function fmtNextProbe(s) {
    if (!s || s <= 0) return "";
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.round(s / 60)}m`;
    return `${(s / 3600).toFixed(1)}h`;
  }

  function fmtProbeTime(ts) {
    const n = Number(ts || 0);
    if (!n) return "";
    const d = new Date(n * 1000);
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${mm}/${dd} ${hh}:${mi}`;
  }

  function providerProbeSummary(activity, isDisabled = false) {
    if (isDisabled) {
      return `<div class="provider-probe-summary empty"><span class="dot2 mute"></span><span>${escapeHtml(t("prov.probe_paused"))}</span></div>`;
    }
    const bucket = activity || {};
    const patrol = bucket.lastProbePatrol;
    const readiness = bucket.lastProbeReadiness;
    // One chip only: the most recent probe wins, and its tier prefix (预检/巡检)
    // already says which checker produced it. The full per-checker history
    // lives in the drawer's probe tab.
    let chip = null;
    let chipTier = "readiness";
    let chipCount = 0;
    if (patrol && (!readiness || Number(patrol.ts || 0) > Number(readiness.ts || 0))) {
      chip = patrol;
      chipTier = "patrol";
      chipCount = bucket.probeCount24hPatrol;
    } else if (readiness) {
      chip = readiness;
      chipTier = "readiness";
      chipCount = bucket.probeCount24hReadiness;
    }
    if (!chip) {
      const legacy = bucket.lastProbe;
      if (legacy) {
        chip = legacy;
        chipTier = String(legacy.idle_tier || "") === "patrol" ? "patrol" : "readiness";
        chipCount = bucket.probeCount24h;
      }
    }
    if (!chip) {
      return `<div class="provider-probe-summary empty" title="${escapeHtml(t("prov.probe_none_title"))}"><span class="dot2 mute"></span><span>${escapeHtml(t("prov.probe_none"))} · ${escapeHtml(t("prov.probe_waiting"))}</span></div>`;
    }
    return `<div class="provider-probe-summary-group">${probeChipHtml(chip, chipTier, chipCount)}</div>`;
  }

  function probeChipHtml(probe, tier, count24h) {
    const isPatrol = tier === "patrol";
    const tone = probeTone(probe);
    const baseLabel = tone === "ok" ? t("prov.probe_ok") : tone === "bad" ? t("prov.probe_failed") : t("prov.probe_observed");
    const label = `${isPatrol ? t("prov.probe_patrol_prefix") : t("prov.probe_readiness_prefix")}${baseLabel}`;
    const details = [];
    if (probe.http_status && tone === "bad") details.push(`${fmtInt(probe.http_status)}`);
    if (tone === "bad" && (probe.action === "cooldown" || probe.action === "reported_failure" || probe.error_type === "cooldown")) {
      details.push(t("prov.in_cooldown"));
    }
    if (probe.latency_ms != null && tone !== "bad") details.push(fmtCompactMs(probe.latency_ms));
    else if (probe.http_status && tone !== "bad") details.push(`HTTP ${fmtInt(probe.http_status)}`);
    if (Number(count24h) > 0) details.push(t("prov.probe_count_short", { count: fmtInt(count24h) }));
    const detail = details.join(" · ");
    const chipTitle = [probeReasonText(probe), probeActionText(probe.action)].filter(Boolean).join(" · ");
    const dotTone = tone === "ok" ? "" : tone === "bad" ? "bad" : "warn";
    const tierTitle = isPatrol ? t("prov.tier_patrol_title") : t("prov.tier_readiness_title");
    return `
      <div class="provider-probe-summary tone-${escapeHtml(tone)}${isPatrol ? " patrol-probe" : " readiness-probe"}" title="${escapeHtml(tierTitle)}${chipTitle ? " — " + escapeHtml(chipTitle) : ""}">
        <span class="dot2 ${escapeHtml(dotTone)}"></span>
        <span>${escapeHtml(label)}</span>
        ${detail ? `<span class="provider-kpi-sep">·</span><small>${escapeHtml(detail)}</small>` : ""}
      </div>
    `;
  }

  function providerProbeRow(probe) {
    const tone = probeTone(probe);
    const reasonRaw = String(probe.reason || probe.error_type || probe.outcome || "probe");
    const reason = probeReasonText(probe) || reasonRaw;
    const actionRaw = String(probe.action || "none");
    const action = probeActionText(actionRaw);
    const model = probe.model || "—";
    const isPatrol = String(probe.idle_tier || "") === "patrol";
    const tierInfo = idleTierLabel(probe.idle_tier);
    const meta = [
      probe.format || "",
      probe.model_source ? `source:${probe.model_source}` : "",
      probe.key_index >= 0 ? `key ${probe.key_index}` : "",
      tierInfo ? `tier:${tierInfo.text}` : "",
      probe.next_probe_in_s ? `next:${fmtNextProbe(probe.next_probe_in_s)}` : "",
    ].filter(Boolean).join(" · ");
    const timing = probe.latency_ms != null ? fmtMs(probe.latency_ms) : probe.http_status ? `HTTP ${fmtInt(probe.http_status)}` : "—";
    // The badge names the CHECKER (预检/巡检), not the idle tier — the tier
    // detail stays in the meta line, which previously made probe types
    // indistinguishable in the activity list.
    const typeBadge = isPatrol
      ? { text: t("prov.probe_type_patrol"), title: t("prov.tier_patrol_title") }
      : { text: t("prov.probe_type_readiness"), title: t("prov.tier_readiness_title") };
    const tierBadge = `<span class="probe-tier-badge${isPatrol ? " patrol-badge" : " tone-neutral"}" title="${escapeHtml(typeBadge.title)}">${escapeHtml(typeBadge.text)}</span>`;
    const nextBadge = probe.next_probe_in_s ? `<span class="probe-next-badge" title="Next probe in ~${fmtNextProbe(probe.next_probe_in_s)}">→ ${escapeHtml(fmtNextProbe(probe.next_probe_in_s))}</span>` : "";
    const timeStr = fmtProbeTime(probe.ts);
    const timeBadge = timeStr ? `<span class="probe-time-badge" title="${escapeHtml(fmtDate(probe.ts))}">${escapeHtml(timeStr)}</span>` : "";
    return `
      <div class="provider-probe-row tone-${escapeHtml(tone)}">
        <span class="provider-probe-model-icon">${modelBrandIconMarkup(model, iconSvg("boxes"))}</span>
        <strong title="${escapeHtml(reasonRaw)}">${escapeHtml(reason)}</strong>
        <span class="provider-probe-model" title="${escapeHtml(model)}">${escapeHtml(model)}</span>
        <small title="${escapeHtml(meta)}">${escapeHtml(meta || "—")}</small>
        <em title="${escapeHtml(actionRaw)}">${escapeHtml(action)}</em>
        <b>${escapeHtml(timing)}</b>
        ${tierBadge}
        ${nextBadge}
        ${timeBadge}
      </div>
    `;
  }

  // The card strip visualizes the most recent calls only (demo-style chunky
  // bars); counts elsewhere keep the full activity window.
  const PROVIDER_SPARK_SLOTS = 14;

  function providerSparklineStats(activity, window = PROVIDER_CALL_BAR_SLOTS) {
    const events = recentProviderActivityEvents(activity?.events).slice(-window);
    const latencies = events.map((event) => Math.max(0, Number(event.latencyMs) || 0));
    const avg = latencies.length ? Math.round(latencies.reduce((sum, value) => sum + value, 0) / latencies.length) : null;
    const failed = events.filter((event) => event.ok === false || event.status === "failed").length;
    return { calls: events.length, avg, failed, latencies, events };
  }

  function providerSparkline(activity, providerName) {
    const stats = providerSparklineStats(activity, PROVIDER_SPARK_SLOTS);
    const events = stats.events;
    if (!events.length) return "";
    // Demo-style strip: capsule bars for the recent calls only (no filler
    // slots), height encodes per-call latency, failed calls render full height.
    const maxLatency = Math.max(1, ...events.map((event) => Math.max(0, Number(event.latencyMs) || 0)));
    const activeBars = events.map((event) => {
      const latency = Math.max(0, Number(event.latencyMs) || 0);
      const bad = event.ok === false || event.status === "failed";
      const warn = !bad && latency > 5000;
      const label = `${bad ? "failed" : warn ? "slow" : "ok"} / ${fmtCompactMs(latency || stats.avg)}`;
      const height = bad ? 100 : Math.round(30 + 70 * Math.min(1, latency / maxLatency));
      return `<i class="${bad ? "is-bad" : warn ? "is-warn" : "is-ok"}" style="height:${height}%" title="${escapeHtml(label)}"></i>`;
    }).join("");
    const emptyCount = Math.max(0, PROVIDER_SPARK_SLOTS - events.length);
    const emptyBars = emptyCount > 0 ? Array.from({ length: emptyCount }, () => `<i class="is-empty" style="height:28%"></i>`).join("") : "";
    return `<div class="provider-kpi-bars" title="${escapeHtml(`${providerName}: ${events.length} recent calls / avg ${fmtCompactMs(stats.avg)} / ${stats.failed} failed`)}" aria-hidden="true">${activeBars}${emptyBars}</div>`;
  }


  function formatChip(fmt) {
    return `<span class="format-chip tone-${escapeHtml(toneForText(fmt))}" title="${escapeHtml(formatLabel(fmt))}">${escapeHtml(shortFormatLabel(fmt))}</span>`;
  }

  function shortFormatLabel(fmt) {
    if (fmt === "chat_completions") return "Chat";
    if (fmt === "responses") return "Responses";
    if (fmt === "anthropic_messages") return "Anthropic";
    if (fmt === "google_generate") return "Gemini";
    return String(fmt || "");
  }

  function providerMiniChart(activity, providerName) {
    const allEvents = Array.isArray(activity?.events) ? activity.events : [];
    const events = allEvents.slice(-30);
    const W = 100;
    const H = 56;
    const pad = 4;
    const safeId = String(providerName || "x").replace(/[^a-zA-Z0-9_-]/g, "_");
    const gradId = `pmc-${safeId}-${Math.random().toString(36).slice(2, 6)}`;

    // Latency thresholds (ms): green ≤ 2000, amber ≤ 5000, red > 5000
    const GREEN_MAX = 2000;
    const AMBER_MAX = 5000;
    const TIER_COLOR = { fast: "var(--pmc-green)", med: "var(--pmc-amber)", slow: "var(--pmc-red)" };

    function latencyTier(ms) {
      if (ms <= GREEN_MAX) return "fast";
      if (ms <= AMBER_MAX) return "med";
      return "slow";
    }

    // Stats — 0ms is valid (means TTFB was 0 or unrecorded), treat as 0
    const latencies = events.map((e) => Number(e.latencyMs) || 0);
    const avgLat = latencies.length ? Math.round(latencies.reduce((a, b) => a + b, 0) / latencies.length) : 0;
    const maxLat = latencies.length ? Math.max(...latencies) : 0;
    const total = events.length;

    // Legend — TTFB value colored by avg tier, everything else neutral
    const avgTier = latencyTier(avgLat);
    const legendHTML = `
      <div class="pmc-legend">
        <span class="pmc-legend-label">TTFB</span>
        <span class="pmc-legend-val" style="color:${TIER_COLOR[avgTier]}">${fmtCompactMs(avgLat)}</span>
        <span class="pmc-legend-sep"></span>
        <span class="pmc-legend-meta">${total} calls · max ${fmtCompactMs(maxLat)}</span>
      </div>`;

    // --- Empty state ---
    if (!events.length) {
      return `
        <div class="provider-chart-block is-empty">
          <div class="pmc-legend">
            <span class="pmc-legend-label">TTFB</span>
            <span class="pmc-legend-val muted">—</span>
          </div>
          <div class="pmc-chart-wrap">
            <svg class="provider-mini-chart is-empty" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="No recent activity">
              <defs>
                <pattern id="pmc-grid-${safeId}" x="0" y="0" width="20" height="10" patternUnits="userSpaceOnUse">
                  <path d="M 20 0 L 0 0 0 10" fill="none" stroke="var(--line-soft)" stroke-width="0.3" />
                </pattern>
              </defs>
              <rect width="${W}" height="${H}" fill="url(#pmc-grid-${safeId})" opacity="0.7" />
              <line x1="0" y1="${(H * 0.5).toFixed(1)}" x2="${W}" y2="${(H * 0.5).toFixed(1)}" stroke="var(--line-strong)" stroke-width="0.3" stroke-dasharray="4 3" />
              <circle cx="${W * 0.5}" cy="${H * 0.5}" r="2" fill="var(--line-strong)" class="pmc-pulse-dot" />
            </svg>
            <span class="pmc-empty-label">${iconSvg("activity")}</span>
          </div>
          <div class="pmc-axis">
            <span class="pmc-axis-label">—</span>
            <span class="pmc-axis-label muted">no data</span>
          </div>
        </div>`;
    }

    // Dynamic scale: ensure AMBER threshold is visible, cap at actual max
    const scaleMax = Math.max(maxLat, AMBER_MAX * 1.15);

    // Map latency → y: 0ms = bottom, high latency = top
    function latToY(ms) {
      const ratio = Math.min(1, ms / scaleMax);
      return pad + (1 - ratio) * (H - 2 * pad);
    }

    const n = events.length;
    const points = events.map((event, i) => {
      const x = n === 1 ? W * 0.5 : pad + (i / (n - 1)) * (W - 2 * pad);
      const lat = Number(event.latencyMs) || 0;
      return { x, y: latToY(lat), latency: lat };
    });

    // Smooth bezier path for the line
    const linePath = smoothPathD(points);
    const areaPath = linePath + ` L ${points[n - 1].x.toFixed(1)} ${H} L ${points[0].x.toFixed(1)} ${H} Z`;

    // Subtle reference lines at 25% / 75% — neutral color, no tier semantics
    const refTop = (H * 0.25).toFixed(1);
    const refBot = (H * 0.75).toFixed(1);

    // Per-point markers — color follows avg tier, small dots
    const tierColor = TIER_COLOR[avgTier];
    const markers = points
      .map((p) => {
        return `<line x1="${p.x.toFixed(1)}" y1="${(p.y - 0.5).toFixed(1)}" x2="${p.x.toFixed(1)}" y2="${(p.y + 0.5).toFixed(1)}" stroke="${tierColor}" stroke-width="1.5" stroke-linecap="round" vector-effect="non-scaling-stroke" />`;
      })
      .join("");

    return `
      <div class="provider-chart-block">
        ${legendHTML}
        <div class="pmc-chart-wrap">
          <svg class="provider-mini-chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="Latency chart for ${escapeHtml(providerName)}">
            <defs>
              <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="${tierColor}" stop-opacity="0.28" />
                <stop offset="100%" stop-color="${tierColor}" stop-opacity="0.02" />
              </linearGradient>
            </defs>
            <line x1="0" y1="${refTop}" x2="${W}" y2="${refTop}" stroke="var(--line-soft)" stroke-width="0.3" stroke-dasharray="2 4" />
            <line x1="0" y1="${refBot}" x2="${W}" y2="${refBot}" stroke="var(--line-soft)" stroke-width="0.3" stroke-dasharray="2 4" />
            <path d="${areaPath}" fill="url(#${gradId})" />
            <path d="${linePath}" fill="none" stroke="${tierColor}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke" />
            ${markers}
          </svg>
        </div>
        <div class="pmc-axis">
          <span class="pmc-axis-label">now</span>
          <span class="pmc-axis-label muted">avg ${fmtCompactMs(avgLat)} · max ${fmtCompactMs(maxLat)}</span>
        </div>
      </div>`;
  }

  function smoothPathD(points) {
    if (!points.length) return "";
    if (points.length === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
    let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
    for (let i = 0; i < points.length - 1; i++) {
      const p0 = points[i - 1] || points[i];
      const p1 = points[i];
      const p2 = points[i + 1];
      const p3 = points[i + 2] || p2;
      const cp1x = p1.x + (p2.x - p0.x) / 6;
      const cp1y = p1.y + (p2.y - p0.y) / 6;
      const cp2x = p2.x - (p3.x - p1.x) / 6;
      const cp2y = p2.y - (p3.y - p1.y) / 6;
      d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
    }
    return d;
  }

  const boundProviderCards = new WeakSet();
  function bindProviderCards(target) {
    target.querySelectorAll("[data-provider-open]").forEach((button) => {
      if (boundProviderCards.has(button)) return;
      boundProviderCards.add(button);
      const open = () => openProviderDrawer(button.dataset.providerOpen || "");
      button.addEventListener("click", (event) => {
        // Whole-card open: nested action buttons and links keep their own
        // behavior; only clicks on the bound element itself (or its non-
        // interactive content) open the drawer.
        if (event.target !== button && event.target.closest("button, a, input, select, label")) return;
        event.stopPropagation();
        open();
      });
      if (button.getAttribute("role") === "button") {
        button.addEventListener("keydown", (event) => {
          if (event.target !== button) return;
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            open();
          }
        });
      }
    });
  }

  function setProvidersViewMode(mode) {
    if (mode !== "cards" && mode !== "table") return;
    if (state.providersViewMode === mode) return;
    state.providersViewMode = mode;
    try { localStorage.setItem("proxyConsoleProvidersView", mode); } catch (_err) {}
    state.providersPage = 0;
    state.forceProvidersRender = true;
    syncProvidersViewToggle();
    renderProvidersTable();
  }

  function syncProvidersViewToggle() {
    document.querySelectorAll("[data-providers-view]").forEach((button) => {
      button.classList.toggle("is-active", (button.dataset.providersView || "") === state.providersViewMode);
    });
  }

  function syncProviderFiltersFromControls() {
    state.providerFilters = {
      search: el("providerSearchInput")?.value || "",
      format: el("providerFormatFilter")?.value || "",
      status: el("providerStatusFilter")?.value || "",
      keys: el("providerKeyFilter")?.value || "",
    };
    state.providersPage = 0;
    state.forceProvidersRender = true;
    syncProviderSearchClear();
    renderProvidersTable();
  }

  // The clear affordance lives inside the search field and only exists while
  // there is something to clear. Driven from the same funnel as the filter
  // state, so typing, "clear filters" and the button itself keep both in step.
  function syncProviderSearchClear() {
    const input = el("providerSearchInput");
    const button = el("clearProviderSearchButton");
    if (!input || !button) return;
    button.hidden = !input.value;
  }

  function clearProviderFilters() {
    ["providerSearchInput", "providerFormatFilter", "providerStatusFilter", "providerKeyFilter"].forEach((id) => {
      const node = el(id);
      if (node) node.value = "";
    });
    syncProviderFiltersFromControls();
  }

  function openProviderDrawer(name, tab = "") {
    if (!name) return;
    closeDrawer(false);
    closeModelDrawer();
    state.providerDrawerName = name;
    if (tab) state.providerDrawerTab = tab;
    // Fresh drawer, fresh automatic choice of the overview activity sub-pane
    // (calls by default, patrol probes when a provider is cooling down).
    state.providerOverviewActivityTab = "";
    // Fresh drawer, all per-key override disclosures start collapsed.
    state.providerKeyOverridesOpen?.clear();
    // Fresh drawer, models-tab disclosures start collapsed as well.
    state.providerModelsDisclosuresOpen?.clear();
    if (state.providerModelFilters) state.providerModelFilters.group = "";
    // Fresh drawer, routing-tab context disclosure starts collapsed.
    state.providerRoutingContextOpen = false;
    // Reset the lazy events cache so the newly opened drawer fetches its own
    // activity events exactly once, regardless of which provider was open before.
    resetProviderActivityEventsCache(name);
    const drawer = el("providerDrawer");
    if (!drawer) return;
    drawer.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");
    renderProviderDrawer({ force: true });
  }

  function closeProviderDrawer() {
    const drawer = el("providerDrawer");
    if (!drawer) return;
    drawer.classList.remove("is-open");
    drawer.setAttribute("aria-hidden", "true");
    state.providerDrawerName = "";
    _lastDrawerRenderSignature = "";
    _deferredDrawerRenderPending = false;
    _lastRenderedDrawerCapStatus = "";
    resetProviderActivityEventsCache("");
    clearDirty("#providerDrawer");
    clearDrawerReturn("providerDrawer");
  }

  function providerDrawerTabMeta(tab) {
    const meta = {
      overview: { label: t("prov.tab_overview"), icon: "activity" },
      keys: { label: t("prov.tab_keys"), icon: "key" },
      models: { label: t("prov.tab_models"), icon: "boxes" },
      routing: { label: t("prov.tab_routing"), icon: "radar" },
      config: { label: t("prov.tab_config"), icon: "settings" },
    };
    return meta[tab] || { label: capitalize(tab), icon: "dot" };
  }

  // Provider-scoped render signature for the drawer. The 5s runtime poll bumps
  // global data versions on nearly every tick on a busy instance (key cooldowns
  // are bucketed to 5s, per-provider activity moves with traffic), so the
  // drawer used to pay providerViewModel + full markup build + morphdom on
  // every poll — long enough to freeze hover/click hit-testing on the drawer
  // header controls. The signature covers ONLY the inputs this provider's view
  // model reads, so unrelated churn elsewhere still allows a skip.
  let _lastDrawerRenderSignature = "";
  function providerDrawerRenderSignature(name) {
    try {
      return JSON.stringify([
        name,
        state.providerDrawerTab,
        getLang(),
        state.data.config?.providers?.[name] ?? null,
        state.data.status?.router?.providers?.[name] ?? null,
        state.data.status?.models?.providers?.[name] ?? null,
        state.data.status?.router?.compatibility_circuits ?? null,
        state.data.providerActivity?.[name] ?? null,
      ]);
    } catch (_err) {
      return "";
    }
  }

  function renderProviderDrawer({ force = false } = {}) {
    const drawer = el("providerDrawer");
    const body = el("providerDrawerBody");
    const name = state.providerDrawerName;
    if (!drawer || !body || !name || !drawer.classList.contains("is-open")) return;
    // Skip while the user is interacting with an editable form control inside
    // the drawer to preserve focus and in-progress typing during auto-refresh.
    if (!force && shouldPreserveContainer("#providerDrawer")) return;
    const signature = providerDrawerRenderSignature(name);
    // Skip the whole viewmodel + markup + morphdom chain when nothing this
    // drawer displays has changed since the last render.
    if (!force && signature === _lastDrawerRenderSignature) return;
    const currentCapStatus = String(state.data?.status?.models?.providers?.[name]?.status || "");
    // If model discovery just transitioned out of "pending" while the user
    // was staring at the spinner, paint the resolved catalog immediately even
    // when the cursor is hovering over the drawer.
    const leavingPendingCap = _lastRenderedDrawerCapStatus === "pending" && currentCapStatus !== "pending";
    // Defer while the pointer rests over the drawer: track _deferredDrawerRenderPending
    // so mouseleave flushes the skipped update immediately instead of losing it.
    if (!force && !leavingPendingCap && drawer.matches(":hover")) {
      _deferredDrawerRenderPending = true;
      _lastDrawerRenderSignature = "";
      return;
    }
    _deferredDrawerRenderPending = false;
    _lastRenderedDrawerCapStatus = currentCapStatus;
    _lastDrawerRenderSignature = signature;
    const view = providerViewModel(name);
    const tabs = ["overview", "keys", "models", "routing", "config"];
    if (!tabs.includes(state.providerDrawerTab)) state.providerDrawerTab = "overview";
    const drawerIconSlot = el("providerDrawerIconSlot");
    if (drawerIconSlot) updateDOM(drawerIconSlot, providerServerIconMarkup(view.config, name));
    const drawerTitleText = el("providerDrawerTitleText");
    if (drawerTitleText) drawerTitleText.textContent = name;
    else el("providerDrawerTitle").textContent = name;
    el("providerDrawerSubtitle").textContent = t("prov.drawer_runtime_summary", {
      state: view.runtimeState.label,
      usable: view.keyStats.usable,
      total: view.keyStats.total,
      models: fmtInt(view.modelItems.length),
    });
    updateDOM(body, `
      <div class="provider-drawer-tabs" role="tablist" aria-label="${escapeHtml(t("prov.drawer_sections"))}">
        ${tabs.map((tab) => {
          const meta = providerDrawerTabMeta(tab);
          const active = state.providerDrawerTab === tab;
          return `
          <button class="provider-drawer-tab ${active ? "is-active" : ""}" type="button" role="tab" aria-selected="${active ? "true" : "false"}" title="${escapeHtml(meta.label)}" aria-label="${escapeHtml(meta.label)}" data-provider-drawer-tab="${escapeHtml(tab)}">
            <span class="provider-drawer-tab-icon">${iconSvg(meta.icon)}</span>
            <span class="provider-drawer-tab-label">${escapeHtml(meta.label)}</span>
          </button>
        `;
        }).join("")}
      </div>
      ${providerDrawerPanel(view)}
    `);
    bindProviderDrawerEvents(body);
    // The overview panel renders the recent activity list lazily: the aggregate
    // stats arrive via the lightweight /provider-activity poll, but the per-event
    // rows are fetched on demand for the currently open drawer only.
    if (state.providerDrawerTab === "overview") {
      loadProviderActivityEvents(name);
    }
    mutationBusyTracker.refresh();
  }

  // Switching tabs only changes which panel is visible; it does not need a full
  // providerViewModel recompute (model sort + route scan + activity lookup). We
  // rebuild just the tab strip + panel from a fresh-but-cheap view model derived
  // from the already-cached data, avoiding the cost of a full drawer re-render
  // on every tab click. The full re-render still runs on data refreshes.
  //
  // CRITICAL: this render is scheduled via requestAnimationFrame and coalesced
  // so that rapid tab clicks (the user clicking through models/keys/config
  // quickly) do NOT stack up synchronous renders. Only the LAST clicked tab is
  // rendered; earlier clicks within the same frame are discarded. Without this,
  // each click synchronously ran providerViewModel + morphdom, and a burst of
  // clicks piled those into one multi-second main-thread freeze.
  let _tabSwitchRaf = 0;
  let _tabSwitchPending = false;
  function renderProviderDrawerTabSwitch() {
    // Mark that a switch is wanted; the actual render runs in the next animation
    // frame. If another switch is requested before that frame fires, we simply
    // keep the latest target tab (already written to state) and render once.
    if (_tabSwitchRaf) return; // already scheduled — will pick up latest state
    _tabSwitchRaf = requestAnimationFrame(() => {
      _tabSwitchRaf = 0;
      _tabSwitchPending = false;
      _renderProviderDrawerTabSwitchNow();
    });
  }
  function _renderProviderDrawerTabSwitchNow() {
    const drawer = el("providerDrawer");
    const body = el("providerDrawerBody");
    const name = state.providerDrawerName;
    if (!drawer || !body || !name || !drawer.classList.contains("is-open")) return;
    const tabs = ["overview", "keys", "models", "routing", "config"];
    if (!tabs.includes(state.providerDrawerTab)) state.providerDrawerTab = "overview";
    const view = providerViewModel(name);
    updateDOM(body, `
      <div class="provider-drawer-tabs" role="tablist" aria-label="${escapeHtml(t("prov.drawer_sections"))}">
        ${tabs.map((tab) => {
          const meta = providerDrawerTabMeta(tab);
          const active = state.providerDrawerTab === tab;
          return `
          <button class="provider-drawer-tab ${active ? "is-active" : ""}" type="button" role="tab" aria-selected="${active ? "true" : "false"}" title="${escapeHtml(meta.label)}" aria-label="${escapeHtml(meta.label)}" data-provider-drawer-tab="${escapeHtml(tab)}">
            <span class="provider-drawer-tab-icon">${iconSvg(meta.icon)}</span>
            <span class="provider-drawer-tab-label">${escapeHtml(meta.label)}</span>
          </button>
        `;
        }).join("")}
      </div>
      ${providerDrawerPanel(view)}
    `);
    bindProviderDrawerEvents(body);
    _lastDrawerRenderSignature = providerDrawerRenderSignature(name);
    if (state.providerDrawerTab === "overview") {
      loadProviderActivityEvents(name);
    }
    mutationBusyTracker.refresh();
  }

  function bindProviderDrawerEvents(root) {
    root.querySelectorAll("[data-edit-groups]").forEach((button) => {
      button.onclick = () => openKeyGroups(button.dataset.editGroups);
    });
    root.querySelectorAll("[data-provider-drawer-tab]").forEach((button) => {
      if (button.dataset.bounddataproviderdrawertab) return;
      button.dataset.bounddataproviderdrawertab = "1";
      button.addEventListener("click", () => {
        // Just record the target tab; the coalesced rAF render picks it up.
        state.providerDrawerTab = button.dataset.providerDrawerTab || "overview";
        renderProviderDrawerTabSwitch();
      });
    });
    root.querySelectorAll("[data-provider-activity-tab]").forEach((button) => {
      if (button.dataset.boundprovideractivitytab) return;
      button.dataset.boundprovideractivitytab = "1";
      button.addEventListener("click", () => {
        const tab = button.getAttribute("data-provider-activity-tab") || "calls";
        state.providerOverviewActivityTab = tab;
        switchProviderActivityPane(button.closest(".provider-overview-activity-card"), tab);
      });
    });
    root.querySelectorAll("[data-provider-copy-endpoint]").forEach((button) => {
      if (button.dataset.boundprovidercopyendpoint) return;
      button.dataset.boundprovidercopyendpoint = "1";
      button.addEventListener("click", async () => {
        const value = button.dataset.providerCopyEndpoint || "";
        try {
          await navigator.clipboard.writeText(value);
          setNotice(t("prov.overview_copied"), "ok");
        } catch (_err) {
          setNotice(value, "info");
        }
      });
    });
    root.querySelectorAll("[data-goto-provider-requests]").forEach((button) => {
      if (button.dataset.boundgotoproviderrequests) return;
      button.dataset.boundgotoproviderrequests = "1";
      button.addEventListener("click", () => {
        gotoProviderRequests(button.dataset.gotoProviderRequests || "");
      });
    });
    // Remember which per-key override disclosures the user expanded, so poll
    // re-renders (morphdom) keep them open instead of collapsing the panel.
    root.querySelectorAll("details[data-key-details]").forEach((details) => {
      if (details.dataset.boundkeydetails) return;
      details.dataset.boundkeydetails = "1";
      details.addEventListener("toggle", () => {
        const keyId = details.dataset.keyDetails || "";
        if (!keyId) return;
        const openSet = state.providerKeyOverridesOpen || (state.providerKeyOverridesOpen = new Set());
        if (details.open) openSet.add(keyId);
        else openSet.delete(keyId);
      });
    });
    // Same for the models-tab disclosures (aliases / fallback / alias editor):
    // morphdom does not preserve <details open> across re-renders.
    root.querySelectorAll("details[data-models-disclosure]").forEach((details) => {
      if (details.dataset.boundmodelsdisclosure) return;
      details.dataset.boundmodelsdisclosure = "1";
      details.addEventListener("toggle", () => {
        const discId = details.dataset.modelsDisclosure || "";
        if (!discId) return;
        const openSet = state.providerModelsDisclosuresOpen || (state.providerModelsDisclosuresOpen = new Set());
        if (details.open) openSet.add(discId);
        else openSet.delete(discId);
      });
    });
    // Routing tab: keep the global-context disclosure open across polls, and
    // wire the default-pool switch (click + Space/Enter on the keyboard-focusable
    // switch) to a routing config patch with optimistic rollback.
    root.querySelectorAll("details[data-routing-context-disclosure]").forEach((details) => {
      if (details.dataset.boundroutingcontext) return;
      details.dataset.boundroutingcontext = "1";
      details.addEventListener("toggle", () => {
        state.providerRoutingContextOpen = details.open;
      });
    });
    root.querySelectorAll("[data-provider-top-priority-toggle]").forEach((switchEl) => {
      if (switchEl.dataset.boundtopprioritytoggle) return;
      switchEl.dataset.boundtopprioritytoggle = "1";
      const toggleTopPriority = async () => {
        const provider = switchEl.dataset.providerTopPriorityToggle || "";
        if (!provider) return;
        const resourceKey = `provider-priority:${provider}`;
        if (pendingRuntimeMutations.has(resourceKey)) return;
        pendingRuntimeMutations.add(resourceKey);
        const runtime = state.data.status?.router?.providers?.[provider];
        const prevTop = Boolean(runtime?.top_priority_active);
        const prevRank = runtime?.top_priority_rank ?? null;
        const prevPriority = runtime?.priority;
        const prevOverride = runtime?.priority_override_active;
        const nextTop = !prevTop;
        if (runtime) {
          runtime.top_priority_active = nextTop;
          runtime.priority_override_active = nextTop;
          if (!nextTop && runtime.configured_priority !== undefined) {
            runtime.priority = runtime.configured_priority;
            runtime.top_priority_rank = null;
          }
        }
        state.forceProvidersRender = true;
        renderAll();
        renderProviderDrawer({ force: true });
        const currentSwitch = () => root.querySelector(`[data-provider-top-priority-toggle="${CSS.escape(provider)}"]`);
        setMutationBusy(currentSwitch(), true);
        try {
          const result = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/priority`, { top_priority: nextTop });
          applyMutationResult(result, { drawer: true });
          const effPriority = Number(result?.priority ?? runtime?.priority ?? 0);
          const cfgPriority = Number(result?.configured_priority ?? runtime?.configured_priority ?? 0);
          const rank = Number(result?.top_priority_rank || 1);
          setNotice(
            nextTop
              ? t("notice.top_priority_on", { provider, rank: fmtInt(rank), priority: fmtInt(effPriority) })
              : t("notice.top_priority_off", { provider, priority: fmtInt(cfgPriority) }),
            "ok",
          );
          scheduleBackgroundRefresh({ quiet: true, preserveNotice: true });
        } catch (err) {
          if (runtime) {
            runtime.top_priority_active = prevTop;
            runtime.top_priority_rank = prevRank;
            runtime.priority = prevPriority;
            runtime.priority_override_active = prevOverride;
          }
          state.forceProvidersRender = true;
          renderAll();
          renderProviderDrawer({ force: true });
          setNotice(t("notice.top_priority_failed", { error: err.message }), "bad");
        } finally {
          pendingRuntimeMutations.delete(resourceKey);
          setMutationBusy(currentSwitch(), false);
        }
      };
      switchEl.addEventListener("click", (event) => {
        event.preventDefault();
        toggleTopPriority();
      });
      switchEl.addEventListener("keydown", (event) => {
        if (event.key !== " " && event.key !== "Enter") return;
        event.preventDefault();
        toggleTopPriority();
      });
    });
    root.querySelectorAll("[data-provider-pool-toggle]").forEach((switchEl) => {
      if (switchEl.dataset.boundproviderpooltoggle) return;
      switchEl.dataset.boundproviderpooltoggle = "1";
      const togglePool = async () => {
        const provider = switchEl.dataset.providerPoolToggle || "";
        if (!provider) return;
        const routing = state.data.config?.routing || {};
        const pool = Array.isArray(routing.default_provider_pool)
          ? routing.default_provider_pool.slice()
          : [];
        const joined = pool.includes(provider);
        const nextPool = joined ? pool.filter((name) => name !== provider) : [...pool, provider];
        await runOptimisticConfigAction(
          switchEl,
          () => apiPatch("/-/admin/routing", { default_provider_pool: nextPool }),
          {
            resourceKey: "routing",
            apply: (config) => {
              ((config.routing ||= {}).default_provider_pool) = nextPool.slice();
            },
          },
          {
            locateRoot: () => root.querySelector(`[data-provider-pool-toggle="${CSS.escape(provider)}"]`),
            onSuccess: () => setNotice(t("notice.default_pool_updated"), "ok"),
            onError: (err) => setNotice(t("notice.default_pool_failed", { error: err.message }), "bad"),
          },
        );
      };
      switchEl.addEventListener("click", (event) => {
        event.preventDefault();
        togglePool();
      });
      switchEl.addEventListener("keydown", (event) => {
        if (event.key !== " " && event.key !== "Enter") return;
        event.preventDefault();
        togglePool();
      });
    });
    if (!root.dataset.boundprovideractivityrows) {
      root.dataset.boundprovideractivityrows = "1";
      root.addEventListener("click", (event) => {
        const row = event.target.closest(".provider-activity-row[data-request-id]");
        if (!row || !root.contains(row)) return;
        openRequestDetail(row.dataset.requestId || "");
      });
    }
    bindKeyDeleteButtons(root);
    bindCompatibilityClearButtons(root);
    bindActionButtons(root);
    bindConfigProviderForms(root);
    bindProviderModelRefreshButtons(root);
    bindProviderModelDisableControls(root);

    // static_models form
    root.querySelectorAll('.config-static-models-form input[name="static_scope_all"]').forEach((allBox) => {
      if (allBox.dataset.boundStaticScopeAll) return;
      allBox.dataset.boundStaticScopeAll = "1";
      allBox.addEventListener("change", () => {
        const form = allBox.closest("form");
        if (!form) return;
        form.querySelectorAll('input[name="static_scope_group"]').forEach((box) => {
          box.disabled = allBox.checked;
        });
      });
    });
    root.querySelectorAll(".config-static-models-form").forEach((form) => {
      if (form.dataset.boundconfigstaticmodelsform) return;
      form.dataset.boundconfigstaticmodelsform = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const provider = form.dataset.provider || "";
        const input = form.elements.namedItem("static_models");
        const raw = String(input?.value || "").trim();
        const additions = mergeStaticModelIds([], raw);
        if (!additions.length) return;
        const pcfg = state.data.config?.providers?.[provider] || {};
        const keyGroups = pcfg.key_groups || [];
        const allBox = form.querySelector('input[name="static_scope_all"]');
        const scopeAll = !keyGroups.length || !allBox || allBox.checked;
        const selectedGroupIds = scopeAll
          ? []
          : [...form.querySelectorAll('input[name="static_scope_group"]:checked')].map((el) => el.value);
        if (!scopeAll && !selectedGroupIds.length) {
          setNotice(t("group.static_scope_required"), "bad");
          return;
        }
        let saved = false;
        if (!keyGroups.length || scopeAll) {
          const existing = pcfg.static_models || [];
          const models = mergeStaticModelIds(existing, raw);
          saved = await runConfigMutation(form, async () => {
            const result = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, { static_models: models });
            setNotice(t("notice.static_models_saved", { provider }), "ok");
            return result;
          }, {
            resourceKey: `provider:${provider}`,
            apply: (config) => {
              if (config.providers?.[provider]) config.providers[provider].static_models = [...models];
            },
          });
        } else {
          const groupStaticPatch = {};
          keyGroups.forEach((g) => {
            if (selectedGroupIds.includes(g.id)) {
              groupStaticPatch[g.id] = mergeStaticModelIds(g.static_models || [], raw);
            }
          });
          saved = await updateProviderStaticModelsScoped(
            provider,
            { groupStaticModels: groupStaticPatch },
            form,
          );
        }
        if (saved) {
          clearLiveFormField(
            root,
            `.config-static-models-form[data-provider="${CSS.escape(provider)}"]`,
            "static_models",
          );
        }
      });
    });
    root.querySelectorAll("[data-clear-static-models]").forEach((button) => {
      if (button.dataset.bounddataclearstaticmodels) return;
      button.dataset.bounddataclearstaticmodels = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.clearStaticModels || "";
        const pcfg = state.data.config?.providers?.[provider] || {};
        const keyGroups = pcfg.key_groups || [];
        if (keyGroups.length) {
          const groupStaticModels = {};
          keyGroups.forEach((g) => {
            if ((g.static_models || []).length) groupStaticModels[g.id] = [];
          });
          await updateProviderStaticModelsScoped(
            provider,
            { providerStaticModels: [], groupStaticModels },
            button,
            { cleared: true },
          );
          return;
        }
        await runOptimisticConfigAction(
          button,
          () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, { static_models: [] }),
          {
            resourceKey: `provider:${provider}`,
            apply: (config) => {
              if (config.providers?.[provider]) config.providers[provider].static_models = [];
            },
          },
          {
            locateRoot: () => root.querySelector(`[data-clear-static-models="${CSS.escape(provider)}"]`),
            onSuccess: () => setNotice(t("notice.static_models_cleared", { provider }), "ok"),
            onError: (err) => setNotice(t("notice.failed", { error: err.message })),
          },
        );
      });
    });
    root.querySelectorAll("[data-delete-static-model]").forEach((button) => {
      if (button.dataset.bounddatadeletestaticmodel) return;
      button.dataset.bounddatadeletestaticmodel = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.deleteStaticProvider || "";
        const model = button.dataset.deleteStaticModel || "";
        const pcfg = state.data.config?.providers?.[provider] || {};
        const keyGroups = pcfg.key_groups || [];
        const models = normalizeStaticModelIds(pcfg.static_models || []).filter((item) => item !== model);
        if (keyGroups.length) {
          const groupStaticModels = {};
          keyGroups.forEach((g) => {
            const list = normalizeStaticModelIds(g.static_models || []);
            if (list.includes(model)) {
              groupStaticModels[g.id] = list.filter((item) => item !== model);
            }
          });
          await updateProviderStaticModelsScoped(
            provider,
            { providerStaticModels: models, groupStaticModels },
            button,
            { removedModel: model },
          );
          return;
        }
        await runOptimisticConfigAction(
          button,
          () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, { static_models: models }),
          {
            resourceKey: `provider:${provider}`,
            apply: (config) => {
              if (config.providers?.[provider]) config.providers[provider].static_models = [...models];
            },
          },
          {
            locateRoot: () => root.querySelector(
              `[data-delete-static-provider="${CSS.escape(provider)}"][data-delete-static-model="${CSS.escape(model)}"]`,
            ),
            onSuccess: () => setNotice(t("notice.static_model_removed", { model, provider }), "ok"),
            onError: (err) => setNotice(t("notice.failed", { error: err.message })),
          },
        );
      });
    });
  }

  function providerDrawerPanel(view) {
    if (state.providerDrawerTab === "keys") return providerDrawerKeys(view);
    if (state.providerDrawerTab === "models") return providerDrawerModels(view);
    if (state.providerDrawerTab === "routing") return providerDrawerRouting(view);
    if (state.providerDrawerTab === "config") return providerDrawerConfig(view);
    return providerDrawerOverview(view);
  }

  function providerOverviewStateLabel(stateId) {
    const key = {
      normal: "prov.overview_state_normal",
      degraded: "prov.overview_state_degraded",
      cooldown: "prov.overview_state_cooldown",
      unavailable: "prov.overview_state_unavailable",
      disabled: "prov.overview_state_disabled",
    }[String(stateId || "")];
    return t(key || "prov.overview_state_unavailable");
  }

  // Icon-tile stat card for the overview metrics row: tone colors the icon
  // tile, and strong gets is-ok/is-warn/is-bad when the value itself warrants it.
  function providerOverviewMetric(icon, label, value, hint, tone = "neutral") {
    const valueCls = tone === "ok" ? " is-ok" : tone === "warn" ? " is-warn" : tone === "bad" ? " is-bad" : "";
    return `
      <article class="provider-overview-kpi tone-${escapeHtml(tone)}" role="listitem">
        <span class="provider-overview-kpi-icon">${iconSvg(icon)}</span>
        <div>
          <small>${escapeHtml(label)}</small>
          <strong${valueCls ? ` class="${valueCls.trim()}"` : ""}>${escapeHtml(value)}</strong>
          <span>${escapeHtml(hint)}</span>
        </div>
      </article>
    `;
  }

  function providerDrawerOverview(view) {
    // Recent activity events are loaded on demand per provider (see
    // loadProviderActivityEvents) so the 5s poll does not carry every
    // provider's event list. Fall back to whatever is cached locally.
    const events = Array.isArray(view.activity.events) ? view.activity.events : [];
    const recent = events.slice(-10).reverse();
    // Both panes show at most the 10 newest records; the fetch above caps the
    // server payload to the same window, so older records simply never load.
    const probeEvents = Array.isArray(view.activity.probeEvents) ? view.activity.probeEvents : [];
    const recentProbes = probeEvents.slice(0, 10);
    const compatibilityCircuits = Array.isArray(view.compatibilityCircuits) ? view.compatibilityCircuits : [];
    const configOn = view.config.enabled !== false && view.runtime.config_enabled !== false;
    const runtimeOn = view.runtime.runtime_enabled !== false;
    const routeEligible = ["normal", "degraded"].includes(view.runtimeState.id);
    const cooldownRemaining = Number(view.runtime.cooldown_remaining_s || 0);
    const hasFailedProbe = recentProbes.some((probe) => probeTone(probe) === "bad");
    const endpoint = String(view.config.base_url || "").trim();
    const successRate = view.activity.successRate;
    // Same value-driven coloring as the provider cards row: tone follows the
    // number itself (no small-sample neutral pass), the hint line keeps
    // disclosing the sample size.
    const successTone = successRate === null
      ? "neutral"
      : successRate >= 0.9 ? "ok" : successRate >= 0.5 ? "warn" : "bad";
    const avgLatency = Number(view.activity.avgLatency || 0);
    const latencyTone = avgLatency
      ? avgLatency <= 1200 ? "ok" : avgLatency <= 8000 ? "warn" : "bad"
      : "neutral";
    const dotTone = view.runtimeState.id === "normal"
      ? "ok"
      : view.runtimeState.id === "disabled" ? "mute" : view.runtimeState.id === "unavailable" ? "bad" : "warn";
    // Readiness ribbon summary: one compact line instead of the old
    // label + title + description + three-fact grid repetition.
    let readinessSummary;
    if (view.runtimeState.id === "normal") {
      readinessSummary = t("prov.overview_summary_ready");
    } else if (cooldownRemaining > 0) {
      readinessSummary = `${t("prov.overview_cooldown_remaining", { time: fmtNextProbe(cooldownRemaining) })} · ${t("prov.overview_cooldown_note")}`;
    } else {
      readinessSummary = t("prov.overview_summary_parts", {
        config: t(configOn ? "prov.overview_enabled" : "prov.overview_disabled"),
        runtime: t(runtimeOn ? "prov.overview_enabled" : "prov.overview_disabled"),
        routing: t(routeEligible ? "prov.overview_available" : "prov.overview_unavailable"),
      });
    }
    // Merged activity card: sub-pane choice is user-pinned once they click a
    // tab; otherwise it falls out automatically (probes while evidence of a
    // failed probe or cooldown exists, calls otherwise).
    const activityTab = state.providerOverviewActivityTab
      || (hasFailedProbe || view.runtimeState.id === "cooldown" ? "probes" : "calls");
    const keyHint = view.keyStats.cooldown > 0
      ? t("prov.overview_keys_cooldown", { count: fmtInt(view.keyStats.cooldown) })
      : view.keyStats.usable === view.keyStats.total
        ? t("prov.overview_keys_all_usable")
        : t("prov.overview_usable_keys", { usable: fmtInt(view.keyStats.usable), total: fmtInt(view.keyStats.total) });
    const keyTone = view.keyStats.usable === 0 ? "bad" : view.keyStats.usable < view.keyStats.total ? "warn" : "ok";
    const activitySettled = _providerActivityEventsState.name === view.name
      && (_providerActivityEventsState.status === "ready" || _providerActivityEventsState.status === "error");
    const emptyActivityText = activitySettled
      ? t("prov.overview_activity_empty")
      : t("prov.overview_activity_loading");
    return `
      <section class="provider-drawer-section provider-overview-workspace">
        <section class="provider-overview-readiness ${view.runtimeState.tone}" aria-label="${escapeHtml(t("prov.overview_readiness"))}">
          <div class="provider-overview-readiness-line1">
            ${stateIconBadge(dotTone === "ok" ? "check-circle" : dotTone === "warn" ? "clock" : dotTone === "bad" ? "alert" : "info", dotTone, "provider-overview-state-icon")}
            <h3>${escapeHtml(providerOverviewStateLabel(view.runtimeState.id))}</h3>
            <p class="provider-overview-readiness-sum">${escapeHtml(readinessSummary)}</p>
            <div class="provider-overview-readiness-side">
              <button class="provider-overview-priority" type="button" data-provider-drawer-tab="routing" title="${escapeHtml(t("prov.overview_priority_tip"))}">${escapeHtml(t("prov.overview_priority", { priority: fmtInt(view.priority) }))}</button>
              <span class="provider-overview-readiness-ops">
                <button class="provider-row-link" type="button" data-action-path="/providers/${encodeURIComponent(view.name)}/cooldown/clear" data-tip="${escapeHtml(t("prov.restore_routing_tip"))}">${escapeHtml(t("prov.restore_routing"))}</button>
                <button class="provider-row-link${runtimeOn ? " is-danger" : ""}" type="button" data-action-path="/providers/${encodeURIComponent(view.name)}/${runtimeOn ? "disable" : "enable"}">${escapeHtml(t(runtimeOn ? "prov.disable" : "prov.enable"))}</button>
              </span>
            </div>
          </div>
          <div class="provider-overview-endpoint">
            <span>${iconSvg("server")} ${escapeHtml(t("prov.overview_endpoint"))}</span>
            <span class="provider-overview-endpoint-value">
              <code translate="no" title="${escapeHtml(endpoint || t("prov.overview_endpoint_missing"))}">${escapeHtml(endpoint || t("prov.overview_endpoint_missing"))}</code>
              ${endpoint ? `<button class="provider-overview-copy" type="button" data-provider-copy-endpoint="${escapeHtml(endpoint)}">${iconSvg("copy")}<span>${escapeHtml(t("prov.overview_copy"))}</span></button>` : ""}
            </span>
          </div>
        </section>

        ${compatibilityCircuits.length ? `
          <section class="provider-overview-section provider-overview-attention">
            <div class="provider-overview-section-head">
              <span class="provider-overview-section-icon">${iconSvg("alert")}</span>
              <div><h3>${escapeHtml(t("prov.overview_routing_exceptions"))}</h3><p>${escapeHtml(t("prov.overview_routing_exceptions_tip"))}</p></div>
              <span class="section-count-badge">${fmtInt(compatibilityCircuits.length)}</span>
              <button class="button provider-compatibility-clear" type="button" data-clear-compatibility="${escapeHtml(view.name)}">${iconSvg("rotate")}<span>${escapeHtml(t("prov.overview_clear_exceptions"))}</span></button>
            </div>
            <div class="provider-route-list">
              ${compatibilityCircuits.map((entry) => `
                <article class="provider-route-card provider-compatibility-circuit" data-compatibility-circuit="${escapeHtml([entry.provider, entry.key_id, entry.canonical_model, entry.upstream_format, entry.compatibility_profile].join(":"))}">
                  <div>
                    <strong class="mono" translate="no">${escapeHtml(entry.canonical_model || "-")} → ${escapeHtml(entry.provider_model || "-")}</strong>
                    <small translate="no">${escapeHtml([entry.key_id && `key ${entry.key_id}`, entry.upstream_format, entry.compatibility_profile].filter(Boolean).join(" · "))}</small>
                  </div>
                  <span class="provider-overview-exception-state">
                    <strong>${escapeHtml(t("prov.overview_failures", { count: fmtInt(entry.fails) }))}</strong>
                    <small>${escapeHtml(t("prov.overview_cooldown_remaining", { time: fmtNextProbe(Number(entry.cooldown_remaining_s || 0)) || "0s" }))}</small>
                  </span>
                </article>
              `).join("")}
            </div>
          </section>
        ` : ""}

        <div class="provider-overview-kpis" role="list" aria-label="${escapeHtml(t("prov.overview_readiness"))}">
          ${providerOverviewMetric("key", t("prov.overview_key_coverage"), `${fmtInt(view.keyStats.usable)}/${fmtInt(view.keyStats.total)}`, keyHint, keyTone)}
          ${providerOverviewMetric("boxes", t("prov.overview_models"), fmtInt(view.modelItems.length), t("prov.overview_models_available"), "neutral")}
          ${providerOverviewMetric("activity", t("prov.overview_recent_success"), successRate === null ? "—" : fmtPct(successRate), t("prov.overview_recent_requests", { count: fmtInt(view.activity.total) }), successTone)}
          ${providerOverviewMetric("clock", t("prov.overview_avg_first_byte"), view.activity.avgLatency ? fmtMs(view.activity.avgLatency) : "—", t("prov.overview_successful_calls"), latencyTone)}
        </div>

        <section class="provider-overview-section provider-overview-activity-card">
          <div class="provider-overview-activity-head">
            <div class="provider-overview-activity-title">
              <h3>${escapeHtml(t("prov.overview_activity_title"))}</h3>
              <p data-provider-activity-tip>${escapeHtml(t(activityTab === "probes" ? "prov.overview_probe_tip" : "prov.overview_activity_tip"))}</p>
            </div>
            <div class="provider-activity-tabs" role="tablist" aria-label="${escapeHtml(t("prov.overview_activity_title"))}">
              <button class="provider-activity-tab${activityTab === "calls" ? " is-active" : ""}" type="button" role="tab" aria-selected="${activityTab === "calls" ? "true" : "false"}" data-provider-activity-tab="calls">${escapeHtml(t("prov.overview_tab_calls"))} <b>${fmtInt(view.activity.total)}</b></button>
              <button class="provider-activity-tab${activityTab === "probes" ? " is-active" : ""}${hasFailedProbe ? " is-alert" : ""}" type="button" role="tab" aria-selected="${activityTab === "probes" ? "true" : "false"}" data-provider-activity-tab="probes">${escapeHtml(t("prov.overview_tab_probes"))} <b data-provider-probe-count>${fmtInt(probeEvents.length)}</b></button>
            </div>
          </div>
          <div class="provider-overview-activity-pane" data-provider-activity-pane="calls" ${activityTab === "calls" ? "" : "hidden"}>
            <div class="provider-overview-callstrip">${providerSparkline(view.activity, view.name)}</div>
            <div class="provider-activity-list" data-provider-activity-list="${escapeHtml(view.name)}">
              ${recent.length ? recent.map(providerActivityRow).join("") : `<div class="empty pad-slim">${escapeHtml(emptyActivityText)}</div>`}
            </div>
            <div class="provider-overview-viewall">
              <button class="provider-row-link" type="button" data-goto-provider-requests="${escapeHtml(view.name)}">${escapeHtml(t("prov.overview_view_all"))}</button>
            </div>
          </div>
          <div class="provider-overview-activity-pane" data-provider-activity-pane="probes" ${activityTab === "probes" ? "" : "hidden"}>
            ${renderIdleStateBar()}
            <div class="provider-probe-legend">${escapeHtml(t("prov.probe_legend"))}</div>
            <div class="provider-probe-list" data-provider-probe-list="${escapeHtml(view.name)}">
              ${recentProbes.length ? recentProbes.map(providerProbeRow).join("") : `<div class="empty pad-slim">${escapeHtml(t("prov.overview_probe_empty"))}</div>`}
            </div>
          </div>
        </section>
      </section>
    `;
  }

  // Lazily fetch the per-provider event list for the drawer's overview panel.
  // The aggregate stats come from the lightweight /provider-activity poll, but
  // the per-event rows are only needed when a drawer is actually open, so they
  // are fetched on demand for that single provider and cached on the activity
  // entry the rest of the UI already reads.
  //
  // Guarded against re-entrancy and redundant fetches: once events for the
  // current drawer provider are loaded (or a fetch is in flight), subsequent
  // renderAll/renderProviderDrawer calls skip the network. The cache is cleared
  // when the drawer provider changes or when the aggregate refresh overwrites
  // the entry, so stale events do not survive a real data change.
  const _providerActivityEventsState = {
    name: "",
    status: "idle",
    loading: false,
    loaded: false,
    seq: 0,
    controller: null,
  };
  function _syncProviderActivityDOM(name, activity) {
    if (state.providerDrawerName !== name || state.providerDrawerTab !== "overview") return;
    const lists = document.querySelectorAll("[data-provider-activity-list]");
    const list = Array.from(lists).find((el) => el.getAttribute("data-provider-activity-list") === name);
    if (list) {
      const events = Array.isArray(activity?.events) ? activity.events : [];
      const recent = events.slice(-10).reverse();
      updateDOM(
        list,
        recent.length
          ? recent.map(providerActivityRow).join("")
          : `<div class="empty pad-slim">${escapeHtml(t("prov.overview_activity_empty"))}</div>`,
      );
    }
    const probeLists = document.querySelectorAll("[data-provider-probe-list]");
    const probeList = Array.from(probeLists).find((el) => el.getAttribute("data-provider-probe-list") === name);
    if (probeList) {
      const probes = Array.isArray(activity?.probeEvents) ? activity.probeEvents : [];
      const visibleProbes = probes.slice(0, 10);
      updateDOM(
        probeList,
        visibleProbes.length
          ? visibleProbes.map(providerProbeRow).join("")
          : `<div class="empty pad-slim">${escapeHtml(t("prov.overview_probe_empty"))}</div>`,
      );
      const badge = document.querySelector("[data-provider-probe-count]");
      if (badge) badge.textContent = fmtInt(probes.length);
      const hasFailed = visibleProbes.some((probe) => probeTone(probe) === "bad");
      const probeTab = document.querySelector('[data-provider-activity-tab="probes"]');
      if (probeTab) probeTab.classList.toggle("is-alert", hasFailed);
      if (hasFailed && !state.providerOverviewActivityTab) {
        switchProviderActivityPane(probeList.closest(".provider-overview-activity-card"), "probes");
      }
    }
  }
  async function loadProviderActivityEvents(name) {
    if (!name) return;
    if (_providerActivityEventsState.loading && _providerActivityEventsState.name === name) return;
    if (_providerActivityEventsState.name === name && _providerActivityEventsState.loaded) {
      const cached = (state.data.providerActivity || {})[name];
      if (cached && Array.isArray(cached.events)) {
        _syncProviderActivityDOM(name, cached);
        return;
      }
      if (_providerActivityEventsState.status === "error") {
        _syncProviderActivityDOM(name, cached || { events: [], probeEvents: [] });
        return;
      }
      _providerActivityEventsState.loaded = false;
      _providerActivityEventsState.status = "idle";
    }
    if (_providerActivityEventsState.controller) {
      try { _providerActivityEventsState.controller.abort(); } catch (_err) {}
    }
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const seq = _providerActivityEventsState.seq + 1;
    _providerActivityEventsState.seq = seq;
    _providerActivityEventsState.controller = controller;
    _providerActivityEventsState.name = name;
    _providerActivityEventsState.status = "loading";
    _providerActivityEventsState.loading = true;
    try {
      const resp = await apiGet(
        `/-/admin/provider-activity/${encodeURIComponent(name)}?limit=10`,
        { signal: controller ? controller.signal : undefined },
      );
      if (seq !== _providerActivityEventsState.seq) return;
      const activity = (resp && resp.activity) || null;
      const activityMap = state.data.providerActivity || (state.data.providerActivity = {});
      const aggregate = activityMap[name] || {};
      const merged = {
        ...aggregate,
        ...(activity || {}),
        events: Array.isArray(activity?.events) ? activity.events : [],
        probeEvents: Array.isArray(activity?.probeEvents) ? activity.probeEvents : [],
      };
      activityMap[name] = merged;
      _providerActivityEventsState.status = "ready";
      _providerActivityEventsState.loaded = true;
      _syncProviderActivityDOM(name, merged);
    } catch (err) {
      if (seq !== _providerActivityEventsState.seq) return;
      if (err && err.name === "AbortError") return;
      _providerActivityEventsState.status = "error";
      _providerActivityEventsState.loaded = true;
      _syncProviderActivityDOM(name, (state.data.providerActivity || {})[name] || { events: [], probeEvents: [] });
    } finally {
      if (seq === _providerActivityEventsState.seq) {
        _providerActivityEventsState.loading = false;
        _providerActivityEventsState.controller = null;
      }
    }
  }

  // Reset the lazy events cache when the drawer provider changes or closes, so
  // switching providers aborts any stale in-flight request and re-fetches once.
  function resetProviderActivityEventsCache(name) {
    if (_providerActivityEventsState.name !== name) {
      if (_providerActivityEventsState.controller) {
        try { _providerActivityEventsState.controller.abort(); } catch (_err) {}
      }
      _providerActivityEventsState.controller = null;
      _providerActivityEventsState.seq += 1;
      _providerActivityEventsState.name = name || "";
      _providerActivityEventsState.status = "idle";
      _providerActivityEventsState.loading = false;
      _providerActivityEventsState.loaded = false;
    }
  }

  // Toggle the merged activity card between its calls and patrol panes without
  // a re-render; renderProviderDrawer reads state.providerOverviewActivityTab
  // on the next full pass so poll refreshes keep the choice.
  function switchProviderActivityPane(card, tab) {
    if (!card) return;
    const tip = card.querySelector("[data-provider-activity-tip]");
    if (tip) tip.textContent = t(tab === "probes" ? "prov.overview_probe_tip" : "prov.overview_activity_tip");
    card.querySelectorAll("[data-provider-activity-tab]").forEach((button) => {
      const active = button.getAttribute("data-provider-activity-tab") === tab;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
    });
    card.querySelectorAll("[data-provider-activity-pane]").forEach((pane) => {
      const active = pane.getAttribute("data-provider-activity-pane") === tab;
      pane.toggleAttribute("hidden", !active);
    });
  }

  // "View all" deep link: open the requests view pre-filtered to this provider.
  function gotoProviderRequests(name) {
    const input = el("filterProvider");
    if (input) input.value = name;
    state.requestsPage = 0;
    state.selectedRequestIds.clear();
    state.allMatchingSelected = false;
    state.forceRequestsFetch = true;
    setView("requests");
    refreshRuntimeData({ forceViewData: true });
  }

  function groupDot(index) {
    return `<span class="kg-icon kg-color-${index % 6}" aria-hidden="true">${iconSvg("layers")}</span>`;
  }

  function groupOptions(groups, selected) {
    return groups.map((g) => `<option value="${escapeHtml(g.id)}" ${g.id === selected ? "selected" : ""}>${escapeHtml(g.name)}</option>`).join("");
  }

  function groupChart(groups, mode, keys) {
    const active = groups.filter((g) => g.key_ids.length);
    const total = active.reduce((n, g) => n + (g.weight || 1), 0);
    if (!active.length) return "";
    const weighted = mode === "weighted";
    if (!weighted) active.sort((a, b) => b.priority - a.priority);
    const bar = weighted ? `<div class="kg-bar">${active.map((g) =>
      `<i class="kg-${groups.indexOf(g) % 6}" style="flex:${Number(g.weight || 1)}"></i>`).join("")}</div>` : "";
    return bar + `<div class="kg-legend">${active.map((g) => {
      const members = keys.filter((k) => g.key_ids.includes(k.key_id)).map((k) => requestKeyNumber(k.index) || `Key ${Number(k.index) + 1}`);
      return `<span>${groupDot(groups.indexOf(g))}${escapeHtml(g.name)}
        <b>${weighted ? Math.round(1000 * (g.weight || 1) / total) / 10 + "%" : "↑ " + Number(g.priority || 1)}</b>
        <small>${escapeHtml(members.join(" · "))}</small></span>`;
    }).join(weighted ? "" : " → ")}</div>`;
  }

  function openKeyGroups(provider) {
    const { revision, providers } = state.data.config;
    const cfg = providers[provider];
    const keys = cfg.keys;
    const groups = (cfg.key_groups || []).map((g) => ({
      priority: 1,
      weight: 1,
      alias_prefix: "",
      alias_suffix: "",
      hide_default: false,
      disabled_models: [],
      static_models: [],
      ...g,
      key_ids: [...(g.key_ids || [])],
      disabled_models: [...(g.disabled_models || [])],
      static_models: [...(g.static_models || [])],
    }));
    let mode = cfg.group_mode || "priority";
    let hideAllDefaults = Boolean(cfg.hide_all_defaults);
    const view = providerViewModel(provider);
    const catalogItems = view?.modelItems || [];
    const sampleModel = String(catalogItems[0]?.label || "gpt-5.4").trim();
    const capability = providerModelItemsCapability(provider);
    const keyCaps = Array.isArray(capability?.keys) ? capability.keys : [];
    const byKey = new Map();
    keyCaps.forEach((k) => {
      if (!k || !k.key_id || (k.status && k.status !== "ok" && k.status !== "stale")) return;
      const set = new Set();
      [...(k.models || []), ...Object.values(k.canonical_map || {}), ...Object.keys(k.canonical_map || {})].forEach((m) => {
        const s = String(m || "").trim();
        if (s) {
          set.add(s);
          set.add(s.toLowerCase());
        }
      });
      byKey.set(k.key_id, set);
    });
    const staticInfo = collectProviderStaticModels(cfg);
    const groupModelCount = (g) => {
      const seen = new Set();
      catalogItems.forEach((item) => {
        if (groupSupportsCatalogModel(g, item, byKey, staticInfo, keyCaps.length)) {
          seen.add(String(item.label || item.raw || "").toLowerCase());
        }
      });
      (staticInfo.global || []).forEach((m) => seen.add(m.toLowerCase()));
      (g.static_models || []).forEach((m) => seen.add(String(m).toLowerCase()));
      return seen.size;
    };
    const add = () => {
      const n = groups.length + 1;
      groups.push({
        id: "g" + Date.now() + "_" + n,
        name: t("group.name") + " " + n,
        weight: 1,
        priority: 1,
        alias_prefix: "",
        alias_suffix: "",
        hide_default: false,
        disabled_models: [],
        static_models: [],
        key_ids: groups.length ? [] : keys.map((k) => k.key_id),
      });
    };
    if (!groups.length) add();
    openFormModal({ title: t("group.title"), subtitle: provider, bodyHtml: `<form class="kg-form"></form>` });
    const form = el("formModalBody").querySelector(".kg-form");
    const render = () => {
      const metric = mode === "weighted" ? "weight" : "priority";
      const weighted = mode === "weighted";
      const metricLabel = t(weighted ? "group.weight" : "group.rank");
      const updateShares = () => {
        const total = groups.reduce((n, g) => n + g.weight, 0);
        const valid = groups.length > 0 && groups.every((g) =>
          Number.isInteger(g[metric]) && g[metric] >= 1 && g[metric] <= 9999);
        const order = [...groups].sort((a, b) => b.priority - a.priority);
        form.querySelectorAll("[data-share]").forEach((out, i) => {
          const g = groups[i];
          const rank = order.findIndex((item) => item.id === g.id);
          out.textContent = !valid ? "—" : weighted
            ? Math.round(1000 * g.weight / total) / 10 + "%" : rank === 0 ? t("group.first") : "#" + (rank + 1);
          out.classList.toggle("is-first", valid && !weighted && rank === 0);
        });
        form.querySelector(".kg-chart").innerHTML = weighted && valid && groups.length > 1
          ? `<div class="kg-bar">${groups.map((g, i) =>
            `<i class="kg-${i % 6}" style="flex:${Number(g.weight)}"></i>`).join("")}</div>` : "";
      };
      const updateRulePreview = (i) => {
        const previewEl = form.querySelector(`[data-rule-preview="${i}"]`);
        const hideInput = form.querySelector(`[data-hide-default="${i}"]`);
        const g = groups[i];
        if (!g) return;
        const p = String(g.alias_prefix || "").trim();
        const s = String(g.alias_suffix || "").trim();
        const hasRule = Boolean(p || s);
        if (hideInput) {
          hideInput.disabled = !hasRule;
          if (!hasRule) {
            hideInput.checked = false;
            g.hide_default = false;
          }
        }
        if (previewEl) {
          previewEl.textContent = hasRule ? t("group.rule_preview", { sample: sampleModel, alias: `${p}${sampleModel}${s}` }) : "";
        }
      };
      form.innerHTML = `<div class="kg-tabs">${["priority", "weighted"].map((m) =>
        `<button type="button" data-mode="${m}" aria-pressed="${mode === m}">${iconSvg(m === "priority" ? "layers" : "split-pie")}<span>${t("group." + m)}</span></button>`).join("")}</div>
        <p class="kg-mode-hint">${escapeHtml(t(weighted ? "group.mode_hint_weighted" : "group.mode_hint_priority"))}</p>
        <div class="kg-chart"></div>
        ${groups.length ? `<div class="kg-edit kg-columns"><span>${t("group.name")}</span><span>${metricLabel}</span><span>${t(weighted ? "group.share" : "group.order")}</span></div>` : ""}
        ${groups.map((g, i) => {
          const locked = cfg.group_aliases?.some((a) => a.group_id === g.id);
          const count = groupModelCount(g);
          const disCount = (g.disabled_models || []).length;
          const staticCount = (g.static_models || []).length;
          const hasAffix = Boolean(String(g.alias_prefix || "").trim() || String(g.alias_suffix || "").trim());
          return `<div class="kg-group-card">
            <div class="kg-edit">
              <label class="kg-field">${groupDot(i)}<input data-name="${i}" required maxlength="32" aria-label="${t("group.name")}" value="${escapeHtml(g.name)}"></label>
              <div class="kg-step">
                <button type="button" data-step="-1" aria-label="${metricLabel} −1">−</button>
                <input data-value="${i}" required type="number" inputmode="numeric" min="1" max="9999" aria-label="${metricLabel}" value="${Number(g[metric])}">
                <button type="button" data-step="1" aria-label="${metricLabel} +1">+</button>
              </div>
              <span data-share ${g.key_ids.length ? "" : `data-unassigned="${escapeHtml(t("group.unassigned"))}"`}></span>
              <button type="button" data-delete="${i}" ${locked ? "disabled" : ""} aria-label="${t("group.remove")}" title="${t(locked ? "group.locked" : "group.remove")}">${iconSvg("trash")}</button>
            </div>
            <div class="kg-rule-row">
              <span class="kg-group-stats">
                <span class="kg-stat-pill">${escapeHtml(t("group.models_count", { count: fmtInt(count) }))}</span>
                ${disCount ? `<span class="kg-stat-pill is-warn">${escapeHtml(t("group.disabled_badge", { count: fmtInt(disCount) }))}</span>` : ""}
                ${staticCount ? `<span class="kg-stat-pill is-static">${escapeHtml(t("group.static_badge", { count: fmtInt(staticCount) }))}</span>` : ""}
              </span>
              <input class="kg-rule-input" data-prefix="${i}" maxlength="64" autocomplete="off" spellcheck="false"
                aria-label="${escapeHtml(t("group.prefix"))}" placeholder="${escapeHtml(t("group.prefix_ph"))}" value="${escapeHtml(g.alias_prefix || "")}" />
              <input class="kg-rule-input" data-suffix="${i}" maxlength="64" autocomplete="off" spellcheck="false"
                aria-label="${escapeHtml(t("group.suffix"))}" placeholder="${escapeHtml(t("group.suffix_ph"))}" value="${escapeHtml(g.alias_suffix || "")}" />
              <label class="kg-rule-hide" title="${escapeHtml(t("group.alias_only_tip"))}">
                <span class="toggle-switch is-sm"><input type="checkbox" data-hide-default="${i}" ${g.hide_default ? "checked" : ""} ${hasAffix ? "" : "disabled"} /><span class="slider"></span></span>
                <span>${escapeHtml(t("group.alias_only"))}</span>
              </label>
              <span class="kg-rule-preview" data-rule-preview="${i}"></span>
            </div>
          </div>`;
        }).join("")}
        <button type="button" data-add>${iconSvg("plus")}<span>${t("group.add")}</span></button>
        ${groups.length ? `<label class="kg-all-default-toggle"><span class="toggle-switch is-sm"><input type="checkbox" name="hideAllDefaults" ${hideAllDefaults ? "checked" : ""}><span class="slider"></span></span><span>${escapeHtml(t("group.hide_all_defaults"))}</span></label>` : ""}
        ${groups.length && keys.length ? `<div class="kg-members">
          <div class="kg-caption">${iconSvg("key-round")}${t("group.members")}<small>${keys.length}</small></div>
          ${keys.map((k, i) => {
          const current = groups.find((g) => g.key_ids.includes(k.key_id)) || groups[0];
          return `<label><span class="kg-index">${escapeHtml(requestKeyNumber(k.index) || `Key ${Number(k.index) + 1}`)}</span><span class="mono">${escapeHtml(k.masked)}</span>
            <span class="kg-field">${groupDot(groups.indexOf(current))}
            <select data-member="${i}">${groupOptions(groups, current.id)}</select>${iconSvg("chevron-right")}</span></label>`;
        }).join("")}</div>` : ""}
        <div class="kg-buttons"><button type="button" data-cancel>${t("form.cancel")}</button>
        <button type="submit">${iconSvg("check")}<span>${t("group.save")}</span></button></div>`;
      updateShares();
      groups.forEach((_g, idx) => updateRulePreview(idx));
      form.querySelectorAll("[data-step]").forEach((btn) => {
        btn.onclick = () => {
          const input = btn.parentElement.querySelector("input");
          input.stepUp(Number(btn.dataset.step));
          input.dispatchEvent(new Event("input", { bubbles: true }));
        };
      });
      form.querySelector("[data-cancel]").onclick = closeFormModal;
      form.querySelector("[data-add]").onclick = () => { add(); render(); form.querySelectorAll("[data-name]")[groups.length - 1].select(); };
      form.querySelectorAll("[data-mode]").forEach((btn) => { btn.onclick = () => { mode = btn.dataset.mode; render(); }; });
      form.querySelectorAll("[data-delete]").forEach((btn) => {
        btn.onclick = () => {
          const [removed] = groups.splice(Number(btn.dataset.delete), 1);
          groups[0]?.key_ids.push(...removed.key_ids);
          render();
        };
      });
      form.querySelectorAll("[data-member]").forEach((select) => {
        select.onchange = () => {
          const id = keys[select.dataset.member].key_id;
          for (const g of groups) g.key_ids = g.key_ids.filter((kid) => kid !== id);
          groups.find((g) => g.id === select.value).key_ids.push(id);
          render();
        };
      });
      form.oninput = ({ target }) => {
        if (target.hasAttribute("data-name")) {
          const index = target.dataset.name;
          groups[index].name = target.value.trim();
          form.querySelectorAll("select").forEach((select) => { select.options[index].textContent = groups[index].name; });
        }
        if (target.hasAttribute("data-value")) {
          groups[target.dataset.value][metric] = Number(target.value);
          updateShares();
        }
        if (target.hasAttribute("data-prefix")) {
          const idx = Number(target.dataset.prefix);
          groups[idx].alias_prefix = target.value.trim();
          updateRulePreview(idx);
        }
        if (target.hasAttribute("data-suffix")) {
          const idx = Number(target.dataset.suffix);
          groups[idx].alias_suffix = target.value.trim();
          updateRulePreview(idx);
        }
      };
      form.onchange = ({ target }) => {
        if (target.hasAttribute("data-hide-default")) {
          groups[Number(target.dataset.hideDefault)].hide_default = Boolean(target.checked);
        }
        if (target.name === "hideAllDefaults") {
          hideAllDefaults = Boolean(target.checked);
        }
      };
    };
    render();
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (new Set(groups.map((g) => g.name.toLowerCase())).size !== groups.length) return setNotice(t("group.duplicate"), "bad");
      const ok = await runConfigMutation(form, () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/key-groups`, {
        revision,
        group_mode: mode,
        hide_all_defaults: hideAllDefaults,
        key_groups: groups,
      }));
      if (ok && form.isConnected) closeFormModal();
    };
  }

  function providerDrawerKeys(view) {
    const groups = view.config?.key_groups || [];
    const keyListId = `key-list-${view.name}`;
    const stats = view.keyStats;
    // Same value-tint rules as the overview KPI row so both tabs read alike.
    const usableTone = stats.usable === 0 ? "bad" : stats.usable < stats.total ? "warn" : "ok";
    const runtimeTone = stats.runtimeEnabled === 0 ? "bad" : stats.runtimeEnabled < stats.total ? "warn" : "ok";
    const cooldownTone = stats.cooldown > 0 ? "warn" : "neutral";
    const failsTone = stats.fails > 2 ? "bad" : stats.fails > 0 ? "warn" : "neutral";
    return `
      <section class="provider-drawer-section provider-keys-workspace">
        <div class="provider-overview-kpis" role="list">
          ${providerOverviewMetric("key", t("prov.keys_usable"), `${fmtInt(stats.usable)}/${fmtInt(stats.total)}`, t("prov.keys_usable_hint"), usableTone)}
          ${providerOverviewMetric("power", t("prov.keys_runtime"), fmtInt(stats.runtimeEnabled), stats.runtimeEnabled < stats.total ? t("prov.keys_runtime_partial", { count: fmtInt(stats.total - stats.runtimeEnabled) }) : t("prov.keys_runtime_hint"), runtimeTone)}
          ${providerOverviewMetric("clock", t("prov.keys_cooldown"), fmtInt(stats.cooldown), stats.cooldown > 0 ? t("prov.overview_cooldown_note") : t("prov.keys_cooldown_none"), cooldownTone)}
          ${providerOverviewMetric("alert", t("prov.keys_fails"), fmtInt(stats.fails), stats.fails > 0 ? t("prov.keys_fails_hint") : t("prov.keys_fails_none"), failsTone)}
        </div>
        <button type="button" class="kg-panel" data-edit-groups="${escapeHtml(view.name)}">
          <span>${iconSvg("layers")}${t("group.title")} <small>${groups.length ? t("group." + (view.config.group_mode || "priority")) : ""}</small>${iconSvg(groups.length ? "pencil" : "plus")}</span>
          ${groups.length ? groupChart(groups, view.config.group_mode, view.config.keys) : ""}
        </button>
        <div class="provider-key-list drawer-key-list" id="${escapeHtml(keyListId)}" role="list">
          ${view.keys.length ? view.keys.map((key) => keyCard(view.name, key, view.keyStats.total)).join("") : `<div class="empty pad-slim">${escapeHtml(t("prov.no_keys_configured"))}</div>`}
        </div>
        <form class="config-key-form provider-key-add-form" data-provider="${escapeHtml(view.name)}">
          <div class="provider-key-add-title">${iconSvg("plus")}<span>${escapeHtml(t("prov.add_key"))}</span></div>
          ${groups.length ? `<label class="field"><span>${t("group.name")}</span><select class="control" name="group_id">${groupOptions(groups)}</select></label>` : ""}
          <div class="provider-key-add-row">
            <label class="field"><span>${escapeHtml(t("prov.api_key"))}</span><input class="control" name="key" type="password" autocomplete="off" spellcheck="false" placeholder="${escapeHtml(t("prov.api_key_ph"))}" required /></label>
            <label class="field"><span>${escapeHtml(t("form.proxy"))}</span>${proxyControlInput("proxy", "", "http://host:port / socks5://host:port")}</label>
            <button class="button primary" type="submit">${escapeHtml(t("prov.add_key"))}</button>
          </div>
        </form>
      </section>
    `;
  }

  function providerModelStatusLabel(status) {
    const key = {
      pending: "prov.models.pending",
      ok: "prov.models.ok",
      stale: "prov.models.stale",
      error: "prov.models.error",
      not_fetched: "prov.models.not_fetched",
    }[String(status || "").toLowerCase()] || "prov.models.unknown";
    return t(key);
  }

  function providerDrawerModels(view) {
    const capability = view.capability || {};
    const configuredVariants = state.data.config?.models?.provider_model_variants?.[view.name] || {};
    const modelItems = view.modelItems;
    const legacyRouteRefs = Array.isArray(modelItems?.legacyRouteRefs) ? modelItems.legacyRouteRefs : [];
    const keyGroups = view.config?.key_groups || [];
    const staticInfo = collectProviderStaticModels(view.config);
    const staticModels = staticInfo.all;
    const visibleItems = filteredProviderModelItems(modelItems);
    const allItems = providerDrawerCatalogItems(view, visibleItems);
    const largeCatalog = visibleItems.length > 24;
    // Dual mode: small catalogs read better as detailed rows; large ones stay
    // in the dense chip grid by default. Based on the filtered set so search
    // results in a big catalog also get the detailed treatment. The operator can
    // override the default for the current catalog (and every other one) with
    // the head toggle, which is why the effective mode is state, not size alone.
    const viewMode = state.providerModelViewMode === "grid" || state.providerModelViewMode === "list"
      ? state.providerModelViewMode
      : (largeCatalog ? "grid" : "list");
    const listView = viewMode === "list";
    // Rows are ~5x the DOM of a chip (status badge + two icon buttons), so the
    // list renders a bounded window and sends the operator to search for the
    // rest instead of paying that cost on every poll and keystroke.
    const listLimit = largeCatalog ? PROVIDER_MODEL_LIST_LIMIT : allItems.length;
    const listItems = allItems.slice(0, listLimit);
    const disabledCount = modelItems.filter((item) => item.disabled).length;
    const keyDisabledCount = allItems.filter((item) => !item.disabled && item.keyDisabled).length;
    const modelFilters = state.providerModelFilters || {};
    const draftCount = providerModelDraftCount(view.name);
    // Same value-tint rules as the overview/keys KPI rows so all three tabs read alike.
    const statusTone = capability.status === "ok" ? "ok" : capability.status === "error" ? "bad" : capability.status === "pending" || capability.status === "stale" ? "warn" : "neutral";
    const usableModels = Math.max(0, modelItems.length - disabledCount - keyDisabledCount);
    const usableTone = usableModels === 0 ? "bad" : (disabledCount > 0 || keyDisabledCount > 0) ? "warn" : "ok";
    const disabledTone = disabledCount > 0 ? "warn" : "neutral";
    const draftTone = draftCount > 0 ? "warn" : "neutral";
    const discOpen = (id) => (state.providerModelsDisclosuresOpen?.has(id) ? " open" : "");
    const variantChoices = [];
    const seenVariantChoices = new Set();
    modelCapabilityItems(
      Array.isArray(capability.models) ? capability.models : [],
      capability.canonical_map || {},
    ).forEach((item) => {
      const rawModel = String(item.raw || item.label || "").trim();
      if (!rawModel || seenVariantChoices.has(rawModel)) return;
      seenVariantChoices.add(rawModel);
      variantChoices.push({ label: String(item.label || rawModel), rawModel });
    });
    return `
      <section class="provider-drawer-section provider-models-workspace">
        <div class="provider-overview-kpis" role="list">
          ${providerOverviewMetric("radar", t("prov.models.discovery"), providerModelStatusLabel(capability.status), capability.fetched_at ? fmtDate(capability.fetched_at) : t("prov.models.no_snapshot"), statusTone)}
          ${providerOverviewMetric("boxes", t("prov.models.kpi_usable"), fmtInt(usableModels), disabledCount > 0 ? t("prov.models.disabled_count", { count: fmtInt(disabledCount) }) : t("prov.models.kpi_all_routable"), usableTone)}
          ${providerOverviewMetric("eye-off", t("prov.models.disabled"), fmtInt(disabledCount), disabledCount > 0 ? t("prov.models.kpi_disabled_hint") : t("prov.models.kpi_disabled_none"), disabledTone)}
          ${providerOverviewMetric("alert", t("prov.models.kpi_staged"), fmtInt(draftCount), draftCount > 0 ? t("prov.models.kpi_staged_pending") : t("prov.models.kpi_staged_none"), draftTone)}
        </div>
        ${capability.status === "pending" ? `<div class="model-capability-refreshing">${refreshSpinner()} ${escapeHtml(t("prov.models.discovering"))}</div>` : ""}
        ${capability.error ? `<div class="model-capability-error">${messageMarkup(capability.error)}</div>` : ""}
        <section class="provider-model-catalog ${largeCatalog ? "is-large-catalog" : ""}" aria-labelledby="provider-model-catalog-title">
          <div class="provider-model-catalog-head">
            <h3 id="provider-model-catalog-title">${iconSvg("boxes")} ${escapeHtml(t("prov.models.catalog"))}</h3>
            <span class="provider-model-section-count">${escapeHtml(t("prov.models.shown", { count: fmtInt(allItems.length) }))}</span>
            <div class="provider-model-catalog-head-actions">
              ${providerModelViewToggle(view.name, viewMode)}
              <button class="button secondary icon-action provider-model-refresh-action" type="button"
                data-provider-models-refresh="${escapeHtml(view.name)}"
                title="${escapeHtml(t("prov.models.refresh"))}"
                aria-label="${escapeHtml(t("prov.models.refresh"))}">${iconSvg("rotate")}</button>
            </div>
          </div>
          <div class="provider-model-toolbar${keyGroups.length ? " has-group-filter" : ""}">
            <input class="control provider-model-search" type="search"
              data-refresh-safe-control
              data-provider-model-search="${escapeHtml(view.name)}"
              placeholder="${escapeHtml(t("prov.models.search"))}"
              aria-label="${escapeHtml(t("prov.models.search"))}"
              value="${escapeHtml(modelFilters.search || "")}" />
            <select class="control provider-model-status-filter" data-refresh-safe-control data-provider-model-status-filter="${escapeHtml(view.name)}" aria-label="${escapeHtml(t("prov.models.filter_status"))}">
              <option value="" ${!modelFilters.status ? "selected" : ""}>${escapeHtml(t("prov.models.all"))}</option>
              <option value="enabled" ${modelFilters.status === "enabled" ? "selected" : ""}>${escapeHtml(t("prov.models.enabled"))}</option>
              <option value="disabled" ${modelFilters.status === "disabled" ? "selected" : ""}>${escapeHtml(t("prov.models.disabled"))}</option>
            </select>
            ${keyGroups.length ? `
              <select class="control provider-model-group-filter" data-refresh-safe-control data-provider-model-group-filter="${escapeHtml(view.name)}" aria-label="${escapeHtml(t("prov.models.filter_group"))}">
                <option value="" ${!modelFilters.group ? "selected" : ""}>${escapeHtml(t("prov.models.all_groups"))}</option>
                ${keyGroups.map((g) => `<option value="${escapeHtml(g.id)}" ${modelFilters.group === g.id ? "selected" : ""}>${escapeHtml(g.name)}</option>`).join("")}
              </select>
            ` : ""}
            <button class="button small secondary icon-action provider-model-toolbar-action" type="button"
              data-provider-model-bulk="${escapeHtml(view.name)}"
              data-provider-model-bulk-action="disable"
              title="${escapeHtml(t("prov.models.disable_shown"))}"
              aria-label="${escapeHtml(t("prov.models.disable_shown"))}"
              ${allItems.length ? "" : "disabled"}>${iconSvg("eye-off")}</button>
            <button class="button small secondary icon-action provider-model-toolbar-action" type="button"
              data-provider-model-bulk="${escapeHtml(view.name)}"
              data-provider-model-bulk-action="enable"
              title="${escapeHtml(t("prov.models.enable_shown"))}"
              aria-label="${escapeHtml(t("prov.models.enable_shown"))}"
              ${allItems.length ? "" : "disabled"}>${iconSvg("eye")}</button>
          </div>
          ${legacyRouteRefs.length ? `
          <div class="provider-model-legacy-notice">
            ${iconSvg("alert")}
            <span>${escapeHtml(t("prov.models.legacy_route_notice", { names: legacyRouteRefs.join(", "), alias: (Object.entries(state.data.config?.models?.provider_model_map?.[view.name] || {}).map(([c, r]) => [r, c])).filter(([r]) => legacyRouteRefs.some(n => String(n).toLowerCase() === String(r).toLowerCase())).map(([, c]) => c).join(", ") }))}</span>
          </div>` : ""}
          ${draftCount ? `
            <div class="provider-model-draft-bar" role="status">
              <div><strong>${escapeHtml(draftCount === 1 ? t("prov.models.staged_one") : t("prov.models.staged_many", { count: fmtInt(draftCount) }))}</strong><small>${escapeHtml(t("prov.models.draft_apply_hint"))}</small></div>
              <div class="provider-model-draft-actions">
                <button class="button secondary icon-action" type="button"
                  data-provider-model-reset="${escapeHtml(view.name)}"
                  title="${escapeHtml(t("prov.models.reset"))}"
                  aria-label="${escapeHtml(t("prov.models.reset"))}">${iconSvg("rotate-ccw")}</button>
                <button class="button icon-action" type="button"
                  data-provider-model-apply="${escapeHtml(view.name)}"
                  title="${escapeHtml(t("prov.models.apply", { count: fmtInt(draftCount) }))}"
                  aria-label="${escapeHtml(t("prov.models.apply", { count: fmtInt(draftCount) }))}">${iconSvg("check")}</button>
              </div>
            </div>
          ` : ""}
          ${listView ? `
          <div class="provider-model-rows" role="list">
            ${listItems.length ? listItems.map((item) => providerModelRow(view.name, item)).join("") + (allItems.length > listItems.length ? `<div class="muted provider-model-overflow-note" role="listitem">${escapeHtml(t("prov.models.more", { count: fmtInt(allItems.length - listItems.length) }))}</div>` : "") : `<div class="empty pad-slim" role="listitem">${escapeHtml(t("prov.models.no_match"))}</div>`}
          </div>
          ` : `
          <div class="model-chip-list provider-drawer-models" role="list" ${largeCatalog ? `aria-label="${escapeHtml(t("prov.models.visible_count", { count: fmtInt(allItems.length) }))}"` : ""}>
            ${allItems.length ? allItems.slice(0, 100).map((item) => {
              const chipTone = item.keyDisabled ? "off" : item.variant ? "variant" : item.static ? "static" : item.disabled ? "off" : item.manual ? "route-info" : "ok";
              const chipIcon = item.keyDisabled ? "power-off" : item.variant ? "layers" : item.static ? "shield" : item.disabled ? "eye-off" : item.manual ? "arrow-right-left" : "check-circle";
              const rawRename = !item.variant && item.raw && item.raw !== item.label;
              const hasMeta = Boolean(item.keyDisabled || item.groupNames?.length || item.groupSummary?.partialDisabled || item.groupSummary?.aliasCount || rawRename);
              const keyOffBadge = item.keyDisabled
                ? `<small class="provider-model-key-off-badge" title="${escapeHtml(t(item.keyDisabledReason === "provider" ? "prov.models.provider_disabled_tip" : "prov.models.key_disabled_tip"))}">${escapeHtml(t(item.keyDisabledReason === "provider" ? "prov.models.provider_disabled_badge" : "prov.models.key_disabled_badge"))}</small>`
                : "";
              return `
              <span class="model-map-chip provider-model-chip ${item.disabled ? "is-disabled" : ""} ${item.keyDisabled ? "is-key-disabled" : ""} ${item.pending ? "is-pending" : ""} ${item.manual ? "is-manual-map" : ""} ${item.static ? "is-static" : ""} ${item.variant ? "is-variant" : ""}" role="listitem">
                <button class="model-chip-toggle" type="button"
                  data-provider-model-disable-provider="${escapeHtml(view.name)}"
                  data-provider-model-disable-model="${escapeHtml(item.sourceModel)}"
                  data-provider-model-disable-next="${item.disabled ? "false" : "true"}"
                  title="${escapeHtml(`${item.disabled ? t("prov.models.stage_enable") : t("prov.models.stage_disable")} ${item.title}`)}"
                  aria-label="${escapeHtml(`${item.disabled ? t("prov.models.stage_enable") : t("prov.models.stage_disable")} ${item.label}${providerCatalogVariantAria(item)}`)}">
                  <span class="model-chip-head">
                    <span class="model-chip-kind-icon tone-${chipTone}" aria-hidden="true">${iconSvg(chipIcon)}</span>
                    <b>${escapeHtml(item.label)}</b>
                  </span>
                  ${hasMeta ? `<span class="model-chip-meta">
                    ${keyOffBadge}
                    ${item.groupNames?.length ? `<small class="provider-model-group-count" title="${escapeHtml(item.groupNames.join(" · "))}">${iconSvg("layers")}<span>${escapeHtml(t("prov.models.group_count", { count: fmtInt(item.groupNames.length) }))}</span></small>` : ""}
                    ${item.groupSummary?.partialDisabled ? `<small class="provider-model-group-state is-partial" title="${escapeHtml(t("group.partial_enabled_tip", { on: fmtInt(item.groupSummary.enabledGroups.length), total: fmtInt(item.groupSummary.supportingGroups.length) }))}">${escapeHtml(t("group.partial_enabled", { on: fmtInt(item.groupSummary.enabledGroups.length), total: fmtInt(item.groupSummary.supportingGroups.length) }))}</small>` : ""}
                    ${item.groupSummary?.aliasCount ? `<small class="provider-model-alias-badge" title="${escapeHtml(t("group.exposed_names_tip", { names: item.groupSummary.exposedNames.map((n) => n.id).join(", ") }))}">+${fmtInt(item.groupSummary.aliasCount)} ${escapeHtml(t("group.alias_short"))}</small>` : ""}
                    ${rawRename ? `<small class="model-chip-raw-name">${escapeHtml(item.raw)}</small>` : ""}
                  </span>` : ""}
                </button>
                ${item.pending ? `<span class="model-chip-pending-flag">${escapeHtml(t("prov.models.pending_short"))}</span>` : ""}
                <button class="model-map-edit-button" type="button"
                  data-provider-model-map-edit-provider="${escapeHtml(view.name)}"
                  data-provider-model-map-edit-model="${escapeHtml(item.label)}"
                  data-provider-model-map-edit-raw="${escapeHtml(item.raw || item.label)}"
                  data-provider-model-map-edit-manual="${item.manual ? "1" : "0"}"
                  title="${escapeHtml(t("prov.models.edit_mapping"))}"
                  aria-label="${escapeHtml(t("prov.models.edit_mapping_for", { model: item.label }))}">${iconSvg("pencil")}</button>
                ${item.variant ? `<span class="model-chip-variant-badge">${escapeHtml(t("prov.models.variant_count_short", { count: fmtInt(item.variantCount) }))}</span>` : item.static ? `<span class="model-chip-static-badge">${escapeHtml(t("prov.models.static_short"))}</span>` : ""}
              </span>
            `; }).join("") + (allItems.length > 100 ? `<span class="muted provider-model-overflow-note" role="listitem">${escapeHtml(t("prov.models.more", { count: fmtInt(allItems.length - 100) }))}</span>` : "") : `<div class="empty pad-slim" role="listitem">${escapeHtml(t("prov.models.no_match"))}</div>`}
          </div>
          `}
        </section>

        <details class="provider-model-disclosure provider-model-aliases" data-models-disclosure="aliases"${discOpen("aliases")}>
          <summary>
            <span class="provider-model-disclosure-icon">${iconSvg("layers")}</span>
            <span class="provider-model-disclosure-head"><strong>${escapeHtml(t("prov.models.canonical_aliases"))}</strong><small>${escapeHtml(t("prov.models.canonical_aliases_desc"))}</small></span>
            <span class="provider-model-disclosure-meta">${escapeHtml(t("prov.models.configured", { count: fmtInt(Object.keys(configuredVariants).length) }))}</span>
            <span class="provider-model-disclosure-chev">${iconSvg("chevron-right")}</span>
          </summary>
          <div class="provider-model-disclosure-body">
            <div class="provider-route-list">
              ${Object.keys(configuredVariants).length ? Object.entries(configuredVariants).map(([canonical, rawVariants]) => {
                const variants = normalizeVariantEntries(rawVariants);
                return `
                <article class="provider-route-card provider-model-alias-card">
                  <div>
                    <strong class="mono">${escapeHtml(canonical)}</strong>
                    <small title="${escapeHtml((variants || []).map((entry) => `${entry.model}:${entry.priority ?? 0}`).join(", "))}">${escapeHtml((variants || []).map((entry) => `${entry.model}:${entry.priority ?? 0}`).join(", "))}</small>
                  </div>
                  ${badge(t("prov.models.variants", { count: fmtInt((variants || []).length) }), "route-info")}
                  <button class="button small secondary icon-action" type="button"
                    data-provider-variant-edit="${escapeHtml(canonical)}"
                    data-provider-variant-provider="${escapeHtml(view.name)}"
                    title="${escapeHtml(t("prov.models.edit_alias"))}"
                    aria-label="${escapeHtml(t("prov.models.edit_alias_for", { model: canonical }))}">${iconSvg("pencil")}</button>
                  <button class="button small danger icon-action" type="button"
                    data-provider-variant-delete="${escapeHtml(canonical)}"
                    data-provider-variant-provider="${escapeHtml(view.name)}"
                    title="${escapeHtml(t("prov.models.delete_alias"))}"
                    aria-label="${escapeHtml(t("prov.models.delete_alias_for", { model: canonical }))}">${iconSvg("trash")}</button>
                </article>
              `; }).join("") : `<div class="empty pad-slim">${escapeHtml(t("prov.models.no_aliases"))}</div>`}
            </div>
            <details class="provider-model-inline-editor" data-models-disclosure="alias-editor"${discOpen("alias-editor")}>
              <summary>${iconSvg("plus")}<span>${escapeHtml(t("prov.models.add_alias"))}</span></summary>
              <form class="provider-variant-form" data-provider="${escapeHtml(view.name)}">
                <div class="form-row">
                  <label>${escapeHtml(t("prov.models.canonical_model"))}</label>
                  <input class="control" name="canonical_model" placeholder="grok-4.3" required />
                </div>
                <div class="provider-variant-picker-shell">
                  <div class="provider-variant-picker-head">
                    <label>${escapeHtml(t("prov.models.choose_variants"))}</label>
                    <input class="control" type="search" data-refresh-safe-control data-provider-variant-search
                      placeholder="${escapeHtml(t("prov.models.search_variants"))}"
                      aria-label="${escapeHtml(t("prov.models.search_variants"))}" />
                  </div>
                  <div class="provider-variant-picker" role="group" aria-label="${escapeHtml(t("prov.models.choose_variants"))}">
                    ${variantChoices.length ? variantChoices.map((item) => `
                      <div class="provider-variant-option" data-provider-variant-option data-search-text="${escapeHtml(`${item.label} ${item.rawModel}`.toLowerCase())}">
                        <label>
                          <input type="checkbox" data-provider-variant-model value="${escapeHtml(item.rawModel)}" />
                          <span><b>${escapeHtml(item.label)}</b>${item.rawModel !== item.label ? `<small>${escapeHtml(item.rawModel)}</small>` : ""}</span>
                        </label>
                        <input class="control provider-variant-priority" type="number" min="-1000" max="1000" value="0"
                          data-provider-variant-priority disabled
                          aria-label="${escapeHtml(t("prov.models.priority_for", { model: item.rawModel }))}" />
                      </div>
                    `).join("") : `<div class="empty pad-slim">${escapeHtml(t("prov.models.no_discovered_variants"))}</div>`}
                  </div>
                </div>
                <details class="provider-variant-custom-input">
                  <summary>${escapeHtml(t("prov.models.custom_variants"))}</summary>
                  <div class="form-row">
                    <label>${escapeHtml(t("prov.models.raw_variants"))}</label>
                    <input class="control" name="variants" placeholder="custom-model:50" />
                    <small class="muted">${escapeHtml(t("prov.models.raw_variants_help"))}</small>
                  </div>
                </details>
                <div class="form-actions">
                  <button class="button small secondary" type="reset">${escapeHtml(t("form.reset"))}</button>
                  <button class="button small" type="submit">${escapeHtml(t("prov.models.save_alias"))}</button>
                </div>
              </form>
            </details>
          </div>
        </details>

        <details class="provider-model-disclosure provider-model-static-fallback" data-models-disclosure="fallback"${discOpen("fallback")}>
          <summary>
            <span class="provider-model-disclosure-icon">${iconSvg("shield")}</span>
            <span class="provider-model-disclosure-head"><strong>${escapeHtml(t("prov.models.advanced_fallback"))}</strong><small>${escapeHtml(t("prov.models.advanced_fallback_desc"))}</small></span>
            <span class="provider-model-disclosure-meta">${escapeHtml(t("prov.models.static_count", { count: fmtInt(staticModels.length) }))}</span>
            <span class="provider-model-disclosure-chev">${iconSvg("chevron-right")}</span>
          </summary>
          <div class="provider-model-disclosure-body">
            <form class="config-static-models-form" data-provider="${escapeHtml(view.name)}">
              ${staticModels.length ? `
                <div class="model-chip-list static-model-chip-list">
                  ${staticModels.slice(0, 100).map((model) => {
                    const scope = keyGroups.length ? staticInfo.scopeOf(model) : null;
                    const scopeLabel = scope
                      ? (scope.isGlobal
                        ? t("group.all_groups")
                        : keyGroups.filter((g) => scope.groupIds.includes(g.id)).map((g) => g.name).join(" · ") || t("prov.models.static"))
                      : t("prov.models.static");
                    return `
                    <span class="model-map-chip static-model-chip">
                      <b>${escapeHtml(model)}</b><small>${escapeHtml(scopeLabel)}</small>
                      <button class="static-model-delete" type="button"
                        title="${escapeHtml(t("prov.models.remove_model", { model }))}"
                        aria-label="${escapeHtml(t("prov.models.remove_model", { model }))}"
                        data-delete-static-provider="${escapeHtml(view.name)}"
                        data-delete-static-model="${escapeHtml(model)}">${iconSvg("x")}</button>
                    </span>
                  `; }).join("") + (staticModels.length > 100 ? `<span class="muted provider-model-overflow-note">${escapeHtml(t("prov.models.more", { count: fmtInt(staticModels.length - 100) }))}</span>` : "")}
                </div>
              ` : `<div class="empty pad-slim">${escapeHtml(t("prov.models.no_static"))}</div>`}
              ${keyGroups.length ? `
                <div class="kg-static-scope">
                  <span class="kg-static-scope-label">${escapeHtml(t("group.static_scope"))}</span>
                  <label class="kg-static-scope-opt"><span class="toggle-switch is-sm"><input type="checkbox" name="static_scope_all" checked /><span class="slider"></span></span><span>${escapeHtml(t("group.all_groups"))}</span></label>
                  ${keyGroups.map((g, i) => `
                    <label class="kg-static-scope-opt"><span class="toggle-switch is-sm"><input type="checkbox" name="static_scope_group" value="${escapeHtml(g.id)}" disabled /><span class="slider"></span></span><span class="kg-icon kg-color-${i % 6}" aria-hidden="true">${iconSvg("layers")}</span><span>${escapeHtml(g.name)}</span></label>
                  `).join("")}
                </div>
              ` : ""}
              <div class="form-row">
                <label for="static-models-${escapeHtml(view.name)}">${escapeHtml(t("prov.models.add_model_ids"))}</label>
                <input id="static-models-${escapeHtml(view.name)}" name="static_models" type="text"
                  placeholder="${escapeHtml(t("prov.models.add_model_ids_ph"))}"
                  value=""
                  style="font-family:monospace;width:100%">
                <small class="muted">${escapeHtml(t("prov.models.add_model_ids_help"))}</small>
              </div>
              <div class="form-actions">
                <button class="button small" type="submit">${escapeHtml(t("prov.models.add_models"))}</button>
                ${staticModels.length ? `<button class="button small secondary" type="button" data-clear-static-models="${escapeHtml(view.name)}">${escapeHtml(t("prov.models.clear"))}</button>` : ""}
              </div>
            </form>
          </div>
        </details>
      </section>
    `;
  }

  // Presentation switch for one catalog: the same two modes the size heuristic
  // already picks between, so a 465-model provider can be read as a detailed
  // list instead of a chip wall. Rendered in the catalog head, next to the
  // count it changes the reading of, and icon-only because the drawer is narrow.
  function providerModelViewToggle(provider, mode) {
    const options = [
      { id: "grid", icon: "grid", label: t("prov.models.view_grid") },
      { id: "list", icon: "list", label: t("prov.models.view_list") },
    ];
    return `
      <div class="provider-model-view-toggle" role="group" aria-label="${escapeHtml(t("prov.models.view_toggle_label"))}">
        ${options.map((option) => {
          const active = mode === option.id;
          return `
          <button class="provider-model-view-btn ${active ? "is-active" : ""}" type="button"
            data-provider-model-view="${option.id}"
            data-provider-model-view-provider="${escapeHtml(provider)}"
            aria-pressed="${active ? "true" : "false"}"
            title="${escapeHtml(option.label)}"
            aria-label="${escapeHtml(option.label)}">${iconSvg(option.icon)}</button>
        `;
        }).join("")}
      </div>
    `;
  }

  // Explicit picks are global (they follow the operator, not one provider) and
  // outlive the session, matching the providers cards/table toggle.
  function setProviderModelViewMode(mode) {
    if (mode !== "grid" && mode !== "list") return;
    if (state.providerModelViewMode === mode) return;
    state.providerModelViewMode = mode;
    try { localStorage.setItem("proxyConsoleProviderModelsView", mode); } catch (_err) {}
    renderProviderDrawer({ force: true });
  }

  // Small-catalog treatment: one detailed row per model (state dot, raw id,
  // live status badge, mapping + stage-toggle ops). Same data attributes as
  // the chip grid, so the delegated bindings stay identical.
  function providerModelRow(provider, item) {
    const subParts = [];
    // A variant group owns the row: its upstream list lives in the tooltip, so
    // the line reports the group shape instead of one shadowed rename target.
    if (item.variant) {
      subParts.push(t("prov.models.variant_group_summary", { count: fmtInt(item.variantCount) }));
    } else {
      if (item.raw && item.raw !== item.label) subParts.push(item.raw);
      if (item.manual) subParts.push(t("prov.models.manual_map"));
    }
    if (item.static) subParts.push(t("prov.models.static"));
    return `
      <article class="provider-model-row ${item.disabled ? "is-off" : ""} ${item.keyDisabled ? "is-key-disabled" : ""} ${item.pending ? "is-pending" : ""} ${item.static ? "is-static" : ""} ${item.variant ? "is-variant" : ""}" role="listitem">
        <span class="provider-model-state-icon state-icon-badge tone-${item.keyDisabled ? "off" : item.variant ? "variant" : item.static ? "static" : item.disabled ? "off" : "ok"}" aria-hidden="true">${iconSvg(item.keyDisabled ? "power-off" : item.variant ? "layers" : item.static ? "shield" : item.disabled ? "eye-off" : "boxes")}</span>
        <div class="provider-model-row-main">
          <b class="mono">${escapeHtml(item.label)}</b>
          ${subParts.length ? `<small>${escapeHtml(subParts.join(" · "))}</small>` : ""}
          ${item.groupNames?.length ? `<small class="provider-model-group-count" title="${escapeHtml(item.groupNames.join(" · "))}">${iconSvg("layers")}<span>${escapeHtml(t("prov.models.group_count", { count: fmtInt(item.groupNames.length) }))}</span></small>` : ""}
          ${item.groupSummary?.partialDisabled ? `<small class="provider-model-group-state is-partial" title="${escapeHtml(t("group.partial_enabled_tip", { on: fmtInt(item.groupSummary.enabledGroups.length), total: fmtInt(item.groupSummary.supportingGroups.length) }))}">${escapeHtml(t("group.partial_enabled", { on: fmtInt(item.groupSummary.enabledGroups.length), total: fmtInt(item.groupSummary.supportingGroups.length) }))}</small>` : ""}
          ${item.groupSummary?.aliasCount ? `<small class="provider-model-alias-badge" title="${escapeHtml(t("group.exposed_names_tip", { names: item.groupSummary.exposedNames.map((n) => n.id).join(", ") }))}">+${fmtInt(item.groupSummary.aliasCount)} ${escapeHtml(t("group.alias_short"))}</small>` : ""}
        </div>
        ${item.pending
          ? badge(t("prov.models.pending_short"), "warn")
          : item.keyDisabled
            ? `<span class="badge off" title="${escapeHtml(t(item.keyDisabledReason === "provider" ? "prov.models.provider_disabled_tip" : "prov.models.key_disabled_tip"))}">${escapeHtml(t(item.keyDisabledReason === "provider" ? "prov.models.provider_disabled_badge" : "prov.models.key_disabled_badge"))}</span>`
            : item.variant
              ? badge(t("prov.models.variant_count_short", { count: fmtInt(item.variantCount) }), "variant")
              : badge(item.disabled ? t("prov.models.disabled") : item.static ? t("prov.models.static") : t("prov.models.enabled"), item.disabled ? "off" : item.static ? "static" : "ok")}
        <div class="provider-model-row-ops">
          <button class="button secondary icon-action model-row-op" type="button"
            data-provider-model-map-edit-provider="${escapeHtml(provider)}"
            data-provider-model-map-edit-model="${escapeHtml(item.label)}"
            data-provider-model-map-edit-raw="${escapeHtml(item.raw || item.label)}"
            data-provider-model-map-edit-manual="${item.manual ? "1" : "0"}"
            title="${escapeHtml(t("prov.models.edit_mapping_for", { model: item.label }))}"
            aria-label="${escapeHtml(t("prov.models.edit_mapping_for", { model: item.label }))}">${iconSvg("pencil")}</button>
          <button class="button ${item.disabled ? "secondary" : "danger"} icon-action model-row-op" type="button"
            data-provider-model-disable-provider="${escapeHtml(provider)}"
            data-provider-model-disable-model="${escapeHtml(item.sourceModel)}"
            data-provider-model-disable-next="${item.disabled ? "false" : "true"}"
            title="${escapeHtml(`${item.disabled ? t("prov.models.stage_enable") : t("prov.models.stage_disable")} ${item.title || item.label}`)}"
            aria-label="${escapeHtml(`${item.disabled ? t("prov.models.stage_enable") : t("prov.models.stage_disable")} ${item.label}${providerCatalogVariantAria(item)}`)}">${iconSvg(item.disabled ? "power" : "eye-off")}</button>
        </div>
      </article>
    `;
  }

  function providerDrawerRouting(view) {
    const routing = state.data.config?.routing || {};
    const defaultPool = Array.isArray(routing.default_provider_pool) ? routing.default_provider_pool : [];
    const routeRows = providerRoutingRows(view.name);
    const currentMode = routing.provider_select || "priority_failover";
    const inPool = defaultPool.includes(view.name);
    const priorityOverride = Boolean(view.runtime.priority_override_active);
    const topPriorityActive = Boolean(view.runtime.top_priority_active);
    const topPriorityRank = Number(view.runtime.top_priority_rank || 0);
    const configuredPriority = Number(view.runtime.configured_priority ?? view.config?.priority ?? view.priority ?? 0);
    const prioritySub = topPriorityActive
      ? t("prov.routing.kpi_priority_top", { rank: fmtInt(topPriorityRank || 1), priority: fmtInt(configuredPriority) })
      : priorityOverride
      ? t("prov.routing.kpi_priority_override")
      : t("prov.routing.kpi_priority_cfg");
    const ctxOpen = state.providerRoutingContextOpen ? " open" : "";
    return `
      <section class="provider-drawer-section provider-routing-workspace">
      <div class="provider-overview-kpis" role="list" aria-label="${escapeHtml(t("prov.tab_routing"))}">
        ${providerOverviewMetric("arrow-up", t("prov.routing.kpi_priority"), fmtInt(view.priority), prioritySub, priorityOverride ? "warn" : "neutral")}
        ${providerOverviewMetric("layers", t("prov.routing.kpi_pool"), inPool ? t("prov.routing.kpi_pool_in") : t("prov.routing.kpi_pool_out"), t("prov.routing.kpi_pool_hint"), inPool ? "ok" : "warn")}
        ${providerOverviewMetric("git-branch", t("prov.routing.kpi_routes"), fmtInt(routeRows.length), routeRows.length ? t("prov.routing.kpi_routes_hint") : t("prov.routing.kpi_routes_none"), routeRows.length ? "ok" : "neutral")}
        ${providerOverviewMetric("arrow-right-left", t("prov.routing.kpi_select"), providerRoutingSelectLabel(currentMode), String(currentMode || "-"), "neutral")}
      </div>
      <section class="provider-routing-card">
        <div class="provider-routing-priority">
          <span class="provider-routing-icon">${iconSvg("zap")}</span>
          <div class="provider-routing-priority-text">
            <strong>${escapeHtml(t("prov.routing.priority_title"))} ${topPriorityActive ? `<span class="badge warn">${escapeHtml(t("prov.routing.top_priority_badge_on", { rank: fmtInt(topPriorityRank || 1) }))}</span>` : priorityOverride ? `<span class="badge warn">${escapeHtml(t("prov.routing.priority_badge_override"))}</span>` : `<span class="badge neutral">${escapeHtml(t("prov.routing.priority_badge_config"))}</span>`}</strong>
            <small>${escapeHtml(t("prov.routing.priority_hint"))}</small>
          </div>
          <input class="control provider-routing-priority-input" type="number" min="-1000" max="1000" step="1" value="${escapeHtml(view.priority ?? 0)}"
            data-hot-priority="${escapeHtml(view.name)}"
            aria-label="${escapeHtml(t("prov.routing.priority_title"))}" />
          <button class="button icon-action provider-routing-priority-apply" type="button"
            data-hot-priority-apply="${escapeHtml(view.name)}"
            title="${escapeHtml(t("prov.routing.priority_apply", { priority: fmtInt(view.priority ?? 0) }))}"
            aria-label="${escapeHtml(t("prov.routing.priority_apply", { priority: fmtInt(view.priority ?? 0) }))}">${iconSvg("check")}</button>
        </div>
      </section>
      <section class="provider-routing-card ${topPriorityActive ? "is-top-priority" : ""}">
        <div class="provider-routing-pool provider-routing-top-priority">
          <span class="provider-routing-icon">${iconSvg("arrow-up")}</span>
          <div class="provider-routing-priority-text">
            <strong>${escapeHtml(t("prov.routing.top_priority_title"))} ${topPriorityActive ? `<span class="badge warn">${escapeHtml(t("prov.routing.top_priority_badge_on", { rank: fmtInt(topPriorityRank || 1) }))}</span>` : `<span class="badge neutral">${escapeHtml(t("prov.routing.top_priority_badge_off"))}</span>`}</strong>
            <small>${escapeHtml(t("prov.routing.top_priority_hint", { priority: fmtInt(configuredPriority) }))}</small>
          </div>
          <label class="format-route-switch provider-routing-pool-switch ${topPriorityActive ? "is-on" : ""}"
            data-provider-top-priority-toggle="${escapeHtml(view.name)}"
            role="switch"
            aria-checked="${topPriorityActive ? "true" : "false"}"
            tabindex="0"
            title="${escapeHtml(t("prov.routing.top_priority_title"))}"
            aria-label="${escapeHtml(t("prov.routing.top_priority_title"))}">
            <span></span>
          </label>
        </div>
      </section>
      <section class="provider-routing-card ${inPool ? "is-in-pool" : ""}">
        <div class="provider-routing-pool">
          <span class="provider-routing-icon">${iconSvg("layers")}</span>
          <div class="provider-routing-priority-text">
            <strong>${escapeHtml(t("prov.routing.pool_title"))} ${inPool ? `<span class="badge ok">${escapeHtml(t("prov.routing.pool_badge_in"))}</span>` : `<span class="badge warn">${escapeHtml(t("prov.routing.pool_badge_out"))}</span>`}</strong>
            <small>${escapeHtml(t("prov.routing.pool_hint"))}</small>
          </div>
          <label class="format-route-switch provider-routing-pool-switch ${inPool ? "is-on" : ""}"
            data-provider-pool-toggle="${escapeHtml(view.name)}"
            role="switch"
            aria-checked="${inPool ? "true" : "false"}"
            tabindex="0"
            title="${escapeHtml(t("prov.routing.pool_title"))}"
            aria-label="${escapeHtml(t("prov.routing.pool_title"))}">
            <span></span>
          </label>
        </div>
      </section>
      <section class="provider-routing-card">
        <div class="provider-routing-head">
          <h3>${iconSvg("git-branch")}<span>${escapeHtml(t("prov.routing.routes_title"))}</span></h3>
          <span class="provider-routing-count">${fmtInt(routeRows.length)}</span>
          <span class="provider-routing-head-meta">${escapeHtml(t("prov.routing.routes_ranked"))}</span>
        </div>
        ${routeRows.length ? `
          <div class="provider-routing-routes" role="list">
            ${routeRows.slice(0, 50).map((row) => `
              <article class="provider-route-chain" role="listitem">
                <div class="provider-route-chain-head">
                  <b class="mono">${escapeHtml(row.model)}</b>
                  ${badge(row.select || currentMode, "info")}
                </div>
                <div class="provider-route-chain-ranks">${providerRouteChainRows(view.name, row)}</div>
              </article>
            `).join("")}
          </div>
          ${routeRows.length > 50 ? `<div class="provider-routing-more muted">${escapeHtml(t("prov.routing.routes_more", { count: routeRows.length - 50 }))}</div>` : ""}
        ` : `<div class="provider-routing-empty">${escapeHtml(t("prov.routing.routes_empty"))}</div>`}
      </section>
      <details class="provider-routing-card provider-routing-context" data-routing-context-disclosure="global"${ctxOpen}>
        <summary>
          ${iconSvg("filter")}
          <span>${escapeHtml(t("prov.routing.ctx_title"))}</span>
          <span class="provider-routing-chev">${iconSvg("chevron-right")}</span>
        </summary>
        <div class="provider-routing-context-grid">
          <div><span>${escapeHtml(t("prov.routing.kpi_select"))}</span><b class="mono">${escapeHtml(String(currentMode || "-"))}</b></div>
          <div><span>${escapeHtml(t("prov.routing.ctx_attempts"))}</span><b class="mono">${escapeHtml(fmtInt(routing.max_attempts))}</b></div>
          <div><span>${escapeHtml(t("prov.routing.ctx_format_pref"))}</span><b class="mono">${escapeHtml(String(routing.format_preference || "-"))}</b></div>
          <div><span>${escapeHtml(t("prov.routing.ctx_semantic"))}</span><b class="mono">${escapeHtml(String(routing.semantic_conversion || "-"))}</b></div>
        </div>
      </details>
      ${providerFormatConfiguration(view.name, view.formats)}
      </section>
    `;
  }

  function providerRoutingSelectLabel(mode) {
    const key = {
      priority_failover: "policy.mode_priority",
      round_robin: "policy.mode_round_robin",
      weighted_rr: "policy.mode_weighted",
      random: "policy.mode_random",
      auto: "policy.mode_auto",
    }[mode];
    return key ? t(key) : String(mode || "-");
  }

  function providerRouteChainRows(name, row) {
    const providerConfigs = state.data.config?.providers || {};
    const ranked = row.providers
      .map((item) => ({
        ...item,
        effectivePriority: item.priority !== null && item.priority !== undefined
          ? item.priority
          : Number(providerConfigs[item.name]?.priority ?? 0),
      }))
      .sort((a, b) => b.effectivePriority - a.effectivePriority);
    return ranked.map((item, index) => {
      const isMe = item.name === name;
      const hasOverride = item.priority !== null && item.priority !== undefined;
      return `
        <div class="provider-route-rank ${isMe ? "is-me" : ""}">
          <span class="provider-route-rank-num" aria-hidden="true">${fmtInt(index + 1)}</span>
          <span class="provider-route-rank-name mono">${escapeHtml(item.name)}</span>
          ${!hasOverride ? `<span class="provider-route-rank-inh">${escapeHtml(t("prov.routing.inherits_global"))}</span>` : ""}
          <span class="provider-route-rank-pv">W${fmtInt(item.weight || 1)} · <b>${hasOverride ? `P${fmtInt(item.priority)}` : escapeHtml(t("prov.routing.prio_inherit"))}</b></span>
        </div>
      `;
    }).join("");
  }

  function providerDrawerConfig(view) {
    return `
      <section class="provider-drawer-section provider-config-inspector-shell">
        ${providerConfigInspector(view.name, view.config)}
        <div class="provider-danger-zone">
          <div>
            <strong>${escapeHtml(t("prov.delete_provider"))}</strong>
            <p>${escapeHtml(t("prov.delete_provider_tip"))}</p>
          </div>
          <button class="button danger icon-action" type="button" data-provider-delete="${escapeHtml(view.name)}" title="${escapeHtml(t("prov.delete_provider"))}" aria-label="${escapeHtml(t("prov.delete_provider"))}">${iconSvg("trash")}</button>
        </div>
      </section>
    `;
  }

  function providerRoutingRows(name) {
    const routes = state.data.config?.models?.routes || {};
    return Object.entries(routes)
      .map(([model, route]) => {
        const providers = routeProviderItems(route?.providers);
        return {
          model,
          select: route?.provider_select || "",
          providers,
          providerText: providers.map((item) => `${item.name}:${item.weight}${item.priority !== null && item.priority !== undefined ? `:${item.priority}` : ""}`).join(", "),
        };
      })
      .filter((row) => row.providers.some((item) => item.name === name))
      .sort((a, b) => a.model.localeCompare(b.model));
  }

  function providerActivityRow(event) {
    const rawStatus = String(event.reason || event.status || "-");
    const statusText = rawStatus.toLowerCase() === "success"
      ? t("req.success")
      : ["failed", "failure", "error"].includes(rawStatus.toLowerCase())
        ? t("req.failed")
        : rawStatus;
    return `
      <button class="provider-activity-row ${escapeHtml(event.tone)}" type="button" ${event.requestId ? `data-request-id="${escapeHtml(event.requestId)}"` : ""}>
        <span class="provider-activity-model-icon">${modelBrandIconMarkup(event.model, iconSvg("boxes"))}</span>
        <strong>${escapeHtml(event.model || "-")}</strong>
        <small>${escapeHtml(fmtDate(event.ts))}</small>
        <span class="provider-activity-status">${messageMarkup(statusText)}</span>
        <em>${event.latencyMs ? escapeHtml(fmtMs(event.latencyMs)) : "-"}</em>
      </button>
    `;
  }

  function capitalize(value) {
    const text = String(value || "");
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
  }

  function renderModelCapabilities() {
    const target = el("modelCapabilities");
    if (!target || target.hidden) return;
    // Only skip while a control inside this block has focus; previously this
    // guarded on the whole #providersView, which blocked model discovery
    // updates whenever any provider card had focus.
    if (!state.forceModelCapsRender && shouldPreserveContainer("#modelCapabilities")) return;
    state.forceModelCapsRender = false;
    const snapshot = state.data.status?.models || {};
    const providers = snapshot.providers || {};
    const configProviders = state.data.config?.providers || {};
    const names = Array.from(new Set([...Object.keys(configProviders), ...Object.keys(providers)])).sort();
    const unionCount = Array.isArray(snapshot.union_model_ids) ? snapshot.union_model_ids.length : 0;
    const header = `
      <div class="model-capability-summary">
        ${miniMetric("Models source", snapshot.models_source || "-", "config")}
        ${miniMetric("Union models", fmtInt(unionCount), "canonical ids")}
        ${miniMetric("Providers", fmtInt(names.length), "configured")}
      </div>
    `;

    if (!names.length) {
      target.classList.add("empty");
      updateDOM(target, `${header}<div class="pad-slim">No providers configured</div>`);
      return;
    }

    target.classList.remove("empty");
    updateDOM(target, `${header}${names.map((name) => modelCapabilityCard(name, providers[name] || {}, configProviders[name] || {})).join("")}`);
  }

  function modelCapabilityCard(name, capability, providerConfig) {
    const status = capability.status || "not_fetched";
    const tone = status === "ok" ? "success" : status === "error" ? "danger" : "neutral";
    const models = Array.isArray(capability.models) ? capability.models : [];
    const canonicalMap = capability.canonical_map || {};
    const mapEntries = Object.entries(canonicalMap).sort();
    const modelItems = modelCapabilityItemsMemo(name, models, canonicalMap);
    const formats = Array.isArray(capability.formats) && capability.formats.length
      ? capability.formats
      : enabledFormats(providerConfig.formats || {});
    return `
      <article class="model-capability-card tone-${toneForText(status)}">
        <div class="provider-runtime-head">
          <div class="provider-title-block">
            <div class="provider-name">${escapeHtml(name)}</div>
            <div class="provider-meta">${chipList(formats, "no enabled formats")}</div>
          </div>
          ${status === "pending" ? `<span class="badge neutral provider-cap-refreshing-badge">${refreshSpinner()} refreshing</span>` : badge(status, tone === "success" ? "ok" : tone === "danger" ? "bad" : "neutral")}
        </div>
        <div class="provider-metrics">
          ${miniMetric("Models", fmtInt(modelItems.length), "available")}
          ${miniMetric("Mapped", fmtInt(mapEntries.length), "canonical ids")}
          ${miniMetric("Fetched", capability.fetched_at ? fmtDate(capability.fetched_at) : "-", "snapshot")}
          ${miniMetric("Config", providerConfig.enabled === false ? "off" : "on", "provider")}
        </div>
        ${capability.error ? `<div class="model-capability-error">${messageMarkup(capability.error)}</div>` : ""}
        <div class="model-chip-list">
          ${modelItems.length ? modelItems.slice(0, 18).map((item) => `
            <span class="model-map-chip" data-model-name="${escapeHtml(item.label)}" title="${escapeHtml(item.title)}">
              <b>${escapeHtml(item.label)}</b>
              ${item.raw && item.raw !== item.label ? `<small>${escapeHtml(item.raw)}</small>` : ""}
              ${modelPriceTooltip(item.label)}
            </span>
          `).join("") : `<span class="muted">No discovered models</span>`}
          ${modelItems.length > 18 ? `<span class="tag">+${fmtInt(modelItems.length - 18)} more</span>` : ""}
        </div>
      </article>
    `;
  }

  // Memoized model capability items. The sort/dedupe below is the hot path on
  // the providers view (each refresh re-sorted the full model list for every
  // provider). Cache by (provider, data version) so identical inputs across
  // refreshes are returned without re-sorting, and the cache auto-invalidates
  // whenever new data lands. Keyed on the inputs' identity via the data version
  // so callers do not need to build their own signature.
  const _modelCapabilityItemsCache = new Map();
  let _modelCapabilityItemsCacheVersion = "";
  function modelCapabilityItemsMemo(name, models, canonicalMap) {
    const version = Number(state.data?.version || 0);
    const modelsVersion = Number(state.data?.modelsVersion || 0);
    const nextVersion = `${version}\n${modelsVersion}`;
    if (nextVersion !== _modelCapabilityItemsCacheVersion) {
      _modelCapabilityItemsCache.clear();
      _modelCapabilityItemsCacheVersion = nextVersion;
    }
    const cacheKey = String(name || "");
    const cached = _modelCapabilityItemsCache.get(cacheKey);
    if (cached) return cached;
    const items = modelCapabilityItems(models, canonicalMap);
    if (_modelCapabilityItemsCache.size >= 512) _modelCapabilityItemsCache.clear();
    _modelCapabilityItemsCache.set(cacheKey, items);
    return items;
  }

  function modelCapabilityItems(models, canonicalMap) {
    const items = [];
    const seen = new Set();
    const seenKey = (value) => String(value || "").trim().toLowerCase();
    const push = (label, raw) => {
      const safeLabel = String(label || raw || "").trim();
      const safeRaw = String(raw || "").trim();
      if (!safeLabel) return;
      if (seen.has(seenKey(safeLabel)) || seen.has(seenKey(safeRaw))) return;
      [safeLabel, safeRaw].forEach((value) => {
        const key = seenKey(value);
        if (key) seen.add(key);
      });
      items.push({
        label: safeLabel,
        raw: safeRaw,
        title: safeRaw && safeRaw !== safeLabel ? `${safeLabel} maps to ${safeRaw}` : safeLabel,
      });
    };
    Object.entries(canonicalMap || {})
      .sort(([a], [b]) => String(a).localeCompare(String(b)))
      .forEach(([canonical, raw]) => push(canonical, raw));
    (Array.isArray(models) ? models : [])
      .slice()
      .sort((a, b) => String(a).localeCompare(String(b)))
      .forEach((model) => push(model, model));
    return items;
  }

  function bindProviderEditDrawers(target) {
    target.querySelectorAll(".provider-runtime-details").forEach((drawer) => {
      if (drawer.dataset.boundproviderruntimedetails) return;
      drawer.dataset.boundproviderruntimedetails = "1";
      drawer.addEventListener("toggle", () => {
        const provider = drawer.dataset.provider || "";
        if (!provider) return;
        if (drawer.open) {
          state.openProviderDetails.add(provider);
        } else {
          state.openProviderDetails.delete(provider);
          state.openProviderEditors.delete(provider);
        }
      });
    });

    target.querySelectorAll(".provider-edit-drawer").forEach((drawer) => {
      if (drawer.dataset.boundprovidereditdrawer) return;
      drawer.dataset.boundprovidereditdrawer = "1";
      drawer.addEventListener("toggle", () => {
        const provider = drawer.dataset.provider || "";
        if (!provider) return;
        if (drawer.open) {
          state.openProviderEditors.add(provider);
        } else {
          state.openProviderEditors.delete(provider);
        }
      });
    });
  }

  function providerConfigInspector(name, provider) {
    // Formats come from the live config so the KPI reflects what routing actually uses.
    const formats = state.data.config?.providers?.[name]?.formats || provider.formats || {};
    const formatRows = Object.entries(formats);
    const enabledFmt = formatRows.filter(([, cfg]) => cfg?.enabled).length;
    const skipIdle = Boolean(provider.skip_idle_probe);
    const skipPatrol = Boolean(provider.skip_patrol_probe);
    const enabled = provider.enabled !== false;
    const probesAllSkipped = skipIdle && skipPatrol;
    let host = "";
    try {
      host = provider.base_url ? new URL(provider.base_url).host : "";
    } catch (_e) {
      host = String(provider.base_url || "");
    }
    const fwdHeaders = Array.isArray(provider.forward_client_headers) ? provider.forward_client_headers.join(", ") : "";
    return `
      <form class="config-provider-form provider-config-inspector" data-provider="${escapeHtml(name)}">
        <div class="provider-overview-kpis" role="list">
          ${providerOverviewMetric("server", t("prov.config.kpi_host"), host || t("prov.config.kpi_host_none"), provider.base_url || t("prov.config.kpi_host_none"), host ? "neutral" : "warn")}
          ${providerOverviewMetric("arrow-up", t("form.priority"), `P${fmtInt(provider.priority ?? 0)}`, t("prov.config.kpi_priority_hint"), "neutral")}
          ${providerOverviewMetric("layers", t("prov.config.kpi_formats"), `${fmtInt(enabledFmt)} / ${fmtInt(formatRows.length)}`, t("prov.config.kpi_formats_hint"), enabledFmt ? "ok" : "warn")}
          ${providerOverviewMetric("radar", t("prov.config.kpi_probes"), probesAllSkipped ? t("prov.config.kpi_probes_skip") : t("prov.config.kpi_probes_on"), skipIdle || skipPatrol ? t("prov.config.kpi_probes_part_hint") : t("prov.config.kpi_probes_on_hint"), probesAllSkipped ? "warn" : "ok")}
        </div>
        <div class="provider-inspector-content">
          <section class="provider-routing-card provider-config-card">
            <div class="provider-routing-head">
              <h3>${iconSvg("server")}<span>${escapeHtml(t("prov.config_connection"))}</span></h3>
              <span class="provider-routing-head-meta"><span class="badge neutral">${escapeHtml(t("prov.config.items", { count: 4 }))}</span></span>
            </div>
            <div class="provider-config-fields">
              <div class="provider-config-field">
                <label for="provider-base-url-${escapeHtml(name)}">${escapeHtml(t("form.base_url"))}</label>
                <input id="provider-base-url-${escapeHtml(name)}" class="control mono" name="base_url" type="url" autocomplete="off" spellcheck="false" value="${escapeHtml(provider.base_url || "")}" placeholder="https://api.example.com" required />
                <small>${escapeHtml(t("form.base_url_tip"))}</small>
              </div>
              <div class="provider-config-field">
                <label for="provider-site-url-${escapeHtml(name)}">${escapeHtml(t("form.site_url"))}</label>
                <input id="provider-site-url-${escapeHtml(name)}" class="control mono" name="site_url" type="url" autocomplete="off" spellcheck="false" value="${escapeHtml(provider.site_url || "")}" placeholder="https://provider.example.com" />
                <small>${escapeHtml(t("form.site_url_tip"))}</small>
              </div>
              <div class="provider-config-field">
                <label for="provider-proxy-${escapeHtml(name)}">${escapeHtml(t("form.proxy"))}</label>
                <div>${proxyControlInput("proxy", provider.proxy || "", "direct / http://host:port / socks5://host:port", `id="provider-proxy-${escapeHtml(name)}" autocomplete="off" spellcheck="false"`)}</div>
                <small>${escapeHtml(t("form.proxy_tip"))}</small>
              </div>
              <div class="provider-config-field">
                <label for="provider-user-agent-${escapeHtml(name)}">${escapeHtml(t("form.user_agent"))}</label>
                <input id="provider-user-agent-${escapeHtml(name)}" class="control mono" name="user_agent" autocomplete="off" spellcheck="false" value="${escapeHtml(provider.user_agent || "")}" placeholder="${escapeHtml(t("prov.inherit_proxy_default"))}" />
                <small>${escapeHtml(t("form.ua_tip"))}</small>
              </div>
            </div>
          </section>
          <section class="provider-routing-card provider-config-card">
            <div class="provider-routing-head">
              <h3>${iconSvg("zap")}<span>${escapeHtml(t("prov.config_runtime"))}</span></h3>
              <span class="provider-routing-head-meta"><span class="badge ${enabled ? "ok" : "warn"}">${escapeHtml(t(enabled ? "prov.config.enabled_badge" : "prov.config.disabled_badge"))}</span></span>
            </div>
            <div class="provider-config-rows">
              ${providerConfigSwitchRow(
                "form.priority",
                "prov.config.kpi_priority_hint",
                `<input class="control mono provider-config-priority-input" name="priority" type="number" inputmode="numeric" min="-1000" max="1000" step="1" value="${escapeHtml(provider.priority ?? 0)}" aria-label="${escapeHtml(t("form.priority"))}" /><span class="badge neutral">${escapeHtml(t("prov.config.saved_badge"))}</span>`,
              )}
              ${providerConfigSwitchRow(
                "prov.provider_enabled",
                "prov.provider_enabled_tip",
                `<span class="provider-setting-switch provider-config-switch"><input type="checkbox" name="enabled" data-provider-flag="${escapeHtml(name)}" data-flag-field="enabled" ${enabled ? "checked" : ""} aria-label="${escapeHtml(t("prov.provider_enabled"))}" /><i></i></span>`,
              )}
            </div>
          </section>
          <section class="provider-routing-card provider-config-card">
            <div class="provider-routing-head">
              <h3>${iconSvg("radar")}<span>${escapeHtml(t("prov.health_probes"))}</span></h3>
              <span class="provider-routing-head-meta"><span class="badge ${probesAllSkipped ? "warn" : "ok"}">${escapeHtml(t(probesAllSkipped ? "prov.config.probes_badge_off" : "prov.config.probes_badge_on"))}</span></span>
            </div>
            <div class="provider-config-rows">
              ${providerConfigSwitchRow(
                "prov.skip_idle_probes",
                "prov.skip_idle_probes_tip",
                `<span class="provider-setting-switch provider-config-switch"><input type="checkbox" name="skip_idle_probe" data-skip-idle-toggle="${escapeHtml(name)}" ${skipIdle ? "checked" : ""} aria-label="${escapeHtml(t("prov.skip_idle_probes"))}" /><i></i></span>`,
              )}
              ${providerConfigSwitchRow(
                "prov.skip_patrol_probes",
                "prov.skip_patrol_probes_tip",
                `<span class="provider-setting-switch provider-config-switch"><input type="checkbox" name="skip_patrol_probe" data-skip-patrol-toggle="${escapeHtml(name)}" ${skipPatrol ? "checked" : ""} aria-label="${escapeHtml(t("prov.skip_patrol_probes"))}" /><i></i></span>`,
              )}
            </div>
          </section>
          <section class="provider-routing-card provider-config-card">
            <div class="provider-routing-head">
              <h3>${iconSvg("brain")}<span>${escapeHtml(t("prov.config.behavior_title"))}</span></h3>
              <span class="provider-routing-head-meta"><span class="badge neutral">${escapeHtml(t("prov.config.items", { count: 5 }))}</span></span>
            </div>
            <div class="provider-config-rows">
              ${providerConfigSwitchRow(
                "prov.config.force_reasoning",
                "prov.config.force_reasoning_tip",
                providerFlagSwitch(name, "force_reasoning_content", "prov.config.force_reasoning", Boolean(provider.force_reasoning_content)),
              )}
              ${providerConfigSwitchRow(
                "prov.config.force_thinking",
                "prov.config.force_thinking_tip",
                providerFlagSwitch(name, "force_anthropic_thinking", "prov.config.force_thinking", Boolean(provider.force_anthropic_thinking)),
              )}
              ${providerConfigSwitchRow(
                "prov.config.assume_unknown",
                "prov.config.assume_unknown_tip",
                providerFlagSwitch(name, "assume_supports_unknown_models", "prov.config.assume_unknown", Boolean(provider.assume_supports_unknown_models)),
              )}
              ${providerConfigSwitchRow(
                "prov.config.skip_cooldown",
                "prov.config.skip_cooldown_tip",
                providerFlagSwitch(name, "skip_cooldown", "prov.config.skip_cooldown", Boolean(provider.skip_cooldown)),
              )}
              <div class="provider-config-row">
                <div class="provider-config-row-text">
                  <strong>${escapeHtml(t("prov.config.forward_headers"))}</strong>
                  <small>${escapeHtml(t("prov.config.forward_headers_tip"))}</small>
                </div>
                <span class="provider-config-row-ctl"><input class="control mono provider-config-headers-input" name="forward_client_headers" type="text" autocomplete="off" spellcheck="false" value="${escapeHtml(fwdHeaders)}" placeholder="X-Trace-Id, X-Request-Id" aria-label="${escapeHtml(t("prov.config.forward_headers"))}" /></span>
              </div>
            </div>
          </section>
        </div>
        <div class="provider-inspector-actions">
          <span class="provider-inspector-status"><b>${escapeHtml(t("prov.config.savebar_hint_on"))}</b> · ${escapeHtml(t("prov.config.savebar_hint_text"))}</span>
          <div>
            <button class="button secondary" type="reset">${escapeHtml(t("form.reset"))}</button>
            <button class="button primary" type="submit">${escapeHtml(t("form.save_configuration"))}</button>
          </div>
        </div>
      </form>
    `;
  }

  function providerConfigSwitchRow(titleKey, tipKey, controlMarkup) {
    return `
      <div class="provider-config-row">
        <div class="provider-config-row-text">
          <strong>${escapeHtml(t(titleKey))}</strong>
          <small>${escapeHtml(t(tipKey))}</small>
        </div>
        <span class="provider-config-row-ctl">${controlMarkup}</span>
      </div>
    `;
  }

  function providerFlagSwitch(name, field, labelKey, checked) {
    return `
      <span class="provider-setting-switch provider-config-switch">
        <input type="checkbox" name="${escapeHtml(field)}" data-provider-flag="${escapeHtml(name)}" data-flag-field="${escapeHtml(field)}" ${checked ? "checked" : ""} aria-label="${escapeHtml(t(labelKey))}" />
        <i></i>
      </span>
    `;
  }

  function providerFormatConfiguration(name, formats) {
    return `
      <section class="provider-tab-section provider-formats-group">
        <div class="provider-tab-section-head">
          <div><strong>${escapeHtml(t("prov.format_routes"))}</strong><small>${escapeHtml(t("prov.format_routes_tip"))}</small></div>
        </div>
        <div class="format-route-list provider-format-edit-list">
          ${formatRouteItems(formats, name, { poolRow: true })}
        </div>
      </section>
    `;
  }

  function providerRuntimeState(p = {}, keyStats = null, config = {}) {
    const stats = keyStats || providerKeyStats(Array.isArray(p.keys) ? p.keys : [], []);
    const enabled = p.enabled !== false && p.config_enabled !== false && p.runtime_enabled !== false && config.enabled !== false;
    const providerCooldown = Number(p.cooldown_remaining_s || 0);
    const compatibilityCircuits = Number(p.compatibility_circuit_count || 0);
    const hardFailure = Boolean(p.has_hard_failure);
    if (!enabled) return { id: "disabled", label: "disabled", tone: "is-disabled", badge: "disabled" };
    if (providerCooldown > 0) return { id: "cooldown", label: "cooldown", tone: "is-cooldown", badge: "warn" };
    if (stats.total > 0 && stats.usable <= 0) {
      if (stats.cooldown > 0) return { id: "cooldown", label: "key cooldown", tone: "is-cooldown", badge: "warn" };
      return { id: "unavailable", label: "no usable key", tone: "is-unavailable", badge: "bad" };
    }
    if (hardFailure) {
      return { id: "degraded", label: "degraded", tone: "is-degraded", badge: "warn" };
    }
    if (compatibilityCircuits > 0) {
      return { id: "degraded", label: "compatibility degraded", tone: "is-degraded", badge: "warn" };
    }
    if (p.available) {
      if (stats.total > 0 && stats.usable < stats.total) {
        return { id: "degraded", label: "degraded", tone: "is-degraded", badge: "warn" };
      }
      return { id: "normal", label: "normal", tone: "is-available", badge: "ok" };
    }
    return { id: "unavailable", label: "unavailable", tone: "is-unavailable", badge: "bad" };
  }

  function miniMetric(label, value, hint) {
    return `
      <div class="mini-metric">
        <span>${escapeHtml(label)}</span>
        <strong>${escapeHtml(value)}</strong>
        <small>${escapeHtml(hint)}</small>
      </div>
    `;
  }

  function compactStat(label, value, hint) {
    return `
      <span class="compact-stat">
        <b>${escapeHtml(label)}</b>
        <strong>${escapeHtml(value)}</strong>
        <small>${escapeHtml(hint)}</small>
      </span>
    `;
  }

  function formatRouteItems(formats, provider, options = {}) {
    const rows = Object.entries(formats || {}).sort();
    if (!rows.length) return `<span class="empty">No format routes</span>`;
    // When a provider name is supplied the row exposes explicit controls:
    // a compact switch toggles the route, while the pencil edits the path.
    const interactive = Boolean(provider);
    return rows.map(([name, cfg]) => {
      const enabled = cfg?.enabled;
      const path = cfg?.path || "-";
      const label = formatLabel(name) || name;
      const dataAttrs = interactive
        ? `data-format-provider="${escapeHtml(provider)}" data-format="${escapeHtml(name)}" data-format-enabled="${enabled ? "1" : "0"}" data-format-path="${escapeHtml(cfg?.path || "")}"`
        : "";
      // The drawer routing tab renders rows in the same capsule style as the
      // default-pool card (icon tile + title/path + switch); other surfaces
      // keep the compact legacy row.
      const icon = options.poolRow
        ? `<span class="format-route-icon" aria-hidden="true">${iconSvg("filter")}</span>`
        : "";
      const toggle = interactive ? `
          <button class="format-route-switch ${enabled ? "is-on" : ""}" type="button"
            data-format-toggle
            role="switch"
            aria-checked="${enabled ? "true" : "false"}"
            title="${escapeHtml(`${enabled ? "Disable" : "Enable"} ${label}`)}"
            aria-label="${escapeHtml(`${enabled ? "Disable" : "Enable"} ${label} for ${provider}`)}">
            <span></span>
          </button>
        ` : "";
      const edit = interactive ? `
          <button class="format-route-edit" type="button"
            data-format-path-edit
            title="Edit path"
            aria-label="${escapeHtml(`Edit ${label} path for ${provider}`)}">${iconSvg("pencil")}</button>
        ` : "";
      return `
        <span class="format-route ${enabled ? "enabled" : "disabled"} ${interactive ? "is-interactive" : ""}" ${dataAttrs}>
          ${icon}
          <span class="format-route-main">
            <b>${escapeHtml(label)}</b>
            <small>${escapeHtml(path)}</small>
          </span>
          <span class="format-route-actions">
            ${toggle}
            ${edit}
          </span>
        </span>
      `;
    }).join("");
  }

  function stateBadges(p) {
    const parts = [];
    parts.push(badge(p.config_enabled ? "config on" : "config off", p.config_enabled ? "ok" : "bad"));
    parts.push(badge(p.runtime_enabled ? "runtime on" : "runtime off", p.runtime_enabled ? "ok" : "bad"));
    parts.push(badge(p.available ? "available" : "unavailable", p.available ? "ok" : "warn"));
    return parts.join(" ");
  }

  function keyCard(provider, key, totalKeys = 0) {
    const available = key.available && key.runtime_enabled;
    const tone = available ? "ok" : key.runtime_enabled ? "warn" : "bad";
    const keyId = `key-${provider}-${key.index}`;
    const proxy = proxyText(key.proxy);
    const models = keyModelsText(key.models);
    const keyInfo = resolveProviderKeyInfo(provider, { keyId: key.key_id, keyIndex: key.index, keyMasked: key.masked });
    const keyNumber = keyInfo.keyNumber || requestKeyNumber(key.index) || `Key ${Number(key.index) + 1}`;
    // Disclosure summary: show the live override values so the collapsed row
    // already answers "does this key diverge from the provider defaults?".
    const overrideCur = proxy || models
      ? [proxy || t("prov.key_inherit_proxy"), models].filter(Boolean).join(" · ")
      : t("prov.key_overrides_none");
    const openAttr = state.providerKeyOverridesOpen?.has(keyId) ? " open" : "";
    return `
      <article class="provider-key-card" data-key="${escapeHtml(keyId)}" data-key-total="${escapeHtml(totalKeys)}" role="listitem">
        <div class="key-card-head">
          ${stateIconBadge(available ? "key-round" : key.runtime_enabled ? "clock" : "power-off", tone, "key-card-state-icon")}
          <span class="key-card-index mono">${escapeHtml(keyNumber)}</span>
          <span class="key-card-name mono" title="${escapeHtml(key.key_id || "")}">${escapeHtml(key.masked || key.key_id || "-")}</span>
          ${keyInfo.hasGroups ? keyGroupPill(keyInfo.groupName || t("group.unassigned_badge"), keyInfo.groupIndex, { provider, unassigned: !keyInfo.groupName }) : ""}
          ${badge(available ? t("prov.key_available") : key.runtime_enabled ? t("prov.key_cooldown_label") : t("prov.key_disabled_label"), tone)}
          <div class="key-card-ops">
            <button class="button secondary icon-action key-op-btn" type="button" data-action-path="/providers/${encodeURIComponent(provider)}/keys/${encodeURIComponent(key.index)}/${key.runtime_enabled ? "disable" : "enable"}" title="${escapeHtml(t(key.runtime_enabled ? "prov.disable_key" : "prov.enable_key"))}" aria-label="${escapeHtml(t(key.runtime_enabled ? "prov.disable_key" : "prov.enable_key"))}">${iconSvg(key.runtime_enabled ? "power-off" : "power")}</button>
            <button class="button secondary icon-action key-op-btn" type="button" data-action-path="/providers/${encodeURIComponent(provider)}/keys/${encodeURIComponent(key.index)}/state/clear" title="${escapeHtml(t("prov.key_clear_state"))}" aria-label="${escapeHtml(t("prov.key_clear_state"))}">${iconSvg("rotate")}</button>
            <button
              class="button danger icon-action key-op-btn"
              type="button"
              data-key-delete-provider="${escapeHtml(provider)}"
              data-key-delete-index="${escapeHtml(key.index)}"
              data-key-delete-total="${escapeHtml(totalKeys)}"
              data-key-delete-label="${escapeHtml(key.masked || key.key_id || `key ${key.index}`)}"
              title="${escapeHtml(t("prov.key_delete"))}"
              aria-label="${escapeHtml(t("prov.key_delete"))}"
            >${iconSvg("trash")}</button>
          </div>
        </div>
        <div class="key-card-stats mono">
          <span class="${Number(key.fails) > 0 ? "is-warn" : ""}">${escapeHtml(t("prov.key_stat_fails"))} <strong>${fmtInt(key.fails)}</strong></span>
          <span class="${Number(key.cooldown_remaining_s) > 0 ? "is-warn" : ""}">${escapeHtml(t("prov.key_stat_cooldown"))} <strong>${fmtInt(key.cooldown_remaining_s)}s</strong></span>
          <span>${escapeHtml(t("prov.key_stat_disabled"))} <strong>${fmtInt(key.disabled_remaining_s)}s</strong></span>
        </div>
        <details class="key-card-details"${openAttr} data-key-details="${escapeHtml(keyId)}">
          <summary>
            ${iconSvg("pencil")}
            <span>${escapeHtml(t("prov.key_overrides"))}</span>
            <span class="key-card-overrides-cur">${escapeHtml(overrideCur)}</span>
            <span class="key-card-chev">${iconSvg("chevron-right")}</span>
          </summary>
          <form class="key-proxy-row" data-provider="${escapeHtml(provider)}" data-key-index="${escapeHtml(key.index)}">
            <label class="field key-proxy-field">
              <span>${escapeHtml(t("form.proxy"))}</span>
              ${proxyControlInput("proxy", proxy, t("prov.inherit"))}
            </label>
            <label class="field key-proxy-field">
              <span>${escapeHtml(t("prov.models_override"))}</span>
              <input class="control" name="models" value="${escapeHtml(models)}" placeholder="${escapeHtml(t("prov.models_ph"))}" />
            </label>
            <button class="button secondary compact-action" type="submit">${escapeHtml(t("form.save"))}</button>
          </form>
        </details>
      </article>
    `;
  }

  function actionButton(label, path, tone, options = {}) {
    const iconOnly = Boolean(options.iconOnly);
    const classes = `button ${tone || "secondary"}${iconOnly ? " icon-action" : ""}`;
    const content = iconOnly
      ? iconSvg(actionIcon(label))
      : escapeHtml(label);
    return `<button class="${classes}" type="button" data-action-path="${escapeHtml(path)}" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}">${content}</button>`;
  }

  function actionIcon(label) {
    const text = String(label || "").toLowerCase();
    if (text.includes("delete")) return "trash";
    if (text.includes("disable")) return "power-off";
    if (text.includes("enable")) return "power";
    if (text.includes("clear")) return "rotate";
    if (text.includes("refresh")) return "rotate";
    if (text.includes("edit")) return "pencil";
    if (text.includes("config")) return "settings";
    if (text.includes("save")) return "check";
    if (text.includes("detail")) return "info";
    return "dot";
  }

  function iconSvg(name) {
    const icons = {
      info: `<circle cx="12" cy="12" r="9"></circle><path d="M12 10v6"></path><path d="M12 7.5h.01"></path>`,
      x: `<path d="M6 6l12 12"></path><path d="M18 6L6 18"></path>`,
      "power": `<path d="M12 3v8"></path><path d="M17.7 6.3a8 8 0 1 1-11.4 0"></path>`,
      "power-off": `<path d="M12 3v4"></path><path d="M6.3 6.3a8 8 0 0 0 11.4 11.4"></path><path d="M18.7 13.8a8 8 0 0 0-2.4-7.5"></path><path d="M4 4l16 16"></path>`,
      rotate: `<path d="M20 11a8 8 0 1 0-2.3 5.7"></path><path d="M20 4v7h-7"></path>`,
      "rotate-reset": `<g transform="scale(.0234375)"><path fill="currentColor" d="M895.701333 391.424h-172.629333a39.850667 39.850667 0 1 1 0-79.701333h69.333333a344.490667 344.490667 0 0 0-281.813333-146.048 345.258667 345.258667 0 1 0 345.301333 345.258666 39.850667 39.850667 0 1 1 79.658667 0c0 234.666667-190.293333 424.96-424.96 424.96-234.666667 0-424.96-190.293333-424.96-424.96 0-234.666667 190.293333-424.96 424.96-424.96a423.765333 423.765333 0 0 1 345.301333 177.834667V192.213333a39.850667 39.850667 0 1 1 79.658667 0V351.573333a39.850667 39.850667 0 0 1-39.850667 39.850667z"></path></g>`,
      trash: `<path d="M4 7h16"></path><path d="M10 11v6"></path><path d="M14 11v6"></path><path d="M6 7l1 14h10l1-14"></path><path d="M9 7V4h6v3"></path>`,
      check: `<path d="M5 12l4 4L19 6"></path>`,
      "check-circle": `<circle cx="12" cy="12" r="10"></circle><path d="m9 12 2 2 4-4"></path>`,
      key: `<circle cx="7.5" cy="12.5" r="3.5"></circle><path d="M11 12.5h9"></path><path d="M16 12.5v3"></path><path d="M19 12.5v2"></path>`,
      "key-round": `<path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"></path><circle cx="16.5" cy="7.5" r=".5" fill="currentColor"></circle>`,
      activity: `<path d="M3 12h4l3-7 4 14 3-7h4"></path>`,
      radar: `<path d="M12 12l6-6"></path><circle cx="12" cy="12" r="2"></circle><path d="M20 12a8 8 0 1 1-2.3-5.7"></path><path d="M16.2 8.2a6 6 0 1 1-8.4 0"></path>`,
      alert: `<path d="M12 3 2.8 20h18.4L12 3z"></path><path d="M12 9v5"></path><path d="M12 17h.01"></path>`,
      gauge: `<path d="M4 14a8 8 0 1 1 16 0"></path><path d="M12 14l4-4"></path><path d="M7 14h.01"></path><path d="M17 14h.01"></path>`,
      layers: `<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83z"></path><path d="M2 12a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 12"></path><path d="M2 17a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 17"></path>`,
      server: `<rect width="20" height="8" x="2" y="2" rx="2" ry="2"></rect><rect width="20" height="8" x="2" y="14" rx="2" ry="2"></rect><line x1="6" x2="6.01" y1="6" y2="6"></line><line x1="6" x2="6.01" y1="18" y2="18"></line>`,
      "arrow-left": `<path d="M19 12H5"></path><path d="M12 19l-7-7 7-7"></path>`,
      "arrow-right": `<path d="M5 12h14"></path><path d="M12 5l7 7-7 7"></path>`,
      "arrow-up": `<path d="M12 19V5"></path><path d="M5 12l7-7 7 7"></path>`,
      "arrow-down": `<path d="M12 5v14"></path><path d="M19 12l-7 7-7-7"></path>`,
      "arrow-up-right": `<path d="M7 17 17 7"></path><path d="M9 7h8v8"></path>`,
      "arrow-right-left": `<path d="M8 3 4 7l4 4"></path><path d="M4 7h16"></path><path d="m16 21 4-4-4-4"></path><path d="M20 17H4"></path>`,
      "git-branch": `<line x1="6" x2="6" y1="3" y2="15"></line><circle cx="18" cy="6" r="3"></circle><circle cx="6" cy="18" r="3"></circle><path d="M18 9a9 9 0 0 1-9 9"></path>`,
      boxes: `<path d="M4 7l8-4 8 4-8 4-8-4z"></path><path d="M4 7v10l8 4 8-4V7"></path><path d="M12 11v10"></path>`,
      "split-pie": `<path d="M10 3a9 9 0 1 0 11 11H10zM14 2v8h8a9 9 0 0 0-8-8Z"></path>`,
      "chevron-right": `<path d="M9 18l6-6-6-6"></path>`,
      clock: `<circle cx="12" cy="12" r="9"></circle><path d="M12 7v5l3 2"></path>`,
      dollar: `<circle cx="12" cy="12" r="9"></circle><path d="M16 8.5c-.8-1-2-1.5-3.5-1.5-2 0-3.5 1-3.5 2.5s1.2 2.2 3.5 2.7 3.5 1.2 3.5 2.8-1.5 2.5-3.7 2.5c-1.7 0-3-.6-3.8-1.7"></path><path d="M12 5v14"></path>`,
      filter: `<path d="M4 5h16l-6 7v5l-4 2v-7L4 5z"></path>`,
      pencil: `<path d="M4 20h4l10.5-10.5a2.8 2.8 0 0 0-4-4L4 16v4z"></path><path d="M13.5 6.5l4 4"></path>`,
      search: `<circle cx="11" cy="11" r="7"></circle><path d="M20 20l-4-4"></path>`,
      eye: `<path d="M2.5 12s3.5-6 9.5-6 9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6z"></path><circle cx="12" cy="12" r="3"></circle>`,
      copy: `<rect width="14" height="14" x="8" y="8" rx="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path>`,
      "eye-off": `<path d="M3 3l18 18"></path><path d="M10.6 10.6A3 3 0 0 0 13.4 13.4"></path><path d="M7.4 7.4C4.3 9 2.5 12 2.5 12s3.5 6 9.5 6c1.5 0 2.8-.4 4-1"></path><path d="M10 6.2A10.6 10.6 0 0 1 12 6c6 0 9.5 6 9.5 6a16 16 0 0 1-2.6 3.2"></path>`,
      save: `<path d="M5 3h12l2 2v16H5z"></path><path d="M8 3v6h8V3"></path><path d="M8 21v-7h8v7"></path>`,
      undo: `<path d="M9 7H4v5"></path><path d="M4 12a8 8 0 1 0 2.3-5.7L4 7"></path>`,
      "rotate-ccw": `<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"></path><path d="M3 3v5h5"></path>`,
      plus: `<path d="M12 5v14"></path><path d="M5 12h14"></path>`,
      settings: `<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"></path><circle cx="12" cy="12" r="3"></circle>`,
      dot: `<circle cx="12" cy="12" r="2"></circle>`,
      bolt: `<path d="M13 2 4 14h6l-1 8 9-12h-6l1-8z"></path>`,
      zap: `<path d="M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z"></path>`,
      message: `<path d="M5 19l3-3h9a3 3 0 0 0 3-3V7a3 3 0 0 0-3-3H7a3 3 0 0 0-3 3v6a3 3 0 0 0 3 3"></path><path d="M8 9h8"></path><path d="M8 12h5"></path>`,
      shield: `<path d="M12 2 4 5v6c0 5 3.5 9 8 11 4.5-2 8-6 8-11V5l-8-3z"></path>`,
      grid: `<rect x="3" y="3" width="7.5" height="7.5" rx="1.6"></rect><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.6"></rect><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.6"></rect><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.6"></rect>`,
      list: `<path d="M8 6h13"></path><path d="M8 12h13"></path><path d="M8 18h13"></path><path d="M3.5 6h.01"></path><path d="M3.5 12h.01"></path><path d="M3.5 18h.01"></path>`,
      brain: `<path d="M9.5 4.5A3 3 0 0 0 4 6v1.2A3 3 0 0 0 3 12a3 3 0 0 0 1.5 4.8V18a3 3 0 0 0 5.5 1.6V4.8"></path><path d="M14.5 4.5A3 3 0 0 1 20 6v1.2a3 3 0 0 1 1 4.8 3 3 0 0 1-1.5 4.8V18a3 3 0 0 1-5.5 1.6V4.8"></path><path d="M8 9h2M14 9h2M8 15h2M14 15h2"></path>`,
    };
    return `<svg class="icon-svg" viewBox="0 0 24 24" aria-hidden="true" focusable="false">${icons[name] || icons.dot}</svg>`;
  }

  function refreshSpinner() {
    return `<span class="refresh-spinner" aria-hidden="true">${iconSvg("rotate")}</span>`;
  }

  function stateIconBadge(icon, tone = "neutral", extraClass = "") {
    return `<span class="state-icon-badge ${extraClass ? `${extraClass} ` : ""}tone-${escapeHtml(tone)}" aria-hidden="true">${iconSvg(icon)}</span>`;
  }

  function resolveProviderKeyInfo(provider, { keyId = "", keyIndex = null, keyMasked = "", fallbackGroupName = "" } = {}) {
    const cfg = state.data.config?.providers?.[provider] || {};
    const keys = Array.isArray(cfg.keys) ? cfg.keys : [];
    const groups = Array.isArray(cfg.key_groups) ? cfg.key_groups : [];
    const targetId = String(keyId || "").trim();
    const targetMask = String(keyMasked || "").trim();
    const hasIndex = keyIndex !== null && keyIndex !== undefined && keyIndex !== "" && Number.isInteger(Number(keyIndex)) && Number(keyIndex) >= 0;
    const numericIndex = hasIndex ? Number(keyIndex) : null;
    let cfgKey = targetId ? keys.find((k) => String(k?.key_id || "") === targetId) : null;
    if (!cfgKey && numericIndex !== null) {
      cfgKey = keys.find((k, idx) => Number(k?.index ?? idx) === numericIndex) || keys[numericIndex] || null;
    }
    if (!cfgKey && targetMask) {
      cfgKey = keys.find((k) => String(k?.masked || "") === targetMask) || null;
    }
    const resolvedKeyId = targetId || String(cfgKey?.key_id || "").trim();
    const resolvedIndex = numericIndex !== null
      ? numericIndex
      : (cfgKey && Number.isInteger(Number(cfgKey.index)) ? Number(cfgKey.index) : null);
    const resolvedMasked = targetMask || String(cfgKey?.masked || "").trim();
    let groupIndex = resolvedKeyId
      ? groups.findIndex((g) => Array.isArray(g?.key_ids) && g.key_ids.includes(resolvedKeyId))
      : -1;
    if (groupIndex < 0 && fallbackGroupName) {
      groupIndex = groups.findIndex((g) => String(g?.name || "") === String(fallbackGroupName));
    }
    const matchedGroup = groupIndex >= 0 ? groups[groupIndex] : null;
    return {
      keyNumber: requestKeyNumber(resolvedIndex),
      masked: resolvedMasked,
      groupName: matchedGroup ? String(matchedGroup.name || "") : String(fallbackGroupName || ""),
      groupIndex,
      hasGroups: groups.length > 0,
    };
  }

  function keyGroupPill(groupName, groupIndex = -1, { compact = false, provider = "", unassigned = false } = {}) {
    const label = String(groupName || "").trim();
    if (!label) return "";
    const toneClass = (!unassigned && Number.isInteger(groupIndex) && groupIndex >= 0)
      ? `kg-tint-${groupIndex % 6}`
      : "is-neutral";
    const classes = `kg-pill ${toneClass}${compact ? " is-compact" : ""}${provider ? " key-card-group" : ""}`;
    const inner = `${iconSvg("layers")}<span>${escapeHtml(label)}</span>`;
    if (provider) {
      return `<button type="button" class="${classes}" data-edit-groups="${escapeHtml(provider)}" title="${escapeHtml(t("group.click_to_manage"))}">${inner}</button>`;
    }
    return `<span class="${classes}" title="${escapeHtml(label)}">${inner}</span>`;
  }

  const boundActionButtons = new WeakSet();
  function bindActionButtons(root) {
    root.querySelectorAll("[data-action-path]").forEach((button) => {
      if (boundActionButtons.has(button)) return;
      boundActionButtons.add(button);
      button.addEventListener("click", async () => {
        const path = `/-/admin${button.dataset.actionPath}`;
        await runExclusiveUiAction(`action:${path}`, async () => {
          button.disabled = true;
          try {
            setNotice(t("notice.action_running") || "Action is running...", "info", { key: "action:manual", sticky: true });
            const result = await apiPost(path);
            applyMutationResult(result, { drawer: true });
            setNotice(t("notice.action_done") || "Action completed.", "ok", { key: "action:manual" });
            scheduleBackgroundRefresh({ quiet: true, staticData: true });
          } catch (err) {
            setNotice(t("notice.action_failed", { error: err.message }), "bad", { key: "action:manual" });
          } finally {
            button.disabled = false;
          }
        }, { duplicateNotice: t("notice.action_already_running") });
      });
    });
  }

  function bindKeyDeleteButtons(root) {
    root.querySelectorAll("[data-key-delete-provider]").forEach((button) => {
      if (button.dataset.bounddatakeydeleteprovider) return;
      button.dataset.bounddatakeydeleteprovider = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.keyDeleteProvider || "";
        const keyIndex = button.dataset.keyDeleteIndex || "";
        const total = Number(button.dataset.keyDeleteTotal || 0);
        const label = button.dataset.keyDeleteLabel || `key ${keyIndex}`;
        if (!provider || keyIndex === "") return;
        const lastKeyText = total <= 1 ? t("confirm.delete_key.last") : "";
        const confirmed = await openConfirmDialog({
          title: t("confirm.delete_key.title"),
          message: t("confirm.delete_key.msg", { label, provider }) + lastKeyText,
          acceptLabel: t("confirm.delete"),
        });
        if (!confirmed) return;
        await runOptimisticConfigAction(
          button,
          () => apiPost(`/-/admin/providers/${encodeURIComponent(provider)}/keys/${encodeURIComponent(keyIndex)}/delete`, { confirm: "delete_key" }),
          {
            resourceKey: `provider-key-list:${provider}`,
            apply: (config) => {
              const keys = config.providers?.[provider]?.keys;
              if (!Array.isArray(keys)) return;
              const key = keys.find((entry, index) => String(entry?.index ?? index) === String(keyIndex));
              if (key && typeof key === "object") key.pending_delete = true;
            },
          },
          {
            locateRoot: () => root.querySelector(
              `[data-key-delete-provider="${CSS.escape(provider)}"][data-key-delete-index="${CSS.escape(String(keyIndex))}"]`,
            ),
            onSuccess: () => setNotice(t("notice.key_deleted", { index: keyIndex, provider }), "ok"),
            onError: (err) => setNotice(t("notice.delete_key_failed", { error: err.message })),
          },
        );
      });
    });
  }

  // Tracks in-flight model refreshes per provider so a double-click or a
  // re-bind (drawer re-render) cannot fire the POST twice for the same provider.
  const _modelRefreshInFlight = new Set();
  function bindProviderModelRefreshButtons(root) {
    root.querySelectorAll("[data-provider-models-refresh]").forEach((button) => {
      if (button.dataset.bounddataprovidermodelsrefresh) return;
      button.dataset.bounddataprovidermodelsrefresh = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.providerModelsRefresh || "";
        if (!provider) return;
        // Dedupe: if a refresh for this provider is already running, ignore.
        if (_modelRefreshInFlight.has(provider)) return;
        _modelRefreshInFlight.add(provider);
        button.disabled = true;
        try {
          const result = await apiPost(`/-/admin/providers/${encodeURIComponent(provider)}/models/refresh`);
          applyMutationResult(result, { drawer: true });
          setNotice(t("notice.models_refreshed", { provider }), "ok");
          scheduleBackgroundRefresh({ quiet: true, preserveNotice: true, staticData: true });
          _maybeScheduleCapabilityFollowUp();
          renderProviderDrawer({ force: true });
        } catch (err) {
          setNotice(t("notice.model_refresh_failed", { error: err.message }), "bad");
        } finally {
          _modelRefreshInFlight.delete(provider);
          button.disabled = false;
        }
      });
    });
  }

  async function updateProviderModelDisabled(provider, models, successMessage, root = null) {
    if (!provider || !models || !Object.keys(models).length) return;
    const locateRoot = liveElementLocator(root, () => (
      qsa("[data-provider-model-apply]").find((button) => button.dataset.providerModelApply === provider) || null
    ));
    return runOptimisticConfigAction(
      root,
      () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/models/disabled`, { models }),
      {
        resourceKey: `provider-model-disabled:${provider}`,
        apply: (config) => {
          const disabled = (((config.models ||= {}).provider_model_disabled ||= {}));
          const providerDisabled = (disabled[provider] ||= {});
          Object.entries(models).forEach(([model, value]) => {
            if (value) providerDisabled[model] = true;
            else delete providerDisabled[model];
          });
        },
      },
      {
        locateRoot,
        onSuccess: () => {
          if (state.providerModelDrafts) delete state.providerModelDrafts[provider];
          setNotice(successMessage || t("notice.model_settings_saved", { provider }), "ok");
        },
        onError: (err) => setNotice(t("notice.model_setting_failed", { error: err.message }), "bad"),
      },
    );
  }

  async function updateProviderModelMapping(provider, oldModel, rawModel, nextModel, aliases = null) {
    if (!provider || !rawModel) return false;
    return runOptimisticConfigAction(
      null,
      () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/models/map`, {
        old_model: oldModel,
        model: nextModel,
        raw_model: rawModel,
        ...aliases,
      }),
      {
        resourceKey: `provider-model-map:${provider}:${oldModel || rawModel}`,
        apply: (config) => {
          if (aliases?.aliases_only) return;
          const providerMap = ((((config.models ||= {}).provider_model_map ||= {})[provider] ||= {}));
          if (oldModel && oldModel !== nextModel) delete providerMap[oldModel];
          if (nextModel) providerMap[nextModel] = rawModel;
        },
      },
      {
        onSuccess: (result) => {
          if (result?.warning) {
            setNotice(String(result.warning), "warn", { duration: 8000, key: "mapping:warning" });
          } else if (aliases?.aliases_only) {
            setNotice(t("modal.aliases_saved"), "ok");
          } else if (nextModel) {
            setNotice(t("notice.model_mapping_saved_detail", { name: nextModel, raw: rawModel }), "ok");
          } else {
            setNotice(t("notice.model_mapping_reset", { provider }), "ok");
          }
        },
        onError: (err) => setNotice(t("notice.model_mapping_failed", { error: err.message }), "bad"),
      },
    );
  }

  function modelMapKeyOwnerMaskedLookup(provider) {
    // key_id → masked identity ("ms-559**1d": real prefix/suffix, middle
    // hidden) from the snapshots the key cards already render.
    const sources = [
      state.data.status?.router?.providers?.[provider]?.keys,
      state.data.config?.providers?.[provider]?.keys,
    ];
    const lookup = {};
    sources.forEach((keys) => {
      (Array.isArray(keys) ? keys : []).forEach((entry) => {
        const id = String(entry?.key_id || "").trim();
        const masked = String(entry?.masked || "").trim();
        if (id && masked && !lookup[id]) lookup[id] = masked;
      });
    });
    return lookup;
  }

  function modelMapKeyOwners(provider, rawModel, canonicalModel) {
    // Which provider keys carry this model in their OWN catalog (per-key
    // /v1/models discovery or per-key manual map). Data source:
    // /-/admin/models/capabilities → providers[p].keys[] (key_id, key_index,
    // status, models, canonical_map) — already fetched for the drawer.
    const capability = providerModelItemsCapability(provider);
    const keys = Array.isArray(capability?.keys) ? capability.keys : [];
    const maskedById = modelMapKeyOwnerMaskedLookup(provider);
    const groupByKeyId = {};
    (state.data.config?.providers?.[provider]?.key_groups || []).forEach((g) => {
      (Array.isArray(g?.key_ids) ? g.key_ids : []).forEach((kid) => {
        if (kid && !groupByKeyId[kid]) groupByKeyId[kid] = String(g.name || "");
      });
    });
    const raw = String(rawModel || "").trim();
    const canonical = String(canonicalModel || "").trim();
    const owners = [];
    keys.forEach((entry) => {
      if (!entry || typeof entry !== "object") return;
      // Capability snapshots are keyed by key fingerprint and outlive the key:
      // a deleted/rotated key leaves an orphan behind. Only chips whose key is
      // still present in the provider's live key list may be offered, otherwise
      // "test model" would probe a key that no longer exists (or the wrong one).
      const keyId = String(entry.key_id || "");
      const masked = maskedById[keyId] || "";
      if (!masked) return;
      const models = Array.isArray(entry.models) ? entry.models.map((m) => String(m || "").trim()) : [];
      const canonicalMap = entry.canonical_map && typeof entry.canonical_map === "object" ? entry.canonical_map : {};
      const rawHit = (raw && models.includes(raw))
        || (raw && Object.values(canonicalMap).some((v) => String(v || "").trim() === raw));
      const canonicalHit = canonical && Object.keys(canonicalMap).some((k) => String(k || "").trim() === canonical);
      if (rawHit || canonicalHit) {
        owners.push({
          key_index: Number(entry.key_index || 0),
          key_id: keyId,
          masked,
          status: String(entry.status || ""),
          groupName: groupByKeyId[keyId] || "",
        });
      }
    });
    owners.sort((a, b) => a.key_index - b.key_index);
    return { owners, keyCatalogCount: keys.length };
  }

  function modelMapKeyOwnersHtml(keyOwnerInfo) {
    if (!keyOwnerInfo.owners.length) {
      // No per-key catalog (or none matches): the probe falls back to the
      // provider-level catalog on Key 1 — say so instead of hiding it.
      return `<div class="model-map-key-owners is-empty" data-model-map-key-owners role="group" aria-label="${escapeHtml(t("modal.key_owner_title"))}">
        <span>${escapeHtml(t("modal.key_owner_none"))}</span>
      </div>`;
    }
    return `<div class="model-map-key-owners" data-model-map-key-owners role="group" aria-label="${escapeHtml(t("modal.key_owner_title"))}">
      ${keyOwnerInfo.owners.map((owner) => `
        <button type="button" class="model-map-key-chip" data-model-map-key-chip="${escapeHtml(owner.key_index)}"
          aria-pressed="false"
          title="${escapeHtml([t("modal.key_owner_title"), `Key ${Number(owner.key_index) + 1}`, owner.masked, owner.groupName, owner.status].filter(Boolean).join(" · "))}">
          <span class="mono">Key ${escapeHtml(Number(owner.key_index) + 1)}</span>
          <small>${escapeHtml(owner.masked)}</small>
          ${owner.groupName ? `<em class="model-map-key-chip-group">${escapeHtml(owner.groupName)}</em>` : ""}
        </button>
      `).join("")}
    </div>`;
  }

  // The upstream member rows of the variant-group editor: the id is free text
  // with the discovered catalog offered as a datalist, so an operator can pick a
  // known model or type an id discovery never returned.
  function providerModelMemberRowHtml(member) {
    const model = String(member?.model || "").trim();
    const priority = Number(member?.priority) || 0;
    return `
      <div class="model-map-member-row" data-model-map-member-row>
        <input class="control mono model-map-member-model" name="member_model" list="model-map-member-choices"
          value="${escapeHtml(model)}" placeholder="${escapeHtml(t("prov.models.raw_variants"))}"
          aria-label="${escapeHtml(t("prov.models.variant_member_model"))}" autocomplete="off" spellcheck="false" />
        <input class="control model-map-member-priority" name="member_priority" type="number" min="-1000" max="1000" step="1"
          value="${escapeHtml(String(priority))}" aria-label="${escapeHtml(t("prov.models.variant_member_priority"))}" />
        <button class="button small secondary icon-action" type="button" data-model-map-member-remove
          title="${escapeHtml(t("prov.models.remove_variant_member_for", { model: model || "-" }))}"
          aria-label="${escapeHtml(t("prov.models.remove_variant_member"))}">${iconSvg("trash")}</button>
      </div>
    `;
  }

  // Discovered upstream ids, offered as completion values in the member editor —
  // the same list the alias disclosure's picker is built from.
  function providerVariantChoiceModels(provider) {
    const capability = providerModelItemsCapability(provider);
    const seen = new Set();
    const choices = [];
    modelCapabilityItems(
      Array.isArray(capability.models) ? capability.models : [],
      capability.canonical_map || {},
    ).forEach((entry) => {
      const raw = String(entry.raw || entry.label || "").trim();
      if (!raw || seen.has(raw)) return;
      seen.add(raw);
      choices.push(raw);
    });
    return choices;
  }

  async function confirmCatalogRenameClash(clash) {
    return openConfirmDialog({
      title: t("modal.rename_clash_title"),
      message: clash.source === "variant"
        ? t("modal.rename_clash_variant", { id: clash.id })
        : t("modal.rename_clash_other", { id: clash.id, kind: t(`prov.models.kind_${clash.source || "discovered"}`) }),
      acceptLabel: t("modal.rename_clash_accept"),
    });
  }

  // Persist a variant group: the members under the (possibly new) client id, and
  // the emptied old key when the operator renamed it. Two writes because the
  // backend renames a key by writing the new one and clearing the old one, so a
  // failure between them can only leave a visible duplicate, never lose a group.
  async function updateProviderVariantGroup(provider, plan, owner) {
    if (!provider || !plan?.writes?.length) return false;
    return runOptimisticConfigAction(
      owner,
      async () => {
        let result = null;
        for (const write of plan.writes) {
          result = await apiPatch(
            `/-/admin/providers/${encodeURIComponent(provider)}/models/${encodeURIComponent(write.model)}/variants`,
            { variants: write.variants },
          );
        }
        setNotice(
          plan.renamed
            ? t("notice.model_alias_renamed", { from: plan.id, to: plan.nextId, provider })
            : t("notice.model_alias_saved", { model: plan.nextId, provider }),
          "ok",
        );
        return result;
      },
      {
        resourceKey: `model-variants:${provider}:${plan.id}`,
        apply: (config) => {
          const modelsConfig = (config.models ||= {});
          const providerVariants = (modelsConfig.provider_model_variants ||= {});
          const groups = (providerVariants[provider] ||= {});
          plan.writes.forEach((write) => {
            if (write.variants.length) groups[write.model] = structuredClone(write.variants);
            else delete groups[write.model];
          });
          if (!Object.keys(groups).length) delete providerVariants[provider];
        },
      },
      { onError: (err) => setNotice(t("notice.model_alias_failed", { error: err.message }), "bad") },
    );
  }

  // Persist the static declaration list. It is a plain ordered list of ids the
  // provider is asserted to support, so a rename is one list rewrite.
  async function updateProviderStaticModels(provider, models, owner, { removedModel = "", renamed = null } = {}) {
    if (!provider) return false;
    return runOptimisticConfigAction(
      owner,
      () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, { static_models: models }),
      {
        resourceKey: `provider-static-models:${provider}`,
        apply: (config) => {
          const providerConfig = (config.providers || {})[provider];
          if (providerConfig) providerConfig.static_models = [...models];
        },
      },
      {
        onSuccess: () => setNotice(
          removedModel
            ? t("notice.static_model_removed", { model: removedModel, provider })
            : renamed
              ? t("notice.static_model_renamed", { from: renamed.from, to: renamed.to, provider })
              : t("notice.static_models_saved", { provider }),
          "ok",
        ),
        onError: (err) => setNotice(t("notice.failed", { error: err.message }), "bad"),
      },
    );
  }

  async function updateProviderStaticModelsScoped(
    provider,
    { providerStaticModels = undefined, groupStaticModels = undefined } = {},
    owner = null,
    { removedModel = "", renamed = null, cleared = false } = {},
  ) {
    if (!provider) return false;
    const revision = state.data.config?.revision;
    const payload = { revision };
    if (providerStaticModels !== undefined) payload.provider_static_models = providerStaticModels;
    if (groupStaticModels !== undefined) payload.group_static_models = groupStaticModels;
    return runOptimisticConfigAction(
      owner,
      () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/static-models`, payload),
      {
        resourceKey: `provider-static-models:${provider}`,
        apply: (config) => {
          const providerConfig = (config.providers || {})[provider];
          if (!providerConfig) return;
          if (providerStaticModels !== undefined) {
            providerConfig.static_models = [...providerStaticModels];
          }
          if (groupStaticModels !== undefined && Array.isArray(providerConfig.key_groups)) {
            providerConfig.key_groups.forEach((g) => {
              if (Object.prototype.hasOwnProperty.call(groupStaticModels, g.id)) {
                g.static_models = [...groupStaticModels[g.id]];
              }
            });
          }
        },
      },
      {
        onSuccess: () => setNotice(
          cleared
            ? t("notice.static_models_cleared", { provider })
            : removedModel
              ? t("notice.static_model_removed", { model: removedModel, provider })
              : renamed
                ? t("notice.static_model_renamed", { from: renamed.from, to: renamed.to, provider })
                : t("notice.static_models_saved", { provider }),
          "ok",
        ),
        onError: (err) => setNotice(t("notice.failed", { error: err.message }), "bad"),
      },
    );
  }

  // Variant-group editor behind the catalog pencil. It edits the exact config
  // keys the alias disclosure edits, so a save here shows up there and the other
  // way round: one source of truth, two doors.
  function openProviderVariantGroupModal({ provider, item }) {
    if (!provider || !item) return;
    const members = Array.isArray(item.variants) ? item.variants : [];
    const choices = providerVariantChoiceModels(provider);
    openFormModal({
      title: t("prov.models.edit_variant_group"),
      subtitle: provider,
      bodyHtml: `
        <form class="model-map-form model-map-variant-group" data-provider-model-map-form>
          ${providerModelKindStrip("variant", item)}
          <label class="model-map-field">
            <span>${escapeHtml(t(state.data.config?.providers?.[provider]?.key_groups?.length ? "group.default" : "prov.models.client_model"))}</span>
            <input name="model" value="${escapeHtml(item.label)}" autocomplete="off" spellcheck="false" />
          </label>
          <fieldset class="model-map-members">
            <legend>${escapeHtml(t("prov.models.variant_members", { count: fmtInt(members.length) }))}</legend>
            <datalist id="model-map-member-choices">
              ${choices.map((choice) => `<option value="${escapeHtml(choice)}"></option>`).join("")}
            </datalist>
            <div class="model-map-member-list" data-model-map-member-list>
              ${members.map((member) => providerModelMemberRowHtml(member)).join("")}
            </div>
            <button class="button small secondary" type="button" data-model-map-member-add>${iconSvg("plus")}${escapeHtml(t("prov.models.add_variant_member"))}</button>
            <small class="muted">${escapeHtml(t("prov.models.variant_members_help"))}</small>
          </fieldset>
          <div class="model-map-actions">
            <button class="model-map-action secondary" type="button" data-model-map-cancel title="${escapeHtml(t("form.cancel"))}" aria-label="${escapeHtml(t("form.cancel"))}">${iconSvg("x")}</button>
            <button class="model-map-action primary" type="submit" title="${escapeHtml(t("prov.models.save_alias"))}" aria-label="${escapeHtml(t("prov.models.save_alias"))}">${iconSvg("save")}</button>
          </div>
        </form>
      `,
    });
    el("formModal")?.classList.add("is-model-map-modal");
    const form = el("formModalBody")?.querySelector("[data-provider-model-map-form]");
    if (!form) return;
    form.elements.model?.focus();
    form.elements.model?.select();
    form.querySelector("[data-model-map-cancel]")?.addEventListener("click", closeFormModal);
    const memberList = form.querySelector("[data-model-map-member-list]");
    const collectMembers = () => Array.from(form.querySelectorAll("[data-model-map-member-row]"))
      .map((row) => ({
        model: String(row.querySelector(".model-map-member-model")?.value || "").trim(),
        priority: Number(row.querySelector(".model-map-member-priority")?.value || 0),
      }))
      .filter((entry) => entry.model);
    const bindMemberRows = () => {
      form.querySelectorAll("[data-model-map-member-remove]").forEach((button) => {
        if (button.dataset.boundmemberremove) return;
        button.dataset.boundmemberremove = "1";
        button.addEventListener("click", () => button.closest("[data-model-map-member-row]")?.remove());
      });
    };
    form.querySelector("[data-model-map-member-add]")?.addEventListener("click", () => {
      memberList?.insertAdjacentHTML("beforeend", providerModelMemberRowHtml({ model: "", priority: 0 }));
      bindMemberRows();
      const rows = form.querySelectorAll("[data-model-map-member-row]");
      rows[rows.length - 1]?.querySelector(".model-map-member-model")?.focus();
    });
    bindMemberRows();
    let submitInFlight = false;
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (submitInFlight) return;
      const plan = planVariantGroupSave({
        canonical: item.label,
        nextModel: String(form.elements.model?.value || "").trim(),
        variants: collectMembers(),
        taken: providerCatalogTakenIds(provider, item.label),
      });
      if (!plan.writes.length) return;
      if (plan.clash && !(await confirmCatalogRenameClash(plan.clash))) return;
      submitInFlight = true;
      try {
        const saved = await updateProviderVariantGroup(provider, plan, form);
        if (saved) closeFormModal();
      } finally {
        submitInFlight = false;
      }
    });
  }

  // Static declaration editor behind the catalog pencil: rename the entry in the
  // provider's static list, bind to specific key groups, or drop it.
  function openProviderStaticModelModal({ provider, item }) {
    if (!provider || !item) return;
    const pcfg = state.data.config?.providers?.[provider] || {};
    const keyGroups = pcfg.key_groups || [];
    const staticInfo = collectProviderStaticModels(pcfg);
    const existingGlobal = staticInfo.global;
    const scope = staticInfo.scopeOf(item.label);
    const initAll = !keyGroups.length || scope.isGlobal || !scope.groupIds.length;
    const initGroupIds = new Set(scope.groupIds);
    const keyOwnerInfo = modelMapKeyOwners(provider, item.label, item.label);
    const groupFields = keyGroups.length ? groupAliasFields(provider, item.label, keyOwnerInfo, item.label) : "";
    openFormModal({
      title: t("prov.models.edit_static_model"),
      subtitle: provider,
      bodyHtml: `
        <form class="model-map-form" data-provider-model-map-form>
          ${providerModelKindStrip("static", item)}
          <label class="model-map-field">
            <span>${escapeHtml(t("prov.models.client_model"))}</span>
            <input name="model" value="${escapeHtml(item.label)}" autocomplete="off" spellcheck="false" />
          </label>
          ${keyGroups.length ? `
            <div class="kg-static-scope">
              <span class="kg-static-scope-label">${escapeHtml(t("group.static_scope"))}</span>
              <label class="kg-static-scope-opt"><span class="toggle-switch is-sm"><input type="checkbox" name="staticScopeAll" ${initAll ? "checked" : ""} /><span class="slider"></span></span><span>${escapeHtml(t("group.all_groups"))}</span></label>
              ${keyGroups.map((g, i) => `
                <label class="kg-static-scope-opt"><span class="toggle-switch is-sm"><input type="checkbox" name="staticScopeGroup" value="${escapeHtml(g.id)}" ${initGroupIds.has(g.id) ? "checked" : ""} ${initAll ? "disabled" : ""} /><span class="slider"></span></span>${groupDot(i)}<span>${escapeHtml(g.name)}</span></label>
              `).join("")}
            </div>
          ` : ""}
          ${groupFields}
          <div class="model-map-raw-line">
            <span>${escapeHtml(t("prov.models.static_list"))}</span>
            <code>${escapeHtml(staticInfo.all.join(", "))}</code>
          </div>
          <div class="model-map-clash-warning" data-model-map-clash hidden></div>
          <div class="model-map-actions">
            <button class="model-map-action secondary" type="button" data-model-map-cancel title="${escapeHtml(t("form.cancel"))}" aria-label="${escapeHtml(t("form.cancel"))}">${iconSvg("x")}</button>
            <button class="model-map-action danger" type="button" data-model-map-remove title="${escapeHtml(t("prov.models.remove_model", { model: item.label }))}" aria-label="${escapeHtml(t("prov.models.remove_model", { model: item.label }))}">${iconSvg("trash")}</button>
            <button class="model-map-action primary" type="submit" title="${escapeHtml(t("prov.models.save_alias"))}" aria-label="${escapeHtml(t("prov.models.save_alias"))}">${iconSvg("save")}</button>
          </div>
        </form>
      `,
    });
    el("formModal")?.classList.add("is-model-map-modal");
    const form = el("formModalBody")?.querySelector("[data-provider-model-map-form]");
    if (!form) return;
    form.elements.model?.focus();
    form.elements.model?.select();
    form.querySelector("[data-model-map-cancel]")?.addEventListener("click", closeFormModal);
    const clashBox = form.querySelector("[data-model-map-clash]");
    const scopeAllBox = form.querySelector('input[name="staticScopeAll"]');
    const scopeGroupBoxes = [...form.querySelectorAll('input[name="staticScopeGroup"]')];
    scopeAllBox?.addEventListener("change", () => {
      scopeGroupBoxes.forEach((box) => { box.disabled = scopeAllBox.checked; });
    });
    const aliasInputs = [...form.querySelectorAll("[data-group-alias]")];
    const groupEnabledInputs = [...form.querySelectorAll("[data-group-enabled]")];
    const showDefault = form.elements.showDefault;
    const preview = form.querySelector(".kg-preview");
    const routingBar = form.querySelector("[data-kg-model-routing]");
    const renderStaticGroupPreview = () => {
      if (!preview && !routingBar) return;
      const name = String(form.elements.model?.value || "").trim() || item.label;
      const draftGroups = keyGroups.map((g) => {
        const disabledCopy = (g.disabled_models || []).filter((m) => String(m || "").toLowerCase() !== item.label.toLowerCase());
        const enabledInput = groupEnabledInputs.find((el) => el.dataset.groupEnabled === g.id);
        if (enabledInput && !enabledInput.checked) disabledCopy.push(name);
        const targetScopeAll = !scopeAllBox || scopeAllBox.checked;
        const targetGroupIds = scopeGroupBoxes.filter((el) => el.checked).map((el) => el.value);
        const staticCopy = (g.static_models || []).filter((m) => String(m || "").toLowerCase() !== item.label.toLowerCase());
        if (!targetScopeAll && targetGroupIds.includes(g.id)) staticCopy.push(name);
        return { ...g, disabled_models: disabledCopy, static_models: staticCopy };
      });
      const draftAliases = aliasInputs
        .filter((f) => f.value.trim())
        .map((f) => ({ raw_model: name, group_id: f.dataset.groupAlias, alias: f.value.trim() }));
      const draftCfg = {
        ...pcfg,
        static_models: (!scopeAllBox || scopeAllBox.checked) ? [name] : [],
        key_groups: draftGroups,
        group_aliases: draftAliases,
        hidden_defaults: showDefault && !showDefault.checked ? [name] : [],
      };
      const sum = computeModelGroupSummary(draftCfg, { label: name, raw: name }, new Map(), 0);
      if (routingBar && sum) {
        const active = sum.defaultServers || [];
        routingBar.innerHTML = `<span class="kg-model-routing-title">${escapeHtml(t("group.model_routing"))}</span>` + (
          active.length
            ? active.map((r) => `<span class="kg-model-routing-item">${groupDot(r.colorIndex)}<span>${escapeHtml(r.name)}</span><b>${sum.mode === "weighted" ? `${r.sharePct}%` : `#${r.rank}`}</b></span>`).join("")
            : `<span class="muted">${escapeHtml(t("group.no_active_groups"))}</span>`
        );
      }
      if (preview && sum) {
        const rows = sum.exposedNames.map((n) => [
          n.id,
          n.source === "default" ? t("group.auto") : `${n.groupName}${n.source === "rule" ? ` · ${t("group.rule_tag")}` : ""}`,
        ]);
        const anyGroupEnabled = !groupEnabledInputs.length || groupEnabledInputs.some((el) => el.checked);
        if (showDefault) showDefault.setCustomValidity((rows.length || !anyGroupEnabled) ? "" : t("group.required"));
        preview.innerHTML = rows.map(([id, label]) =>
          `<button type="button" data-copy-alias="${escapeHtml(id)}" title="${escapeHtml(t("modal.copy_alias"))}">
            <b>${escapeHtml(id)}</b><span>→ ${escapeHtml(label)}</span>${iconSvg("copy")}</button>`
        ).join("");
      }
    };
    if (keyGroups.length) {
      form.addEventListener("input", renderStaticGroupPreview);
      form.addEventListener("change", renderStaticGroupPreview);
      renderStaticGroupPreview();
    }
    let inFlight = false;
    const write = async (models, notice) => {
      if (inFlight) return;
      inFlight = true;
      try {
        const saved = await updateProviderStaticModels(provider, models, form, notice);
        if (saved) closeFormModal();
      } finally {
        inFlight = false;
      }
    };
    form.querySelector("[data-model-map-remove]")?.addEventListener("click", async () => {
      if (inFlight) return;
      if (!keyGroups.length) {
        const plan = planStaticModelSave({ existing: existingGlobal, model: item.label, remove: true });
        write(plan.models, { removedModel: item.label });
        return;
      }
      inFlight = true;
      try {
        const nextGlobal = existingGlobal.filter((m) => m !== item.label);
        const groupStaticModels = {};
        keyGroups.forEach((g) => {
          const list = normalizeStaticModelIds(g.static_models || []);
          if (list.includes(item.label)) groupStaticModels[g.id] = list.filter((m) => m !== item.label);
        });
        const saved = await updateProviderStaticModelsScoped(
          provider,
          { providerStaticModels: nextGlobal, groupStaticModels },
          form,
          { removedModel: item.label },
        );
        if (saved) closeFormModal();
      } finally {
        inFlight = false;
      }
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (inFlight) return;
      const nextModel = String(form.elements.model?.value || "").trim() || item.label;
      if (!keyGroups.length) {
        const plan = planStaticModelSave({ existing: existingGlobal, model: item.label, nextModel });
        if (plan.clash) {
          if (clashBox) {
            clashBox.innerHTML = `${iconSvg("alert")}<div><strong>${escapeHtml(t("modal.static_clash_title"))}</strong><small>${escapeHtml(t("modal.static_clash_msg", { id: plan.clash.id }))}</small></div>`;
            clashBox.hidden = false;
          }
          return;
        }
        if (!plan.renamed) {
          closeFormModal();
          return;
        }
        write(plan.models, { renamed: { from: item.label, to: nextModel } });
        return;
      }
      const targetAll = !scopeAllBox || scopeAllBox.checked;
      const selectedGroupIds = targetAll ? [] : scopeGroupBoxes.filter((el) => el.checked).map((el) => el.value);
      if (!targetAll && !selectedGroupIds.length) {
        setNotice(t("group.static_scope_required"), "bad");
        return;
      }
      const renamed = nextModel.toLowerCase() !== item.label.toLowerCase();
      if (renamed && staticInfo.all.some((m) => m.toLowerCase() === nextModel.toLowerCase() && m.toLowerCase() !== item.label.toLowerCase())) {
        if (clashBox) {
          clashBox.innerHTML = `${iconSvg("alert")}<div><strong>${escapeHtml(t("modal.static_clash_title"))}</strong><small>${escapeHtml(t("modal.static_clash_msg", { id: nextModel }))}</small></div>`;
          clashBox.hidden = false;
        }
        return;
      }
      const scopeChanged = (targetAll !== initAll) || (!targetAll && (
        selectedGroupIds.length !== initGroupIds.size || selectedGroupIds.some((id) => !initGroupIds.has(id))
      ));
      const aliasesChanged = (showDefault && showDefault.checked !== showDefault.defaultChecked)
        || aliasInputs.some((field) => field.value.trim() !== field.defaultValue);
      const groupDisabledChanged = groupEnabledInputs.some((el) => el.checked !== el.defaultChecked);
      if (!renamed && !scopeChanged && !aliasesChanged && !groupDisabledChanged) {
        closeFormModal();
        return;
      }
      inFlight = true;
      try {
        if (renamed || scopeChanged) {
          const withoutOldGlobal = existingGlobal.filter((m) => m.toLowerCase() !== item.label.toLowerCase());
          const nextGlobal = targetAll ? [...withoutOldGlobal, nextModel] : withoutOldGlobal;
          const groupStaticModels = {};
          keyGroups.forEach((g) => {
            const cleaned = normalizeStaticModelIds(g.static_models || []).filter((m) => m.toLowerCase() !== item.label.toLowerCase());
            if (!targetAll && selectedGroupIds.includes(g.id)) cleaned.push(nextModel);
            groupStaticModels[g.id] = cleaned;
          });
          const staticOk = await updateProviderStaticModelsScoped(
            provider,
            { providerStaticModels: nextGlobal, groupStaticModels },
            form,
            renamed ? { renamed: { from: item.label, to: nextModel } } : {},
          );
          if (!staticOk) return;
        }
        if (aliasesChanged || groupDisabledChanged) {
          const groupDisabled = {};
          groupEnabledInputs.forEach((el) => { groupDisabled[el.dataset.groupEnabled] = !el.checked; });
          const aliases = aliasInputs.filter((f) => f.value.trim()).map((f) => ({
            group_id: f.dataset.groupAlias,
            alias: f.value.trim(),
          }));
          const mapOk = await updateProviderModelMapping(
            provider,
            "",
            nextModel,
            "",
            {
              revision: state.data.config?.revision,
              group_aliases: aliases,
              group_disabled: groupDisabled,
              hide_default: showDefault ? !showDefault.checked : false,
              aliases_only: true,
            },
          );
          if (!mapOk) return;
        }
        closeFormModal();
      } finally {
        inFlight = false;
      }
    });
  }

  function providerModelKindTone(kind) {
    return { variant: "variant", static: "static", renamed: "route-info" }[kind] || "ok";
  }

  // Every catalog edit modal renders the same strip: which source owns this
  // client id, what saving writes, and the advisory conflicts the catalog
  // tooltip already reports. One vocabulary for the tooltip and the editor.
  // The mapping editor passes `secondary`: its primary slot belongs to the
  // per-key test panel, so the strip reads as a footnote to the save button.
  function providerModelKindStrip(kind, item, { secondary = false } = {}) {
    const others = (item?.sources || []).filter((source) => source !== kind);
    const warnings = (item?.warnings || []).map((warning) => providerCatalogWarningLabel(warning));
    return `
      <div class="model-map-kind-strip${secondary ? " is-secondary" : ""}" data-model-map-kind="${escapeHtml(kind)}">
        <div class="model-map-kind-head">
          <span class="model-map-kind-label">${escapeHtml(t("prov.models.current_kind"))}</span>
          ${badge(t(`prov.models.kind_${kind}`), providerModelKindTone(kind))}
          ${others.map((source) => `<span class="model-map-kind-also">${escapeHtml(t("prov.models.kind_also", { kind: t(`prov.models.kind_${source}`) }))}</span>`).join("")}
        </div>
        <small class="model-map-kind-hint">${escapeHtml(t(`prov.models.kind_hint_${kind}`))}</small>
        ${warnings.length ? `<ul class="model-map-kind-warnings">${warnings.map((line) => `<li>${escapeHtml(line)}</li>`).join("")}</ul>` : ""}
      </div>
    `;
  }

  function groupAliasFields(provider, rawModel, owners, canonicalModel = rawModel) {
    const config = state.data.config?.providers?.[provider];
    const saved = (config?.group_aliases || []).filter((row) => row.raw_model === rawModel);
    const rawLower = String(rawModel || "").trim().toLowerCase();
    const canon = String(canonicalModel || rawModel || "").trim();
    const canonLower = canon.toLowerCase();
    const globalStatic = new Set(
      (Array.isArray(config?.static_models) ? config.static_models : [])
        .map((m) => String(typeof m === "object" && m ? (m.id || "") : (m || "")).trim().toLowerCase())
        .filter(Boolean),
    );
    const rows = (config?.key_groups || []).map((group, i) => {
      const alias = saved.find((row) => row.group_id === group.id)?.alias || "";
      const groupStatic = new Set(
        (Array.isArray(group.static_models) ? group.static_models : [])
          .map((m) => String(typeof m === "object" && m ? (m.id || "") : (m || "")).trim().toLowerCase())
          .filter(Boolean),
      );
      const inStatic = globalStatic.has(rawLower) || globalStatic.has(canonLower) || groupStatic.has(rawLower) || groupStatic.has(canonLower);
      const supported = inStatic || group.key_ids.some((id) => !owners.keyCatalogCount || owners.owners.some((k) => k.key_id === id));
      const disabledSet = new Set(
        (Array.isArray(group.disabled_models) ? group.disabled_models : [])
          .map((m) => String(m || "").trim().toLowerCase())
          .filter(Boolean),
      );
      const disabledInGroup = disabledSet.has(rawLower) || (canonLower && disabledSet.has(canonLower));
      if (!supported && !alias && !disabledInGroup) return "";
      const prefix = String(group.alias_prefix || "").trim();
      const suffix = String(group.alias_suffix || "").trim();
      const ruleHint = (prefix || suffix) && canon ? `${prefix}${canon}${suffix}` : "";
      const ph = ruleHint ? t("group.rule_auto", { alias: ruleHint }) : t("group.alias");
      return `<div class="kg-alias">
        <span class="kg-alias-label">${groupDot(i)}<span>${escapeHtml(group.name)}</span>${group.hide_default ? `<em class="kg-alias-flag">${escapeHtml(t("group.alias_only"))}</em>` : ""}${!supported ? `<em class="kg-alias-flag is-muted">${escapeHtml(t("group.unsupported_short"))}</em>` : ""}</span>
        <label class="kg-group-switch" title="${escapeHtml(t("group.enable_in_group", { group: group.name }))}">
          <span class="toggle-switch is-sm"><input type="checkbox" data-group-enabled="${escapeHtml(group.id)}" ${disabledInGroup ? "" : "checked"} aria-label="${escapeHtml(t("group.enable_in_group", { group: group.name }))}" /><span class="slider"></span></span>
        </label>
        <input class="control" data-group-alias="${escapeHtml(group.id)}" data-live="${supported}"
          autocomplete="off" spellcheck="false" maxlength="128" placeholder="${escapeHtml(ph)}" value="${escapeHtml(alias)}" ${disabledInGroup ? "disabled" : ""} />
      </div>`;
    }).join("");
    if (!rows) return "";
    return `<section class="kg-aliases">
      <div class="kg-model-routing" data-kg-model-routing></div>
      ${rows}
      <div class="kg-default"><code>/v1/models</code><label class="kg-toggle-label"><span class="toggle-switch is-sm"><input type="checkbox" name="showDefault"
        ${config.hidden_defaults?.includes(rawModel) ? "" : "checked"}><span class="slider"></span></span><span>${t("group.showDefault")}</span></label></div>
      <div class="kg-preview" aria-live="polite"></div>
    </section>`;
  }

  function openProviderModelMappingModal({ provider, oldModel, rawModel, isManual, item = null }) {
    if (!provider || !oldModel || !rawModel) return;
    const kind = item ? providerCatalogEditKind(item) : (isManual ? "renamed" : "discovered");
    const keyOwnerInfo = modelMapKeyOwners(provider, rawModel, oldModel);
    const groupFields = groupAliasFields(provider, rawModel, keyOwnerInfo, oldModel);
    const revision = state.data.config?.revision;
    openFormModal({
      title: t("modal.edit_mapping_title"),
      subtitle: provider,
      bodyHtml: `
        <form class="model-map-form" data-provider-model-map-form>
          <div class="model-map-raw-hero">
            <span class="model-map-raw-hero-icon">${modelBrandIconMarkup(rawModel, iconSvg("boxes"))}</span>
            <div class="model-map-raw-hero-text">
              <span class="model-map-raw-hero-label">${escapeHtml(t("prov.models.upstream_model"))}</span>
              <strong class="mono">${escapeHtml(rawModel)}</strong>
            </div>
          </div>
          <label class="model-map-field">
            <span>${escapeHtml(t("prov.models.client_model"))}</span>
            <input name="model" value="${escapeHtml(oldModel)}" autocomplete="off" spellcheck="false" />
          </label>
          ${isManual ? `<p class="model-map-hint">${escapeHtml(t("prov.models.empty_name_restores"))}</p>` : ""}
          ${groupFields}
          <div class="model-map-test-panel" data-model-map-test-panel>
            <div class="model-map-test-head">
              <span class="model-map-test-title">${escapeHtml(t("modal.mapping_test"))}</span>
              <button class="model-map-action secondary model-map-test-button" type="button" data-model-map-test title="${escapeHtml(t("modal.mapping_test_action"))}" aria-label="${escapeHtml(t("modal.mapping_test_action"))}">${iconSvg("activity")}<span>${escapeHtml(t("modal.mapping_test_action"))}</span></button>
            </div>
            ${modelMapKeyOwnersHtml(keyOwnerInfo)}
            <div class="model-map-test-result" data-model-map-test-result aria-live="polite" hidden></div>
          </div>
          <div class="model-map-clash-warning" data-model-map-clash hidden></div>
          <div class="model-map-actions">
            ${providerModelKindStrip(kind, item, { secondary: true })}
            <div class="model-map-actions-buttons">
              <button class="model-map-action secondary" type="button" data-model-map-cancel title="${escapeHtml(t("form.cancel"))}" aria-label="${escapeHtml(t("form.cancel"))}">${iconSvg("x")}</button>
              ${isManual ? `<button class="model-map-action danger" type="button" data-model-map-reset title="${escapeHtml(t("prov.models.reset_mapping"))}" aria-label="${escapeHtml(t("prov.models.reset_mapping"))}">${iconSvg("trash")}</button>` : ""}
              <button class="model-map-action primary" type="submit" title="${escapeHtml(t("prov.models.save_mapping"))}" aria-label="${escapeHtml(t("prov.models.save_mapping"))}">${iconSvg("save")}</button>
            </div>
          </div>
        </form>
      `,
    });
    el("formModal")?.classList.add("is-model-map-modal");
    const form = el("formModalBody")?.querySelector("[data-provider-model-map-form]");
    if (!form) return;
    form.elements.model?.focus();
    form.elements.model?.select();
    form.querySelector("[data-model-map-cancel]")?.addEventListener("click", closeFormModal);
    const aliasInputs = [...form.querySelectorAll("[data-group-alias]")];
    const groupEnabledInputs = [...form.querySelectorAll("[data-group-enabled]")];
    const showDefault = form.elements.showDefault;
    const readAliases = () => aliasInputs.filter((field) => field.value.trim()).map((field) => ({
      group_id: field.dataset.groupAlias, alias: field.value.trim(),
    }));
    const readGroupDisabled = () => {
      const out = {};
      groupEnabledInputs.forEach((input) => {
        out[input.dataset.groupEnabled] = !input.checked;
      });
      return out;
    };
    const preview = form.querySelector(".kg-preview");
    const routingBar = form.querySelector("[data-kg-model-routing]");
    const pcfg = state.data.config?.providers?.[provider] || {};
    const capability = providerModelItemsCapability(provider);
    const keyCaps = Array.isArray(capability?.keys) ? capability.keys : [];
    const byKey = new Map();
    keyCaps.forEach((k) => {
      if (!k || !k.key_id || (k.status && k.status !== "ok" && k.status !== "stale")) return;
      const set = new Set();
      [...(k.models || []), ...Object.values(k.canonical_map || {}), ...Object.keys(k.canonical_map || {})].forEach((m) => {
        const s = String(m || "").trim();
        if (s) {
          set.add(s);
          set.add(s.toLowerCase());
        }
      });
      byKey.set(k.key_id, set);
    });
    const renderAliases = () => {
      groupEnabledInputs.forEach((box) => {
        const aliasEl = form.querySelector(`[data-group-alias="${CSS.escape(box.dataset.groupEnabled)}"]`);
        if (aliasEl) aliasEl.disabled = !box.checked;
      });
      if (!preview && !routingBar) return;
      const name = form.elements.model.value.trim() || rawModel;
      const names = new Set([name, rawModel]);
      aliasInputs.forEach((field) => {
        const value = field.value.trim();
        const enabledEl = groupEnabledInputs.find((el) => el.dataset.groupEnabled === field.dataset.groupAlias);
        const active = !enabledEl || enabledEl.checked;
        field.setCustomValidity(active && value && names.has(value) ? t("group.duplicate") : "");
        if (active && value) names.add(value);
      });
      const draftGroups = (pcfg.key_groups || []).map((g) => {
        const disabledCopy = (g.disabled_models || []).filter(
          (m) => String(m || "").toLowerCase() !== rawModel.toLowerCase() && String(m || "").toLowerCase() !== oldModel.toLowerCase(),
        );
        const enabledEl = groupEnabledInputs.find((el) => el.dataset.groupEnabled === g.id);
        if (enabledEl && !enabledEl.checked) disabledCopy.push(rawModel);
        return { ...g, disabled_models: disabledCopy };
      });
      const draftCfg = {
        ...pcfg,
        key_groups: draftGroups,
        group_aliases: readAliases().map((r) => ({ ...r, raw_model: rawModel })),
        hidden_defaults: showDefault && !showDefault.checked ? [rawModel] : [],
      };
      const summary = computeModelGroupSummary(draftCfg, { label: name, raw: rawModel }, byKey, keyCaps.length);
      if (routingBar && summary) {
        const active = summary.defaultServers || [];
        routingBar.innerHTML = `<span class="kg-model-routing-title">${escapeHtml(t("group.model_routing"))}</span>` + (
          active.length
            ? active.map((r) => `<span class="kg-model-routing-item">${groupDot(r.colorIndex)}<span>${escapeHtml(r.name)}</span><b>${summary.mode === "weighted" ? `${r.sharePct}%` : `#${r.rank}`}</b></span>`).join("")
            : `<span class="muted">${escapeHtml(t("group.no_active_groups"))}</span>`
        );
      }
      if (preview && summary) {
        aliasInputs.forEach((field) => {
          const row = summary.groupRows.find((r) => r.id === field.dataset.groupAlias);
          if (!row) return;
          const prefix = String(pcfg.key_groups?.find((g) => g.id === row.id)?.alias_prefix || "").trim();
          const suffix = String(pcfg.key_groups?.find((g) => g.id === row.id)?.alias_suffix || "").trim();
          const ruleHint = (prefix || suffix) ? `${prefix}${name}${suffix}` : "";
          field.placeholder = ruleHint ? t("group.rule_auto", { alias: ruleHint }) : t("group.alias");
        });
        const rows = summary.exposedNames.map((n) => [
          n.id,
          n.source === "default" ? t("group.auto") : `${n.groupName}${n.source === "rule" ? ` · ${t("group.rule_tag")}` : ""}`,
        ]);
        const conflictNotes = summary.groupRows
          .filter((r) => r.ruleCollision && !r.disabledInGroup && r.supported)
          .map((r) => `<div class="kg-preview-warn">${iconSvg("alert")}<span>${escapeHtml(r.ruleRaw)} · ${escapeHtml(t("group.rule_conflict"))}</span></div>`)
          .join("");
        const anyGroupEnabled = !groupEnabledInputs.length || groupEnabledInputs.some((el) => el.checked);
        if (showDefault) showDefault.setCustomValidity((rows.length || !anyGroupEnabled) ? "" : t("group.required"));
        preview.innerHTML = rows.map(([id, label]) =>
          `<button type="button" data-copy-alias="${escapeHtml(id)}" title="${escapeHtml(t("modal.copy_alias"))}">
            <b>${escapeHtml(id)}</b><span>→ ${escapeHtml(label)}</span>${iconSvg("copy")}</button>`
        ).join("") + conflictNotes;
      }
    };
    form.addEventListener("input", renderAliases);
    form.addEventListener("change", renderAliases);
    preview?.addEventListener("click", async (event) => {
      const button = event.target.closest("[data-copy-alias]");
      if (!button) return;
      try {
        await navigator.clipboard.writeText(button.dataset.copyAlias);
        button.querySelector("svg")?.replaceWith(document.createRange().createContextualFragment(iconSvg("check")));
      } catch {
        const selection = window.getSelection();
        selection?.selectAllChildren(button.querySelector("b"));
      }
    });
    renderAliases();
    const testButton = form.querySelector("[data-model-map-test]");
    const testResult = form.querySelector("[data-model-map-test-result]");
    // Key-level test targeting: the probe sends the raw id the SELECTED key's
    // own catalog maps this model to. Defaults to the first owner; with no
    // per-key owners the backend falls back to its provider-level behavior.
    let selectedKeyIndex = keyOwnerInfo.owners.length ? keyOwnerInfo.owners[0].key_index : null;
    // Each tested key keeps its own outcome on its chip, so one modal can show
    // several keys' results side by side without re-running a probe.
    const markKeyOutcome = (keyIndex, outcome) => {
      const chip = keyIndex === null ? null : form.querySelector(`[data-model-map-key-chip="${Number(keyIndex)}"]`);
      if (!chip) return;
      const ok = Boolean(outcome?.ok);
      const text = ok
        ? `${fmtInt(outcome.latency_ms || 0)}ms`
        : String(outcome?.http_status ? `HTTP ${outcome.http_status}` : (outcome?.error_type || "fail"));
      chip.classList.toggle("is-ok", ok);
      chip.classList.toggle("is-bad", !ok);
      chip.querySelector(".model-map-key-chip-result")?.remove();
      chip.insertAdjacentHTML(
        "beforeend",
        `<small class="model-map-key-chip-result ${ok ? "is-ok" : "is-bad"}">${escapeHtml(text)}</small>`,
      );
    };
    const syncKeyChipSelection = () => {
      form.querySelectorAll("[data-model-map-key-chip]").forEach((chip) => {
        const isSelected = Number(chip.dataset.modelMapKeyChip) === selectedKeyIndex;
        chip.classList.toggle("is-selected", isSelected);
        chip.setAttribute("aria-pressed", isSelected ? "true" : "false");
      });
    };
    form.querySelectorAll("[data-model-map-key-chip]").forEach((chip) => {
      chip.addEventListener("click", () => {
        selectedKeyIndex = Number(chip.dataset.modelMapKeyChip);
        syncKeyChipSelection();
      });
    });
    syncKeyChipSelection();
    testButton?.addEventListener("click", async () => {
      if (testButton.disabled) return;
      testButton.disabled = true;
      form.querySelectorAll("[data-model-map-key-chip]").forEach((chip) => { chip.disabled = true; });
      if (testResult) {
        testResult.hidden = false;
        testResult.className = "model-map-test-result is-running";
        testResult.innerHTML = `${refreshSpinner()}<span>${escapeHtml(t("modal.mapping_test_running"))}</span>`;
      }
      try {
        const payload = { provider, model: rawModel };
        if (selectedKeyIndex !== null) payload.key_index = selectedKeyIndex;
        const viaKeySuffix = selectedKeyIndex !== null
          ? ` ${escapeHtml(t("modal.test_via_key", { index: selectedKeyIndex + 1 }))}`
          : "";
        const resp = await apiPost("/-/admin/models/test", payload);
        const result = resp?.result || {};
        markKeyOutcome(selectedKeyIndex, result);
        if (testResult) {
          if (result.ok) {
            testResult.className = "model-map-test-result is-ok";
            testResult.innerHTML = `${iconSvg("check")}<span>${escapeHtml(t("modal.mapping_test_ok", { ms: fmtInt(result.latency_ms || 0) }))}${viaKeySuffix}</span>`;
          } else {
            const errText = [
              result.error_type || "",
              result.http_status ? `HTTP ${result.http_status}` : "",
              result.error || "",
            ].filter(Boolean).join(" · ");
            testResult.className = "model-map-test-result is-bad";
            testResult.innerHTML = `${iconSvg("alert")}<span>${escapeHtml(t("modal.mapping_test_failed", { error: errText || "unknown" }))}${viaKeySuffix}</span>`;
          }
        }
      } catch (err) {
        markKeyOutcome(selectedKeyIndex, { ok: false, error_type: "request_error" });
        if (testResult) {
          testResult.className = "model-map-test-result is-bad";
          testResult.innerHTML = `${iconSvg("alert")}<span>${escapeHtml(t("modal.mapping_test_failed", { error: errorMessage(err) }))}</span>`;
        }
      } finally {
        testButton.disabled = false;
        form.querySelectorAll("[data-model-map-key-chip]").forEach((chip) => { chip.disabled = false; });
      }
    });
    form.querySelector("[data-model-map-reset]")?.addEventListener("click", async () => {
      const resetBtn = form.querySelector("[data-model-map-reset]");
      if (resetBtn) resetBtn.disabled = true;
      const cleared = await updateProviderModelMapping(
        provider,
        providerModelMappingOldId({ label: oldModel, manual: isManual }),
        rawModel,
        "",
      );
      if (cleared) closeFormModal();
      else if (resetBtn) resetBtn.disabled = false;
    });
    let mappingSubmitInFlight = false;
    let clashAcknowledged = false;
    const input = form.elements.model;
    const submitBtn = form.querySelector('button[type="submit"]');
    const clashBox = form.querySelector("[data-model-map-clash]");
    const defaultSubmitLabel = submitBtn?.innerHTML || "";
    const findClash = (target) => {
      if (!target) return null;
      const capability = providerModelItemsCapability(provider);
      const rows = providerModelItems(provider, capability);
      return rows.find((item) => {
        const label = String(item.label || "").trim().toLowerCase();
        const raw = String(item.raw || "").trim();
        return label === String(target).trim().toLowerCase()
          && raw !== String(rawModel).trim()
          && label !== String(oldModel || "").trim().toLowerCase();
      }) || null;
    };

    const variantGroupOwner = (target) => {
      const groups = state.data.config?.models?.provider_model_variants?.[provider] || {};
      const wanted = String(target || "").trim().toLowerCase();
      const current = String(oldModel || "").trim().toLowerCase();
      return Object.keys(groups).find((id) => id.trim().toLowerCase() === wanted && wanted !== current) || "";
    };
    const resetClashUi = () => {
      clashAcknowledged = false;
      if (clashBox) clashBox.hidden = true;
      if (submitBtn) {
        submitBtn.innerHTML = defaultSubmitLabel;
        submitBtn.classList.remove("is-danger");
      }
    };
    input?.addEventListener("input", resetClashUi);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (mappingSubmitInFlight) return;
      const nextModel = String(input?.value || "").trim();
      if (!nextModel && !isManual) {
        setNotice(t("notice.model_mapping_required"), "bad");
        input?.focus();
        return;
      }
      const aliasesChanged = showDefault?.checked !== showDefault?.defaultChecked || aliasInputs.some((field) => field.value.trim() !== field.defaultValue);
      const groupDisabledChanged = groupEnabledInputs.some((field) => field.checked !== field.defaultChecked);
      if (nextModel === oldModel && !aliasesChanged && !groupDisabledChanged) {
        closeFormModal();
        return;
      }
      // Two-stage clash guard: the FIRST save click renders an in-form
      // warning naming BOTH models (the one being edited and the current
      // owner of the target name) and flips the button to an explicit
      // "rename anyway" state; only the SECOND click submits. This keeps
      // the confirmation in context, right next to the raw-model hero.
      // Two-stage clash guard: the FIRST save click renders an in-form
      // warning naming BOTH models (the one being edited and the current
      // owner of the target name) and flips the button to an explicit
      // "rename anyway" state; only the SECOND click submits. This keeps
      // the confirmation in context, right next to the raw-model hero.
      const clash = findClash(nextModel);
      // Renaming onto a variant group deserves its own wording: the group keeps
      // winning resolution, so the rename would be saved but never used.
      const shadowOwner = variantGroupOwner(nextModel);
      if ((clash || shadowOwner) && !clashAcknowledged) {
        clashAcknowledged = true;
        if (clashBox) {
          clashBox.innerHTML = shadowOwner && !clash
            ? `${iconSvg("alert")}<div><strong>${escapeHtml(t("modal.mapping_variant_owner_title"))}</strong><small>${escapeHtml(t("modal.mapping_variant_owner_msg", { name: nextModel, owner: shadowOwner }))}</small></div>`
            : `${iconSvg("alert")}<div><strong>${escapeHtml(t("modal.mapping_clash_title"))}</strong><small>${escapeHtml(t("modal.mapping_clash_msg", {
              editingRaw: rawModel,
              name: nextModel,
              ownerRaw: clash?.raw || rawModel,
            }))}</small></div>`;
          clashBox.hidden = false;
        }
        if (submitBtn) {
          submitBtn.innerHTML = `${iconSvg("alert")} ${escapeHtml(t("modal.mapping_clash_accept"))}`;
          submitBtn.classList.add("is-danger");
        }
        input?.focus();
        return;
      }
      mappingSubmitInFlight = true;
      if (submitBtn) submitBtn.disabled = true;
      try {
        const saved = await updateProviderModelMapping(
          provider,
          providerModelMappingOldId({ label: oldModel, manual: isManual }),
          rawModel,
          nextModel,
          (aliasesChanged || groupDisabledChanged) ? {
            revision,
            group_aliases: readAliases(),
            ...(groupDisabledChanged ? { group_disabled: readGroupDisabled() } : {}),
            hide_default: showDefault ? !showDefault.checked : false,
            aliases_only: nextModel === oldModel,
          } : null,
        );
        if (saved) closeFormModal();
      } finally {
        mappingSubmitInFlight = false;
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  function openProviderFormatPathModal({ provider, fmt, label, path, enabled, ownerCard }) {
    if (!provider || !fmt) return;
    const current = path || defaultFormatPath(fmt);
    openFormModal({
      title: t("modal.edit_format_title"),
      subtitle: provider,
      bodyHtml: `
        <form class="format-path-form" data-provider-format-path-form>
          <div class="format-path-summary">
            <span class="format-path-state ${enabled ? "is-enabled" : "is-disabled"}">${enabled ? iconSvg("check") : iconSvg("x")}</span>
            <div>
              <strong>${escapeHtml(label || formatLabel(fmt) || fmt)}</strong>
              <code>${escapeHtml(fmt)}</code>
            </div>
          </div>
          <label class="format-path-field">
            <span>Upstream path</span>
            <input name="path" value="${escapeHtml(current)}" autocomplete="off" spellcheck="false" required />
          </label>
          <p class="format-path-hint">Use the provider endpoint path, for example /v1/chat/completions.</p>
          <div class="model-map-actions">
            <button class="model-map-action secondary" type="button" data-format-path-cancel title="Cancel" aria-label="Cancel">${iconSvg("x")}</button>
            <button class="model-map-action primary" type="submit" title="Save path" aria-label="Save path">${iconSvg("save")}</button>
          </div>
        </form>
      `,
    });
    el("formModal")?.classList.add("is-format-path-modal");
    const form = el("formModalBody")?.querySelector("[data-provider-format-path-form]");
    if (!form) return;
    form.elements.path?.focus();
    form.elements.path?.select();
    form.querySelector("[data-format-path-cancel]")?.addEventListener("click", closeFormModal);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = form.elements.path;
      const trimmed = String(input?.value || "").trim();
      if (!trimmed) {
        setNotice(t("notice.format_path_empty"), "bad");
        input?.focus();
        return;
      }
      const normalized = trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
      if (normalized === current) {
        closeFormModal();
        return;
      }
      const submit = form.querySelector('button[type="submit"]');
      if (submit) submit.disabled = true;
       const saved = await runFormatMutation(ownerCard, async () => {
           const resp = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/formats/${encodeURIComponent(fmt)}`, { path: normalized });
           setNotice(t("notice.format_updated", { provider, format: fmt }), "ok");
           return resp;
       }, {
         resourceKey: `provider-format:${provider}:${fmt}`,
         apply: (config) => {
           const formatConfig = config.providers?.[provider]?.formats?.[fmt];
           if (formatConfig) formatConfig.path = normalized;
         },
       });
      if (saved) {
        closeFormModal();
      } else {
        if (submit) submit.disabled = false;
      }
    });
  }

  function bindProviderModelDisableControls(root) {
    if (root.dataset.boundProviderModelControls === "1") return;
    root.dataset.boundProviderModelControls = "1";
    root.addEventListener("input", (event) => {
      const input = event.target.closest("[data-provider-model-search]");
      if (!input || !root.contains(input)) return;
      state.providerModelFilters.search = String(input.value || "");
      renderProviderDrawer({ force: true });
    });
    root.addEventListener("change", (event) => {
      const select = event.target.closest("[data-provider-model-status-filter]");
      if (select && root.contains(select)) {
        state.providerModelFilters.status = String(select.value || "");
        renderProviderDrawer({ force: true });
        return;
      }
      const groupSelect = event.target.closest("[data-provider-model-group-filter]");
      if (groupSelect && root.contains(groupSelect)) {
        state.providerModelFilters.group = String(groupSelect.value || "");
        renderProviderDrawer({ force: true });
      }
    });
    root.addEventListener("click", async (event) => {
      const viewButton = event.target.closest("[data-provider-model-view]");
      if (viewButton && root.contains(viewButton)) {
        setProviderModelViewMode(viewButton.dataset.providerModelView || "");
        return;
      }
      const mapEditButton = event.target.closest("[data-provider-model-map-edit-provider]");
      if (mapEditButton && root.contains(mapEditButton)) {
        const provider = mapEditButton.dataset.providerModelMapEditProvider || "";
        const oldModel = mapEditButton.dataset.providerModelMapEditModel || "";
        const rawModel = mapEditButton.dataset.providerModelMapEditRaw || "";
        const isManual = mapEditButton.dataset.providerModelMapEditManual === "1";
        // The row's identity picks the editor. A variant group and a static
        // declaration are not 1:1 mappings, so the mapping modal used to save a
        // rename that could never take effect for them.
        const item = providerCatalogEntry(provider, oldModel);
        const kind = item ? providerCatalogEditKind(item) : (isManual ? "renamed" : "discovered");
        if (kind === "variant") {
          openProviderVariantGroupModal({ provider, item });
          return;
        }
        if (kind === "static") {
          openProviderStaticModelModal({ provider, item });
          return;
        }
        openProviderModelMappingModal({ provider, oldModel, rawModel, isManual, item });
        return;
      }

      const modelButton = event.target.closest("[data-provider-model-disable-model]");
      if (modelButton && root.contains(modelButton)) {
        const provider = modelButton.dataset.providerModelDisableProvider || "";
        const model = modelButton.dataset.providerModelDisableModel || "";
        const next = modelButton.dataset.providerModelDisableNext === "true";
        setProviderModelDisabledDraft(provider, model, next);
        renderProviderDrawer({ force: true });
        return;
      }

      const bulkButton = event.target.closest("[data-provider-model-bulk]");
      if (bulkButton && root.contains(bulkButton)) {
        const provider = bulkButton.dataset.providerModelBulk || "";
        const action = bulkButton.dataset.providerModelBulkAction || "";
        const view = providerViewModel(provider);
        if (!view) return;
        // Match the rendered catalog (filtered models + static fallbacks) so the
        // bulk button never stages a different set than the drawer shows.
        const visibleItems = providerDrawerCatalogItems(view, filteredProviderModelItems(view.modelItems));
        const next = action === "disable";
        const models = {};
        visibleItems.forEach((item) => {
          if (!item.sourceModel) return;
          models[item.sourceModel] = next;
        });
        if (!Object.keys(models).length) return;
        setProviderModelsDisabledDraft(provider, models);
        renderProviderDrawer({ force: true });
        return;
      }

      const applyButton = event.target.closest("[data-provider-model-apply]");
      if (applyButton && root.contains(applyButton)) {
        const provider = applyButton.dataset.providerModelApply || "";
        const draft = providerModelDraft(provider);
        if (!Object.keys(draft).length) return;
        await updateProviderModelDisabled(
          provider,
          draft,
          `Applied ${Object.keys(draft).length} model changes for ${provider}.`,
          applyButton,
        );
        renderProviderDrawer({ force: true });
        return;
      }

      const resetButton = event.target.closest("[data-provider-model-reset]");
      if (resetButton && root.contains(resetButton)) {
        const provider = resetButton.dataset.providerModelReset || "";
        if (state.providerModelDrafts) delete state.providerModelDrafts[provider];
        renderProviderDrawer({ force: true });
      }
    });
  }

  function renderPolicy() {
    const policy = state.data.routing?.policy || state.data.status?.policy || {};
    const ruleRows = Array.isArray(policy.rule_table) ? policy.rule_table : [];
    const retryStatuses = Array.isArray(policy.retryable_status) ? policy.retryable_status : [];
    renderPolicyControls(policy);
    updateDOM(el("ruleTable"), ruleRows.length ? `
      <div class="policy-facts">
        <span class="policy-fact" title="${escapeHtml(t("policy.max_attempts_tip"))}">${iconSvg("rotate")}${t("policy.max_attempts")}<b>${fmtInt(policy.max_attempts)}</b></span>
        <span class="policy-fact" title="connect / read">${iconSvg("clock")}${t("policy.timeouts")}<b>${fmtInt(policy.connect_timeout_s)}s · ${fmtInt(policy.read_timeout_s)}s</b></span>
        <span class="policy-fact" title="${escapeHtml(t("policy.retryable_tip"))}">${iconSvg("shield")}${t("policy.retryable_statuses")}<b>${retryStatuses.length ? retryStatuses.join(", ") : "-"}</b></span>
      </div>
      <div class="policy-matrix-wrap">
        <table class="policy-matrix">
          <thead>
            <tr>
              <th class="pm-idx">#</th>
              <th class="pm-trigger">${t("policy.col_trigger")}</th>
              <th class="pm-col">${iconSvg("rotate")}<span>${t("policy.col_retry")}</span></th>
              <th class="pm-col">${iconSvg("arrow-right")}<span>${t("policy.col_switch")}</span></th>
              <th class="pm-col">${iconSvg("power-off")}<span>${t("policy.col_stop")}</span></th>
              <th class="pm-col">${iconSvg("clock")}<span>${t("policy.col_cooldown")}</span></th>
              <th class="pm-col">${iconSvg("key")}<span>${t("policy.col_key")}</span></th>
            </tr>
          </thead>
          <tbody>
            ${ruleRows.map(renderPolicyRule).join("")}
          </tbody>
        </table>
      </div>
    ` : `<div class="empty pad">No rule table</div>`);

    renderFailurePolicies(policy);
  }

  function renderFailurePolicies(policy) {
    const target = el("failurePoliciesTable");
    if (!target) return;
    const active = document.activeElement;
    if (!state.forceFailurePoliciesRender && active && active.closest("#failurePoliciesTable")) return;

    const policies = state.data.config?.retry?.failure_policies || policy.failure_policies || {};
    const rows = Object.entries(policies).sort();
    updateDOM(target, rows.length ? `
      <div class="failure-policy-list">
        ${rows.map(([errorType, cfg]) => failurePolicyCard(errorType, cfg || {})).join("")}
      </div>
    ` : `<div class="empty pad">No failure policies</div>`);
    state.forceFailurePoliciesRender = false;
    bindFailurePolicyForms(target);
  }

  function renderPolicyControls(policy) {
    const target = el("policyControls");
    if (!target) return;
    const active = document.activeElement;
    if (!state.forcePolicyRender && active && active.closest("#policyControls")) return;

    const config = state.data.config || {};
    const routing = config.routing || {};
    const retry = config.retry || {};
    const cooldown = retry.cooldown_s || policy.cooldown_s || {};
    const ladder = Array.isArray(retry.key_failure_ladder_s) ? retry.key_failure_ladder_s : [10, 60, 3600];
    const providerPool = Array.isArray(routing.default_provider_pool) ? routing.default_provider_pool.join(", ") : "";
    const currentSelect = String(routing.provider_select || "priority_failover");
    const currentFormatPreference = String(routing.format_preference || "priority_first");
    const currentSemanticConversion = String(routing.semantic_conversion || "safe");
    const routeModes = [
      { value: "priority_failover", icon: "bolt", label: t("policy.mode_priority"), tip: t("policy.mode_priority_tip") },
      { value: "auto", icon: "settings", label: t("policy.mode_auto"), tip: t("policy.mode_auto_tip") },
      { value: "round_robin", icon: "rotate", label: t("policy.mode_round_robin"), tip: t("policy.mode_round_robin_tip") },
      { value: "weighted_rr", icon: "layers", label: t("policy.mode_weighted"), tip: t("policy.mode_weighted_tip") },
      { value: "random", icon: "dot", label: t("policy.mode_random"), tip: t("policy.mode_random_tip") },
    ];
    updateDOM(target, `
      <div class="policy-control-grid">
        <form id="routingControlForm" class="policy-control-card">
          <div class="policy-control-card-head">
            <h3>${iconSvg("git-branch")}<span>${t("policy.routing_controls")}</span><span class="help-tip" data-tip="${escapeHtml(t("policy.routing_tip2"))}">?</span></h3>
          </div>
          <label class="field">
            <span class="label-with-tip">${t("policy.provider_pool")}<span class="help-tip" data-tip="${escapeHtml(t("policy.provider_pool_tip"))}">?</span></span>
            <textarea class="control" name="default_provider_pool" rows="2" placeholder="opencode, deepseek, rawchat" required>${escapeHtml(providerPool)}</textarea>
          </label>
          <div class="form-pair-grid routing-mode-grid">
            <div class="field selection-mode-field">
              <span class="label-with-tip">${t("policy.selection_mode")}<span class="help-tip" data-tip="${escapeHtml(t("policy.selection_tip"))}">?</span></span>
              <input type="hidden" name="provider_select" value="${escapeHtml(currentSelect)}" />
              <div class="icon-btn-group" id="routeModeGroup">
                ${routeModes.map((m) => `<button type="button" data-route-mode="${escapeHtml(m.value)}" class="${currentSelect === m.value ? "is-active" : ""}" title="${escapeHtml(m.tip)}">${iconSvg(m.icon)}<span>${escapeHtml(m.label)}</span></button>`).join("")}
              </div>
            </div>
            <label class="field">
              <span class="label-with-tip">${t("policy.max_attempts")}<span class="help-tip" data-tip="${escapeHtml(t("policy.max_attempts_tip"))}">?</span></span>
              <input class="control" name="max_attempts" type="number" min="1" max="50" value="${escapeHtml(routing.max_attempts ?? policy.max_attempts ?? 6)}" required />
            </label>
          </div>
          <div class="form-pair-grid routing-format-grid">
            <label class="field">
              <span class="label-with-tip">${t("policy.format_preference")}<span class="help-tip" data-tip="${escapeHtml(t("policy.format_preference_tip"))}">?</span></span>
              <select class="control" name="format_preference">
                <option value="priority_first" ${currentFormatPreference === "priority_first" ? "selected" : ""}>${escapeHtml(t("policy.format_priority"))}</option>
                <option value="native_first" ${currentFormatPreference === "native_first" ? "selected" : ""}>${escapeHtml(t("policy.format_native"))}</option>
              </select>
            </label>
            <label class="field">
              <span class="label-with-tip">${t("policy.semantic_conversion")}<span class="help-tip" data-tip="${escapeHtml(t("policy.semantic_conversion_tip"))}">?</span></span>
              <select class="control" name="semantic_conversion">
                <option value="safe" ${currentSemanticConversion === "safe" ? "selected" : ""}>${escapeHtml(t("policy.semantic_safe"))}</option>
                <option value="strict" ${currentSemanticConversion === "strict" ? "selected" : ""}>${escapeHtml(t("policy.semantic_strict"))}</option>
              </select>
            </label>
            <label class="field">
              <span class="label-with-tip">${t("policy.anthropic_default_tokens")}<span class="help-tip" data-tip="${escapeHtml(t("policy.anthropic_default_tokens_tip"))}">?</span></span>
              <input class="control" name="anthropic_default_max_tokens" type="number" min="1" max="1000000" value="${escapeHtml(routing.anthropic_default_max_tokens ?? 4096)}" required />
            </label>
          </div>
          <div class="policy-routing-footer">
            <details class="policy-advanced">
              <summary>${t("policy.timeouts")}</summary>
              <div class="form-pair-grid" style="margin-top:10px">
                <label class="field">
                  <span class="label-with-tip">${t("policy.connect")}<span class="help-tip" data-tip="${escapeHtml(t("policy.connect_tip"))}">?</span></span>
                  <input class="control" name="connect_timeout_s" type="number" min="1" max="3600" value="${escapeHtml(routing.connect_timeout_s ?? policy.connect_timeout_s ?? 15)}" required />
                </label>
                <label class="field">
                  <span class="label-with-tip">${t("policy.read")}<span class="help-tip" data-tip="${escapeHtml(t("policy.read_tip"))}">?</span></span>
                  <input class="control" name="read_timeout_s" type="number" min="1" max="3600" value="${escapeHtml(routing.read_timeout_s ?? policy.read_timeout_s ?? 120)}" required />
                </label>
                <label class="field">
                  <span class="label-with-tip">${t("policy.first_token")}<span class="help-tip" data-tip="${escapeHtml(t("policy.first_token_tip"))}">?</span></span>
                  <input class="control" name="first_token_timeout_s" type="number" min="0" max="600" value="${escapeHtml(routing.first_token_timeout_s ?? policy.first_token_timeout_s ?? 30)}" required />
                </label>
              </div>
            </details>
            <button class="button secondary" type="submit">${t("policy.save_routing")}</button>
          </div>
        </form>

        <form id="retryControlForm" class="policy-control-card">
          <div class="policy-control-card-head">
            <h3>${iconSvg("rotate")}<span>${t("policy.retry_controls")}</span><span class="help-tip" data-tip="${escapeHtml(t("policy.retry_tip"))}">?</span></h3>
          </div>
          <label class="field">
            <span class="label-with-tip">${t("policy.retryable_statuses")}<span class="help-tip" data-tip="${escapeHtml(t("policy.retryable_tip"))}">?</span></span>
            <input class="control" name="retryable_status" value="${escapeHtml(joinList(retry.retryable_status || policy.retryable_status || []))}" placeholder="408, 429, 500, 502, 503, 504" required />
          </label>
          <label class="field">
            <span class="label-with-tip">${t("policy.fatal_key_statuses")}<span class="help-tip" data-tip="${escapeHtml(t("policy.fatal_tip"))}">?</span></span>
            <input class="control" name="key_fatal_status" value="${escapeHtml(joinList(retry.key_fatal_status || policy.key_fatal_status || []))}" placeholder="401, 403" required />
          </label>
          <details class="policy-advanced">
            <summary>${t("policy.advanced_cooldown")}</summary>
            <label class="check-field" style="margin-top:10px">
              <span class="toggle-switch"><input type="checkbox" name="respect_retry_after" ${retry.respect_retry_after ?? policy.respect_retry_after ? "checked" : ""} /><span class="slider"></span></span>
              <span class="label-with-tip">${t("policy.respect_retry_after")}<span class="help-tip" data-tip="${escapeHtml(t("policy.respect_tip"))}">?</span></span>
            </label>
            <div class="form-pair-grid" style="margin-top:8px">
              <label class="field">
                <span class="label-with-tip">${t("policy.same_key_retries")}<span class="help-tip" data-tip="${escapeHtml(t("policy.same_key_tip"))}">?</span></span>
                <input class="control" name="same_key_retries" type="number" min="0" max="3" value="${escapeHtml(retry.same_key_retries ?? 1)}" required />
              </label>
              <label class="field">
                <span class="label-with-tip">${t("policy.failure_ladder")}<span class="help-tip" data-tip="${escapeHtml(t("policy.ladder_tip"))}">?</span></span>
                <input class="control" name="key_failure_ladder_s" value="${escapeHtml(joinNumberList(ladder))}" placeholder="10, 60, 3600" required />
              </label>
              ${cooldownField("rate_limit", t("policy.cooldown_rate_limit"), t("policy.cooldown_rate_limit_tip"), cooldown.rate_limit ?? 30)}
              ${cooldownField("server_error", t("policy.cooldown_server_error"), t("policy.cooldown_server_error_tip"), cooldown.server_error ?? 10)}
              ${cooldownField("network_error", t("policy.cooldown_network_error"), t("policy.cooldown_network_error_tip"), cooldown.network_error ?? 10)}
              ${cooldownField("key_invalid", t("policy.cooldown_key_invalid"), t("policy.cooldown_key_invalid_tip"), cooldown.key_invalid ?? 3600)}
              ${cooldownField("quota_or_balance", t("policy.cooldown_quota_or_balance"), t("policy.cooldown_quota_or_balance_tip"), cooldown.quota_or_balance ?? 3600)}
            </div>
          </details>
          <button class="button secondary" type="submit">${t("policy.save_retry")}</button>
        </form>
      </div>
    `);
    state.forcePolicyRender = false;
    bindPolicyControlForms(target);
  }

  function cooldownField(name, label, tip, value) {
    return `
      <label class="field">
        <span class="label-with-tip">${escapeHtml(label)}<span class="help-tip" data-tip="${escapeHtml(tip)}">?</span></span>
        <input class="control" name="${escapeHtml(name)}" type="number" min="0" max="86400" value="${escapeHtml(value)}" required />
      </label>
    `;
  }

  function bindPolicyControlForms(root) {
    const routingForm = root.querySelector("#routingControlForm");
    if (routingForm) {
      const routeModeGroup = routingForm.querySelector("#routeModeGroup");
      if (routeModeGroup) {
        routeModeGroup.addEventListener("click", (event) => {
          const btn = event.target.closest("[data-route-mode]");
          if (!btn) return;
          const mode = btn.dataset.routeMode || "";
          routingForm.elements.provider_select.value = mode;
          routeModeGroup.querySelectorAll("button").forEach((b) => b.classList.toggle("is-active", b === btn));
        });
      }
      routingForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const payload = {
          default_provider_pool: String(routingForm.elements.default_provider_pool.value || "").trim(),
          provider_select: String(routingForm.elements.provider_select.value || "").trim(),
          format_preference: String(routingForm.elements.format_preference.value || "priority_first").trim(),
          semantic_conversion: String(routingForm.elements.semantic_conversion.value || "safe").trim(),
          anthropic_default_max_tokens: Number(routingForm.elements.anthropic_default_max_tokens.value || 0),
          max_attempts: Number(routingForm.elements.max_attempts.value || 0),
          connect_timeout_s: Number(routingForm.elements.connect_timeout_s.value || 0),
          read_timeout_s: Number(routingForm.elements.read_timeout_s.value || 0),
          first_token_timeout_s: Number(routingForm.elements.first_token_timeout_s.value || 0),
        };
        await runPolicyMutation(routingForm, async () => {
          const result = await apiPatch("/-/admin/routing", payload);
          setNotice(t("notice.routing_updated"), "ok");
          return result;
        }, {
          resourceKey: "routing",
          apply: (config) => {
            Object.assign((config.routing ||= {}), payload, {
              default_provider_pool: String(payload.default_provider_pool || "").split(",").map((item) => item.trim()).filter(Boolean),
            });
          },
          drawer: false,
        });
      });
    }

    const retryForm = root.querySelector("#retryControlForm");
    if (retryForm) {
      retryForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const payload = {
          retryable_status: String(retryForm.elements.retryable_status.value || "").trim(),
          key_fatal_status: String(retryForm.elements.key_fatal_status.value || "").trim(),
          respect_retry_after: Boolean(retryForm.elements.respect_retry_after.checked),
          same_key_retries: Number(retryForm.elements.same_key_retries.value || 0),
          key_failure_ladder_s: parseNumberList(retryForm.elements.key_failure_ladder_s.value),
          cooldown_s: {
            rate_limit: Number(retryForm.elements.rate_limit.value || 0),
            server_error: Number(retryForm.elements.server_error.value || 0),
            network_error: Number(retryForm.elements.network_error.value || 0),
            key_invalid: Number(retryForm.elements.key_invalid.value || 0),
            quota_or_balance: Number(retryForm.elements.quota_or_balance.value || 0),
          },
        };
        await runPolicyMutation(retryForm, async () => {
          const result = await apiPatch("/-/admin/retry", payload);
          setNotice(t("notice.retry_updated"), "ok");
          return result;
        }, {
          resourceKey: "retry",
          apply: (config) => { Object.assign((config.retry ||= {}), structuredClone(payload)); },
          drawer: false,
        });
      });
    }
  }

  function bindFailurePolicyForms(root) {
    root.querySelectorAll(".failure-policy-form").forEach((form) => {
      if (form.dataset.boundfailurepolicyform) return;
      form.dataset.boundfailurepolicyform = "1";
      const errorType = form.dataset.errorType || "";
      const storageKey = `proxyConsoleFold_failure_${errorType}`;
      try {
        if (localStorage.getItem(storageKey) === "1") form.classList.add("is-open");
      } catch (_e) {}
      const header = form.querySelector(".collapsible-card-header");
      if (header) {
        header.addEventListener("click", (event) => {
          if (event.target.closest("select, input, button, .help-tip, .toggle-switch")) return;
          const willOpen = !form.classList.contains("is-open");
          form.classList.toggle("is-open");
          try {
            localStorage.setItem(storageKey, willOpen ? "1" : "0");
          } catch (_e) {}
        });
      }
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const payload = {
          error_type: form.dataset.errorType || "",
          cooldown_scope: String(form.elements.cooldown_scope.value || "none"),
          cooldown_s: Number(form.elements.cooldown_s.value || 0),
          provider_cooldown_s: Number(form.elements.provider_cooldown_s.value || 0),
          disables_key: Boolean(form.elements.disables_key.checked),
        };
        await runPolicyMutation(form, async () => {
          const result = await apiPatch("/-/admin/retry/failure-policies", payload);
          setNotice(t("notice.failure_policy_updated", { type: payload.error_type }), "ok");
          return result;
        }, {
          resourceKey: `failure-policy:${payload.error_type}`,
          apply: (config) => {
            const policies = ((config.retry ||= {}).failure_policies ||= {});
            policies[payload.error_type] = {
              cooldown_scope: payload.cooldown_scope,
              cooldown_s: payload.cooldown_s,
              provider_cooldown_s: payload.provider_cooldown_s,
              disables_key: payload.disables_key,
            };
          },
          drawer: false,
        });
      });
    });
  }

  async function runPolicyMutation(form, operation, optimistic = null) {
    return runConfigMutation(form, operation, optimistic);
  }

  function pmStateCell(tone, icon, tip) {
    return `<td class="pm-state ${tone}" title="${escapeHtml(tip)}">${icon ? iconSvg(icon) : `<span class="pm-dash">—</span>`}</td>`;
  }

  function pmShortDuration(value) {
    const n = Number(value) || 0;
    if (n >= 3600 && n % 3600 === 0) return `${n / 3600}h`;
    if (n >= 60 && n % 60 === 0) return `${n / 60}m`;
    return `${n}s`;
  }

  function renderPolicyRule(rule, index) {
    const decision = policyDecision(rule);
    const scope = decision.cooldown_scope || "none";
    const canSwitch = Boolean(rule.retry_next_attempt);
    const codes = [decision.error_type, decision.reason].filter((item, idx, arr) => item && arr.indexOf(item) === idx);
    const tip = [rule.notes || "", codes.join(" · ")].filter(Boolean).join("\n");
    return `
      <tr>
        <td class="pm-idx">${String(index + 1).padStart(2, "0")}</td>
        <td class="pm-trigger" title="${escapeHtml(tip)}">${escapeHtml(rule.match || rule.name || "-")}</td>
        ${decision.retryable ? pmStateCell("pass", "check", "retry") : pmStateCell("deny", "x", "no retry")}
        ${canSwitch ? pmStateCell("pass", "check", "switch attempt") : pmStateCell("deny", "x", "no switch")}
        ${decision.stop_attempts ? pmStateCell("deny", "power-off", "stop attempts") : pmStateCell("idle", "", "continue")}
        ${scope === "none"
          ? pmStateCell("idle", "", "no cooldown")
          : `<td class="pm-state cool" title="cooldown ${escapeHtml(scope)} · ${fmtInt(decision.cooldown_s)}s">${iconSvg("clock")}<span>${pmShortDuration(decision.cooldown_s)}</span></td>`}
        ${decision.disables_key ? pmStateCell("deny", "key", "disable key") : pmStateCell("idle", "", "keep key")}
      </tr>
    `;
  }

  function failurePolicyCard(errorType, cfg) {
    const scope = cfg.cooldown_scope || "none";
    const dotTone = scope === "none" ? "off" : scope === "key" ? "warn" : scope === "provider" ? "warn" : "bad";
    return `
      <form class="failure-policy-card failure-policy-form collapsible-card" data-error-type="${escapeHtml(errorType)}">
        <div class="failure-policy-head collapsible-card-header">
          ${stateIconBadge(dotTone === "bad" ? "alert" : dotTone === "warn" ? "clock" : "shield", dotTone, "policy-state-icon")}
          <h3>${escapeHtml(errorType)}</h3>
          <select class="control compact-control" name="cooldown_scope" aria-label="${escapeHtml(errorType)} cooldown scope">
            ${["none", "key", "provider", "key_provider"].map((item) => `<option value="${item}" ${scope === item ? "selected" : ""}>${item}</option>`).join("")}
          </select>
          <svg class="chevron" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18l6-6-6-6"></path></svg>
        </div>
        <div class="collapsible-card-body">
          <div class="failure-policy-edit-grid">
            <label class="field">
              <span class="label-with-tip">${t("policy.key_cooldown")}<span class="help-tip" data-tip="${escapeHtml(t("policy.key_cooldown_tip"))}">?</span></span>
              <input class="control" name="cooldown_s" type="number" min="0" max="86400" value="${escapeHtml(cfg.cooldown_s ?? 0)}" required />
            </label>
            <label class="field">
              <span class="label-with-tip">${t("policy.provider_cooldown")}<span class="help-tip" data-tip="${escapeHtml(t("policy.provider_cooldown_tip"))}">?</span></span>
              <input class="control" name="provider_cooldown_s" type="number" min="0" max="300" value="${escapeHtml(cfg.provider_cooldown_s ?? 0)}" required />
            </label>
            <label class="check-field failure-disable-check">
              <span class="toggle-switch"><input type="checkbox" name="disables_key" ${cfg.disables_key ? "checked" : ""} /><span class="slider"></span></span>
              <span class="label-with-tip">${t("policy.disable_key")}<span class="help-tip" data-tip="${escapeHtml(failurePolicyDescription(errorType))}">?</span></span>
            </label>
            <button class="button secondary" type="submit">${t("policy.save_policy")}</button>
          </div>
        </div>
      </form>
    `;
  }

  function failurePolicyDescription(errorType) {
    const text = String(errorType || "");
    if (text.includes("key_invalid")) return "Auth/key failures mark that key unhealthy; rotation may continue with another key.";
    if (text.includes("rate")) return "Rate limits cool the key briefly; Retry-After can extend this when upstream provides it.";
    if (text.includes("network")) return "Network and timeout failures cool the current key by default; provider cooldown is optional.";
    if (text.includes("server")) return "Provider-side failures are retryable before the client response starts.";
    if (text.includes("empty_visible")) return "Empty converted output is retried without cooling the upstream key.";
    if (text.includes("compat")) return "Compatibility failures are retried when another format/provider may satisfy the request.";
    return "Default failure handling for this error type.";
  }

  function policyDecision(rule) {
    const decision = rule?.decision && typeof rule.decision === "object" ? rule.decision : rule || {};
    return {
      error_type: decision.error_type || rule?.error_type || "",
      retryable: Boolean(decision.retryable ?? rule?.retryable),
      reason: decision.reason || rule?.reason || "",
      stop_attempts: Boolean(decision.stop_attempts ?? rule?.stop_attempts),
      cooldown_scope: decision.cooldown_scope || rule?.cooldown_scope || "none",
      cooldown_s: Number(decision.cooldown_s ?? rule?.cooldown_s ?? 0),
      disables_key: Boolean(decision.disables_key ?? rule?.disables_key),
    };
  }

  function decisionText(rule) {
    const decision = policyDecision(rule);
    const pieces = [];
    pieces.push(decision.retryable ? "retry" : "no retry");
    if (rule.retry_next_attempt !== undefined) pieces.push(rule.retry_next_attempt ? "switch attempt" : "no switch");
    if (decision.stop_attempts) pieces.push("stop");
    if (decision.cooldown_scope) pieces.push(`cooldown ${decision.cooldown_scope}`);
    if (decision.disables_key) pieces.push("disable key");
    return pieces.join(", ") || rule.decision || "-";
  }

  function usageStatisticsParams() {
    const params = new URLSearchParams({ range: state.usageStatisticsRange || "all" });
    const filters = state.usageStatisticsFilters || {};
    Object.entries(filters).forEach(([key, value]) => {
      if (value) params.set(key, value);
    });
    if (state.usageStatisticsRange === "custom") {
      const start = usageStatisticsCustomTimestamp(state.usageStatisticsCustomStart);
      const end = usageStatisticsCustomTimestamp(state.usageStatisticsCustomEnd, true);
      if (start && end && start < end) {
        params.set("start", String(start));
        params.set("end", String(end));
      }
    }
    return params;
  }

  // 模型数据视图与使用统计共用同一套范围词汇与来源筛选（provider / client_format），
  // 两者只差一个维度下拉（模型数据用搜索框代替「全部模型」）。
  function modelUsageParams() {
    const params = new URLSearchParams({ range: state.modelUsageRange || "7d" });
    if (state.modelUsageProvider) params.set("provider", state.modelUsageProvider);
    if (state.modelUsageFormat) params.set("client_format", state.modelUsageFormat);
    if (state.modelUsageRange === "custom") {
      const start = usageStatisticsCustomTimestamp(state.modelUsageCustomStart);
      const end = usageStatisticsCustomTimestamp(state.modelUsageCustomEnd, true);
      if (start && end && start < end) {
        params.set("start", String(start));
        params.set("end", String(end));
      }
    }
    return params;
  }

  async function ensureUsageStatisticsDimensions() {
    if (state.data.usageStatisticsDimensions) return;
    try {
      state.data.usageStatisticsDimensions = await apiGet("/-/admin/usage-statistics/dimensions");
    } catch (_e) {
      return;
    }
    populateUsageStatisticsDimensions();
  }

  function setUsageStatisticsBusy(parts, busy) {
    const mapping = {
      summary: "usageStatisticsSummary",
      timeseries: "usageStatisticsChart",
      breakdown: "usageStatisticsBreakdown",
    };
    parts.forEach((part) => el(mapping[part])?.setAttribute("aria-busy", busy ? "true" : "false"));
    el("usageStatisticsRefresh")?.classList.toggle("is-loading", busy);
  }

  async function loadUsageStatistics({ force = false, parts = ["summary", "timeseries", "breakdown"], includeDimensions = false } = {}) {
    if (state.configTab !== "models" || state.statisticsView !== "usage") return;
    if (state.usageStatisticsLoading && !force) return;
    const requested = Array.from(new Set(parts));
    const hasData = state.data.usageStatistics && typeof state.data.usageStatistics === "object";
    if (!force && hasData && requested.every((part) => state.data.usageStatistics?.[part])) {
      renderUsageStatistics();
      return;
    }
    const sequence = Number(state.usageStatisticsLoadSeq || 0) + 1;
    const requestedMetric = state.usageStatisticsMetric || "tokens";
    state.usageStatisticsLoadSeq = sequence;
    el("usageStatisticsChart")?.setAttribute("data-requested-metric", requestedMetric);
    state.usageStatisticsLoading = true;
    setUsageStatisticsBusy(requested, true);
    const notice = el("usageStatisticsNotice");
    if (notice) notice.textContent = "";
    const base = usageStatisticsParams();
    const requests = [];
    requested.forEach((part) => {
      const params = new URLSearchParams(base);
      if (part === "summary") requests.push([part, apiGet(`/-/admin/usage-statistics/summary?${params.toString()}`)]);
      if (part === "timeseries") {
        params.set("metric", requestedMetric);
        params.set("resolution", "auto");
        requests.push([part, apiGet(`/-/admin/usage-statistics/timeseries?${params.toString()}`)]);
      }
      if (part === "breakdown") {
        params.set("group_by", state.usageStatisticsBreakdown || "model");
        params.set("sort", state.usageStatisticsBreakdownSort || "tokens");
        params.set("order", "desc");
        params.set("limit", String(USAGE_STATISTICS_BREAKDOWN_PAGE_SIZE));
        params.set("offset", String(Math.max(0, Number(state.usageStatisticsBreakdownPage || 0)) * USAGE_STATISTICS_BREAKDOWN_PAGE_SIZE));
        requests.push([part, apiGet(`/-/admin/usage-statistics/breakdown?${params.toString()}`)]);
      }
    });
    if (includeDimensions || !state.data.usageStatisticsDimensions) {
      requests.push(["dimensions", apiGet("/-/admin/usage-statistics/dimensions")]);
    }
    try {
      const settled = await Promise.allSettled(requests.map(([, promise]) => promise));
      if (sequence !== state.usageStatisticsLoadSeq) return;
      const current = { ...(state.data.usageStatistics || {}) };
      const failures = [];
      settled.forEach((result, index) => {
        const key = requests[index][0];
        if (result.status === "fulfilled") {
          if (key === "dimensions") state.data.usageStatisticsDimensions = result.value;
          else {
            current[key] = result.value;
            if (key === "timeseries") el("usageStatisticsChart")?.setAttribute("data-response-metric", result.value?.metric || "");
          }
        } else {
          failures.push(result.reason?.message || String(result.reason || key));
        }
      });
      state.data.usageStatistics = current;
      renderUsageStatistics();
      if (failures.length && notice) {
        notice.innerHTML = `<span class="notice danger">${escapeHtml(t("usage_stats.partial_load_failed", { error: failures.join(" · ") }))}</span>`;
      }
    } catch (err) {
      if (sequence !== state.usageStatisticsLoadSeq) return;
      if (notice) notice.innerHTML = `<span class="notice danger">${escapeHtml(t("usage_stats.failed", { error: err.message }))}</span>`;
    } finally {
      if (sequence === state.usageStatisticsLoadSeq) {
        state.usageStatisticsLoading = false;
        setUsageStatisticsBusy(requested, false);
        renderUsageStatistics();
      }
    }
  }

  function populateUsageStatisticsDimensions() {
    const dimensions = state.data.usageStatisticsDimensions || {};
    const specs = [
      ["usageStatisticsModel", "models", "model", t("usage_stats.all_models"), state.usageStatisticsFilters],
      ["usageStatisticsProvider", "providers", "provider", t("usage_stats.all_providers"), state.usageStatisticsFilters],
      ["usageStatisticsFormat", "client_formats", "client_format", t("usage_stats.all_formats"), state.usageStatisticsFilters],
      // 模型数据视图的筛选下拉复用同一份维度数据（同一套 provider / client_format 口径）。
      ["modelUsageProvider", "providers", "provider", t("usage_stats.all_providers"), { provider: state.modelUsageProvider }],
      ["modelUsageFormat", "client_formats", "client_format", t("usage_stats.all_formats"), { client_format: state.modelUsageFormat }],
    ];
    specs.forEach(([id, listKey, filterKey, allLabel, source]) => {
      const select = el(id);
      if (!select) return;
      const values = Array.isArray(dimensions[listKey]) ? dimensions[listKey] : [];
      const selected = String(source?.[filterKey] || "");
      const signature = JSON.stringify([values, allLabel, selected]);
      if (select.dataset.dimensionSignature !== signature) {
        select.dataset.dimensionSignature = signature;
        const options = values.map((value) => `<option value="${escapeHtml(value)}">${escapeHtml(value)}</option>`).join("");
        updateDOM(select, `<option value="">${escapeHtml(allLabel)}</option>${options}`);
      }
      select.value = selected;
    });
  }

  function usageStatisticsMetaPayload() {
    const data = state.data.usageStatistics || {};
    return data.summary || data.timeseries || data.breakdown || {};
  }

  // Ranges wider than the retained history get floored to statistics_started_at;
  // surface that effective start so identical-looking windows stay explainable.
  function usageStatisticsDataFromStart(payload) {
    const range = payload?.range || {};
    const name = String(range.name || "");
    const start = Number(range.start || 0);
    const end = Number(range.end || 0);
    if (!start) return 0;
    const spans = { "24h": 86400, "7d": 604800, "30d": 2592000, "90d": 7776000, "1y": 31536000 };
    if (name === "all") return start;
    return spans[name] && end && start > end - spans[name] ? start : 0;
  }

  function usageStatisticsShortDate(ts) {
    const n = Number(ts || 0);
    if (!n) return "-";
    const locale = getLang() === "zh" ? "zh-CN" : "en-US";
    return new Date(n * 1000).toLocaleDateString(locale, { month: "short", day: "numeric" });
  }

  function renderUsageStatisticsMeta() {
    const payload = usageStatisticsMetaPayload();
    const target = el("usageStatisticsMeta");
    if (!target) return;
    const startedAt = Number(payload.statistics_started_at || 0);
    const dataFrom = usageStatisticsDataFromStart(payload);
    const timezone = payload.reporting_timezone || payload.range?.timezone || "";
    const complete = !payload.partial;
    const tip = [(startedAt || dataFrom) ? t("usage_stats.since", { date: fmtDate(startedAt || dataFrom) }) : t("usage_stats.awaiting_data"), timezone]
      .filter(Boolean)
      .join(" · ");
    // 有效数据窗口只保留在 tooltip（tip 已含统计起始时间 + 时区）与图表副标题里：
    // 内联「· 自 9月7日」会把 chip 撑宽 ~62px，在 ~1400px 窗口下把工具条顶成两行。
    updateDOM(target, `
      <span class="usage-statistics-completeness ${complete ? "is-complete" : "is-partial"}" data-tip="${escapeHtml(tip)}"><i aria-hidden="true"></i>${escapeHtml(complete ? t("usage_stats.synced") : t("usage_stats.partial"))}</span>
    `);
  }

  function usageStatisticsCostStatus(summary) {
    const statuses = summary?.cost?.statuses || {};
    const pending = Number(statuses.pending || 0);
    const unpriced = Number(statuses.unpriced || 0);
    if (pending) return { tone: "warning", icon: "clock", label: t("usage_stats.cost_pending", { count: fmtInt(pending) }) };
    if (unpriced) return { tone: "danger", icon: "alert", label: t("usage_stats.cost_unpriced", { count: fmtInt(unpriced) }) };
    const estimated = Number(statuses.estimated || 0);
    if (estimated) return { tone: "info", icon: "info", label: t("usage_stats.cost_estimated", { count: fmtInt(estimated) }) };
    return { tone: "success", icon: "check", label: t("usage_stats.cost_priced") };
  }

  function usageMiniCard(icon, label, value, tone, text) {
    return `
      <article class="usage-mini-card tone-${escapeHtml(tone)}">
        <span class="usage-mini-icon">${iconSvg(icon)}</span>
        <span class="usage-mini-copy"><small>${escapeHtml(label)}</small><strong>${escapeHtml(text)}</strong></span>
      </article>
    `;
  }

  function usageStatisticsDensePoints(payload) {
    const rawPoints = Array.isArray(payload?.points) ? payload.points : [];
    if (!rawPoints.length) return [];
    const sorted = rawPoints.slice().sort((a, b) => Number(a.start || 0) - Number(b.start || 0));
    const step = Math.max(60, Number(payload?.bucket_s || (payload?.resolution === "hour" ? 3600 : 86400)));
    const firstStart = Number(sorted[0].start || 0);
    const lastStart = Number(sorted[sorted.length - 1].start || firstStart);
    if (!Number.isFinite(firstStart) || firstStart <= 0) return sorted;
    const alignOffset = ((firstStart % step) + step) % step;
    const alignFloor = (ts) => Math.floor((ts - alignOffset) / step) * step + alignOffset;
    const rangeStartRaw = Number(payload?.range?.start || 0);
    const rangeEndRaw = Number(payload?.range?.end || 0);
    const statsStartRaw = Number(payload?.statistics_started_at || 0);
    const isHour = payload?.resolution === "hour" || step <= 3600;
    let effectiveStart = rangeStartRaw > 0 ? rangeStartRaw : firstStart;
    if (!isHour && statsStartRaw > 0 && effectiveStart < statsStartRaw) {
      effectiveStart = statsStartRaw;
    }
    const gridStart = Math.min(firstStart, alignFloor(effectiveStart));
    const gridEnd = Math.max(lastStart, rangeEndRaw > 0 ? alignFloor(rangeEndRaw) : lastStart);
    const count = Math.floor((gridEnd - gridStart) / step) + 1;
    const emptyPoint = (ts) => ({
      start: ts,
      requests: 0,
      success: 0,
      failed: 0,
      recovered: 0,
      usage: {},
      cost: {},
      latency: {},
    });
    if (count >= 2 && count <= 200) {
      const byStart = new Map();
      sorted.forEach((pt) => byStart.set(alignFloor(Number(pt.start || 0)), pt));
      const dense = [];
      for (let i = 0; i < count; i += 1) {
        const ts = gridStart + i * step;
        dense.push(byStart.get(ts) || emptyPoint(ts));
      }
      return dense;
    }
    if (sorted.length === 1) {
      return [emptyPoint(firstStart - step), sorted[0], emptyPoint(firstStart + step)];
    }
    return sorted;
  }

  function kettuMiniSparklineSvg(values) {
    const clean = (Array.isArray(values) ? values : []).map((v) => Math.max(0, Number(v || 0)));
    if (!clean.length || !clean.some((v) => v > 0)) return "";
    // Normalize to 12..14 crisp slim bars so sparse windows (e.g. 24h with 1 active hour) never render as a solid block.
    const minBars = 12;
    const maxBars = 14;
    let bars = clean;
    if (clean.length > maxBars) {
      bars = [];
      for (let i = 0; i < maxBars; i += 1) {
        const s = Math.floor((i * clean.length) / maxBars);
        const e = Math.max(s + 1, Math.floor(((i + 1) * clean.length) / maxBars));
        let sum = 0;
        for (let j = s; j < e; j += 1) sum += clean[j];
        bars.push(sum / (e - s));
      }
    } else if (clean.length < minBars) {
      bars = Array.from({ length: minBars - clean.length }, () => 0).concat(clean);
    }
    const maxV = Math.max(1e-9, ...bars);
    const w = 78;
    const h = 28;
    const gap = 2;
    const bw = Math.min(5, Math.max(2.5, (w - gap * (bars.length - 1)) / bars.length));
    const totalW = bars.length * bw + (bars.length - 1) * gap;
    const offsetX = Math.max(0, w - totalW);
    let lastActiveIdx = -1;
    for (let i = bars.length - 1; i >= 0; i -= 1) {
      if (bars[i] > 0) {
        lastActiveIdx = i;
        break;
      }
    }
    const rects = bars.map((v, idx) => {
      const bh = v > 0 ? Math.max(3, (v / maxV) * (h - 2)) : 1.5;
      const x = offsetX + idx * (bw + gap);
      const y = h - bh;
      const isLast = idx === lastActiveIdx;
      return `<rect x="${svgNum(x)}" y="${svgNum(y)}" width="${svgNum(bw)}" height="${svgNum(bh)}" rx="1.2" class="kettu-spark-bar${isLast ? " is-last" : ""}"></rect>`;
    }).join("");
    return `<svg class="kettu-kpi-spark" viewBox="0 0 ${w} ${h}" aria-hidden="true">${rects}</svg>`;
  }

  function renderUsageStatisticsSummary() {
    const payload = state.data.usageStatistics?.summary;
    const target = el("usageStatisticsSummary");
    if (!target) return;
    if (!payload) {
      if (!state.usageStatisticsLoading) updateDOM(target, `<div class="empty pad">${escapeHtml(t("usage_stats.empty"))}</div>`);
      return;
    }
    const summary = payload.summary || {};
    const usage = usageFrom(summary.usage || {});
    const total = Math.max(1, Number(usage.total_tokens || 0));
    const cost = summary.cost || {};
    const statuses = cost.statuses || {};
    const costStatus = usageStatisticsCostStatus(summary);
    const requestCount = Number(summary.requests || 0);
    const successCount = Number(summary.success || 0);
    const failedCount = Number(summary.failed || 0);
    const successRate = Math.max(0, Math.min(1, Number(summary.success_rate || 0)));
    const cacheRate = Math.max(0, Math.min(1, Number(summary.cache_rate || 0)));
    const tokensKnown = Number(usage.total_tokens || 0) > 0;
    const tokenShare = (value) => `${svgNum((Math.max(0, Number(value || 0)) / total) * 100)}%`;
    const knownUsd = Number(cost.known_usd || 0);
    const avgPerM = tokensKnown ? Math.round((knownUsd / Number(usage.total_tokens)) * 1e6 * 100) / 100 : 0;
    const avgTokensPerReq = requestCount > 0 && tokensKnown ? Math.round(Number(usage.total_tokens) / requestCount) : 0;
    const rangeTag = usageStatisticsRangeLabel(payload.range?.name || state.usageStatisticsRange);
    const tsPoints = usageStatisticsDensePoints(state.data.usageStatistics?.timeseries);
    const sparkTokens = kettuMiniSparklineSvg(tsPoints.map((p) => Number(p.usage?.total_tokens || 0)));
    const sparkReqs = kettuMiniSparklineSvg(tsPoints.map((p) => Number(p.requests || 0)));
    const sparkCost = kettuMiniSparklineSvg(tsPoints.map((p) => Number(p.cost?.known_usd || 0)));
    updateDOM(target, `
      <div class="usage-hero-grid is-kettu-4">
        <article class="usage-hero-card tone-tokens">
          <div class="usage-hero-head"><span class="usage-hero-label">${iconSvg("layers")}${escapeHtml(t("usage_stats.hero_tokens"))}</span><span class="usage-hero-scope">${escapeHtml(rangeTag)}</span></div>
          <div class="usage-hero-value"><strong>${escapeHtml(tokensKnown ? fmtTokenCount(usage.total_tokens) : "—")}</strong>${sparkTokens || `<span class="usage-hero-exact">${escapeHtml(tokensKnown ? fmtInt(usage.total_tokens) : "")}</span>`}</div>
          <div class="usage-hero-foot"><span>${escapeHtml(t("usage_stats.input_share", { pct: fmtPct(usage.uncached_input_tokens / total) }))}</span><span>${escapeHtml(t("usage_stats.output_share", { pct: fmtPct(usage.output_tokens / total) }))}</span></div>
        </article>
        <article class="usage-hero-card tone-requests">
          <div class="usage-hero-head"><span class="usage-hero-label">${iconSvg("arrow-right-left")}${escapeHtml(t("usage_stats.hero_requests"))}</span><span class="usage-hero-rate">${escapeHtml(fmtPct(successRate))}</span></div>
          <div class="usage-hero-value"><strong>${escapeHtml(fmtInt(requestCount))}</strong>${sparkReqs || `<span class="usage-hero-sub">${escapeHtml(avgTokensPerReq > 0 ? `${fmtTokenCount(avgTokensPerReq)}/req` : "")}</span>`}</div>
          <div class="usage-hero-foot"><span class="tone-success-text">${escapeHtml(t("usage_stats.hero_success_count", { n: fmtInt(successCount) }))}</span><span class="${avgTokensPerReq > 0 ? "" : (failedCount > 0 ? "tone-warning-text" : "")}">${escapeHtml(avgTokensPerReq > 0 ? `${fmtTokenCount(avgTokensPerReq)}/req` : t("usage_stats.hero_failed_count", { n: fmtInt(failedCount) }))}</span></div>
        </article>
        <article class="usage-hero-card tone-cost">
          <div class="usage-hero-head"><span class="usage-hero-label">${iconSvg("dollar")}${escapeHtml(t("usage_stats.hero_cost"))}</span><span class="usage-hero-cost-status tone-${escapeHtml(costStatus.tone)}">${iconSvg(costStatus.icon)}${escapeHtml(costStatus.label)}</span></div>
          <div class="usage-hero-value"><strong>${escapeHtml(fmtCost3(knownUsd))}</strong>${sparkCost || `<span class="usage-hero-sub">USD</span>`}</div>
          <div class="usage-hero-foot"><span>${escapeHtml(t("usage_stats.cost_counts", { priced: fmtInt(Number(statuses.priced || 0)), estimated: fmtInt(Number(statuses.estimated || 0)) }))}</span><span>${escapeHtml(t("usage_stats.avg_per_1m", { cost: fmtCost(avgPerM) }))}</span></div>
        </article>
        <article class="usage-hero-card tone-cache">
          <div class="usage-hero-head"><span class="usage-hero-label">${iconSvg("zap")}${escapeHtml(t("model_usage.cache_rate"))}</span><span class="usage-hero-scope">${escapeHtml(t("usage_stats.upstream_consumption"))}</span></div>
          <div class="usage-hero-value is-cache-row"><strong>${escapeHtml(fmtPct(cacheRate))}</strong><div class="usage-hero-bar is-inline" role="img" aria-label="${escapeHtml(`${t("tokens.uncached")} ${fmtTokenCount(usage.uncached_input_tokens)} · ${t("tokens.cached")} ${fmtTokenCount(usage.cached_input_tokens)} · ${t("tokens.output")} ${fmtTokenCount(usage.output_tokens)}`)}"><i class="seg-input" style="width:${tokenShare(usage.uncached_input_tokens)}"></i><i class="seg-cache" style="width:${tokenShare(usage.cached_input_tokens)}"></i><i class="seg-write" style="width:${tokenShare(usage.cache_write_tokens)}"></i><i class="seg-output" style="width:${tokenShare(usage.output_tokens)}"></i></div></div>
          <div class="usage-hero-foot"><span class="tone-success-text">${escapeHtml(`${t("tokens.cached")} ${fmtTokenCount(usage.cached_input_tokens)}`)}</span><span>${escapeHtml(`${t("tokens.cache_write")} ${fmtTokenCount(usage.cache_write_tokens)}`)}</span></div>
        </article>
      </div>
    `);
  }

  function usageStatisticsRangeLabel(range) {
    const labels = {
      today: t("usage_stats.today"),
      "24h": "24h",
      "7d": "7d",
      "30d": "30d",
      "90d": "90d",
      "1y": t("usage_stats.one_year"),
      all: t("req.all"),
      custom: t("usage_stats.custom"),
    };
    return labels[range] || range || "-";
  }

  function usageStatisticsMetricSeries(metric) {
    const configs = {
      tokens: [
        { key: "uncached", label: t("tokens.uncached"), color: "#2f7df4", value: (point) => Number(point.usage?.uncached_input_tokens || 0) },
        { key: "cached", label: t("tokens.cached"), color: "#12a36b", value: (point) => Number(point.usage?.cached_input_tokens || 0) },
        { key: "write", label: t("tokens.cache_write"), color: "#e89420", value: (point) => Number(point.usage?.cache_write_tokens || 0) },
        { key: "output", label: t("tokens.output"), color: "#8157d9", value: (point) => Number(point.usage?.output_tokens || 0) },
      ],
      cost: [
        { key: "priced", label: t("cost.priced"), color: "#12a36b", value: (point) => Number(point.cost?.priced_usd || 0) },
        { key: "estimated", label: t("cost.estimated"), color: "#e89420", value: (point) => Number(point.cost?.estimated_usd || 0) },
        { key: "legacy", label: t("cost.legacy"), color: "#718096", value: (point) => Number(point.cost?.legacy_usd || 0) },
      ],
      requests: [
        { key: "success", label: t("usage_stats.success"), color: "#12a36b", value: (point) => Number(point.success || 0) },
        { key: "failed", label: t("usage_stats.failed_requests"), color: "#e34b59", value: (point) => Number(point.failed || 0) },
        { key: "recovered", label: t("usage_stats.recovered"), color: "#e89420", value: (point) => Number(point.recovered || 0) },
      ],
      latency: [
        { key: "first", label: t("usage_stats.first_event"), color: "#2f7df4", value: (point) => Number(point.latency?.avg_first_event_ms || 0) },
        { key: "duration", label: t("usage_stats.total_duration"), color: "#8157d9", value: (point) => Number(point.latency?.avg_duration_ms || 0) },
      ],
    };
    return configs[metric] || configs.tokens;
  }

  function formatUsageStatisticsMetric(metric, value) {
    if (metric === "cost") return fmtCost(value);
    if (metric === "latency") return fmtCompactMs(value);
    if (metric === "tokens") return fmtTokenCount(value);
    return fmtInt(value);
  }

  function usageStatisticsAxisDate(timestamp, resolution) {
    const value = new Date(Number(timestamp || 0) * 1000);
    if (!Number.isFinite(value.getTime())) return "-";
    const locale = getLang() === "zh" ? "zh-CN" : "en-US";
    return value.toLocaleString(locale, resolution === "hour"
      ? { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }
      : { year: "2-digit", month: "2-digit", day: "2-digit" });
  }

  function renderUsageStatisticsChart() {
    const payload = state.data.usageStatistics?.timeseries;
    const target = el("usageStatisticsChart");
    if (!target) return;
    if (!payload) {
      if (!state.usageStatisticsLoading) updateDOM(target, `<div class="empty pad">${escapeHtml(t("usage_stats.empty_series"))}</div>`);
      return;
    }
    const rawPoints = Array.isArray(payload.points) ? payload.points : [];
    const points = usageStatisticsDensePoints(payload);
    const metric = payload.metric || state.usageStatisticsMetric || "tokens";
    target.setAttribute("data-rendered-metric", metric);
    const series = usageStatisticsMetricSeries(metric).map((definition) => ({
      ...definition,
      values: points.map((point) => Math.max(0, definition.value(point))),
    })).filter((definition) => definition.values.some((value) => value > 0));
    const subtitle = el("usageStatisticsChartSubtitle");
    if (subtitle) {
      const dataFrom = usageStatisticsDataFromStart(payload);
      subtitle.textContent = t("usage_stats.chart_context", {
        range: usageStatisticsRangeLabel(payload.range?.name || state.usageStatisticsRange)
          + (dataFrom ? ` · ${t("usage_stats.data_from", { date: usageStatisticsShortDate(dataFrom) })}` : ""),
        resolution: payload.resolution === "hour" ? t("usage_stats.hourly") : t("usage_stats.daily"),
        count: fmtInt(rawPoints.length),
      });
    }
    if (!points.length || !series.some((definition) => definition.values.some((value) => value > 0))) {
      updateDOM(target, `<div class="usage-statistics-empty-state">${iconSvg("activity")}<span><strong>${escapeHtml(t("usage_stats.no_series_title"))}</strong><small>${escapeHtml(t("usage_stats.no_series_hint"))}</small></span></div>`);
      return;
    }
    const width = Math.max(640, Math.min(2600, Math.round(target.clientWidth || 1000)));
    const height = 296;
    const pad = { top: 26, right: 24, bottom: 38, left: 56 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;
    const maxValue = niceChartMax(Math.max(1, ...series.flatMap((definition) => definition.values)));
    const xFor = (index) => pad.left + (points.length > 1 ? (index / (points.length - 1)) * plotW : plotW / 2);
    const yFor = (value) => pad.top + plotH - (Math.max(0, value) / maxValue) * plotH;
    const seriesGeometry = series.map((definition, seriesIndex) => {
      const linePoints = definition.values.map((value, index) => ({ x: xFor(index), y: yFor(value) }));
      const path = smoothSvgPath(linePoints, pad.top, pad.top + plotH);
          const gradientId = `usage-statistics-fill-${seriesIndex}`;
          const area = path
            ? `${path} L ${svgNum(linePoints[linePoints.length - 1].x)} ${svgNum(pad.top + plotH)} L ${svgNum(linePoints[0].x)} ${svgNum(pad.top + plotH)} Z`
            : "";
          return { definition, linePoints, path, gradientId, area };
        });
        // Paint every series area first, then lines/dots, so multi-series fills never cover stroke markers.
        const gradientDefs = seriesGeometry.map(({ definition, gradientId }) => (
          `<linearGradient id="${gradientId}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${definition.color}" stop-opacity=".14"></stop><stop offset="1" stop-color="${definition.color}" stop-opacity="0"></stop></linearGradient>`
        )).join("");
        const seriesAreas = seriesGeometry.map(({ area, gradientId }) => (
          area ? `<path class="usage-statistics-area" d="${area}" fill="url(#${gradientId})"></path>` : ""
        )).join("");
        const seriesLines = seriesGeometry.map(({ definition, path }) => (
          `<path class="usage-statistics-line" d="${path}" style="--series-color:${definition.color}"></path>`
        )).join("");
        const grid = [0, 0.25, 0.5, 0.75, 1].map((ratio) => {
          const y = pad.top + plotH - ratio * plotH;
          return `<line x1="${pad.left}" y1="${svgNum(y)}" x2="${width - pad.right}" y2="${svgNum(y)}"></line><text x="${pad.left - 12}" y="${svgNum(y + 3)}" text-anchor="end">${escapeHtml(formatUsageStatisticsMetric(metric, maxValue * ratio))}</text>`;
        }).join("");
        const rawLabelCandidates = Array.from(new Set([0, ...Array.from({ length: 5 }, (_, index) => Math.round(((index + 1) / 6) * (points.length - 1))), points.length - 1])).filter((index) => index >= 0 && index < points.length);
        const labelIndexes = [];
        const minLabelGapPx = 92;
        rawLabelCandidates.forEach((idx, pos) => {
          const x = xFor(idx);
          if (!labelIndexes.length) {
            labelIndexes.push(idx);
            return;
          }
          const prevX = xFor(labelIndexes[labelIndexes.length - 1]);
          const isLast = pos === rawLabelCandidates.length - 1;
          if (x - prevX >= minLabelGapPx) {
            labelIndexes.push(idx);
          } else if (isLast && labelIndexes.length > 1) {
            labelIndexes[labelIndexes.length - 1] = idx;
          }
        });
        const xLabels = labelIndexes.map((index) => `<text x="${svgNum(xFor(index))}" y="${height - 12}" text-anchor="middle">${escapeHtml(usageStatisticsAxisDate(points[index].start, payload.resolution))}</text>`).join("");
        const slot = Math.max(3, plotW / Math.max(1, points.length));
        const inspection = points.map((point, index) => {
          const details = series.map((definition) => `${definition.label}: ${formatUsageStatisticsMetric(metric, definition.values[index])}`).join(" · ");
          const label = `${fmtDate(point.start)} · ${details}`;
          return `<rect class="usage-statistics-inspection" x="${svgNum(xFor(index) - slot / 2)}" y="${pad.top}" width="${svgNum(slot)}" height="${plotH}" tabindex="0" role="img" aria-label="${escapeHtml(label)}" data-tip="${escapeHtml(label)}"></rect>`;
        }).join("");
        const bucketTotals = points.map((_, index) => (
          metric === "latency"
            ? Math.max(...series.map((d) => d.values[index] || 0))
            : series.reduce((acc, d) => acc + (d.values[index] || 0), 0)
        ));
        const activeBuckets = bucketTotals.filter((v) => v > 0);
        const avgBucket = activeBuckets.length ? activeBuckets.reduce((a, b) => a + b, 0) / activeBuckets.length : 0;
        let peakIndex = 0;
        let peakSeriesVal = 0;
        for (let i = 0; i < bucketTotals.length; i += 1) {
          if (bucketTotals[i] > bucketTotals[peakIndex]) peakIndex = i;
        }
        const peakSeriesYVal = Math.max(...series.map((d) => d.values[peakIndex] || 0));
        peakSeriesVal = bucketTotals[peakIndex] || 0;
        const peakCallout = peakSeriesVal > 0 && points[peakIndex]
          ? `<text class="usage-statistics-peak-label" x="${svgNum(Math.max(pad.left + 28, Math.min(width - pad.right - 28, xFor(peakIndex))))}" y="${svgNum(Math.max(14, yFor(peakSeriesYVal) - 8))}" text-anchor="middle">${escapeHtml(formatUsageStatisticsMetric(metric, peakSeriesVal))}</text>`
          : "";
        const avgLineY = activeBuckets.length >= 2 && avgBucket > 0 && avgBucket <= maxValue ? yFor(avgBucket) : null;
        const avgReferenceLine = avgLineY !== null
          ? `<line class="usage-statistics-avg-line" x1="${pad.left}" y1="${svgNum(avgLineY)}" x2="${width - pad.right}" y2="${svgNum(avgLineY)}"></line>`
          : "";
        const seriesDots = activeBuckets.length <= 4
          ? seriesGeometry.map(({ definition, linePoints }) => (
              linePoints.map((pt, idx) => (
                definition.values[idx] > 0
                  ? `<circle cx="${svgNum(pt.x)}" cy="${svgNum(pt.y)}" r="3.5" fill="#ffffff" stroke="${definition.color}" stroke-width="2"></circle>`
                  : ""
              )).join("")
            )).join("")
          : "";
        const isZh = getLang() === "zh";
        const peakLabel = points[peakIndex]
          ? `${isZh ? "最忙" : "Peak"} ${usageStatisticsAxisDate(points[peakIndex].start, payload.resolution)} · ${formatUsageStatisticsMetric(metric, bucketTotals[peakIndex])}`
          : "";
        const avgLabel = activeBuckets.length >= 2 && avgBucket > 0
          ? `${isZh ? "均值" : "Avg"} ${formatUsageStatisticsMetric(metric, avgBucket)}`
          : "";
        const activeCountLabel = isZh
          ? `${points.length} 个区间中有 ${activeBuckets.length} 个有数据`
          : `${activeBuckets.length} / ${points.length} active buckets`;
        updateDOM(target, `
          <div class="usage-statistics-legend">${series.map((definition) => `<span><i style="--series-color:${definition.color}"></i>${escapeHtml(definition.label)}</span>`).join("")}${avgLineY !== null ? `<span class="usage-statistics-legend-avg"><i></i>${escapeHtml(isZh ? "均值" : "Average")}</span>` : ""}</div>
          <div class="usage-statistics-chart-canvas">
            <svg viewBox="0 0 ${width} ${height}" role="img" aria-label="${escapeHtml(t("usage_stats.chart_aria", { metric: metric }))}">
              <defs>${gradientDefs}</defs>
              <g class="usage-statistics-grid">${grid}</g>
              <g class="usage-statistics-x-axis">${xLabels}</g>
              <g>${seriesAreas}</g>
              ${avgReferenceLine}
              <g>${seriesLines}</g>
              ${seriesDots ? `<g>${seriesDots}</g>` : ""}
              ${peakCallout}
              <g>${inspection}</g>
            </svg>
          </div>
          <div class="usage-statistics-chart-footer">
            ${peakLabel ? `<span><strong>${escapeHtml(peakLabel)}</strong></span>` : ""}
            <span>${escapeHtml(activeCountLabel)}</span>
            ${avgLabel ? `<span>${escapeHtml(avgLabel)}</span>` : ""}
          </div>
        `);
      }

  function usageStatisticsBreakdownMetric(item) {
    const sort = state.usageStatisticsBreakdownSort || "tokens";
    if (sort === "cost") return Number(item.cost?.known_usd || 0);
    if (sort === "requests") return Number(item.requests || 0);
    if (sort === "latency") return Number(item.latency?.avg_duration_ms || 0);
    return Number(item.usage?.total_tokens || 0);
  }

  function usageStatisticsBreakdownMetricText(item) {
    const sort = state.usageStatisticsBreakdownSort || "tokens";
    return formatUsageStatisticsMetric(sort === "requests" ? "requests" : sort, usageStatisticsBreakdownMetric(item));
  }

  function usageStatisticsBreakdownPagination(payload) {
    const total = Math.max(0, Number(payload?.total || 0));
    const limit = Math.max(1, Number(payload?.limit || USAGE_STATISTICS_BREAKDOWN_PAGE_SIZE));
    const pages = Math.max(1, Math.ceil(total / limit));
    const page = Math.min(pages, Math.max(1, Number(state.usageStatisticsBreakdownPage || 0) + 1));
    if (pages <= 1) return "";
    return `<div class="usage-statistics-breakdown-pagination"><span>${escapeHtml(t("usage_stats.page_of", { page: fmtInt(page), total: fmtInt(pages) }))}</span><span><button class="icon-button" type="button" data-usage-statistics-breakdown-page="${page - 2}" aria-label="${escapeHtml(t("req.previous_page"))}" ${page <= 1 ? "disabled" : ""}>${iconSvg("chevron-left")}</button><button class="icon-button" type="button" data-usage-statistics-breakdown-page="${page}" aria-label="${escapeHtml(t("req.next_page"))}" ${page >= pages ? "disabled" : ""}>${iconSvg("chevron-right")}</button></span></div>`;
  }

  function bindUsageStatisticsBreakdownPagination(target) {
    target?.querySelectorAll("[data-usage-statistics-breakdown-page]").forEach((button) => {
      button.addEventListener("click", () => {
        if (button.disabled) return;
        state.usageStatisticsBreakdownPage = Math.max(0, Number(button.dataset.usageStatisticsBreakdownPage || 0));
        loadUsageStatistics({ force: true, parts: ["breakdown"] });
      });
    });
  }

  const KETTU_DONUT_PALETTE = ["#3b82f6", "#8b5cf6", "#10b981", "#f59e0b", "#ec4899", "#94a3b8"];

  function renderUsageStatisticsBreakdown() {
    const payload = state.data.usageStatistics?.breakdown;
    const target = el("usageStatisticsBreakdown");
    if (!target) return;
    if (!payload) {
      if (!state.usageStatisticsLoading) updateDOM(target, `<div class="empty pad">${escapeHtml(t("usage_stats.empty_breakdown"))}</div>`);
      return;
    }
    const items = Array.isArray(payload.items) ? payload.items : [];
    const group = payload.group_by || state.usageStatisticsBreakdown || "model";
    const maxValue = Math.max(1, ...items.map(usageStatisticsBreakdownMetric));
    const subtitle = el("usageStatisticsBreakdownSubtitle");
    if (subtitle) subtitle.textContent = group === "provider" ? t("usage_stats.provider_semantics") : t("usage_stats.model_semantics");
    if (!items.length) {
      updateDOM(target, `<div class="usage-statistics-empty-state">${iconSvg(group === "provider" ? "server" : "boxes")}<span><strong>${escapeHtml(t("usage_stats.no_breakdown_title"))}</strong><small>${escapeHtml(t("usage_stats.no_breakdown_hint"))}</small></span></div>`);
      return;
    }
    const summaryData = state.data.usageStatistics?.summary?.summary || {};
    const sort = state.usageStatisticsBreakdownSort || "tokens";
    const visibleSum = items.reduce((acc, item) => acc + Math.max(0, usageStatisticsBreakdownMetric(item)), 0);
    const grandTotal = sort === "cost"
      ? Math.max(visibleSum, Number(summaryData.cost?.known_usd || 0))
      : sort === "requests"
        ? Math.max(visibleSum, Number(summaryData.requests || 0))
        : sort === "latency"
          ? visibleSum
          : Math.max(visibleSum, Number(summaryData.usage?.total_tokens || 0));
    const donutDenom = Math.max(1e-9, grandTotal || visibleSum || 1);
    const r = 38;
    const circumference = 2 * Math.PI * r;
    let offsetAcc = 0;
    const donutSegments = items.map((item, idx) => {
      const val = Math.max(0, usageStatisticsBreakdownMetric(item));
      const frac = Math.max(0, Math.min(1, val / donutDenom));
      const dash = frac * circumference;
      const seg = `<circle class="kettu-donut-seg" cx="56" cy="56" r="${r}" stroke="${KETTU_DONUT_PALETTE[idx % KETTU_DONUT_PALETTE.length]}" stroke-dasharray="${svgNum(Math.max(0, dash - 1.2))} ${svgNum(circumference)}" stroke-dashoffset="${svgNum(-offsetAcc)}"></circle>`;
      offsetAcc += dash;
      return seg;
    });
    const remainderFrac = Math.max(0, 1 - offsetAcc / circumference);
    if (remainderFrac > 0.01) {
      donutSegments.push(`<circle class="kettu-donut-seg is-rest" cx="56" cy="56" r="${r}" stroke="#d4d4d8" stroke-dasharray="${svgNum(Math.max(0, remainderFrac * circumference - 1.2))} ${svgNum(circumference)}" stroke-dashoffset="${svgNum(-offsetAcc)}"></circle>`);
    }
    const totalCount = Math.max(items.length, Number(payload.total || items.length));
    const isZh = getLang() === "zh";
    const totalHeadline = formatUsageStatisticsMetric(sort === "requests" ? "requests" : sort, grandTotal);
    const totalSub = group === "provider"
      ? (isZh ? `${fmtInt(totalCount)} 个供应商` : `${fmtInt(totalCount)} providers`)
      : (isZh ? `${fmtInt(totalCount)} 个模型` : `${fmtInt(totalCount)} models`);
    const totalCostNote = Number(summaryData.cost?.known_usd || 0) > 0
      ? `${isZh ? "估算费用" : "Est. cost"} ${fmtCost3(summaryData.cost.known_usd)}`
      : "";
    const colName = group === "provider" ? (isZh ? "供应商" : "Provider") : (isZh ? "模型" : "Model");
    const colMetric = sort === "cost"
      ? (isZh ? "费用" : "Cost")
      : sort === "requests"
        ? (isZh ? "请求数" : "Requests")
        : sort === "latency"
          ? (isZh ? "耗时" : "Latency")
          : "Token";
    const colCost = isZh ? "费用" : "Cost";
    const colShare = isZh ? "占比" : "Share";
    updateDOM(target, `
      <div class="kettu-breakdown-donut-head">
        <svg class="kettu-donut-svg" viewBox="0 0 112 112" role="img" aria-label="${escapeHtml(`${totalHeadline} · ${totalSub}`)}">
          <circle class="kettu-donut-track" cx="56" cy="56" r="${r}"></circle>
          ${donutSegments.join("")}
        </svg>
        <div class="kettu-breakdown-donut-meta">
          <strong>${escapeHtml(totalHeadline)}</strong>
          <span>${escapeHtml(totalSub)}</span>
          ${totalCostNote ? `<small>${escapeHtml(totalCostNote)}</small>` : ""}
        </div>
      </div>
      <div class="kettu-breakdown-col-head" aria-hidden="true">
        <span></span>
        <span>${escapeHtml(colName)}</span>
        <span class="is-num">${escapeHtml(colMetric)}</span>
        <span class="is-num">${escapeHtml(colCost)}</span>
        <span class="is-num">${escapeHtml(colShare)}</span>
      </div>
      <div class="usage-statistics-breakdown-list">
        ${items.map((item, index) => {
          const dimension = item.dimension || "-";
          const metricValue = usageStatisticsBreakdownMetric(item);
          const sharePct = grandTotal > 0 ? Math.round((metricValue / grandTotal) * 100) : 0;
          const dotColor = KETTU_DONUT_PALETTE[index % KETTU_DONUT_PALETTE.length];
          const brand = group === "provider"
            ? providerBrandIconMarkup(dimension, iconSvg("server"))
            : modelBrandIconMarkup(dimension, iconSvg("boxes"));
          const tipDetail = `${dimension} · ${t("usage_stats.requests_and_success", { requests: fmtInt(item.requests || 0), rate: fmtPct(item.success_rate || 0) })}`;
          return `<article class="usage-statistics-breakdown-row" data-tip="${escapeHtml(tipDetail)}">
            <span class="usage-statistics-rank"><i class="kettu-breakdown-swatch" style="background:${dotColor}"></i></span>
            <span class="usage-statistics-breakdown-identity">${brand}<span><strong>${escapeHtml(dimension)}</strong></span></span>
            <span class="usage-statistics-breakdown-result"><strong>${escapeHtml(usageStatisticsBreakdownMetricText(item))}</strong></span>
            <span class="usage-statistics-breakdown-cost"><strong>${escapeHtml(fmtCost3(item.cost?.known_usd || 0))}</strong></span>
            <span class="usage-statistics-breakdown-share">${escapeHtml(`${sharePct}%`)}</span>
          </article>`;
        }).join("")}
      </div>
      ${usageStatisticsBreakdownPagination(payload)}
    `);
    bindUsageStatisticsBreakdownPagination(target);
  }

  function renderUsageStatisticsActivity() {
    const target = el("usageStatisticsActivityRow");
    if (!target) return;
    const tsPayload = state.data.usageStatistics?.timeseries;
    const points = Array.isArray(tsPayload?.points) ? tsPayload.points : [];
    const metric = tsPayload?.metric || state.usageStatisticsMetric || "tokens";
    const isZh = getLang() === "zh";
    if (!points.length) {
      updateDOM(target, "");
      return;
    }

    const pointMetricValue = (pt) => {
      if (metric === "cost") return Number(pt.cost?.known_usd || 0);
      if (metric === "requests") return Number(pt.requests || 0);
      if (metric === "latency") return Number(pt.latency?.avg_first_event_ms || pt.latency?.avg_duration_ms || 0);
      return Number(pt.usage?.total_tokens || 0);
    };

    const dayKeyOf = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const byDay = new Map();
    const weekdayTotals = [0, 0, 0, 0, 0, 0, 0]; // 0=Mon .. 6=Sun
    const hourTotals = Array.from({ length: 24 }, () => 0);

    points.forEach((pt) => {
      const d = new Date(Number(pt.start || 0) * 1000);
      if (!Number.isFinite(d.getTime())) return;
      const val = Math.max(0, pointMetricValue(pt));
      const dk = dayKeyOf(d);
      const prev = byDay.get(dk) || { value: 0, tokens: 0, requests: 0, cost: 0, date: d };
      prev.value += val;
      prev.tokens += Number(pt.usage?.total_tokens || 0);
      prev.requests += Number(pt.requests || 0);
      prev.cost += Number(pt.cost?.known_usd || 0);
      byDay.set(dk, prev);
      const monIdx = (d.getDay() + 6) % 7;
      weekdayTotals[monIdx] += val;
      hourTotals[d.getHours()] += val;
    });

    // Build Kettu 36-week (~8.5 month) calendar grid ending this week so cells stay crisp and readable
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const todayKey = dayKeyOf(today);
    const todayMonIdx = (today.getDay() + 6) % 7;
    const totalWeeks = 36;
    const gridEnd = new Date(today);
    gridEnd.setDate(today.getDate() + (6 - todayMonIdx));
    const gridStart = new Date(gridEnd);
    gridStart.setDate(gridEnd.getDate() - (totalWeeks * 7 - 1));

    const activeDayVals = Array.from(byDay.values()).map((x) => x.value).filter((v) => v > 0);
    const maxDayVal = Math.max(1e-9, ...activeDayVals);
    const levelFor = (v) => {
      if (v <= 0) return 0;
      const ratio = v / maxDayVal;
      if (ratio >= 0.72) return 4;
      if (ratio >= 0.42) return 3;
      if (ratio >= 0.16) return 2;
      return 1;
    };

    const monthLabels = [];
    let lastMonth = -1;
    let lastMonthWeek = -99;
    const weekCols = [];
    let activeDaysCount = 0;
    let activeTotalSum = 0;
    let longestStreak = 0;
    let currentStreak = 0;
    let runningStreak = 0;

    for (let w = 0; w < totalWeeks; w += 1) {
      const cells = [];
      for (let dow = 0; dow < 7; dow += 1) {
        const cellDate = new Date(gridStart);
        cellDate.setDate(gridStart.getDate() + w * 7 + dow);
        const key = dayKeyOf(cellDate);
        if (dow === 0 && cellDate.getMonth() !== lastMonth) {
          lastMonth = cellDate.getMonth();
          if (w - lastMonthWeek >= 3) {
            lastMonthWeek = w;
            monthLabels.push({ week: w, label: isZh ? `${lastMonth + 1}月` : cellDate.toLocaleString("en-US", { month: "short" }) });
          }
        }
        const isFuture = cellDate > today;
        const rec = byDay.get(key);
        const val = !isFuture && rec ? rec.value : 0;
        const lvl = isFuture ? -1 : levelFor(val);
        if (!isFuture) {
          if (val > 0) {
            activeDaysCount += 1;
            activeTotalSum += val;
            runningStreak += 1;
            if (runningStreak > longestStreak) longestStreak = runningStreak;
          } else {
            runningStreak = 0;
          }
          if (key === todayKey) currentStreak = runningStreak;
        }
        const tip = isFuture
          ? ""
          : val > 0
            ? `${key} · ${fmtTokenCount(rec.tokens)} tokens · ${fmtInt(rec.requests)} ${isZh ? "次请求" : "reqs"}${rec.cost > 0 ? ` · ${fmtCost3(rec.cost)}` : ""}`
            : `${key} · ${isZh ? "无用量" : "No activity"}`;
        cells.push(`<span class="kettu-hm-cell lvl-${lvl < 0 ? "future" : lvl}${key === todayKey ? " is-today" : ""}"${tip ? ` data-tip="${escapeHtml(tip)}"` : ""}></span>`);
      }
      weekCols.push(`<div class="kettu-hm-col">${cells.join("")}</div>`);
    }

    const totalDaysWindow = totalWeeks * 7 - (6 - todayMonIdx);
    const avgPerActiveDay = activeDaysCount > 0 ? activeTotalSum / activeDaysCount : 0;
    const weekdayNamesZh = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
    const weekdayNamesEn = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    const wdNames = isZh ? weekdayNamesZh : weekdayNamesEn;
    const wdSum = weekdayTotals.reduce((a, b) => a + b, 0);
    let bestWd = 0;
    let quietWd = 0;
    for (let i = 1; i < 7; i += 1) {
      if (weekdayTotals[i] > weekdayTotals[bestWd]) bestWd = i;
      if (weekdayTotals[i] < weekdayTotals[quietWd]) quietWd = i;
    }
    const bestWdPct = wdSum > 0 ? Math.round((weekdayTotals[bestWd] / wdSum) * 100) : 0;

    // Right card: Hourly distribution when resolution === "hour", else Weekday distribution
    const isHourly = tsPayload?.resolution === "hour";
    const distBins = isHourly
      ? hourTotals.map((v, h) => ({ label: h % 6 === 0 ? (isZh ? `${h}时` : `${h}h`) : "", fullLabel: isZh ? `${h}:00–${h}:59` : `${String(h).padStart(2, "0")}:00`, value: v }))
      : weekdayTotals.map((v, idx) => ({ label: wdNames[idx], fullLabel: wdNames[idx], value: v }));
    const distMax = Math.max(1e-9, ...distBins.map((b) => b.value));
    const distSum = distBins.reduce((a, b) => a + b.value, 0);
    let peakBinIdx = 0;
    let minBinIdx = 0;
    for (let i = 1; i < distBins.length; i += 1) {
      if (distBins[i].value > distBins[peakBinIdx].value) peakBinIdx = i;
      if (distBins[i].value < distBins[minBinIdx].value) minBinIdx = i;
    }
    const peakBinPct = distSum > 0 ? Math.round((distBins[peakBinIdx].value / distSum) * 100) : 0;

    const monthHeaderHtml = monthLabels.map((m) => (
      `<span style="grid-column:${m.week + 1} / span 3;grid-row:1">${escapeHtml(m.label)}</span>`
    )).join("");

    const distBarsHtml = distBins.map((bin, idx) => {
      const hPct = bin.value > 0 ? Math.max(6, Math.round((bin.value / distMax) * 100)) : 3;
      const isPeak = idx === peakBinIdx && bin.value > 0;
      const tip = `${bin.fullLabel} · ${formatUsageStatisticsMetric(metric, bin.value)}${distSum > 0 ? ` (${Math.round((bin.value / distSum) * 100)}%)` : ""}`;
      return `<div class="kettu-dist-col${isPeak ? " is-peak" : ""}" data-tip="${escapeHtml(tip)}">
        <div class="kettu-dist-bar-wrap"><span class="kettu-dist-bar" style="height:${hPct}%"></span></div>
        <span class="kettu-dist-label">${escapeHtml(bin.label)}</span>
      </div>`;
    }).join("");

    updateDOM(target, `
      <section class="kettu-activity-card">
        <div class="kettu-activity-head">
          <div class="kettu-activity-title">
            <h3>${escapeHtml(isZh ? "活动" : "Activity")}</h3>
            <span>${escapeHtml(isZh ? `近 ${totalWeeks} 周` : `Last ${totalWeeks} weeks`)}</span>
          </div>
          <div class="kettu-hm-legend" aria-hidden="true">
            <span>${escapeHtml(isZh ? "少" : "Less")}</span>
            <i class="lvl-0"></i><i class="lvl-1"></i><i class="lvl-2"></i><i class="lvl-3"></i><i class="lvl-4"></i>
            <span>${escapeHtml(isZh ? "多" : "More")}</span>
          </div>
        </div>
        <div class="kettu-hm-body">
          <div class="kettu-hm-months" style="--hm-weeks:${totalWeeks}">${monthHeaderHtml}</div>
          <div class="kettu-hm-matrix">
            <div class="kettu-hm-days" aria-hidden="true">
              <span>${escapeHtml(isZh ? "周一" : "Mon")}</span>
              <span></span>
              <span>${escapeHtml(isZh ? "周三" : "Wed")}</span>
              <span></span>
              <span>${escapeHtml(isZh ? "周五" : "Fri")}</span>
              <span></span>
              <span></span>
            </div>
            <div class="kettu-hm-grid" style="--hm-weeks:${totalWeeks}">${weekCols.join("")}</div>
          </div>
        </div>
        <div class="kettu-activity-stats">
          <div><span>${escapeHtml(isZh ? "活跃天数" : "Active days")}</span><strong>${escapeHtml(fmtInt(activeDaysCount))}<em> / ${escapeHtml(fmtInt(totalDaysWindow))}${isZh ? " 天" : "d"}</em></strong></div>
          <div><span>${escapeHtml(isZh ? "日均" : "Daily avg")}</span><strong>${escapeHtml(avgPerActiveDay > 0 ? formatUsageStatisticsMetric(metric, avgPerActiveDay) : "—")}<em>${escapeHtml(isZh ? " 按活跃天" : " active")}</em></strong></div>
          <div><span>${escapeHtml(isZh ? "当前连续" : "Current streak")}</span><strong>${escapeHtml(fmtInt(currentStreak))}${escapeHtml(isZh ? " 天" : "d")}</strong></div>
          <div><span>${escapeHtml(isZh ? "最长连续" : "Longest streak")}</span><strong>${escapeHtml(fmtInt(longestStreak))}${escapeHtml(isZh ? " 天" : "d")}</strong></div>
          <div><span>${escapeHtml(isZh ? "最活跃星期几" : "Most active day")}</span><strong>${escapeHtml(wdSum > 0 ? `${wdNames[bestWd]} ${bestWdPct}%` : "—")}</strong></div>
        </div>
      </section>
      <section class="kettu-dist-card">
        <div class="kettu-activity-head">
          <div class="kettu-activity-title">
            <h3>${escapeHtml(isHourly ? (isZh ? "按小时分布" : "Hourly distribution") : (isZh ? "按星期分布" : "Weekday distribution"))}</h3>
            <span>${escapeHtml(usageStatisticsRangeLabel(tsPayload?.range?.name || state.usageStatisticsRange))}</span>
          </div>
        </div>
        <div class="kettu-dist-chart${isHourly ? " is-hourly" : ""}">${distBarsHtml}</div>
        <div class="kettu-dist-footer">
          <span>${escapeHtml(isZh ? "最忙" : "Peak")} <strong>${escapeHtml(distBins[peakBinIdx]?.fullLabel || "-")}</strong>${peakBinPct > 0 ? ` · ${peakBinPct}%` : ""}</span>
          <span>${escapeHtml(isZh ? "最闲" : "Quiet")} <strong>${escapeHtml(distBins[minBinIdx]?.fullLabel || "-")}</strong></span>
        </div>
      </section>
    `);
    const hmBody = target.querySelector(".kettu-hm-body");
    if (hmBody && hmBody.dataset.hmInit !== "1") {
      hmBody.dataset.hmInit = "1";
      requestAnimationFrame(() => {
        if (hmBody.scrollWidth > hmBody.clientWidth) {
          hmBody.scrollLeft = hmBody.scrollWidth;
        }
      });
    }
  }

  function renderUsageStatistics() {
    populateUsageStatisticsDimensions();
    renderUsageStatisticsMeta();
    renderUsageStatisticsSummary();
    renderUsageStatisticsChart();
    renderUsageStatisticsBreakdown();
    renderUsageStatisticsActivity();
    const payload = usageStatisticsMetaPayload();
    const notice = el("usageStatisticsNotice");
    if (notice && payload.partial && !notice.textContent.trim()) {
      const remaining = Number(payload.backfill?.remaining || 0);
      notice.innerHTML = `<span class="usage-statistics-partial">${iconSvg("info")}<span><strong>${escapeHtml(t("usage_stats.backfill_title"))}</strong><small>${escapeHtml(t("usage_stats.backfill_hint", { count: fmtInt(remaining) }))}</small></span></span>`;
    }
  }

  function renderConfig() {
    const config = state.data.config || {};
    const locale = getLang();
    const configChanged = state.forceConfigRender || config !== _lastRenderedConfigObject || locale !== _lastRenderedConfigLocale;
    const overlayChanged = configChanged || state.data.overlay !== _lastRenderedOverlayObject;
    if (configChanged) {
      const snapshot = el("configSnapshot");
      if (snapshot) snapshot.textContent = JSON.stringify(config, null, 2);
      renderConfigSummary(config);
      renderGlobalProxy(config);
      renderModelRoutes(config);
      renderProviderModelMap(config);
      renderConfigProviders(config);
      renderAuditTrail();
      const childPreserved =
        (!state.forceConfigRender && shouldPreserveContainer("#configProviders"))
        || (!state.forceModelRoutesRender && shouldPreserveContainer("#modelRoutesPanel"))
        || shouldPreserveContainer("#globalProxyForm");
      if (!childPreserved) {
        _lastRenderedConfigObject = config;
        _lastRenderedConfigLocale = locale;
        state.forceConfigRender = false;
      }
    }
    if (overlayChanged) {
      renderOverlaySafety(config);
      _lastRenderedOverlayObject = state.data.overlay;
    }
    if (state.data.usageStatistics && (configChanged || state.data.usageStatistics !== _lastRenderedUsageStatisticsObject)) {
      renderUsageStatistics();
      _lastRenderedUsageStatisticsObject = state.data.usageStatistics;
    }
    if (state.data.modelUsage && (configChanged || state.data.modelUsage !== _lastRenderedModelUsageObject)) {
      renderModelUsage();
      _lastRenderedModelUsageObject = state.data.modelUsage;
    }
    if (configChanged || state.data.conversionDiagnostics !== _lastRenderedConversionDiagnosticsObject) {
      renderConversionDiagnostics();
      _lastRenderedConversionDiagnosticsObject = state.data.conversionDiagnostics;
    }
  }

  function fmtFileSize(value) {
    const bytes = Math.max(0, Number(value || 0));
    if (bytes < 1024) return `${fmtInt(bytes)} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes >= 10240 ? 0 : 1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(bytes >= 10 * 1024 * 1024 ? 0 : 1)} MB`;
  }

  function renderConversionDiagnostics() {
    const target = el("conversionDiagnosticsStatus");
    if (!target) return;
    const data = state.data.conversionDiagnostics;
    if (!data) {
      const emptyMsg = state.staticDataState === "loading" ? t("model_usage.loading") : t("cfg.diagnostics_empty");
      updateDOM(target, `<span class="conversion-diagnostics-empty">${iconSvg(state.staticDataState === "loading" ? "rotate" : "alert")}<span>${escapeHtml(emptyMsg)}</span></span>`);
      renderConversionDiagRecords();
      return;
    }
    if (!data.enabled) {
      updateDOM(target, `<span class="conversion-diagnostics-empty">${iconSvg("alert")}<span>${escapeHtml(t("cfg.diagnostics_disabled"))}</span></span>`);
      renderConversionDiagRecords();
      return;
    }
    const records = Math.max(0, Number(data.records || 0));
    updateDOM(target, records ? `
      <span><small>${escapeHtml(t("cfg.diagnostics_records"))}</small><strong>${fmtInt(records)}</strong></span>
      <span><small>${escapeHtml(t("cfg.diagnostics_files"))}</small><strong>${fmtInt(data.files || 0)}</strong></span>
      <span><small>${escapeHtml(t("cfg.diagnostics_size"))}</small><strong>${escapeHtml(fmtFileSize(data.bytes || 0))}</strong></span>
      <span class="${Number(data.dropped || 0) ? "tone-warning" : ""}"><small>${escapeHtml(t("cfg.diagnostics_dropped"))}</small><strong>${fmtInt(data.dropped || 0)}</strong></span>
    ` : `<span class="conversion-diagnostics-empty">${iconSvg("check")}<span>${escapeHtml(t("cfg.diagnostics_empty"))}</span></span>`);
    renderConversionDiagRecords();
  }

  function renderConversionDiagRecords() {
    const target = el("conversionDiagnosticsRecords");
    if (!target) return;
    const items = Array.isArray(state.data.conversionDiagRecords?.items) ? state.data.conversionDiagRecords.items : [];
    if (!items.length) {
      updateDOM(target, "");
      return;
    }
    const rows = items.slice(0, 20).map((item) => {
      const error = item.error || {};
      const time = Number(item.timestamp || 0)
        ? new Date(Number(item.timestamp) * 1000).toLocaleString(getLang() === "zh" ? "zh-CN" : "en-US", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
        : "-";
      const formats = [item.source_format, item.target_format].filter(Boolean).join(" → ");
      const message = String(error.message || error.code || "-");
      const model = String(item.provider_model || (item.context && item.context.model) || "");
      const tip = escapeHtml(`${String(error.code || "")} ${message}`.trim().slice(0, 300));
      return `
        <div class="conversion-diag-record" data-tip="${tip}" tabindex="0">
          <span class="conversion-diag-time mono">${escapeHtml(time)}</span>
          ${badge(String(item.stage || "-"), item.stage === "request" ? "warn" : "info")}
          <span class="conversion-diag-formats mono">${escapeHtml(formats || "-")}</span>
          <span class="conversion-diag-provider">${escapeHtml(String(item.provider || "-"))}</span>
          <span class="conversion-diag-model mono">${escapeHtml(model || "-")}</span>
          <span class="conversion-diag-message">${escapeHtml(message.slice(0, 120))}</span>
        </div>
      `;
    }).join("");
    updateDOM(target, `<div class="conversion-diag-records-head">${escapeHtml(t("cfg.diagnostics_recent"))}</div>${rows}`);
  }

  async function loadModelUsage({ force = false } = {}) {
    if (state.configTab !== "models") return;
    if (!force && state.modelUsageLoading) return;
    if (state.data.modelUsage && !force) {
      state.modelUsageStatus = "ready";
      renderModelUsage();
      return;
    }
    const { seq, signal } = _modelUsageLoader.start();
    state.modelUsageLoading = true;
    state.modelUsageStatus = "loading";
    state.modelUsageError = "";
    const tableTarget = el("modelUsageTable");
    tableTarget?.setAttribute("aria-busy", "true");
    el("usageStatisticsRefresh")?.classList.toggle("is-loading", true);
    if (!state.data.modelUsage) updateDOM(tableTarget, `<div class="empty pad">${escapeHtml(t("model_usage.loading"))}</div>`);
    await ensureUsageStatisticsDimensions();
    if (!_modelUsageLoader.isCurrent(seq)) return;
    const params = modelUsageParams();
    params.set("query", state.modelUsageQuery || "");
    params.set("sort", state.modelUsageSort || "calls");
    params.set("order", "desc");
    params.set("limit", String(MODEL_USAGE_PAGE_SIZE));
    params.set("offset", String(Math.max(0, Number(state.modelUsagePage || 0)) * MODEL_USAGE_PAGE_SIZE));
    try {
      const payload = await apiGet(`/-/admin/models/usage?${params.toString()}`, { signal });
      if (!_modelUsageLoader.isCurrent(seq)) return;
      state.data.modelUsage = payload;
      state.modelUsageStatus = "ready";
      _modelUsageLoader.succeed(seq);
      renderModelUsage();
    } catch (err) {
      if (!_modelUsageLoader.fail(seq, err)) return;
      state.modelUsageStatus = "error";
      state.modelUsageError = errorMessageFrom(err);
      updateDOM(el("modelUsageTable"), `<div class="notice danger pad">${escapeHtml(t("model_usage.failed", { error: err.message }))}</div>`);
    } finally {
      if (_modelUsageLoader.isCurrent(seq)) {
        state.modelUsageLoading = false;
        tableTarget?.setAttribute("aria-busy", "false");
        el("usageStatisticsRefresh")?.classList.toggle("is-loading", false);
      }
    }
  }

  function tokenCompositionBar(usageValue, label = "") {
    const usage = usageFrom(usageValue);
    const total = Math.max(1, usage.total_tokens);
    const parts = [
      ["uncached", usage.uncached_input_tokens, t("tokens.uncached")],
      ["cached", usage.cached_input_tokens, t("tokens.cached")],
      ["write", usage.cache_write_tokens, t("tokens.cache_write")],
      ["output", usage.output_tokens, t("tokens.output")],
    ];
    const aria = parts.map(([, value, name]) => `${name} ${fmtInt(value)}`).join(", ");
    return `<div class="model-token-composition" data-tip="${escapeHtml(aria)}"><div class="token-composition-bar" role="img" aria-label="${escapeHtml(`${label} ${aria}`)}">${parts.map(([tone, value]) => `<i class="token-segment token-${tone}" aria-hidden="true" style="--token-share:${svgNum((value / total) * 100)}%"></i>`).join("")}</div><small>${escapeHtml(t("model_usage.token_in_out", { input: fmtTokenCount(usage.input_tokens), output: fmtTokenCount(usage.output_tokens) }))}</small></div>`;
  }

  function modelUsagePagination(payload) {
    const total = Math.max(0, Number(payload?.total || 0));
    const limit = Math.max(1, Number(payload?.limit || MODEL_USAGE_PAGE_SIZE));
    const totalPages = Math.max(1, Math.ceil(total / limit));
    const currentPage = Math.min(totalPages, Math.max(1, Number(state.modelUsagePage || 0) + 1));
    const start = total ? Number(payload?.offset || 0) + 1 : 0;
    const end = total ? Math.min(total, start + (Array.isArray(payload?.items) ? payload.items.length : 0) - 1) : 0;
    return `
      <div class="model-usage-pagination" aria-label="${escapeHtml(t("model_usage.pages"))}">
        <span class="model-usage-page-copy"><strong>${escapeHtml(t("model_usage.range_of", { start: fmtInt(start), end: fmtInt(end), total: fmtInt(total) }))}</strong><small>${escapeHtml(t("model_usage.aggregation_hint"))}</small></span>
        <span class="model-usage-page-actions">
          <button class="icon-button model-usage-page-button" type="button" data-model-usage-page="${currentPage - 2}" aria-label="${escapeHtml(t("req.previous_page"))}" ${currentPage <= 1 ? "disabled" : ""}>${iconSvg("chevron-left")}</button>
          <strong>${escapeHtml(t("req.page_of", { page: fmtInt(currentPage), total: fmtInt(totalPages) }))}</strong>
          <button class="icon-button model-usage-page-button" type="button" data-model-usage-page="${currentPage}" aria-label="${escapeHtml(t("req.next_page"))}" ${currentPage >= totalPages ? "disabled" : ""}>${iconSvg("chevron-right")}</button>
        </span>
      </div>
    `;
  }

  function bindModelUsagePagination(target) {
    target?.querySelectorAll("[data-model-usage-page]").forEach((button) => {
      button.addEventListener("click", () => {
        if (button.disabled) return;
        state.modelUsagePage = Math.max(0, Number(button.dataset.modelUsagePage || 0));
        loadModelUsage({ force: true });
      });
    });
  }

  function renderModelUsage() {
    const payload = state.data.modelUsage || {};
    const items = Array.isArray(payload.items) ? payload.items : [];
    const summary = payload.summary || {};
    const rangeLabel = usageStatisticsRangeLabel(state.modelUsageRange);
    updateDOM(el("modelUsagePageNav"), modelUsagePagination(payload));
    updateDOM(el("modelUsageSummary"), `
      <article class="model-overview-card tone-info">
        <div class="model-overview-head"><span>${escapeHtml(t("model_usage.fleet_assets"))}</span>${iconSvg("boxes")}</div>
        <div class="model-overview-value"><strong>${escapeHtml(fmtInt(Number(payload.total || 0)))}</strong><span>${escapeHtml(t("model_usage.fleet_assets_note"))}</span></div>
        <div class="model-overview-note">${escapeHtml(t("model_usage.fleet_assets_hint"))}</div>
      </article>
      <article class="model-overview-card tone-success">
        <div class="model-overview-head"><span>${escapeHtml(t("model_usage.fleet_calls"))}</span>${iconSvg("zap")}</div>
        <div class="model-overview-value"><strong>${escapeHtml(fmtInt(summary.calls || 0))}</strong><span>${escapeHtml(t("model_usage.fleet_calls_unit"))}</span></div>
        <div class="model-overview-note">${escapeHtml(t("model_usage.fleet_calls_note", { range: rangeLabel }))}</div>
      </article>
      <article class="model-overview-card tone-compat">
        <div class="model-overview-head"><span>${escapeHtml(t("model_usage.fleet_tokens"))}</span>${iconSvg("layers")}</div>
        <div class="model-overview-value"><strong>${escapeHtml(fmtTokenCount(summary.total_tokens || 0))}</strong><span>Tokens</span></div>
        <div class="model-overview-note">${escapeHtml(t("model_usage.fleet_tokens_note", { cost: fmtCost3(summary.cost_usd || 0) }))}</div>
      </article>
      <article class="model-overview-card tone-cache">
        <div class="model-overview-head"><span>${escapeHtml(t("model_usage.fleet_cache"))}</span>${iconSvg("gauge")}</div>
        <div class="model-overview-value"><strong>${escapeHtml(fmtPct(summary.cache_rate || 0))}</strong><span>${escapeHtml(t("model_usage.cache_rate"))}</span></div>
        <div class="model-overview-note">${escapeHtml(t("model_usage.fleet_cache_note"))}</div>
      </article>
    `);
    const target = el("modelUsageTable");
    if (!items.length) {
      updateDOM(target, `<div class="empty pad">${escapeHtml(t("model_usage.empty"))}</div>`);
      return;
    }
    updateDOM(target, `
      <div class="model-usage-table-scroll">
      <table class="model-usage-table">
        <caption class="sr-only">${escapeHtml(t("model_usage.table_label"))}</caption>
        <thead><tr><th scope="col">${escapeHtml(t("model_usage.col_model"))}</th><th scope="col">${escapeHtml(t("model_usage.col_calls"))}</th><th scope="col">${escapeHtml(t("model_usage.col_success"))}</th><th scope="col">${escapeHtml(t("model_usage.col_tokens"))}</th><th scope="col">${escapeHtml(t("model_usage.col_cache"))}</th><th scope="col">${escapeHtml(t("model_usage.col_cost"))}</th><th scope="col">${escapeHtml(t("model_usage.col_support"))}</th><th scope="col">${escapeHtml(t("model_usage.col_recent"))}</th><th scope="col"><span class="sr-only">${escapeHtml(t("req.open"))}</span></th></tr></thead>
        <tbody>${items.map((item) => {
          const support = Array.isArray(item.current_support) ? item.current_support.filter((entry) => entry.enabled) : [];
          const providers = support.slice(0, 2).map((entry) => entry.provider);
          const more = Math.max(0, support.length - providers.length);
          const successRate = Number(item.success_rate || 0);
          const successTone = successRate >= 0.98 ? "success" : successRate >= 0.8 ? "warning" : "danger";
          const cacheRate = Number(item.cache_rate || 0);
          const cacheTone = cacheRate > 0 ? "compat" : "neutral";
          const recent = fmtRequestDateParts(item.last_used);
          return `<tr data-model-usage-row="${escapeHtml(item.client_model || "")}">
            <td class="mono model-usage-model" data-tip="${escapeHtml(item.client_model || "-")}"><span class="model-usage-identity">${modelBrandIconMarkup(item.client_model, iconSvg("boxes"))}<strong>${escapeHtml(item.client_model || "-")}</strong></span></td>
            <td class="model-usage-calls" data-label="${escapeHtml(t("model_usage.col_calls"))}"><strong class="model-call-count">${escapeHtml(fmtInt(item.calls || 0))}</strong></td>
            <td class="model-usage-success" data-label="${escapeHtml(t("model_usage.col_success"))}"><small class="model-rate-badge tone-${successTone}">${iconSvg(successTone === "success" ? "check" : successTone === "warning" ? "clock" : "alert")}${escapeHtml(fmtPct(successRate))}</small></td>
            <td class="model-usage-tokens">${tokenCompositionBar(item.usage, item.client_model)}</td>
            <td class="model-usage-cache"><span class="model-cache-badge tone-${cacheTone}">${iconSvg("layers")}${escapeHtml(fmtPct(cacheRate))}</span></td>
            <td class="model-usage-cost">${renderCost({ cost_usd: item.cost_usd, cost_status: dominantCostStatus(item.cost_statuses) }, { compact: true })}</td>
            <td class="model-usage-support"><div class="model-support-tags">${providers.map((provider) => `<span>${iconSvg("server")}${escapeHtml(provider)}</span>`).join("")}${more ? `<span class="is-more">+${fmtInt(more)}</span>` : ""}${!providers.length && !more ? `<span class="is-empty">—</span>` : ""}</div></td>
            <td class="model-usage-recent"><time class="model-last-used" datetime="${escapeHtml(recent.iso)}"><strong>${escapeHtml(recent.date)}</strong><small>${escapeHtml(recent.time)}</small></time></td>
            <td class="model-usage-open"><button class="icon-action model-usage-open-button" type="button" data-model-usage-open="${escapeHtml(item.client_model || "")}" aria-label="${escapeHtml(t("model_usage.open_model", { model: item.client_model || "-" }))}">${iconSvg("chevron-right")}</button></td>
          </tr>`;
        }).join("")}</tbody>
      </table>
      </div>
    `);
    bindModelUsagePagination(el("modelUsagePageNav"));
    target.querySelectorAll("[data-model-usage-row]").forEach((row) => {
      const open = () => openUsageModelDrawer(row.dataset.modelUsageRow || "");
      row.addEventListener("click", (event) => {
        if (event.target.closest("button, a, input")) return;
        open();
      });
    });
    target.querySelectorAll("[data-model-usage-open]").forEach((button) => {
      button.addEventListener("click", () => openUsageModelDrawer(button.dataset.modelUsageOpen || ""));
    });
  }

  function dominantCostStatus(statuses) {
    const counts = statuses || {};
    return ["pending", "unpriced", "estimated", "priced", "legacy"].find((key) => Number(counts[key] || 0) > 0) || "legacy";
  }

  async function openUsageModelDrawer(modelName) {
    if (!modelName) return;
    closeDrawer(false);
    closeProviderDrawer();
    state.modelDrawerMode = "usage";
    const drawer = el("modelDrawer");
    const body = el("modelDrawerBody");
    el("modelDrawerTitle").innerHTML = `${modelBrandIconMarkup(modelName, iconSvg("boxes"))}<span>${escapeHtml(modelName)}</span>`;
    el("modelDrawerSubtitle").textContent = t("model_usage.drawer_subtitle");
    updateDOM(body, `<div class="empty pad">${escapeHtml(t("model_usage.loading"))}</div>`);
    drawer.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");
    const { seq, signal } = _usageModelDrawerLoader.start();
    try {
      const detail = await apiGet(`/-/admin/models/usage/${encodeURIComponent(modelName)}?${modelUsageParams().toString()}`, { signal });
      if (!_usageModelDrawerLoader.isCurrent(seq)) return;
      _usageModelDrawerLoader.succeed(seq);
      state.data.modelUsageDetail = detail;
      renderUsageModelDrawer(detail);
    } catch (err) {
      if (!_usageModelDrawerLoader.fail(seq, err)) return;
      updateDOM(body, `<div class="notice danger pad">${escapeHtml(t("model_usage.failed", { error: err.message }))}</div>`);
    }
  }

  function modelSupportReasonLabel(code, item) {
    if (code === "provider_cooldown") return t("model_usage.reason_provider_cooldown", { seconds: fmtInt(item.cooldown_remaining_s || 0) });
    return t(`model_usage.reason_${code}`);
  }

  function modelSupportPriorityBadge(item) {
    const priorityKnown = Number.isFinite(Number(item.effective_priority));
    const sourceTag = item.priority_source === "top_priority"
      ? t("model_usage.priority_top")
      : item.priority_source === "model_route"
      ? t("model_usage.priority_route")
      : item.priority_source === "runtime_override"
      ? t("model_usage.priority_override")
      : "";
    const priorityTags = [sourceTag, item.auto_adjusted ? t("model_usage.priority_auto") : ""].filter(Boolean);
    if (!priorityKnown && !priorityTags.length) return "";
    return `<span class="support-priority mono" data-tip="${escapeHtml(t("model_usage.priority_tip"))}">${priorityKnown ? `P${escapeHtml(fmtInt(item.effective_priority))}` : "P?"}${priorityTags.map((tag) => `<em>${escapeHtml(tag)}</em>`).join("")}</span>`;
  }

  function renderModelRoutingStep(step) {
    const keysLabel = step.key_count !== undefined
      ? `${fmtInt(step.available_key_count || 0)}/${fmtInt(step.key_count || 0)} ${t("model_usage.keys_available")}`
      : "";
    return `<div class="support-row is-available"><span class="support-rank">#${escapeHtml(fmtInt(step.rank || 0))}</span><strong>${escapeHtml(step.provider || "-")}</strong>${modelSupportPriorityBadge(step)}<span class="mono">${escapeHtml(step.provider_model || "-")}</span><span>${escapeHtml(shortFormatLabel(step.upstream_format || "-"))}</span>${keysLabel ? `<small>${escapeHtml(keysLabel)}</small>` : ""}</div>`;
  }

  function renderModelSupportRow(item, { excluded = false } = {}) {
    const enriched = item.available !== undefined;
    const isAvailable = enriched ? !!item.available : !!item.enabled;
    const keysLabel = enriched
      ? `${fmtInt(item.available_key_count || 0)}/${fmtInt(item.key_count || 0)} ${t("model_usage.keys_available")}`
      : `${fmtInt(item.key_coverage?.eligible || 0)}/${fmtInt(item.key_coverage?.total || 0)} ${t("model_usage.keys")}`;
    const reasonCodes = Array.isArray(item.unavailable_reasons) ? item.unavailable_reasons : [];
    const reasons = reasonCodes.map((code) => modelSupportReasonLabel(code, item)).join(" · ")
      || (excluded && isAvailable ? t("model_usage.reason_not_selected") : "");
    const rowClass = excluded ? "is-excluded" : isAvailable ? "is-available" : "is-unavailable";
    return `<div class="support-row ${rowClass}"><span class="support-rank">${excluded ? "—" : isAvailable ? "•" : iconSvg("alert")}</span><strong>${escapeHtml(item.provider || "-")}</strong>${modelSupportPriorityBadge(item)}<span class="mono">${escapeHtml(item.provider_model || "-")}</span><span>${(Array.isArray(item.formats) ? item.formats : []).map(shortFormatLabel).map(escapeHtml).join(" · ") || "-"}</span><small>${escapeHtml(keysLabel)}</small>${reasons ? `<span class="support-reason">${escapeHtml(reasons)}</span>` : ""}</div>`;
  }

  function renderUsageModelDrawer(detail) {
    const body = el("modelDrawerBody");
    const summary = detail.summary || {};
    const providers = Array.isArray(detail.providers) ? detail.providers : [];
    const support = Array.isArray(detail.current_support) ? detail.current_support : [];
    const routeOverview = detail.routing_overview || {};
    const routingPath = Array.isArray(detail.routing_path) ? detail.routing_path : [];
    const pathProviders = new Set(routingPath.map((step) => step.provider));
    const excludedSupport = support.filter((item) => !pathProviders.has(item.provider));
    const rotationMode = ["round_robin", "weighted_rr", "random"].includes(routeOverview.provider_select) ? routeOverview.provider_select : "";
    const series = Array.isArray(detail.timeseries) ? detail.timeseries : [];
    const maxCalls = Math.max(1, ...series.map((item) => Number(item.calls || 0)));
    const seriesSummary = series.map((item) => `${fmtDate(item.start)}: ${fmtInt(item.calls)} ${t("model_usage.calls")}`).join(", ");
    updateDOM(body, `
      <div class="model-usage-drawer">
        <div class="model-usage-summary drawer-summary">
          <span class="model-summary-stat tone-info"><i>${iconSvg("activity")}</i><span><small>${escapeHtml(t("model_usage.calls"))}</small><strong>${escapeHtml(fmtInt(summary.calls || 0))}</strong></span></span>
          <span class="model-summary-stat tone-success"><i>${iconSvg("check")}</i><span><small>${escapeHtml(t("model_usage.success_rate"))}</small><strong>${escapeHtml(fmtPct(summary.success_rate || 0))}</strong></span></span>
          <span class="model-summary-stat tone-compat"><i>${iconSvg("boxes")}</i><span><small>${escapeHtml(t("model_usage.total_tokens"))}</small><strong>${escapeHtml(fmtTokenCount(summary.usage?.total_tokens || 0))}</strong></span></span>
          <span class="model-summary-stat tone-warning"><i>${iconSvg("dollar")}</i><span><small>${escapeHtml(t("model_usage.cost"))}</small><strong>${escapeHtml(fmtCost(summary.cost_usd || 0))}</strong></span></span>
        </div>
        ${renderUsageComposition({ usage: summary.usage, cost_usd: summary.cost_usd, cost_status: dominantCostStatus(summary.cost_statuses) })}
        <section class="model-usage-series"><h3>${escapeHtml(t("model_usage.timeline"))}</h3><div role="img" aria-label="${escapeHtml(t("model_usage.timeline_label", { summary: seriesSummary || t("model_usage.empty") }))}">${series.map((item) => `<span aria-hidden="true" style="--series-height:${svgNum(Math.max(6, (Number(item.calls || 0) / maxCalls) * 100))}%" data-tip="${escapeHtml(`${fmtDate(item.start)} · ${fmtInt(item.calls)} ${t("model_usage.calls")}`)}"></span>`).join("") || `<span class="empty">${escapeHtml(t("model_usage.empty"))}</span>`}</div></section>
        <section class="model-provider-breakdown"><h3 class="drawer-section-title model-drawer-section-head"><span>${escapeHtml(t("model_usage.provider_breakdown"))}</span><strong>${escapeHtml(fmtInt(providers.length))}</strong></h3>
          <div class="attempt-table-scroll"><table class="model-provider-usage-table"><thead><tr><th scope="col">${escapeHtml(t("req.provider"))} / ${escapeHtml(t("req.attempt_model"))}</th><th scope="col">${escapeHtml(t("req.attempt_format"))}</th><th scope="col">${escapeHtml(t("model_usage.calls"))}</th><th scope="col">${escapeHtml(t("req.col_tokens"))} / ${escapeHtml(t("req.col_cost"))}</th><th scope="col">${escapeHtml(t("req.col_latency"))}</th></tr></thead><tbody>${providers.map((item) => `<tr><td><span class="model-provider-identity"><strong>${iconSvg("server")}${escapeHtml(item.provider || "-")}</strong><small class="mono">${escapeHtml(item.provider_model || "-")}</small></span></td><td><span class="model-format-badge">${escapeHtml(shortFormatLabel(item.upstream_format || "-"))}</span></td><td><span class="model-attempt-badge">${iconSvg("check")}${escapeHtml(`${fmtInt(item.success || 0)}/${fmtInt(item.attempts || 0)}`)}</span></td><td><span class="model-provider-usage"><strong>${escapeHtml(fmtTokenCount(item.total_tokens || 0))}</strong><small>${escapeHtml(fmtCost(item.cost_usd || 0))}</small></span></td><td><span class="model-latency-badge mono">${iconSvg("clock")}${escapeHtml(fmtCompactMs(item.avg_first_event_ms || item.avg_duration_ms || 0))}</span></td></tr>`).join("")}</tbody></table></div>
        </section>
        <section class="model-current-support"><h3 class="drawer-section-title model-drawer-section-head"><span>${escapeHtml(routingPath.length ? t("model_usage.routing_path") : t("model_usage.current_support"))}</span><strong>${escapeHtml(routingPath.length ? (excludedSupport.length ? `${fmtInt(routingPath.length)}/${fmtInt(routingPath.length + excludedSupport.length)}` : fmtInt(routingPath.length)) : `${fmtInt(support.filter((item) => (item.available !== undefined ? item.available : item.enabled)).length)}/${fmtInt(support.length)}`)}</strong></h3>${rotationMode ? `<p class="support-mode-note">${escapeHtml(t("model_usage.rotation_note", { mode: rotationMode }))}</p>` : ""}${routingPath.length ? `${routingPath.map(renderModelRoutingStep).join("")}${excludedSupport.map((item) => renderModelSupportRow(item, { excluded: true })).join("")}` : support.map((item) => renderModelSupportRow(item)).join("") || `<div class="empty">${escapeHtml(t("model_usage.no_support"))}</div>`}</section>
      </div>
    `);
  }

  function renderConfigSummary(config) {
    const target = el("configSummary");
    if (!target) return;
    const providers = config.providers || {};
    const names = Object.keys(providers).filter((name) => !providers[name]?.pending_delete).sort();
    const providerCount = names.length;
    const keyCount = names.reduce((sum, name) => sum + (Array.isArray(providers[name]?.keys) ? providers[name].keys.length : 0), 0);
    const enabledProviders = names.filter((name) => providers[name]?.enabled !== false).length;
    const overlayPath = config.overlay_path || "-";
    const formatCounts = { chat_completions: 0, responses: 0, anthropic_messages: 0, google_generate: 0 };
    names.forEach((name) => {
      Object.entries(providers[name]?.formats || {}).forEach(([fmt, cfg]) => {
        if (cfg?.enabled && formatCounts[fmt] !== undefined) formatCounts[fmt] += 1;
      });
    });
    updateDOM(target, `
      <div class="config-summary-grid config-status-grid">
        ${miniMetric(t("cfg.summary_providers"), `${fmtInt(enabledProviders)}/${fmtInt(providerCount)}`, t("cfg.summary_enabled"))}
        ${miniMetric(t("cfg.summary_keys"), fmtInt(keyCount), t("cfg.summary_masked"))}
        ${miniMetric(t("cfg.summary_global_proxy"), proxyLabel(config.proxy, t("cfg.summary_direct")), t("cfg.summary_fallback"))}
        ${miniMetric(t("cfg.summary_overlay"), config.has_overlay ? t("cfg.summary_overlay_active") : t("cfg.summary_overlay_none"), "runtime_config")}
        ${miniMetric(t("cfg.summary_formats"), Object.entries(formatCounts).map(([k, v]) => `${shortFormatName(k)} ${v}`).join(" / "), t("cfg.summary_enabled_routes"))}
      </div>
      <div class="config-path-row">
        <span>${escapeHtml(t("cfg.summary_overlay_path"))}</span>
        <strong class="mono">${escapeHtml(overlayPath)}</strong>
      </div>
    `);
  }

  function renderGlobalProxy(config) {
    const form = el("globalProxyForm");
    if (!form) return;
    const active = document.activeElement;
    if (active && (active.closest("#globalProxyForm") || isContainerDirty("#globalProxyForm"))) return;
    form.elements.proxy.value = proxyText(config.proxy);
  }

  function renderOverlaySafety(config) {
    const target = el("overlaySafety");
    if (!target) return;
    const overlay = state.data.overlay || {};
    const hasOverlay = Boolean(overlay.has_overlay ?? config.has_overlay);
    const overlayPath = overlay.overlay_path || config.overlay_path || "-";
    const overlayKeys = overlay.overlay && typeof overlay.overlay === "object" ? Object.keys(overlay.overlay).sort() : [];
    updateDOM(target, `
      <div class="config-summary-grid overlay-summary-grid">
        ${miniMetric("Overlay", hasOverlay ? "active" : "none", "runtime_config")}
        ${miniMetric("Sections", overlayKeys.length ? overlayKeys.join(", ") : "-", "overlay")}
        ${miniMetric("Preview", state.data.overlayPreviewStatus || "-", "last validation")}
        ${miniMetric("Rollback", hasOverlay ? "available" : "not needed", "clear overlay")}
      </div>
      <div class="config-path-row">
        <span>Overlay path</span>
        <strong class="mono">${escapeHtml(overlayPath)}</strong>
      </div>
    `);
    const preview = el("overlayPreview");
    if (preview && !state.data.overlayPreviewPinned) {
      preview.textContent = JSON.stringify(overlay.overlay || {}, null, 2);
    }
  }

  function renderConfigProviders(config) {
    const target = el("configProviders");
    if (!target) return;
    const active = document.activeElement;
    if (!state.forceConfigRender && active && (active.closest("#configProviders") || isContainerDirty("#configProviders"))) return;

    const providers = config.providers || {};
    const names = Object.keys(providers).sort();
    if (!names.length) {
      target.classList.add("empty");
      updateDOM(target, "No providers configured");
      state.forceConfigRender = false;
      return;
    }

    const page = paginate(names, "configProvidersPage", CONFIG_PROVIDERS_PAGE_SIZE);
    target.classList.remove("empty");
    updateDOM(target, `
      ${panelPagination("configProvidersPage", page, "providers")}
      <div class="config-provider-tile-grid">
        ${page.items.map((name) => providerConfigSummaryCard(name, providers[name] || {})).join("")}
      </div>
    `);
    bindPanelPagination(target);
    state.forceConfigRender = false;
  }

  function renderModelRoutes(config) {
    const target = el("modelRoutes");
    if (!target) return;
    const active = document.activeElement;
    if (!state.forceModelRoutesRender && active && (active.closest("#modelRoutesPanel") || isContainerDirty("#modelRoutesPanel"))) return;

    const providers = Object.keys(config.providers || {}).sort();
    const routes = config.models?.routes || {};
    const entries = Object.entries(routes)
      .filter(([_model, route]) => route && typeof route === "object")
      .sort(([a], [b]) => a.localeCompare(b));
    const hint = providers.length
      ? `<div class="model-route-hint">${escapeHtml(t("cfg.route_available_providers"))} ${chipList(providers)}</div>`
      : `<div class="model-route-hint muted">${escapeHtml(t("cfg.route_no_providers"))}</div>`;

    if (!entries.length) {
      target.classList.add("empty");
      updateDOM(target, `${hint}<div class="pad-slim">${escapeHtml(t("cfg.no_routes"))}</div>`);
      state.forceModelRoutesRender = false;
      return;
    }

    target.classList.remove("empty");
    const page = paginate(entries, "modelRoutesPage", MODEL_ROUTES_PAGE_SIZE);
    updateDOM(target, `
      ${hint}
      ${panelPagination("modelRoutesPage", page, "routes")}
      <div class="model-route-page-list">
        ${page.items.map(([model, route]) => modelRouteCard(model, route, config.providers || {})).join("")}
      </div>
    `);
    bindPanelPagination(target);
    state.forceModelRoutesRender = false;
  }

  function modelRouteCard(model, route, providerConfigs = {}) {
    const providers = routeProviderItems(route.providers);
    const providerSelect = route.provider_select || "priority_failover";
    const formatPreference = route.format_preference || "";
    return `
      <article class="model-route-card">
        <div class="model-route-main">
          <div class="provider-name mono">${escapeHtml(model)}</div>
          <div class="model-route-provider-list">
            ${providers.length ? providers.map((item) => {
              const configuredPriority = Number(providerConfigs[item.name]?.priority);
              const globalPriority = Number.isFinite(configuredPriority) ? configuredPriority : 0;
              const hasOverride = item.priority !== null && item.priority !== undefined;
              return `
                <div class="model-route-provider-priority">
                  <span class="tag">${escapeHtml(item.name)} · W${escapeHtml(item.weight)}</span>
                  <input
                    class="control"
                    type="number"
                    min="-1000"
                    max="1000"
                    value="${hasOverride ? escapeHtml(item.priority) : ""}"
                    placeholder="P${escapeHtml(globalPriority)}"
                    data-model-route-priority
                    aria-label="Model priority for ${escapeHtml(item.name)} on ${escapeHtml(model)}"
                  />
                  <button
                    class="button secondary compact-action"
                    type="button"
                    data-model-route-priority-apply
                    data-model="${escapeHtml(model)}"
                    data-provider="${escapeHtml(item.name)}"
                  >${escapeHtml(t("cfg.route_save_priority"))}</button>
                  <small>${hasOverride ? escapeHtml(t("cfg.route_model_prio", { n: item.priority })) : escapeHtml(t("cfg.route_inherits_prio", { n: globalPriority }))}</small>
                </div>
              `;
            }).join("") : `<span class="muted">${escapeHtml(t("cfg.route_no_providers_row"))}</span>`}
          </div>
        </div>
        <div class="model-route-side">
          ${badge(providerSelect, providerSelect === "random" ? "warn" : providerSelect === "weighted_rr" ? "info" : "ok")}
          ${badge(formatPreference ? (formatPreference === "native_first" ? t("policy.format_native") : t("policy.format_priority")) : t("cfg.format_inherit"), formatPreference ? "info" : "neutral")}
          ${route.reasoning_effort ? badge(`${t("cfg.reasoning_effort")}: ${route.reasoning_effort}`, route.reasoning_effort === "off" ? "warn" : "info") : ""}
          <div class="actions tight">
            <button class="button secondary compact-action icon-action" type="button" data-model-route-edit="${escapeHtml(model)}" title="${escapeHtml(t("cfg.route_edit_route"))}" aria-label="${escapeHtml(t("cfg.route_edit_route"))}">${iconSvg("pencil")}</button>
            <button class="button danger compact-action icon-action" type="button" data-model-route-delete="${escapeHtml(model)}" title="${escapeHtml(t("cfg.route_delete_route"))}" aria-label="${escapeHtml(t("cfg.route_delete_route"))}">${iconSvg("trash")}</button>
          </div>
        </div>
      </article>
    `;
  }

  function routeProviderItems(providers) {
    if (!Array.isArray(providers)) return [];
    return providers
      .map((item) => {
        if (typeof item === "string") {
          const parts = String(item).split(":").map((part) => part.trim());
          const priority = parts[2] === undefined || parts[2] === ""
            ? null
            : Number(parts.slice(2).join(":"));
          return { name: parts[0] || "", weight: Number(parts[1] || 1), priority: Number.isFinite(priority) ? priority : null };
        }
        if (item && typeof item === "object") return { name: item.name || "", weight: item.weight || 1, priority: item.priority ?? null };
        return null;
      })
      .filter((item) => item && item.name);
  }

  function parseRouteProvidersInput(value) {
    return routeProviderItems(String(value || "").split(",").map((item) => item.trim()).filter(Boolean));
  }

  function routeProvidersText(providers) {
    return routeProviderItems(providers)
      .map((item) => `${item.name}:${item.weight || 1}${item.priority !== null && item.priority !== undefined ? `:${item.priority}` : ""}`)
      .join(", ");
  }

  function renderProviderModelMap(config) {
    const target = el("providerModelMap");
    if (!target) return;
    const map = config.models?.provider_model_map || {};
    const providers = Object.entries(map)
      .filter(([_provider, entries]) => entries && typeof entries === "object" && Object.keys(entries).length)
      .sort(([a], [b]) => a.localeCompare(b));
    if (!providers.length) {
      target.classList.add("empty");
      updateDOM(target, `<div class="pad-slim">${escapeHtml(t("cfg.no_pmm"))}</div>`);
      return;
    }

    target.classList.remove("empty");
    const page = paginate(providers, "providerModelMapPage", PROVIDER_MODEL_MAP_PAGE_SIZE);
    updateDOM(target, `
      ${panelPagination("providerModelMapPage", page, "maps")}
      <div class="provider-model-map-page-list">
        ${page.items.map(([provider, entries]) => {
      const pairs = Object.entries(entries || {}).sort(([a], [b]) => a.localeCompare(b));
      return `
        <article class="provider-model-map-card">
          <div class="provider-model-map-head">
            <span class="provider-name">${escapeHtml(provider)}</span>
            ${badge(t("cfg.pmm_overrides", { n: fmtInt(pairs.length) }), "info")}
          </div>
          <div class="provider-model-map-pairs">
            ${pairs.map(([canonical, upstream]) => `
              <div class="provider-model-map-pair">
                <span class="mono">${escapeHtml(canonical)}</span>
                <strong class="mono">${escapeHtml(upstream)}</strong>
              </div>
            `).join("")}
          </div>
        </article>
      `;
    }).join("")}
      </div>
    `);
    bindPanelPagination(target);
  }

  function routeByModel(model) {
    const routes = state.data.config?.models?.routes || {};
    const route = routes[model];
    return route && typeof route === "object" ? route : null;
  }

  function renderAuditTrail() {
    const target = el("auditTrail");
    if (!target) return;
    const audit = state.data.audit || {};
    const items = Array.isArray(audit.items) ? audit.items : [];
    if (!items.length) {
      target.classList.add("empty");
      updateDOM(target, "No audit events recorded");
      return;
    }

    target.classList.remove("empty");
    const page = paginate(items, "auditPage", AUDIT_PAGE_SIZE);
    updateDOM(target, `
      ${panelPagination("auditPage", page, "events")}
      <div class="audit-page-list">
        ${page.items.map((item) => auditTrailItem(item)).join("")}
      </div>
    `);
    bindPanelPagination(target);
  }

  // Known audit actions → i18n labels. Unknown actions fall back to the raw
  // mono name so new backend events never render as a blank title.
  const AUDIT_ACTION_LABEL_KEYS = {
    admin_key_updated: "cfg.audit_admin_key_updated",
    client_key_deleted: "cfg.audit_client_key_deleted",
    client_key_usage_reset: "cfg.audit_client_key_usage_reset",
    config_overlay_clear_failed: "cfg.audit_config_overlay_clear_failed",
    config_overlay_cleared: "cfg.audit_config_overlay_cleared",
    config_overlay_compact_failed: "cfg.audit_config_overlay_compact_failed",
    config_overlay_compacted: "cfg.audit_config_overlay_compacted",
    config_overlay_validate_failed: "cfg.audit_config_overlay_validate_failed",
    config_overlay_validated: "cfg.audit_config_overlay_validated",
    config_reload_failed: "cfg.audit_config_reload_failed",
    config_reloaded: "cfg.audit_config_reloaded",
    failure_policy_updated: "cfg.audit_failure_policy_updated",
    format_updated: "cfg.audit_format_updated",
    global_proxy_updated: "cfg.audit_global_proxy_updated",
    health_monitor_updated: "cfg.audit_health_monitor_updated",
    key_add_failed: "cfg.audit_key_add_failed",
    key_added: "cfg.audit_key_added",
    key_deleted: "cfg.audit_key_deleted",
    key_state_cleared: "cfg.audit_key_state_cleared",
    key_updated: "cfg.audit_key_updated",
    model_route_deleted: "cfg.audit_model_route_deleted",
    model_route_updated: "cfg.audit_model_route_updated",
    models_refreshed: "cfg.audit_models_refreshed",
    patrol_triggered: "cfg.audit_patrol_triggered",
    provider_added: "cfg.audit_provider_added",
    provider_cooldown_cleared: "cfg.audit_provider_cooldown_cleared",
    provider_delete_failed: "cfg.audit_provider_delete_failed",
    provider_deleted: "cfg.audit_provider_deleted",
    provider_disabled: "cfg.audit_provider_disabled",
    provider_enabled: "cfg.audit_provider_enabled",
    provider_models_disabled_updated: "cfg.audit_provider_models_disabled_updated",
    provider_models_refreshed: "cfg.audit_provider_models_refreshed",
    provider_priority_hot_updated: "cfg.audit_provider_priority_hot_updated",
    provider_priority_hot_reset: "cfg.audit_provider_priority_hot_reset",
    provider_top_priority_updated: "cfg.audit_provider_top_priority_updated",
    provider_updated: "cfg.audit_provider_updated",
    provider_weight_hot_updated: "cfg.audit_provider_weight_hot_updated",
    retry_updated: "cfg.audit_retry_updated",
    routing_updated: "cfg.audit_routing_updated",
    admin_patch_error: "cfg.audit_admin_patch_error",
    admin_patch_failed: "cfg.audit_admin_patch_failed",
    client_key_created: "cfg.audit_client_key_created",
    client_key_updated: "cfg.audit_client_key_updated",
    compatibility_circuits_cleared: "cfg.audit_compatibility_circuits_cleared",
    conversion_diagnostics_cleared: "cfg.audit_conversion_diagnostics_cleared",
    key_delete_failed: "cfg.audit_key_delete_failed",
    key_enabled: "cfg.audit_key_enabled",
    key_probed: "cfg.audit_key_probed",
    model_mapping_auto_inferred: "cfg.audit_model_mapping_auto_inferred",
    model_mapping_inferred: "cfg.audit_model_mapping_inferred",
    model_pricing_override_deleted: "cfg.audit_model_pricing_override_deleted",
    model_pricing_override_updated: "cfg.audit_model_pricing_override_updated",
    model_route_delete_failed: "cfg.audit_model_route_delete_failed",
    model_tested: "cfg.audit_model_tested",
    provider_add_failed: "cfg.audit_provider_add_failed",
    provider_model_disabled_updated: "cfg.audit_provider_model_disabled_updated",
    provider_model_mapping_updated: "cfg.audit_provider_model_mapping_updated",
    provider_model_variants_updated: "cfg.audit_provider_model_variants_updated",
    proxy_tested: "cfg.audit_proxy_tested",
    request_history_clear_failed: "cfg.audit_request_history_clear_failed",
    request_history_cleared: "cfg.audit_request_history_cleared",
    request_matching_delete_failed: "cfg.audit_request_matching_delete_failed",
    request_matching_records_deleted: "cfg.audit_request_matching_records_deleted",
    request_records_delete_failed: "cfg.audit_request_records_delete_failed",
    request_records_deleted: "cfg.audit_request_records_deleted",
    usage_statistics_clear_failed: "cfg.audit_usage_statistics_clear_failed",
    usage_statistics_cleared: "cfg.audit_usage_statistics_cleared",
  };

  function auditTrailItem(item) {
    const status = String(item.status || "success");
    const tone = status === "failed" ? "bad" : "ok";
    const statusKey = status === "failed" ? "cfg.audit_status_failed" : "cfg.audit_status_success";
    const detail = item.detail && Object.keys(item.detail).length ? JSON.stringify(item.detail) : "";
    const labelKey = AUDIT_ACTION_LABEL_KEYS[String(item.action || "")];
    const actionTitle = labelKey
      ? `${escapeHtml(t(labelKey))}<span class="mono audit-action-raw">${escapeHtml(item.action || "")}</span>`
      : `<span class="mono">${escapeHtml(item.action || "unknown")}</span>`;
    return `
      <article class="audit-item tone-${escapeHtml(tone)}">
        <div class="audit-item-main">
          <div class="audit-item-title">
            <span class="audit-action-name">${actionTitle}</span>
            ${badge(t(statusKey), tone)}
          </div>
          <div class="audit-item-meta">
            <span>${escapeHtml(fmtDate(item.ts))}</span>
            <span>${escapeHtml(item.target || "-")}</span>
            <span>${escapeHtml(item.source_ip || "-")}</span>
          </div>
          ${detail ? `
            <details class="audit-detail-details">
              <summary>${escapeHtml(t("cfg.audit_detail"))}</summary>
              <pre class="audit-detail">${escapeHtml(detail)}</pre>
            </details>
          ` : ""}
          ${item.error ? `<div class="audit-error">${escapeHtml(item.error)}</div>` : ""}
        </div>
      </article>
    `;
  }

  function providerConfigSummaryCard(name, provider) {
    const formats = provider.formats || {};
    const enabled = enabledFormats(formats);
    const priority = Number(provider.priority || 0);
    return `
      <article class="config-provider-tile" data-view-target="providers" role="button" tabindex="0" aria-label="${escapeHtml(t("prov.open_details", { name }))}" title="${escapeHtml(t("prov.open_details", { name }))}">
        <div class="config-provider-tile-head">
          ${providerBrandIconMarkup(name, iconSvg("server"))}
          <div class="config-provider-tile-main">
            <b class="provider-name">${escapeHtml(name)}</b>
            <small class="provider-meta">${escapeHtml(provider.base_url || "-")}</small>
          </div>
        </div>
        <div class="config-provider-tile-foot">
          <span class="config-provider-tile-fmts">
            ${enabled.length ? enabled.map((fmt) => `<span class="fmt-chip">${escapeHtml(shortFormatName(fmt))}</span>`).join("") : `<span class="muted">${escapeHtml(t("prov.no_formats"))}</span>`}
          </span>
          <span class="config-provider-tile-badges">
            ${provider.enabled === false ? badge(t("prov.config_off"), "neutral") : ""}
            ${badge(`P${fmtInt(priority)}`, "info")}
          </span>
        </div>
      </article>
    `;
  }

  function shortFormatName(format) {
    if (format === "chat_completions") return "Chat";
    if (format === "responses") return "Resp";
    if (format === "anthropic_messages") return "Anth";
    if (format === "google_generate") return "Gem";
    return String(format || "");
  }

  function providerConfigCard(name, provider) {
    const formats = provider.formats || {};
    const keys = Array.isArray(provider.keys) ? provider.keys : [];
    const isEnabled = provider.enabled !== false;
    const enabledFmtList = enabledFormats(formats);
    const dotTone = isEnabled ? "ok" : "off";
    return `
      <article class="config-provider-card collapsible-card">
        <div class="config-provider-head collapsible-card-header">
          ${stateIconBadge(dotTone === "ok" ? "server" : "power-off", dotTone, "config-provider-state-icon")}
          <div style="flex:1;min-width:0">
            <div class="provider-name">${escapeHtml(name)}</div>
            <div class="provider-meta">${fmtInt(keys.length)} ${escapeHtml(t("prov.keys"))} / ${enabledFmtList.length ? enabledFmtList.map(shortFormatName).join(", ") : escapeHtml(t("prov.no_formats"))}</div>
          </div>
          <svg class="chevron" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18l6-6-6-6"></path></svg>
        </div>
        <div class="collapsible-card-body">
          <div class="config-provider-body-inner">
            <form class="config-provider-form" data-provider="${escapeHtml(name)}">
              <label class="field">
                <span class="label-with-tip">${t("form.base_url")}<span class="help-tip" data-tip="${escapeHtml(t("form.base_url_tip"))}">?</span></span>
                <input class="control" name="base_url" value="${escapeHtml(provider.base_url || "")}" placeholder="https://api.example.com" required />
              </label>
              <label class="field">
                <span class="label-with-tip">${t("form.site_url")}<span class="help-tip" data-tip="${escapeHtml(t("form.site_url_tip"))}">?</span></span>
                <input class="control" name="site_url" type="url" value="${escapeHtml(provider.site_url || "")}" placeholder="https://provider.example.com" />
              </label>
              <label class="field">
                <span class="label-with-tip">${t("form.proxy")}<span class="help-tip" data-tip="${escapeHtml(t("form.proxy_tip"))}">?</span></span>
                ${proxyControlInput("proxy", provider.proxy || "", "direct or http://127.0.0.1:8002")}
              </label>
              <label class="field">
                <span class="label-with-tip">${t("form.user_agent")}<span class="help-tip" data-tip="${escapeHtml(t("form.ua_tip"))}">?</span></span>
                <input class="control" name="user_agent" value="${escapeHtml(provider.user_agent || "")}" placeholder="${escapeHtml(t("prov.inherit_proxy_default"))}" />
              </label>
              <label class="field">
                <span class="label-with-tip">${t("form.priority")}<span class="help-tip" data-tip="${escapeHtml(t("form.priority_tip"))}">?</span></span>
                <input class="control" name="priority" type="number" min="-1000" max="1000" step="1" value="${escapeHtml(provider.priority ?? 0)}" />
              </label>
              <label class="check-field">
                <span class="toggle-switch"><input type="checkbox" name="enabled" ${isEnabled ? "checked" : ""} /><span class="slider"></span></span>
                <span class="label-with-tip">${t("form.enabled")}<span class="help-tip" data-tip="${escapeHtml(t("form.enabled_tip"))}">?</span></span>
              </label>
              <div class="provider-skip-probe-row">
                <label class="check-field config-probe-switch" title="${escapeHtml(t("prov.skip_idle_probes_tip"))}">
                  <span class="toggle-switch is-sm"><input type="checkbox" name="skip_idle_probe" ${provider.skip_idle_probe ? "checked" : ""} data-skip-idle-toggle="${escapeHtml(name)}" /><span class="slider"></span></span>
                  <span>${escapeHtml(t("prov.skip_idle_probes"))}</span>
                </label>
                <label class="check-field config-probe-switch" title="${escapeHtml(t("prov.skip_patrol_probes_tip"))}">
                  <span class="toggle-switch is-sm"><input type="checkbox" name="skip_patrol_probe" ${provider.skip_patrol_probe ? "checked" : ""} data-skip-patrol-toggle="${escapeHtml(name)}" /><span class="slider"></span></span>
                  <span>${escapeHtml(t("prov.skip_patrol_probes"))}</span>
                </label>
              </div>
              <button class="button secondary" type="submit">${t("form.save_provider")}</button>
              <button class="button danger icon-action" type="button" data-provider-delete="${escapeHtml(name)}" title="${escapeHtml(t("confirm.delete_provider.title"))}" aria-label="${escapeHtml(t("confirm.delete_provider.title"))}">${iconSvg("trash")}</button>
            </form>

            <div class="masked-key-list">
              ${keys.length ? keys.map((key) => {
                const keyInfo = resolveProviderKeyInfo(name, { keyId: key.key_id, keyIndex: key.index, keyMasked: key.masked });
                const label = keyInfo.keyNumber || requestKeyNumber(key.index) || `Key ${Number(key.index) + 1}`;
                return `
                <span class="tag" title="${escapeHtml(key.key_id || "")}">${escapeHtml(label)} · ${escapeHtml(key.masked || key.key_id || "-")}${keyInfo.groupName ? ` · ${escapeHtml(keyInfo.groupName)}` : ""}</span>
              `; }).join("") : `<span class="muted">${escapeHtml(t("prov.no_keys"))}</span>`}
            </div>

            <form class="config-key-form" data-provider="${escapeHtml(name)}">
              <input class="control" name="key" type="password" autocomplete="off" placeholder="${escapeHtml(t("prov.api_key_ph"))}" required />
              <button class="button secondary" type="submit">${escapeHtml(t("prov.add_key"))}</button>
            </form>

            <div class="format-route-list">
              ${formatRouteItems(formats, name)}
            </div>
          </div>
        </div>
      </article>
    `;
  }

  function formatEditRow(provider, fmt, config) {
    return `
      <form class="format-edit-row" data-provider="${escapeHtml(provider)}" data-format="${escapeHtml(fmt)}">
        <label class="check-field">
          <span class="toggle-switch"><input type="checkbox" name="enabled" ${config.enabled ? "checked" : ""} /><span class="slider"></span></span>
          <span>${escapeHtml(formatLabel(fmt))}</span>
        </label>
        <input class="control" name="path" value="${escapeHtml(config.path || defaultFormatPath(fmt))}" required />
        <button class="button secondary" type="submit">Save</button>
      </form>
    `;
  }

  function formatLabel(fmt) {
    if (fmt === "chat_completions") return "OpenAI Chat Completions";
    if (fmt === "responses") return "OpenAI Responses";
    if (fmt === "anthropic_messages") return "Anthropic Messages";
    if (fmt === "google_generate") return "Google Gemini (generateContent)";
    return String(fmt || "");
  }

  function defaultFormatPath(fmt) {
    if (fmt === "responses") return "/v1/responses";
    if (fmt === "anthropic_messages") return "/v1/messages";
    if (fmt === "google_generate") return "/v1beta/models/{model}:generateContent";
    return "/v1/chat/completions";
  }

  function bindConfigProviderForms(root) {
    root.querySelectorAll(".config-provider-card.collapsible-card").forEach((card) => {
      if (card.dataset.boundcollapsible) return;
      card.dataset.boundcollapsible = "1";
      const providerName = card.querySelector(".provider-name")?.textContent || "";
      const storageKey = `proxyConsoleFold_provider_${providerName}`;
      try {
        if (localStorage.getItem(storageKey) === "1") card.classList.add("is-open");
      } catch (_e) {}
      const header = card.querySelector(".collapsible-card-header");
      if (header) {
        header.addEventListener("click", (event) => {
          if (event.target.closest("input, button, select, .help-tip, .toggle-switch, .capsule-toggle")) return;
          const willOpen = !card.classList.contains("is-open");
          card.classList.toggle("is-open");
          try {
            localStorage.setItem(storageKey, willOpen ? "1" : "0");
          } catch (_e) {}
          if (willOpen) {
            requestAnimationFrame(() => {
              const rect = card.getBoundingClientRect();
              if (rect.bottom > window.innerHeight) {
                card.scrollIntoView({ behavior: "smooth", block: "nearest" });
              }
            });
          }
        });
      }
    });
    root.querySelectorAll("[data-provider-delete]").forEach((button) => {
      if (button.dataset.bounddataproviderdelete) return;
      button.dataset.bounddataproviderdelete = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.providerDelete || "";
        if (!provider) return;
        const confirmed = await openConfirmDialog({
          title: t("confirm.delete_provider.title"),
          message: t("confirm.delete_provider.msg", { provider }),
          acceptLabel: t("confirm.delete"),
        });
        if (!confirmed) return;
        await runOptimisticConfigAction(
          button,
          () => apiPost(`/-/admin/providers/${encodeURIComponent(provider)}/delete`, { confirm: "delete_provider" }),
          {
            resourceKey: `provider:${provider}`,
            apply: (config) => {
              if (config.providers?.[provider]) config.providers[provider].pending_delete = true;
            },
          },
          {
            locateRoot: () => root.querySelector(`[data-provider-delete="${CSS.escape(provider)}"]`),
            onSuccess: () => {
              state.openProviderDetails.delete(provider);
              state.openProviderEditors.delete(provider);
              if (state.providerDrawerName === provider) closeProviderDrawer();
              if (state.data.status?.router?.providers) delete state.data.status.router.providers[provider];
              state.forceProvidersRender = true;
              renderAll();
              setNotice(t("notice.provider_deleted", { provider }), "ok");
            },
            onError: (err) => setNotice(t("notice.delete_provider_failed", { error: err.message })),
          },
        );
      });
    });

    root.querySelectorAll("[data-hot-priority-apply]").forEach((button) => {
      if (button.dataset.boundHotPriority) return;
      button.dataset.boundHotPriority = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.hotPriorityApply || "";
        if (!provider) return;
        const input = root.querySelector(`[data-hot-priority="${CSS.escape(provider)}"]`);
        if (!input) return;
        const priority = Number(input.value || 0);
        const resourceKey = `provider-priority:${provider}`;
        if (pendingRuntimeMutations.has(resourceKey)) return;
        pendingRuntimeMutations.add(resourceKey);
        const runtime = state.data.status?.router?.providers?.[provider];
        const previousPriority = runtime?.priority;
        const previousOverride = runtime?.priority_override_active;
        const previousTop = runtime?.top_priority_active;
        const previousTopRank = runtime?.top_priority_rank;
        if (runtime) {
          runtime.priority = priority;
          runtime.priority_override_active = true;
          runtime.top_priority_active = false;
          runtime.top_priority_rank = null;
        }
        state.forceProvidersRender = true;
        renderAll();
        renderProviderDrawer({ force: true });
        const currentButton = () => root.querySelector(`[data-hot-priority-apply="${CSS.escape(provider)}"]`);
        setMutationBusy(currentButton(), true);
        try {
          const result = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/priority`, { priority });
          applyMutationResult(result, { drawer: true });
          setNotice(t("notice.priority_hot_updated", { provider, priority }), "ok");
          scheduleBackgroundRefresh({ quiet: true, preserveNotice: true });
        } catch (err) {
          if (runtime) {
            runtime.priority = previousPriority;
            runtime.priority_override_active = previousOverride;
            runtime.top_priority_active = previousTop;
            runtime.top_priority_rank = previousTopRank;
          }
          state.forceProvidersRender = true;
          renderAll();
          renderProviderDrawer({ force: true });
          const restoredInput = root.querySelector(`[data-hot-priority="${CSS.escape(provider)}"]`);
          if (restoredInput) {
            restoredInput.value = String(priority);
            restoredInput.focus();
          }
          setNotice(t("notice.priority_hot_failed", { error: err.message }), "bad");
        } finally {
          pendingRuntimeMutations.delete(resourceKey);
          setMutationBusy(currentButton(), false);
        }
      });
    });

    // Enter inside the routing-tab priority input applies the same hot update,
    // so the flow is: type a number, press Enter, done.
    root.querySelectorAll("[data-hot-priority]").forEach((input) => {
      if (input.dataset.boundHotPriorityEnter) return;
      input.dataset.boundHotPriorityEnter = "1";
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        const provider = input.dataset.hotPriority || "";
        root.querySelector(`[data-hot-priority-apply="${CSS.escape(provider)}"]`)?.click();
      });
    });

    root.querySelectorAll(".config-provider-form").forEach((form) => {
      if (form.dataset.boundconfigproviderform) return;
      form.dataset.boundconfigproviderform = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const provider = form.dataset.provider || "";
        const payload = {
          base_url: String(form.elements.base_url.value || "").trim(),
          site_url: String(form.elements.site_url?.value || "").trim(),
          proxy: String(form.elements.proxy.value || "").trim(),
          user_agent: String(form.elements.user_agent?.value || "").trim(),
          priority: Number(form.elements.priority.value || 0),
          enabled: Boolean(form.elements.enabled.checked),
        };
        if (form.elements.skip_idle_probe) {
          payload.skip_idle_probe = Boolean(form.elements.skip_idle_probe.checked);
        }
        if (form.elements.skip_patrol_probe) {
          payload.skip_patrol_probe = Boolean(form.elements.skip_patrol_probe.checked);
        }
        // Header whitelist lives only on the drawer form; the providers-page
        // card form must not wipe a configured list by omitting the field.
        if (form.elements.forward_client_headers) {
          const rawHeaders = String(form.elements.forward_client_headers.value || "").trim();
          payload.forward_client_headers = rawHeaders
            ? rawHeaders.split(",").map((part) => part.trim()).filter(Boolean)
            : [];
        }
        await runConfigMutation(form, async () => {
          const result = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, payload);
          setNotice(t("notice.provider_updated", { provider }), "ok");
          return result;
        }, {
          resourceKey: `provider:${provider}`,
          apply: (config) => {
            if (config.providers?.[provider]) Object.assign(config.providers[provider], payload);
          },
        });
      });
    });

    // Skip-probe capsule toggles — instant hot-reload without full form submit.
    root.querySelectorAll("[data-skip-idle-toggle], [data-skip-patrol-toggle]").forEach((toggle) => {
      if (toggle.dataset.boundskipprobe) return;
      toggle.dataset.boundskipprobe = "1";
      toggle.addEventListener("change", async () => {
        const provider = toggle.dataset.skipIdleToggle || toggle.dataset.skipPatrolToggle || "";
        if (!provider) return;
        const field = toggle.dataset.skipIdleToggle ? "skip_idle_probe" : "skip_patrol_probe";
        const value = Boolean(toggle.checked);
        const selector = toggle.dataset.skipIdleToggle ? "data-skip-idle-toggle" : "data-skip-patrol-toggle";
        await runOptimisticConfigAction(
          toggle,
          () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, { [field]: value }),
          {
            resourceKey: `provider:${provider}`,
            apply: (config) => {
              if (config.providers?.[provider]) config.providers[provider][field] = value;
            },
          },
          {
            locateRoot: () => root.querySelector(`[${selector}="${CSS.escape(provider)}"]`),
            onSuccess: () => setNotice(
              t(value ? "notice.provider_flag_on" : "notice.provider_flag_off", {
                provider,
                field: t(toggle.dataset.skipIdleToggle ? "prov.skip_idle_probes" : "prov.skip_patrol_probes"),
              }),
              "ok",
            ),
            onError: (err) => setNotice(t("notice.provider_flag_failed", { error: err.message }), "bad"),
          },
        );
      });
    });

    // Drawer behavior-flag switches (enabled, reasoning/thinking force flags,
    // unknown-model assumption) — same instant-PATCH-with-rollback flow as the
    // skip-probe toggles, keyed by field so each switch tracks its own state.
    root.querySelectorAll("[data-provider-flag]").forEach((toggle) => {
      if (toggle.dataset.boundproviderflag) return;
      toggle.dataset.boundproviderflag = "1";
      toggle.addEventListener("change", async () => {
        const provider = toggle.dataset.providerFlag || "";
        const field = toggle.dataset.flagField || "";
        if (!provider || !field) return;
        const value = Boolean(toggle.checked);
        const labelKey = {
          enabled: "prov.provider_enabled",
          force_reasoning_content: "prov.config.force_reasoning",
          force_anthropic_thinking: "prov.config.force_thinking",
          assume_supports_unknown_models: "prov.config.assume_unknown",
          skip_cooldown: "prov.config.skip_cooldown",
        }[field] || field;
        await runOptimisticConfigAction(
          toggle,
          () => apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}`, { [field]: value }),
          {
            resourceKey: `provider:${provider}`,
            apply: (config) => {
              if (config.providers?.[provider]) config.providers[provider][field] = value;
            },
          },
          {
            locateRoot: () => root.querySelector(`[data-provider-flag="${CSS.escape(provider)}"][data-flag-field="${field}"]`),
            onSuccess: () => setNotice(
              t(value ? "notice.provider_flag_on" : "notice.provider_flag_off", { provider, field: t(labelKey) }),
              "ok",
            ),
            onError: (err) => setNotice(t("notice.provider_flag_failed", { error: err.message }), "bad"),
          },
        );
      });
    });

    root.querySelectorAll(".config-key-form").forEach((form) => {
      if (form.dataset.boundconfigkeyform) return;
      form.dataset.boundconfigkeyform = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const provider = form.dataset.provider || "";
        const key = String(form.elements.key.value || "").trim();
        const proxy = String(form.elements.proxy?.value || "").trim();
        const payload = { key };
        if (form.elements.group_id) payload.group_id = form.elements.group_id.value;
        if (proxy) payload.proxy = proxy;
        const saved = await runConfigMutation(form, async () => {
          const result = await apiPost(`/-/admin/providers/${encodeURIComponent(provider)}/keys`, payload);
          setNotice(t("notice.key_added", { provider }), "ok");
          return result;
        }, {
          resourceKey: `provider-key-list:${provider}`,
          apply: (config) => appendPendingKey(config, provider, payload),
        });
        if (saved) {
          resetLiveForm(
            root,
            `.config-key-form[data-provider="${CSS.escape(provider)}"]`,
          );
        }
      });
    });

    root.querySelectorAll(".key-proxy-row").forEach((form) => {
      if (form.dataset.boundkeyproxyrow) return;
      form.dataset.boundkeyproxyrow = "1";
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const provider = form.dataset.provider || "";
        const keyIndex = String(form.dataset.keyIndex || "").trim();
        const proxy = String(form.elements.proxy.value || "").trim();
        const models = keyModelsPatchValue(form.elements.models?.value || "");
        await runConfigMutation(form, async () => {
          const result = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/keys/${encodeURIComponent(keyIndex)}`, { proxy, models });
          setNotice(t("notice.key_proxy_updated", { index: keyIndex, provider }), "ok");
          return result;
        }, {
          resourceKey: `key:${provider}:${keyIndex}`,
          apply: (config) => {
            const keys = config.providers?.[provider]?.keys;
            if (!Array.isArray(keys)) return;
            const key = keys.find((entry, index) => String(entry?.index ?? index) === keyIndex);
            if (key && typeof key === "object") {
              key.proxy = proxy;
              if (models) key.models = models;
              else delete key.models;
            }
          },
        });
      });
    });

    root.querySelectorAll("[data-provider-variant-edit]").forEach((button) => {
      if (button.dataset.boundprovidervariantedit) return;
      button.dataset.boundprovidervariantedit = "1";
      button.addEventListener("click", () => {
        const provider = button.dataset.providerVariantProvider || "";
        const canonicalModel = button.dataset.providerVariantEdit || "";
        const form = Array.from(root.querySelectorAll(".provider-variant-form"))
          .find((candidate) => candidate.dataset.provider === provider);
        if (!form || !canonicalModel) return;
        const configured = normalizeVariantEntries(
          state.data.config?.models?.provider_model_variants?.[provider]?.[canonicalModel] || [],
        );
        const byModel = new Map(configured.map((entry) => [entry.model, entry.priority]));
        const knownModels = new Set();
        form.querySelectorAll("[data-provider-variant-model]").forEach((checkbox) => {
          const model = String(checkbox.value || "");
          const selected = byModel.has(model);
          knownModels.add(model);
          checkbox.checked = selected;
          const priority = checkbox.closest("[data-provider-variant-option]")?.querySelector("[data-provider-variant-priority]");
          if (priority) {
            priority.disabled = !selected;
            priority.value = String(selected ? byModel.get(model) : 0);
          }
        });
        const custom = configured
          .filter((entry) => !knownModels.has(entry.model))
          .map((entry) => `${entry.model}:${entry.priority ?? 0}`)
          .join(", ");
        const canonicalInput = form.elements.namedItem("canonical_model");
        const variantsInput = form.elements.namedItem("variants");
        if (!canonicalInput || !variantsInput) return;
        canonicalInput.value = canonicalModel;
        // The canonical stays editable: renaming an alias moves its key, and
        // dataset.editingCanonical remembers the stored id for the submit.
        variantsInput.value = custom;
        form.dataset.editingCanonical = canonicalModel;
        const editor = form.closest(".provider-model-inline-editor");
        if (editor) editor.open = true;
        form.scrollIntoView?.({ block: "nearest" });
      });
    });

    root.querySelectorAll("[data-provider-variant-delete]").forEach((button) => {
      if (button.dataset.boundprovidervariantdelete) return;
      button.dataset.boundprovidervariantdelete = "1";
      button.addEventListener("click", async () => {
        const provider = button.dataset.providerVariantProvider || "";
        const canonicalModel = button.dataset.providerVariantDelete || "";
        if (!provider || !canonicalModel) return;
        const confirmed = await openConfirmDialog({
          title: t("confirm.delete_alias.title"),
          message: t("confirm.delete_alias.msg", { model: canonicalModel, provider }),
          acceptLabel: t("confirm.delete"),
        });
        if (!confirmed) return;
        await runOptimisticConfigAction(
          button,
          () => apiPatch(
            `/-/admin/providers/${encodeURIComponent(provider)}/models/${encodeURIComponent(canonicalModel)}/variants`,
            { variants: [] },
          ),
          {
            resourceKey: `model-variants:${provider}:${canonicalModel}`,
            apply: (config) => {
              const providerVariants = config.models?.provider_model_variants?.[provider];
              if (!providerVariants) return;
              delete providerVariants[canonicalModel];
              if (!Object.keys(providerVariants).length) delete config.models.provider_model_variants[provider];
            },
          },
          {
            locateRoot: () => root.querySelector(
              `[data-provider-variant-delete="${CSS.escape(canonicalModel)}"][data-provider-variant-provider="${CSS.escape(provider)}"]`,
            ),
            onSuccess: () => setNotice(t("notice.model_alias_deleted", { model: canonicalModel, provider }), "ok"),
            onError: (err) => setNotice(t("notice.failed", { error: err.message }), "bad"),
          },
        );
      });
    });

    root.querySelectorAll(".provider-variant-form").forEach((form) => {
      if (form.dataset.boundprovidervariantform) return;
      form.dataset.boundprovidervariantform = "1";
      const search = form.querySelector("[data-provider-variant-search]");
      search?.addEventListener("input", () => {
        const query = String(search.value || "").trim().toLowerCase();
        form.querySelectorAll("[data-provider-variant-option]").forEach((option) => {
          option.hidden = Boolean(query && !String(option.dataset.searchText || "").includes(query));
        });
      });
      form.querySelectorAll("[data-provider-variant-model]").forEach((checkbox) => {
        checkbox.addEventListener("change", () => {
          const priority = checkbox.closest("[data-provider-variant-option]")?.querySelector("[data-provider-variant-priority]");
          if (priority) priority.disabled = !checkbox.checked;
        });
      });
      form.addEventListener("reset", () => {
        window.setTimeout(() => {
          form.elements.canonical_model.readOnly = false;
          delete form.dataset.editingCanonical;
          form.querySelectorAll("[data-provider-variant-option]").forEach((option) => { option.hidden = false; });
          form.querySelectorAll("[data-provider-variant-priority]").forEach((priority) => { priority.disabled = true; });
        }, 0);
      });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const provider = form.dataset.provider || "";
        const canonicalModel = String(form.elements.canonical_model?.value || "").trim();
        const variantsByModel = new Map();
        form.querySelectorAll("[data-provider-variant-model]:checked").forEach((checkbox) => {
          const model = String(checkbox.value || "").trim();
          const priority = Number(checkbox.closest("[data-provider-variant-option]")?.querySelector("[data-provider-variant-priority]")?.value || 0);
          if (model) variantsByModel.set(model, { model, priority: Number.isFinite(priority) ? priority : 0 });
        });
        parseModelVariants(form.elements.variants?.value || "").forEach((entry) => {
          if (!variantsByModel.has(entry.model)) variantsByModel.set(entry.model, entry);
        });
        const variants = Array.from(variantsByModel.values());
        if (!provider || !canonicalModel) return;
        // One write plan for both doors: the alias disclosure and the catalog
        // editor rename a group the same way (new key first, then the emptied
        // old one), so a rename from either side lands identically.
        const plan = planVariantGroupSave({
          canonical: form.dataset.editingCanonical || canonicalModel,
          nextModel: canonicalModel,
          variants,
          taken: providerCatalogTakenIds(provider, form.dataset.editingCanonical || canonicalModel),
        });
        if (!plan.writes.length) return;
        if (plan.clash && !(await confirmCatalogRenameClash(plan.clash))) return;
        const saved = await runConfigMutation(form, async () => {
          let result = null;
          for (const write of plan.writes) {
            result = await apiPatch(
              `/-/admin/providers/${encodeURIComponent(provider)}/models/${encodeURIComponent(write.model)}/variants`,
              { variants: write.variants },
            );
          }
          setNotice(
            plan.renamed
              ? t("notice.model_alias_renamed", { from: plan.id, to: plan.nextId, provider })
              : t("notice.model_alias_saved", { model: plan.nextId, provider }),
            "ok",
          );
          return result;
        }, {
          resourceKey: `model-variants:${provider}:${plan.id}`,
          apply: (config) => {
            const modelsConfig = config.models ||= {};
            const providerVariants = (modelsConfig.provider_model_variants ||= {});
            const groups = (providerVariants[provider] ||= {});
            plan.writes.forEach((write) => {
              if (write.variants.length) groups[write.model] = structuredClone(write.variants);
              else delete groups[write.model];
            });
            if (!Object.keys(groups).length) delete providerVariants[provider];
          },
        });
        if (saved) {
          const liveForm = Array.from(root.querySelectorAll(".provider-variant-form"))
            .find((candidate) => candidate.dataset.provider === provider);
          liveForm?.reset();
        }
      });
    });

    root.querySelectorAll(".format-route.is-interactive").forEach((card) => {
      if (card.dataset.boundformatrouteisinteractive) return;
      card.dataset.boundformatrouteisinteractive = "1";
      const provider = card.dataset.formatProvider || "";
      const fmt = card.dataset.format || "";
      const label = card.querySelector(".format-route-main b")?.textContent || formatLabel(fmt) || fmt;

      const toggle = async () => {
        const nextEnabled = card.dataset.formatEnabled !== "1";
        await runFormatMutation(card, async () => {
          const resp = await apiPatch(`/-/admin/providers/${encodeURIComponent(provider)}/formats/${encodeURIComponent(fmt)}`, { enabled: nextEnabled });
          setNotice(t("notice.format_toggled", { provider, format: fmt, state: nextEnabled ? t("notice.enabled") : t("notice.disabled") }), "ok");
          return resp;
        }, {
          resourceKey: `provider-format:${provider}:${fmt}`,
          apply: (config) => {
            const formatConfig = config.providers?.[provider]?.formats?.[fmt];
            if (formatConfig) formatConfig.enabled = nextEnabled;
          },
        });
      };

      const editPath = () => {
        openProviderFormatPathModal({
          provider,
          fmt,
          label,
          path: card.dataset.formatPath || defaultFormatPath(fmt),
          enabled: card.dataset.formatEnabled === "1",
          ownerCard: card,
        });
      };

      card.querySelector("[data-format-path-edit]")?.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        editPath();
      });

      card.querySelector("[data-format-toggle]")?.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        toggle();
      });

      card.addEventListener("keydown", (event) => {
        if (event.key === "F2") {
          event.preventDefault();
          editPath();
        }
      });
    });
  }

  async function runFormatMutation(card, operation, optimistic = null) {
    const provider = card?.dataset?.formatProvider || "";
    const fmt = card?.dataset?.format || "";
    const locateCard = liveElementLocator(card, () => (
      qsa(".format-route.is-interactive").find((candidate) => (
        candidate.dataset.formatProvider === provider && candidate.dataset.format === fmt
      )) || null
    ));
    const mutation = optimistic
      ? beginOptimisticConfigMutation(optimistic.resourceKey, optimistic.apply)
      : null;
    if (optimistic && !mutation) return false;
    const finishBusy = mutationBusyTracker.start(locateCard);
    try {
      setNotice(t("notice.saving"), "info", { key: "mutation:format", sticky: true });
      const result = await operation();
      if (mutation && result?.config !== undefined) {
        if (!confirmOptimisticConfigMutation(mutation, result.config, { render: false })) return false;
      } else if (mutation) {
        rejectOptimisticConfigMutation(mutation);
      }
      // Clear dirty state — the mutation has been saved to the server.
      clearAllDirty();
      const applied = applyMutationResult(result, {
        drawer: true,
        skipConfig: Boolean(mutation && result?.config !== undefined),
      });
      if (!applied) {
        state.data.version = Number(state.data.version || 0) + 1;
        state.forceConfigRender = true;
        state.forceProvidersRender = true;
        state.forceModelCapsRender = true;
        renderAll();
        renderProviderDrawer({ force: true });
      }
      setNotice(t("notice.saved"), "ok", { key: "mutation:format" });
      scheduleBackgroundRefresh({ quiet: true, preserveNotice: true, staticData: true });
      return true;
    } catch (err) {
      if (mutation) rejectOptimisticConfigMutation(mutation);
      setNotice(t("notice.format_update_failed", { error: err.message }), "bad", { key: "mutation:format" });
      return false;
    } finally {
      finishBusy();
    }
  }

  async function runConfigMutation(form, operation, optimistic = null) {
    const mutationScope = configRefreshCoordinator.beginMutation();
    const locateForm = formLocator(form);
    const formSnapshot = captureFormState(form);
    const mutation = optimistic
      ? beginOptimisticConfigMutation(optimistic.resourceKey, optimistic.apply, { drawer: optimistic.drawer !== false })
      : null;
    if (optimistic && !mutation) {
      mutationScope.finish();
      return false;
    }
    const finishBusy = mutationBusyTracker.start(locateForm);
    try {
      setNotice(t("notice.saving"), "info", { key: "mutation:config", sticky: true });
      const result = await operation();
      if (mutation && result?.config !== undefined) {
        if (!confirmOptimisticConfigMutation(mutation, result.config, { render: false })) return false;
      } else if (mutation) {
        rejectOptimisticConfigMutation(mutation, { drawer: optimistic?.drawer !== false });
      }
      // Clear dirty state for all tracked containers — the mutation has been
      // saved to the server and the forced re-render below will show new values.
      clearAllDirty();
      if (document.activeElement && typeof document.activeElement.blur === "function") {
        document.activeElement.blur();
      }
      const applied = applyMutationResult(result, {
        drawer: Boolean(state.providerDrawerName),
        skipConfig: Boolean(mutation && result?.config !== undefined),
      });
      if (!applied) {
        state.forceConfigRender = true;
        state.forceModelRoutesRender = true;
        renderAll({ force: true });
        if (state.providerDrawerName) renderProviderDrawer({ force: true });
      }
      setNotice(t("notice.saved"), "ok", { key: "mutation:config" });
      scheduleBackgroundRefresh({
        quiet: true,
        preserveNotice: true,
        staticData: true,
        staticDomains: result?.config !== undefined ? POST_CONFIG_MUTATION_DOMAINS : null,
      });
      return true;
    } catch (err) {
      if (mutation) {
        rejectOptimisticConfigMutation(mutation, { drawer: optimistic?.drawer !== false });
        restoreFormState(locateForm(), formSnapshot);
      }
      setNotice(t("notice.config_update_failed", { error: err.message }), "bad", { key: "mutation:config" });
      return false;
    } finally {
      mutationScope.finish();
      finishBusy();
      // Optimistic toggle actions should not leave their host container marked
      // dirty in _dirtyContainers and stall subsequent capability/status updates.
      clearDirty("#providerDrawer");
      clearDirty("#providersTable");
    }
  }

  function table(headers, rows, options = {}) {
    const mono = new Set(options.monospaceCols || []);
    const html = new Set(options.htmlCols || []);
    return `
      <table>
        <thead><tr>${headers.map((h) => `<th>${escapeHtml(h)}</th>`).join("")}</tr></thead>
        <tbody>
          ${rows.map((row) => `
            <tr>${row.map((cell, idx) => `<td class="${mono.has(idx) ? "mono" : ""}">${html.has(idx) ? cell : escapeHtml(cell)}</td>`).join("")}</tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }

  // Last successfully loaded request detail. The result band's jump buttons
  // read their target from here instead of re-parsing the rendered DOM.
  let _currentRequestDetail = null;

  async function openRequestDetail(requestId) {
    if (!requestId) return;
    state.detailDrawerReturn = null;
    if (el("providerDrawer")?.classList.contains("is-open") && state.providerDrawerName) {
      state.detailDrawerReturn = {
        type: "provider",
        name: state.providerDrawerName,
        tab: state.providerDrawerTab || "overview",
      };
    } else if (el("modelDrawer")?.classList.contains("is-open")) {
      const modelName = el("modelDrawerTitle")?.textContent || "";
      if (modelName) {
        state.detailDrawerReturn = { type: "model", name: modelName, mode: state.modelDrawerMode || "summary" };
      }
    }
    closeProviderDrawer();
    closeModelDrawer();
    const drawer = el("detailDrawer");
    drawer.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");
    el("drawerSubtitle").textContent = requestId;
    updateDOM(el("drawerBody"), `<div class="empty">${escapeHtml(t("req.detail_loading"))}</div>`);
    const { seq, signal } = _requestDetailLoader.start();
    try {
      const detail = await apiGet(`/-/admin/requests/${encodeURIComponent(requestId)}`, { signal });
      if (!_requestDetailLoader.isCurrent(seq)) return;
      _requestDetailLoader.succeed(seq);
      _currentRequestDetail = detail && typeof detail === "object" ? detail : null;
      renderDrawer(detail);
    } catch (err) {
      if (!_requestDetailLoader.fail(seq, err)) return;
      _currentRequestDetail = null;
      updateDOM(el("drawerBody"), `<div class="notice">${escapeHtml(t("req.detail_failed", { error: err.message }))}</div>`);
    }
  }

  function renderDrawer(detail) {
    const attempts = Array.isArray(detail.attempts) ? detail.attempts : [];
    const summary = detail.routing_summary || {};
    const usage = usageFrom(detail);
    const firstEvent = firstByteMsFromRequest(detail);
    const outcome = summary.outcome || "unknown";
    const routeTone = routeOutcomeTone(outcome);
    const clientKeyTitle = [String(detail.client_key_name || "").trim(), String(detail.client_key_masked || "").trim()]
      .filter(Boolean)
      .join(" · ");
    const traceEvents = Array.isArray(detail.routing_trace) ? detail.routing_trace : [];
    const finalAttempt = [...attempts].reverse().find((a) => a && a.outcome === "success" && (!summary.final_provider || a.provider === summary.final_provider))
      || [...attempts].reverse().find((a) => a && (!summary.final_provider || a.provider === summary.final_provider))
      || null;
    const finalSelectedEvent = [...traceEvents].reverse().find((ev) => ev?.code === "selected" && (!summary.final_provider || ev.provider === summary.final_provider)) || null;
    const finalKeyInfo = summary.final_provider ? resolveProviderKeyInfo(summary.final_provider, {
      keyId: finalAttempt?.key_id || finalSelectedEvent?.key_id || "",
      keyIndex: finalAttempt?.key_index ?? finalSelectedEvent?.key_index ?? null,
      keyMasked: finalAttempt?.key_masked || finalSelectedEvent?.key_masked || "",
      fallbackGroupName: finalSelectedEvent?.key_group || "",
    }) : null;
    const finalProviderMarkup = finalKeyInfo && (finalKeyInfo.keyNumber || finalKeyInfo.masked || finalKeyInfo.groupName)
      ? `<div class="request-result-provider-detail"><div class="request-result-provider-head"><strong>${escapeHtml(summary.final_provider)}</strong>${finalKeyInfo.groupName ? keyGroupPill(finalKeyInfo.groupName, finalKeyInfo.groupIndex, { compact: true }) : ""}</div>${(finalKeyInfo.keyNumber || finalKeyInfo.masked) ? `<span class="request-result-provider-meta">${finalKeyInfo.keyNumber ? `<span class="request-result-key-tag mono">${escapeHtml(finalKeyInfo.keyNumber)}</span>` : ""}${finalKeyInfo.masked ? `<code class="mono">${escapeHtml(finalKeyInfo.masked)}</code>` : ""}</span>` : ""}</div>`
      : "";
    el("drawerSubtitle").textContent = `${detail.request_id || "-"} / ${detail.state || "unknown"}`;
    updateDOM(el("drawerBody"), `
      <section class="request-result-band tone-${escapeHtml(requestTone(detail))} outcome-${escapeHtml(routeTone)}${clientKeyTitle ? " has-client-key" : ""}">
        <div class="request-result-status">
          ${statusBadge(detail.status || detail.state, detail.status_code || "")}
          <span class="request-detail-route-chip tone-${escapeHtml(routeTone)}">${iconSvg(routeOutcomeIcon(outcome))}${escapeHtml(routeOutcomeLabel(outcome))}</span>
        </div>
        <div class="request-result-stats">
          ${requestResultStat({
            kind: "model",
            icon: "boxes",
            label: t("req.col_model"),
            value: detail.model || "",
            mono: true,
            jump: "model",
          })}
          ${requestResultStat({
            kind: "provider",
            icon: "server",
            label: t("req.summary_final_provider"),
            value: summary.final_provider || "",
            markup: finalProviderMarkup,
            jump: "provider",
            tip: [summary.final_provider, finalKeyInfo?.keyNumber, finalKeyInfo?.masked, finalKeyInfo?.groupName].filter(Boolean).join(" · "),
          })}
          ${clientKeyTitle ? requestResultStat({
            kind: "client-key",
            icon: "key-round",
            label: t("req.meta_client_key"),
            value: clientKeyTitle,
            jump: detail.client_key_id ? "client-key" : "",
            tip: clientKeyTitle,
          }) : ""}
          ${requestResultStat({
            kind: "latency",
            icon: "clock",
            label: t("req.col_latency"),
            value: `${firstEvent ? fmtCompactMs(firstEvent) : "-"} / ${fmtCompactMs(detail.duration_ms)}`,
            mono: true,
          })}
          ${requestResultStat({
            kind: "cost",
            icon: "dollar",
            label: t("req.col_cost"),
            markup: renderCost({ ...detail, cost_usd: usage.cost_usd }, { compact: true }),
          })}
        </div>
        <p class="request-result-message tone-${escapeHtml(routeTone)}">${iconSvg(routeOutcomeIcon(outcome))}<span>${requestResultHeadlineMarkup(summary.headline || detail.error || "-")}</span></p>
      </section>
      ${renderRequestIssuePanel(detail, attempts, summary)}
      ${renderRoutingTrace(detail.routing_trace, {
        clientFormat: detail.client_format || "",
        finalFormat: summary.final_upstream_format || "",
      })}
      ${renderUsageComposition(detail)}
      <section class="request-attempts-section">
        <h3 class="drawer-section-title request-attempts-title"><span>${escapeHtml(t("req.attempts"))}</span><strong>${escapeHtml(fmtInt(attempts.length))}</strong></h3>
        ${renderAttemptsTable(attempts, detail)}
      </section>
      ${renderRequestMetadata(detail)}
    `);
  }

  function requestResultHeadlineMarkup(value) {
    return messageMarkup(String(value || "-").replace(/;\s+/g, ". "));
  }

  /**
   * One cell of the request result band.
   *
   * Cells with a destination (`jump`) render as real <button> elements so
   * keyboard users get Enter/Space activation and a focus ring for free. Cells
   * without one keep the original <div> markup. Every cell carries a stable
   * `request-result-stat--<kind>` modifier: the band's column count changes when
   * a client key is present, so positional selectors (nth-of-type) are unsafe.
   */
  function requestResultStat({ kind, icon, label, value = "", markup = "", mono = false, jump = "", tip = "" }) {
    const body = markup || `<strong class="${mono ? "mono" : ""}">${escapeHtml(value || "-")}</strong>`;
    const baseClass = `request-result-stat request-result-stat--${kind}`;
    if (!jump) {
      const titleAttr = tip ? ` title="${escapeHtml(tip)}"` : "";
      return `<div class="${baseClass}"${titleAttr}>${iconSvg(icon)}<span><small>${escapeHtml(label)}</small>${body}</span></div>`;
    }
    const action = t(`req.jump_${jump.replace("-", "_")}`);
    const title = [tip, action].filter(Boolean).join(" · ");
    // The glyph rides inside the label row instead of being absolutely
    // positioned over it: at this drawer width the label is only a few
    // characters wide and an overlay clipped it ("最终提供" instead of
    // "最终提供商").
    return `<button class="${baseClass} is-jumpable" type="button" data-request-stat-jump="${escapeHtml(jump)}" title="${escapeHtml(title)}" aria-label="${escapeHtml(`${label}: ${value || "-"} — ${action}`)}">${iconSvg(icon)}<span><small>${escapeHtml(label)}<i class="request-result-jump-glyph" aria-hidden="true">${iconSvg("arrow-up-right")}</i></small>${body}</span></button>`;
  }

  // ---- Result-band jumps -------------------------------------------------
  // Each destination lives in another view, and the provider / model-usage /
  // client-key drawers all close the request drawer when they open. The return
  // affordance is therefore stored on the destination drawer itself (dataset),
  // not in global state: opening a drawer never clears it, closing that drawer
  // does, so a stale "back to request" can never leak into an unrelated visit.
  const DRAWER_RETURN_TARGETS = [
    ["providerDrawer", "providerDrawerReturnButton"],
    ["modelDrawer", "modelDrawerReturnButton"],
    ["keyDrawer", "keyDrawerReturnButton"],
  ];

  function syncDrawerReturnButtons() {
    DRAWER_RETURN_TARGETS.forEach(([drawerId, buttonId]) => {
      const drawer = el(drawerId);
      const button = el(buttonId);
      if (!drawer || !button) return;
      const requestId = drawer.dataset.returnRequest || "";
      button.hidden = !requestId;
      if (!requestId) return;
      const label = t("req.back_to_request");
      button.title = label;
      button.setAttribute("aria-label", `${label}: ${requestId}`);
      updateDOM(button, `${iconSvg("arrow-left")}<span>${escapeHtml(label)}</span>`);
    });
  }

  function markDrawerReturn(drawerId, requestId) {
    const drawer = el(drawerId);
    if (!drawer || !requestId) return;
    drawer.dataset.returnRequest = requestId;
    syncDrawerReturnButtons();
  }

  function clearDrawerReturn(drawerId) {
    const drawer = el(drawerId);
    if (!drawer || !drawer.dataset.returnRequest) return;
    delete drawer.dataset.returnRequest;
    syncDrawerReturnButtons();
  }

  function returnToRequest(drawerId) {
    const requestId = el(drawerId)?.dataset.returnRequest || "";
    if (!requestId) return;
    if (drawerId === "providerDrawer") closeProviderDrawer();
    else if (drawerId === "modelDrawer") closeModelDrawer();
    else if (drawerId === "keyDrawer") closeKeyDrawer();
    setView("requests");
    openRequestDetail(requestId);
  }

  async function jumpToRequestModel(model) {
    const name = String(model || "").trim();
    if (!name) return;
    const requestId = _currentRequestDetail?.request_id || "";
    closeDrawer(false);
    setView("config");
    switchConfigTab("models");
    switchStatisticsView("models");
    markDrawerReturn("modelDrawer", requestId);
    await openUsageModelDrawer(name);
  }

  function jumpToRequestProvider(provider) {
    const name = String(provider || "").trim();
    if (!name) return;
    const requestId = _currentRequestDetail?.request_id || "";
    setView("providers");
    openProviderDrawer(name);
    markDrawerReturn("providerDrawer", requestId);
  }

  async function jumpToRequestClientKey(keyId, keyLabel) {
    const id = String(keyId || "").trim();
    if (!id) return;
    const requestId = _currentRequestDetail?.request_id || "";
    closeDrawer(false);
    setView("settings");
    switchSettingsTab("keys");
    const keys = await ensureClientKeysFresh();
    const record = keys.find((item) => String(item?.id ?? "") === id);
    if (!record) {
      // Deleted or re-created since the request was recorded. Landing on the
      // keys tab is still the right destination, but say why the drawer is not
      // opening instead of failing silently.
      setNotice(t("req.jump_client_key_missing", { name: keyLabel || id }), "info");
      return;
    }
    markDrawerReturn("keyDrawer", requestId);
    openKeyDrawer("edit", record);
  }

  function handleRequestStatJump(kind) {
    const detail = _currentRequestDetail;
    if (!detail) return;
    if (kind === "model") jumpToRequestModel(detail.model);
    else if (kind === "provider") jumpToRequestProvider(detail.routing_summary?.final_provider);
    else if (kind === "client-key") jumpToRequestClientKey(detail.client_key_id, detail.client_key_name);
  }

  function renderRequestIssuePanel(detail, attempts, summary) {
    const outcome = String(summary?.outcome || "unknown");
    if (outcome === "direct_success" || (outcome === "unknown" && requestTone(detail) === "success")) return "";
    const failedAttempts = (Array.isArray(attempts) ? attempts : []).filter((attempt) => attempt?.outcome !== "success");
    const failedAttempt = failedAttempts[failedAttempts.length - 1] || {};
    const trace = Array.isArray(detail?.routing_trace) ? detail.routing_trace : [];
    const terminalEvent = [...trace].reverse().find((event) => ["attempt_failed", "no_candidate"].includes(String(event?.code || ""))) || {};
    const recovered = outcome === "recovered";
    const noAttempts = outcome === "no_attempts";
    const ownerRaw = summary?.owner || failedAttempt.failure_owner || terminalEvent.owner || (noAttempts ? "proxy_routing" : "");
    const provider = failedAttempt.provider || terminalEvent.provider || "";
    const stage = failedAttempt.diagnostic_stage || terminalEvent.stage || (noAttempts ? "routing" : "");
    const errorType = failedAttempt.error_type || terminalEvent.error_type || (noAttempts ? terminalEvent.code : "") || "";
    const reason = failedAttempt.reason || terminalEvent.reason || detail?.error || "";
    const httpStatus = failedAttempt.http_status || (!recovered ? detail?.status_code : "") || "";
    const evidence = requestErrorEvidenceSummary(failedAttempt.upstream_error_summary || detail?.error || summary?.headline || reason || "-");
    const stateAction = requestStateActionText(failedAttempt.state_action);
    const facts = [
      ownerRaw ? requestIssueFact("shield", t("req.failure_owner"), requestFailureOwnerLabel(ownerRaw)) : "",
      provider ? requestIssueFact("server", recovered ? t("req.failed_provider") : t("req.provider"), provider) : "",
      stage ? requestIssueFact("layers", t("req.failure_stage"), stage, true) : "",
      (errorType || reason) ? requestIssueFact("alert", t("req.failure_type"), errorType || reason, true) : "",
      httpStatus ? requestIssueFact("info", t("req.failure_http"), String(httpStatus), true) : "",
      stateAction ? requestIssueFact("activity", t("req.failure_state_action"), stateAction, true) : "",
    ].filter(Boolean).join("");
    const tone = recovered ? "warn" : "bad";
    const title = recovered
      ? t("req.recovery_title")
      : noAttempts
        ? t("req.no_attempts_title")
        : t("req.failure_title");
    const label = recovered ? t("req.recovery_locator") : t("req.failure_locator");
    return `
      <section class="request-issue-panel tone-${escapeHtml(tone)}" aria-label="${escapeHtml(label)}">
        <header class="request-issue-head">
          <span class="request-issue-marker">${iconSvg(recovered ? "rotate" : "alert")}</span>
          <div><small>${escapeHtml(label)}</small><h3>${escapeHtml(title)}</h3></div>
        </header>
        ${facts ? `<div class="request-issue-facts">${facts}</div>` : ""}
        <div class="request-issue-evidence"><span>${escapeHtml(t("req.failure_evidence"))}</span><strong>${messageMarkup(evidence)}</strong></div>
        <div class="request-issue-action">${iconSvg("arrow-right")}<span><small>${escapeHtml(t("req.summary_next_action"))}</small><strong>${messageMarkup(summary?.next_action || "-")}</strong></span></div>
      </section>
    `;
  }

  function requestIssueFact(icon, label, value, mono = false) {
    return `<div class="request-issue-fact">${iconSvg(icon)}<span><small>${escapeHtml(label)}</small><strong class="${mono ? "mono" : ""}" title="${escapeHtml(value || "-")}">${escapeHtml(value || "-")}</strong></span></div>`;
  }

  function requestFailureOwnerLabel(owner) {
    const key = {
      upstream: "req.owner_upstream",
      proxy_routing: "req.owner_proxy_routing",
      proxy_session: "req.owner_proxy_session",
      client: "req.owner_client",
    }[String(owner || "").toLowerCase()];
    return key ? t(key) : String(owner || "-");
  }

  function requestErrorEvidenceSummary(value) {
    const text = String(value || "").trim();
    if (!text) return "-";
    let payload = null;
    try {
      payload = JSON.parse(text);
    } catch (error) {
      const jsonStart = text.indexOf("{");
      const jsonEnd = text.lastIndexOf("}");
      if (jsonStart >= 0 && jsonEnd > jsonStart) {
        try {
          payload = JSON.parse(text.slice(jsonStart, jsonEnd + 1));
        } catch (nestedError) {
          payload = null;
        }
      }
    }
    const message = payload?.error?.message
      || payload?.message
      || (typeof payload?.error === "string" ? payload.error : "");
    return String(message || text);
  }

  function requestStateActionText(action) {
    if (!action || typeof action !== "object") return "";
    const parts = [action.action, action.scope].filter(Boolean);
    if (Number(action.cooldown_s || 0) > 0) parts.push(`${fmtInt(action.cooldown_s)}s`);
    if (Number(action.provider_cooldown_s || 0) > 0) parts.push(`provider ${fmtInt(action.provider_cooldown_s)}s`);
    return parts.join(" · ");
  }

  function fmtPriceRate(value) {
    const n = Number(value) || 0;
    if (n <= 0) return "$0";
    // Small per-million rates (cache-hit can be $0.0028) must not round to $0.
    if (n >= 100) return `$${Math.round(n)}`;
    if (n >= 10) return `$${parseFloat(n.toFixed(1))}`;
    if (n >= 1) return `$${parseFloat(n.toFixed(2))}`;
    return `$${parseFloat(n.toFixed(4))}`;
  }

  function renderTokenLegendCacheRate(usage) {
    const inputTokens = Number(usage.input_tokens || 0);
    if (inputTokens <= 0) return "";
    const pct = (Math.max(0, Number(usage.cached_input_tokens || 0)) / inputTokens) * 100;
    const rate = pct >= 10 ? `${Math.round(pct)}%` : `${parseFloat(pct.toFixed(1))}%`;
    return `
      <span data-tip="${escapeHtml(t("tokens.cache_rate_tip"))}" tabindex="0">
        <i class="token-dot token-cached" aria-hidden="true"></i><small>${escapeHtml(t("tokens.cache_rate"))}</small><strong>${escapeHtml(rate)}</strong>
      </span>
    `;
  }

  function renderTokenLegendPrices(value) {
    const pricing = (value && typeof value.pricing_snapshot === "object" && value.pricing_snapshot) || null;
    if (!pricing) return "";
    const parts = [
      `${t("tokens.price_in")} ${fmtPriceRate(pricing.input_per_million)}`,
      `${t("tokens.price_cache_write")} ${fmtPriceRate(pricing.cache_write_per_million)}`,
      `${t("tokens.price_out")} ${fmtPriceRate(pricing.output_per_million)}`,
    ];
    let title = t("tokens.pricing_title", { source: pricing.source || "-" });
    if (Number(pricing.cache_read_per_million) > 0) {
      title += ` · ${t("tokens.price_cache")} ${fmtPriceRate(pricing.cache_read_per_million)}/M`;
    }
    return `
      <span class="token-legend-prices" data-tip="${escapeHtml(title)}" tabindex="0">
        ${parts.map((part) => `<b>${escapeHtml(part)}</b>`).join("")}
        <small>${escapeHtml(t("tokens.pricing_unit"))}</small>
      </span>
    `;
  }

  function renderUsageComposition(value) {
    const usage = usageFrom(value);
    if (usage.total_tokens <= 0 && Number(usage.cost_usd || 0) <= 0) {
      return `
        <section class="usage-composition is-empty" aria-label="${escapeHtml(t("tokens.composition"))}">
          <div class="usage-composition-head"><h3>${escapeHtml(t("tokens.composition"))}</h3><strong>0</strong>${renderCost({ ...value, cost_usd: 0 })}</div>
          <div class="usage-empty-state">${iconSvg("activity")}<span><strong>${escapeHtml(t("req.no_usage"))}</strong><small>${escapeHtml(t("req.no_usage_desc"))}</small></span></div>
        </section>
      `;
    }
    const total = Math.max(1, usage.total_tokens);
    const segments = [
      ["uncached", usage.uncached_input_tokens, t("tokens.uncached")],
      ["cached", usage.cached_input_tokens, t("tokens.cached")],
      ["write", usage.cache_write_tokens, t("tokens.cache_write")],
      ["output", usage.output_tokens, t("tokens.output")],
    ];
    return `
      <section class="usage-composition" aria-label="${escapeHtml(t("tokens.composition"))}">
        <div class="usage-composition-head"><h3>${escapeHtml(t("tokens.composition"))}</h3><strong>${escapeHtml(fmtTokenCount(usage.total_tokens))}</strong>${renderCost({ ...value, cost_usd: usage.cost_usd })}</div>
        <div class="token-composition-bar" role="img" aria-label="${escapeHtml(segments.map(([, count, label]) => `${label} ${fmtInt(count)}`).join(", "))}">
          ${segments.map(([tone, count, label]) => `<i class="token-segment token-${tone}" aria-hidden="true" style="--token-share:${svgNum((count / total) * 100)}%" data-tip="${escapeHtml(`${label}: ${fmtInt(count)}`)}"></i>`).join("")}
        </div>
        <div class="token-composition-legend">
          ${segments.map(([tone, count, label]) => `<span><i class="token-dot token-${tone}" aria-hidden="true"></i><small>${escapeHtml(label)}</small><strong>${escapeHtml(fmtTokenCount(count))}</strong></span>`).join("")}
          ${renderTokenLegendCacheRate(usage)}
          ${usage.reasoning_tokens ? `<span data-tip="${escapeHtml(t("tokens.reasoning_subset"))}" tabindex="0"><i class="token-dot token-reasoning" aria-hidden="true"></i><small>${escapeHtml(t("tokens.reasoning"))}</small><strong>${escapeHtml(fmtTokenCount(usage.reasoning_tokens))}</strong></span>` : ""}
          ${renderTokenLegendPrices(value)}
        </div>
      </section>
    `;
  }

  function renderAttemptsTable(attempts, detail = {}) {
    if (!attempts.length) {
      // A "synthetic" record was closed without a matching start: attempts and
      // duration are unknown, not zero, so say so instead of implying the
      // request stopped before reaching any provider.
      const synthetic = Boolean(detail?.synthetic);
      const title = synthetic ? t("req.synthetic_record") : t("req.no_attempts");
      const desc = synthetic ? t("req.synthetic_record_desc") : t("req.no_attempts_desc");
      return `<div class="request-attempts-empty">${iconSvg("info")}<span><strong>${escapeHtml(title)}</strong><small>${escapeHtml(desc)}</small></span></div>`;
    }
    const traceGroupByAttempt = new Map();
    const traceGroupByProviderKey = new Map();
    const traceSelected = Array.isArray(detail?.routing_trace) ? detail.routing_trace : [];
    traceSelected.forEach((ev) => {
      if (ev?.code !== "selected") return;
      const gname = String(ev.key_group || "").trim();
      if (!gname) return;
      if (ev.attempt_no) traceGroupByAttempt.set(Number(ev.attempt_no), gname);
      if (ev.provider !== undefined && ev.key_index !== undefined) {
        traceGroupByProviderKey.set(`${ev.provider}:${ev.key_index}`, gname);
      }
    });
    return `
      <div class="attempt-table-scroll">
        <table class="attempt-data-table">
          <caption class="sr-only">${escapeHtml(t("req.attempts"))}</caption>
          <thead><tr>
            <th scope="col"># / ${escapeHtml(t("req.attempt_result"))}</th><th scope="col">${escapeHtml(t("req.attempt_provider_key"))}</th><th scope="col">${escapeHtml(t("req.attempt_model"))} / ${escapeHtml(t("req.attempt_format"))}</th><th scope="col">${escapeHtml(t("req.col_latency"))}</th><th scope="col">${escapeHtml(t("req.col_tokens"))} / ${escapeHtml(t("req.col_cost"))}</th>
          </tr></thead>
          <tbody>${attempts.map((attempt) => {
            const usage = usageFrom(attempt);
            const result = attempt.outcome === "success" ? t("req.success") : (attempt.reason || attempt.error_type || t("req.failed"));
            const key = attempt.key_masked || attempt.key_id || "-";
            const fallbackGroup = traceGroupByAttempt.get(Number(attempt.attempt_no))
              || traceGroupByProviderKey.get(`${attempt.provider}:${attempt.key_index}`)
              || "";
            const keyInfo = resolveProviderKeyInfo(attempt.provider, {
              keyId: attempt.key_id,
              keyIndex: attempt.key_index,
              keyMasked: attempt.key_masked,
              fallbackGroupName: fallbackGroup,
            });
            const keyNumber = keyInfo.keyNumber || requestKeyNumber(attempt.key_index);
            const keyDisplay = [keyNumber, key, keyInfo.groupName].filter(Boolean).join(" · ");
            return `<tr class="tone-${attempt.outcome === "success" ? "success" : "danger"}">
              <td><span class="attempt-result-cluster"><strong class="mono">#${escapeHtml(attempt.attempt_no || "-")}</strong><span data-tip="${escapeHtml(attempt.upstream_error_summary || result)}">${badge(result, attempt.outcome === "success" ? "ok" : "bad")}</span></span></td>
              <td><span class="attempt-provider-cluster"><strong>${iconSvg("server")}${escapeHtml(attempt.provider || "-")}</strong><small class="attempt-key-meta" data-tip="${escapeHtml(keyDisplay)}">${keyNumber ? `<b>${escapeHtml(keyNumber)}</b>` : ""}<span class="mono">${escapeHtml(key)}</span>${keyInfo.groupName ? keyGroupPill(keyInfo.groupName, keyInfo.groupIndex, { compact: true }) : ""}</small></span></td>
              <td><span class="attempt-model-cluster"><strong class="mono" data-tip="${escapeHtml(attempt.provider_model || "-")}">${escapeHtml(attempt.provider_model || "-")}</strong><small>${escapeHtml(shortFormatLabel(attempt.upstream_format || "-"))}</small></span></td>
              <td><span class="attempt-timing-cluster mono"><span>${escapeHtml(t("req.attempt_headers"))} <strong>${attempt.upstream_headers_ms ? escapeHtml(fmtCompactMs(attempt.upstream_headers_ms)) : "-"}</strong></span><span>${escapeHtml(t("req.attempt_first_event"))} <strong>${attempt.first_event_ms ? escapeHtml(fmtCompactMs(attempt.first_event_ms)) : "-"}</strong></span><span>${escapeHtml(t("req.attempt_total"))} <strong>${attempt.duration_ms ? escapeHtml(fmtCompactMs(attempt.duration_ms)) : "-"}</strong></span></span></td>
              <td><span class="attempt-usage-cluster"><strong class="mono" data-tip="${escapeHtml(fmtInt(usage.total_tokens))}">${escapeHtml(fmtTokenCount(usage.total_tokens))}</strong>${renderCost({ ...attempt, cost_usd: usage.cost_usd }, { compact: true })}</span></td>
            </tr>`;
          }).join("")}</tbody>
        </table>
      </div>
    `;
  }

  function requestKeyNumber(value) {
    if (value === null || value === undefined || value === "") return "";
    const index = Number(value);
    if (!Number.isInteger(index) || index < 0) return "";
    return t("req.key_number", { index: fmtInt(index + 1) });
  }

  function reasoningEffortText(detail) {
    const clientEffort = String(detail?.reasoning_effort || "");
    let overrideTo = "";
    let overrideFrom = "";
    const attempts = Array.isArray(detail?.attempts) ? detail.attempts : [];
    for (const attempt of attempts) {
      const adaptations = Array.isArray(attempt?.parameter_adaptations) ? attempt.parameter_adaptations : [];
      for (const item of adaptations) {
        if (item?.field === "reasoning_effort" && item.to) {
          overrideTo = String(item.to);
          overrideFrom = String(item.from || "");
        }
      }
    }
    if (overrideTo) {
      const from = overrideFrom || clientEffort;
      return from
        ? `${reasoningEffortLabel(from)} → ${reasoningEffortLabel(overrideTo)}`
        : reasoningEffortLabel(overrideTo);
    }
    return reasoningEffortLabel(clientEffort);
  }

  function renderRequestMetadata(detail) {
    const rows = [
      [t("req.meta_ip"), detail.client_ip || "-"],
      [t("req.meta_ip_source"), detail.client_ip_source || "-"],
      ["User-Agent", detail.user_agent || "-"],
      ["Path", detail.path || "-"],
      [t("req.meta_size"), detail.request_bytes ? `${fmtInt(detail.request_bytes)} B` : "-"],
      [t("req.meta_profile"), detail.request_profile || "plain"],
      [t("req.meta_effort"), reasoningEffortText(detail)],
      [t("req.meta_started"), fmtDate(detail.started_at)],
      [t("req.meta_finished"), fmtDate(detail.finished_at)],
    ];
    return `<details class="request-metadata"><summary>${iconSvg("info")}<span>${escapeHtml(t("req.metadata"))}</span></summary><dl>${rows.map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd class="mono" title="${escapeHtml(value)}">${escapeHtml(value)}</dd>`).join("")}</dl></details>`;
  }

  function renderAttempt(attempt) {
    const ok = attempt.outcome === "success";
    const keyLabel = attempt.key_masked
      ? `key ${attempt.key_index ?? "-"} / ${attempt.key_masked}`
      : `key ${attempt.key_index ?? "-"}`;
    const maskedKey = attempt.key_masked || attempt.key_id || "-";
    const explanation = attempt.routing_explanation || {};
    const diagnosticRows = renderAttemptDiagnostics(attempt);
    return `
      <article class="attempt tone-${escapeHtml(explanation.tone || toneForText(attempt.reason || attempt.error_type || attempt.outcome || ""))}">
        <div class="attempt-head">
          <strong class="mono">#${escapeHtml(attempt.attempt_no || "-")} ${chipList([attempt.provider || "-"])}</strong>
          ${badge(attempt.outcome || "unknown", ok ? "ok" : "bad")}
        </div>
        ${renderAttemptExplanation(explanation)}
        <div class="kv-grid">
          <span>Key</span><span>${escapeHtml(keyLabel)}</span>
          <span>Key ID</span><span>${escapeHtml(maskedKey)}</span>
          <span>Upstream Model ID</span><span class="mono">${escapeHtml(attempt.provider_model || "-")}</span>
          <span>Upstream Format</span><span>${chipList([attempt.upstream_format || "-"])}</span>
          <span>Duration</span><span>${attempt.duration_ms ? escapeHtml(fmtMs(attempt.duration_ms)) : escapeHtml("-")}</span>
          <span>HTTP Status</span><span>${attempt.http_status ? statusBadge("", attempt.http_status) : escapeHtml("-")}</span>
          <span>Tokens</span><span class="mono" title="${escapeHtml(fmtInt(usageFrom(attempt).total_tokens))} tokens">${escapeHtml(fmtTokenCount(usageFrom(attempt).total_tokens))}</span>
          <span>Cost</span><span class="mono">${escapeHtml(fmtCost(usageFrom(attempt).cost_usd))}</span>
          <span>Error Type</span><span>${messageMarkup(attempt.error_type || "-")}</span>
          <span>Reason</span><span>${messageMarkup(attempt.reason || "-")}</span>
          ${diagnosticRows}
        </div>
      </article>
    `;
  }

  function renderAttemptDiagnostics(attempt) {
    const rows = [];
    if (attempt.failure_owner) {
      rows.push(`<span>Failure owner</span><span>${messageMarkup(attempt.failure_owner)}</span>`);
    }
    if (attempt.state_action && typeof attempt.state_action === "object") {
      const action = attempt.state_action;
      const parts = [action.action, action.scope].filter(Boolean);
      if (Number(action.cooldown_s || 0) > 0) parts.push(`${fmtInt(action.cooldown_s)}s`);
      if (Number(action.provider_cooldown_s || 0) > 0) parts.push(`provider ${fmtInt(action.provider_cooldown_s)}s`);
      rows.push(`<span>State action</span><span>${messageMarkup(parts.join(" · ") || "observed")}</span>`);
    }
    if (attempt.diagnostic_stage) {
      rows.push(`<span>Stage</span><span>${messageMarkup(attempt.diagnostic_stage)}</span>`);
    }
    if (attempt.upstream_error_summary) {
      rows.push(`<span>Upstream Error</span><span>${messageMarkup(attempt.upstream_error_summary)}</span>`);
    }
    if (attempt.upstream_error_type) {
      rows.push(`<span>Upstream Type</span><span>${messageMarkup(attempt.upstream_error_type)}</span>`);
    }
    if (attempt.upstream_error_code) {
      rows.push(`<span>Upstream Code</span><span>${messageMarkup(attempt.upstream_error_code)}</span>`);
    }
    if (attempt.upstream_error_param) {
      rows.push(`<span>Upstream Param</span><span>${messageMarkup(attempt.upstream_error_param)}</span>`);
    }
    return rows.join("");
  }

  function keyModelsText(models) {
    if (Array.isArray(models)) return models.join(", ");
    if (!models || typeof models !== "object") return "";
    return Object.entries(models).map(([canonical, raw]) => `${canonical}=${raw}`).join(", ");
  }

  function parseModelVariants(value) {
    return String(value || "").split(/[\n,;]+/).map((item) => item.trim()).filter(Boolean).map((item) => {
      const match = item.match(/^(.*?):(-?\d+)$/);
      return match
        ? { model: match[1].trim(), priority: Number(match[2]) }
        : { model: item, priority: 0 };
    }).filter((entry) => entry.model);
  }

  function renderRoutingTrace(rawTrace, context = {}) {
    const trace = Array.isArray(rawTrace) ? rawTrace : [];
    if (!trace.length) return "";
    const steps = groupRoutingTrace(trace);
    return `
      <section class="routing-path-shell" aria-labelledby="routing-path-title">
        <header class="routing-path-header">
          <div>
            <h3 id="routing-path-title">${iconSvg("radar")}<span>${escapeHtml(t("req.route_path"))}</span></h3>
            <p>${escapeHtml(t("req.route_path_desc"))}</p>
          </div>
          <span class="routing-path-count">${escapeHtml(t("req.route_steps_events", { steps: fmtInt(steps.length), events: fmtInt(trace.length) }))}</span>
        </header>
        <ol class="routing-path" aria-label="${escapeHtml(t("req.route_path"))}">
          ${steps.map((step, index) => renderRoutingTraceStep(step, index, context)).join("")}
        </ol>
        <details class="routing-diagnostics">
          <summary>
            <span class="routing-diagnostics-title">${iconSvg("info")}<span><strong>${escapeHtml(t("req.route_diagnostics"))}</strong><small>${escapeHtml(t("req.route_diagnostics_desc"))}</small></span></span>
            <span class="routing-diagnostics-count">${escapeHtml(t("req.route_event_count", { count: fmtInt(trace.length) }))}</span>
          </summary>
          <ol class="routing-diagnostic-list">
            ${collapseRoutingDiagnostics(trace).map(renderRoutingDiagnosticEvent).join("")}
          </ol>
        </details>
      </section>
    `;
  }

  function collapseRoutingDiagnostics(trace) {
    const out = [];
    (Array.isArray(trace) ? trace : []).forEach((event) => {
      const key = [event.stage, event.code, event.provider, event.key_id || event.key_masked, event.provider_model, event.upstream_format, event.reason, event.target_format].join("|");
      const previous = out[out.length - 1];
      if (previous && previous._collapseKey === key) {
        previous._repeatCount = Number(previous._repeatCount || 1) + 1;
        return;
      }
      out.push({ ...event, _collapseKey: key, _repeatCount: 1 });
    });
    return out;
  }

  function routingTraceCodeLabel(code) {
    const key = {
      provider_cooldown: "req.route_code_provider_cooldown",
      key_cooldown: "req.route_code_key_cooldown",
      key_disabled: "req.route_code_key_disabled",
      model_unsupported_by_key: "req.route_code_model_unsupported",
      compatibility_circuit: "req.route_code_compatibility",
      duplicate_candidate: "req.route_code_duplicate",
    }[String(code || "")];
    return key ? t(key) : String(code || "unknown");
  }

  function routingTraceStepLabel(step) {
    if (step.kind === "format_evaluation") return t("req.route_format_evaluation");
    if (step.kind === "candidate_filter") return t("req.route_candidate_filter");
    if (step.code === "selected") return t("req.route_selected");
    if (step.code === "attempt_succeeded" || step.code === "attempt_failed") return t("req.route_upstream_result");
    if (step.code === "no_candidate") return t("req.route_no_candidate");
    return step.stage && step.stage !== "routing" ? step.stage : t("req.route_event");
  }

  function routingTraceStepStatus(step, context = {}) {
    if (step.kind === "format_evaluation") {
      const summary = summarizeFormatTraceStep(step, context);
      if (summary.mode === "converted") return t("req.route_proxy_conversion");
      if (summary.mode === "blocked") return t("req.route_format_excluded", { count: fmtInt(summary.blocked.length) });
      if (summary.mode === "native") return t("req.route_no_conversion");
      return t("req.route_no_special_limits");
    }
    if (step.kind === "candidate_filter") return t("req.route_candidates_skipped", { count: fmtInt(step.eventCount) });
    if (step.code === "selected") return t("req.route_selected_status");
    if (step.code === "attempt_succeeded") return t("req.route_success");
    if (step.code === "attempt_failed") return t("req.route_failed_status");
    if (step.code === "no_candidate") return t("req.route_unavailable");
    return routingTraceCodeLabel(step.code);
  }

  function routingTraceStepIcon(step) {
    if (step.kind === "format_evaluation") return "layers";
    if (step.kind === "candidate_filter") return "filter";
    if (step.code === "selected") return "radar";
    if (step.code === "attempt_succeeded") return "check";
    if (step.code === "attempt_failed" || step.code === "no_candidate") return "alert";
    return "info";
  }

  function renderRoutingFormatPath(source, target) {
    const formats = [source, target].filter(Boolean);
    if (!formats.length) return escapeHtml("-");
    if (formats.length === 1 || source === target) return chipList([formats[0]]);
    return `<span class="routing-format-path">${chip(source)}${iconSvg("arrow-right")}${chip(target)}</span>`;
  }

  function renderRoutingTraceStep(step, index, context = {}) {
    const tone = routingTraceTone(step);
    const event = step.event || {};
    const identity = routingTraceIdentity(event);
    const keyInfo = (event.provider || event.key_index !== undefined || event.key_masked || event.key_group || event.key_id)
      ? resolveProviderKeyInfo(event.provider, {
        keyId: event.key_id,
        keyIndex: event.key_index,
        keyMasked: event.key_masked,
        fallbackGroupName: event.key_group || "",
      })
      : null;
    const keyNumber = keyInfo?.keyNumber || requestKeyNumber(event.key_index);
    const insertChips = [keyNumber, keyInfo?.groupName].filter(Boolean);
    if (insertChips.length) {
      const providerIndex = identity.indexOf(event.provider);
      identity.splice(providerIndex >= 0 ? providerIndex + 1 : 0, 0, ...insertChips);
    }
    let evidence = identity.length ? chipList(identity) : escapeHtml("-");
    const notes = [];
    if (step.kind === "format_evaluation") {
      const summary = summarizeFormatTraceStep(step, context);
      evidence = renderRoutingFormatPath(summary.sourceFormat, summary.mode === "converted" ? summary.targetFormat : "");
      summary.transformations.forEach((item) => {
        notes.push(t("req.route_parameter_mapped", { source: item.field || "-", target: item.target || "-" }));
      });
      if (summary.droppedHints.length) {
        notes.push(t("req.route_hints_omitted", { fields: summary.droppedHints.map((item) => item.field).filter(Boolean).join(", ") || "-" }));
      }
      summary.blocked.forEach(({ format, fields }) => {
        notes.push(t("req.route_blocked_format", {
          format,
          fields: fields.join(", ") || "-",
        }));
      });
    } else if (step.kind === "candidate_filter") {
      evidence = step.providers.length ? chipList(step.providers) : escapeHtml("-");
      const reasons = step.codes.map(routingTraceCodeLabel);
      if (reasons.length) notes.push(reasons.join(" · "));
    } else if (step.code === "attempt_failed" && (event.reason || event.error_type)) {
      notes.push(t("req.route_failure_reason", { reason: event.reason || event.error_type }));
    }
    return `
      <li class="routing-path-step tone-${escapeHtml(tone)}">
        <span class="routing-path-marker" aria-hidden="true">${iconSvg(routingTraceStepIcon(step))}</span>
        <div class="routing-path-step-body">
          <div class="routing-path-step-head">
            <strong><span class="routing-path-step-index">${fmtInt(index + 1)}</span>${escapeHtml(routingTraceStepLabel(step))}</strong>
            <span class="routing-path-status">${escapeHtml(routingTraceStepStatus(step, context))}</span>
          </div>
          <p class="routing-path-summary">${escapeHtml(routingTraceStepSummary(step, context))}</p>
          <details class="routing-path-technical">
            <summary>${escapeHtml(t("req.route_technical_evidence"))}</summary>
            <div class="routing-path-evidence">${evidence}</div>
          </details>
          ${notes.length ? `<p>${messageMarkup(notes.join(" · "))}</p>` : ""}
        </div>
      </li>
    `;
  }

  function routingTraceStepSummary(step, context = {}) {
    const event = step.event || {};
    if (step.kind === "format_evaluation") {
      const summary = summarizeFormatTraceStep(step, context);
      if (summary.mode === "converted") {
        return t("req.route_summary_converted", {
          source: routingFormatDisplayName(summary.sourceFormat),
          target: routingFormatDisplayName(summary.targetFormat),
        });
      }
      return t("req.route_summary_native", { format: routingFormatDisplayName(summary.sourceFormat) });
    }
    if (step.kind === "candidate_filter") {
      return t("req.route_summary_filtered", { count: fmtInt(step.eventCount || 0) });
    }
    if (step.code === "selected") {
      const keyInfo = resolveProviderKeyInfo(event.provider, {
        keyId: event.key_id,
        keyIndex: event.key_index,
        keyMasked: event.key_masked,
        fallbackGroupName: event.key_group || "",
      });
      const keyBase = keyInfo.keyNumber || t("req.key_unknown");
      const keyDetails = [keyInfo.masked, keyInfo.groupName].filter(Boolean).join(" · ");
      return t("req.route_summary_selected", {
        provider: event.provider || "-",
        key: keyDetails ? t("req.key_with_meta", { key: keyBase, meta: keyDetails }) : keyBase,
        model: event.provider_model || "-",
      });
    }
    if (step.code === "attempt_succeeded") {
      return t("req.route_summary_succeeded", { provider: event.provider || "-" });
    }
    if (step.code === "attempt_failed") {
      return t("req.route_summary_failed", {
        provider: event.provider || "-",
        reason: event.reason || event.error_type || "-",
      });
    }
    if (step.code === "no_candidate") return t("req.route_summary_no_candidate");
    return routingTraceStepLabel(step);
  }

  function routingDiagnosticDetails(event) {
    const details = [];
    if (event.field) details.push(`${t("req.route_field")}: ${event.field}`);
    if (event.fidelity) details.push(`${t("req.route_fidelity")}: ${event.fidelity}`);
    if (event.compatibility_profile) details.push(`${t("req.route_profile")}: ${event.compatibility_profile}`);
    if (Number(event.cooldown_remaining_s || 0) > 0) details.push(`${t("req.route_recovery")}: ${fmtInt(event.cooldown_remaining_s)}s`);
    const action = event.state_action && typeof event.state_action === "object" ? event.state_action : null;
    if (action?.action) {
      details.push(`${t("req.route_action")}: ${action.action}${action.scope ? ` (${action.scope})` : ""}${Number(action.cooldown_s || 0) > 0 ? ` ${fmtInt(action.cooldown_s)}s` : ""}`);
    }
    return details;
  }

  function routingFormatDisplayName(format) {
    return {
      anthropic_messages: "Anthropic Messages",
      chat_completions: "Chat Completions",
      responses: "Responses",
      google_generate: "Gemini generateContent",
    }[String(format || "")] || String(format || "-");
  }

  function routingDiagnosticStageLabel(event) {
    if (event.stage === "format_compatibility") return t("req.diag_stage_format");
    if (event.stage === "upstream_result") return t("req.diag_stage_upstream");
    if (["selected", "no_candidate"].includes(event.code)) return t("req.diag_stage_routing");
    if (event.stage === "routing") return t("req.diag_stage_candidate");
    return String(event.stage || t("req.diag_stage_routing"));
  }

  function routingDiagnosticStatus(event) {
    const key = {
      format_eligible: "req.diag_status_allowed",
      format_blocked_by_parameter: "req.diag_status_blocked",
      format_parameter_mapped: "req.diag_status_mapped",
      format_hint_dropped: "req.diag_status_omitted",
      selected: "req.diag_status_selected",
      attempt_succeeded: "req.route_success",
      attempt_failed: "req.route_failed_status",
      no_candidate: "req.route_unavailable",
      provider_cooldown: "req.diag_status_skipped",
      key_cooldown: "req.diag_status_skipped",
      key_disabled: "req.diag_status_skipped",
      model_unsupported_by_key: "req.diag_status_skipped",
      compatibility_circuit: "req.diag_status_skipped",
      duplicate_candidate: "req.diag_status_skipped",
    }[String(event.code || "")];
    return key ? t(key) : t("req.diag_status_observed");
  }

  function routingDiagnosticHeadline(event) {
    const format = routingFormatDisplayName(event.target_format || event.upstream_format);
    const provider = String(event.provider || "-");
    if (event.code === "format_eligible") return t("req.diag_format_eligible", { format });
    if (event.code === "format_blocked_by_parameter") return t("req.diag_format_blocked", { format, field: event.field || "-" });
    if (event.code === "format_parameter_mapped") return t("req.diag_parameter_mapped", { field: event.field || "-", target: event.target || "-" });
    if (event.code === "format_hint_dropped") return t("req.diag_hint_omitted", { field: event.field || "-", format });
    if (event.code === "selected") return t("req.diag_provider_selected", { provider });
    if (event.code === "attempt_succeeded") return t("req.diag_upstream_success", { provider });
    if (event.code === "attempt_failed") return t("req.diag_upstream_failed", { provider });
    if (event.code === "no_candidate") return t("req.diag_no_candidate");
    if (event.stage === "routing") return t("req.diag_candidate_skipped", { provider });
    return routingTraceCodeLabel(event.code);
  }

  function routingDiagnosticDescription(event) {
    const fidelityKey = {
      lossless: "req.diag_fidelity_lossless",
      mapped: "req.diag_fidelity_mapped",
      safe_drop: "req.diag_fidelity_safe_drop",
      blocked: "req.diag_fidelity_blocked",
    }[String(event.fidelity || "")];
    if (fidelityKey) return t(fidelityKey);
    if (event.code === "attempt_succeeded") return t("req.diag_upstream_success_desc");
    if (event.code === "attempt_failed" && (event.reason || event.error_type)) {
      return t("req.route_failure_reason", { reason: event.reason || event.error_type });
    }
    if (event.stage === "routing" && !["selected", "no_candidate"].includes(event.code)) {
      return routingTraceCodeLabel(event.code);
    }
    return "";
  }

  function routingDiagnosticIcon(event) {
    if (event.code === "attempt_succeeded") return "check";
    if (["attempt_failed", "no_candidate", "format_blocked_by_parameter"].includes(event.code)) return "alert";
    if (event.code === "selected") return "radar";
    if (event.stage === "format_compatibility") return "layers";
    if (event.stage === "routing") return "filter";
    return "dot";
  }

  function renderRoutingDiagnosticEvent(event, index) {
    const identity = routingTraceIdentity(event);
    const details = routingDiagnosticDetails(event);
    const tone = routingTraceTone({ kind: "event", code: event.code, event });
    const description = routingDiagnosticDescription(event);
    return `
      <li class="routing-diagnostic-event tone-${escapeHtml(tone)}">
        <span class="routing-diagnostic-marker" aria-hidden="true">${iconSvg(routingDiagnosticIcon(event))}</span>
        <div class="routing-diagnostic-content">
          <div class="routing-diagnostic-head">
            <div><strong>${escapeHtml(routingDiagnosticHeadline(event))}</strong><small>${escapeHtml(`${fmtInt(index + 1)} · ${routingDiagnosticStageLabel(event)}`)}</small></div>
            <span class="routing-diagnostic-status">${escapeHtml(routingDiagnosticStatus(event))}${Number(event._repeatCount || 1) > 1 ? ` ×${fmtInt(event._repeatCount)}` : ""}</span>
          </div>
          ${identity.length && event.stage !== "format_compatibility" ? `<div class="routing-diagnostic-identity">${chipList(identity)}</div>` : ""}
          ${description ? `<p>${messageMarkup(description)}</p>` : ""}
          ${event.owner ? `<p class="routing-diagnostic-owner">${escapeHtml(t("req.diag_owner_value", { owner: event.owner }))}</p>` : ""}
          ${details.length && !event.fidelity ? `<p class="routing-diagnostic-meta">${messageMarkup(details.join(" · "))}</p>` : ""}
          <small class="routing-diagnostic-internal"><span>${escapeHtml(t("req.diag_internal_id"))}</span><code>${escapeHtml(event.stage || "routing")}</code><i>/</i><code>${escapeHtml(event.code || "unknown")}</code></small>
        </div>
      </li>
    `;
  }

  function routingSummaryInline(summary) {
    if (!summary || typeof summary !== "object") return messageMarkup("-");
    const outcome = summary.outcome || "unknown";
    const headline = summary.headline || "-";
    return `
      <div class="route-inline tone-${escapeHtml(toneForText(outcome))}">
        ${badge(routeOutcomeLabel(outcome), routeOutcomeTone(outcome))}
        <span>${messageMarkup(headline)}</span>
      </div>
    `;
  }

  function renderRoutingSummary(summary) {
    if (!summary || typeof summary !== "object" || !summary.headline) return "";
    return `
      <section class="routing-summary-card tone-${escapeHtml(routeOutcomeTone(summary.outcome))}">
        <div class="routing-summary-head">
          <div>
            <h3>${escapeHtml(t("req.routing_summary"))}</h3>
            <p>${messageMarkup(summary.headline)}</p>
          </div>
          ${badge(routeOutcomeLabel(summary.outcome), routeOutcomeTone(summary.outcome))}
        </div>
        <div class="routing-summary-grid">
          <span>${escapeHtml(t("req.summary_attempts"))}</span><strong>${fmtInt(summary.attempts)}</strong>
          <span>${escapeHtml(t("req.summary_failed"))}</span><strong>${fmtInt(summary.failed_attempts)}</strong>
          <span>${escapeHtml(t("req.summary_final_provider"))}</span><strong>${escapeHtml(summary.final_provider || "-")}</strong>
          <span>${escapeHtml(t("req.summary_final_format"))}</span><strong>${chipList([summary.final_upstream_format || "-"])}</strong>
        </div>
        <div class="routing-next-action">
          <span>${escapeHtml(t("req.summary_next_action"))}</span>
          <strong>${messageMarkup(summary.next_action || "-")}</strong>
        </div>
      </section>
    `;
  }

  function renderAttemptExplanation(explanation) {
    if (!explanation || typeof explanation !== "object") return "";
    return `
      <div class="attempt-explain">
        <div><span>Selected</span><strong>${messageMarkup(explanation.selected || "-")}</strong></div>
        <div><span>Result</span><strong>${messageMarkup(explanation.result || "-")}</strong></div>
        <div><span>Next</span><strong>${messageMarkup(explanation.next_step || "-")}</strong></div>
      </div>
    `;
  }

  function routeOutcomeLabel(outcome) {
    if (outcome === "direct_success") return t("req.route_direct");
    if (outcome === "recovered") return t("req.route_recovered");
    if (outcome === "failed") return t("req.route_failed_status");
    if (outcome === "no_attempts") return t("req.route_no_attempts");
    return outcome || t("req.route_unknown");
  }

  function routeOutcomeTone(outcome) {
    if (outcome === "direct_success") return "ok";
    if (outcome === "recovered") return "warn";
    if (outcome === "failed") return "bad";
    if (outcome === "no_attempts") return "route-info";
    return "neutral";
  }

  function routeOutcomeIcon(outcome) {
    if (outcome === "direct_success") return "check";
    if (outcome === "recovered") return "rotate";
    if (outcome === "failed") return "alert";
    if (outcome === "no_attempts") return "info";
    return "dot";
  }

  function setView(view, { skipFetch = false } = {}) {
    const nextView = views[view] ? view : "overview";
    const viewChanged = nextView !== state.view;
    // Clear dirty state when switching views — the user is leaving the current
    // form context, so unsaved input on the previous view is abandoned.
    if (viewChanged) {
      clearAllDirty();
      _runtimeViewAbortController?.abort();
    }
    state.view = nextView;
    try {
      localStorage.setItem("proxyConsoleView", nextView);
    } catch (err) {
      // Ignore storage failures; navigation should still work.
    }
    try {
      const nextHash = `#${nextView}`;
      if (window.location.hash !== nextHash) {
        window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}${nextHash}`);
      }
    } catch (err) {
      // Ignore URL update failures; local navigation still works.
    }
    const meta = views[nextView] || views.overview;
    el("viewTitle").textContent = meta.title;
    el("viewSubtitle").textContent = meta.subtitle;
    qsa(".nav-item").forEach((button) => {
      button.classList.toggle("is-active", (button.dataset.view || button.dataset.viewTarget) === nextView);
    });
    qsa(".view").forEach((node) => node.classList.remove("is-active"));
    el(`${nextView}View`)?.classList.add("is-active");
    // Views share document scroll. Reset it on primary navigation so a tall
    // settings page never enters halfway down after switching from another view.
    if (viewChanged) window.scrollTo(0, 0);
    renderAll();
    // When entering a view whose heavy data may be stale (not polled while the
    // user was elsewhere), force a one-shot fetch of that payload so the view
    // shows fresh data immediately instead of waiting for the next tick.
    if (!skipFetch) {
      if (nextView === "overview" || nextView === "requests" || nextView === "providers") {
        refreshRuntimeData({ forceViewData: true });
      } else if (nextView === "playground") {
        pgLoadModels();
      }
      if (nextView === "providers") {
        ensureModelPricingLoaded();
      } else if (nextView === "config" && state.configTab === "advanced") {
        ensureConversionDiagRecords();
      }
    }
    closeMobileSettings();
  }

  function captureMobileAnchor(id) {
    const node = el(id);
    if (!node) return;
    mobileSettings.anchors[id] = {
      parent: node.parentNode,
      next: node.nextSibling,
    };
  }

  function moveNodeTo(id, targetId) {
    const node = el(id);
    const target = el(targetId);
    if (node && target && node.parentNode !== target) target.appendChild(node);
  }

  function restoreNode(id) {
    const node = el(id);
    const anchor = mobileSettings.anchors[id];
    if (!node || !anchor?.parent || node.parentNode === anchor.parent) return;
    if (anchor.next && anchor.next.parentNode === anchor.parent) {
      anchor.parent.insertBefore(node, anchor.next);
    } else {
      anchor.parent.appendChild(node);
    }
  }

  function syncNavItemTitles() {
    qsa("#sectionNav .nav-item").forEach((button) => {
      const label = (button.textContent || "").trim();
      if (label) {
        button.setAttribute("title", label);
        button.setAttribute("aria-label", label);
      }
    });
  }

  function setSidebarRailExpanded(expanded) {
    const isCompactViewport = window.matchMedia("(max-width: 1080px)").matches;
    const next = Boolean(expanded) && isCompactViewport;
    document.body.classList.toggle("is-rail-expanded", next);
    const toggle = el("sidebarRailToggle");
    if (toggle) {
      toggle.setAttribute("aria-expanded", next ? "true" : "false");
      const isZh = getLang() === "zh";
      const label = next
        ? (isZh ? "收起侧栏" : "Collapse sidebar")
        : (isZh ? "展开侧栏" : "Expand sidebar");
      toggle.setAttribute("aria-label", label);
      toggle.setAttribute("title", label);
    }
    const backdrop = el("sidebarRailBackdrop");
    if (backdrop) {
      backdrop.hidden = !next;
      backdrop.classList.toggle("is-open", next);
    }
  }

  function applyMobileSettingsMode() {
    const isMobile = Boolean(mobileSettings.media?.matches);
    document.body.classList.toggle("has-mobile-settings", isMobile);
    closeMobileSettings();
    restoreNode("sectionNav");
    restoreNode("sidebarActions");
    if (!window.matchMedia("(max-width: 1080px)").matches) {
      setSidebarRailExpanded(false);
    }
    syncNavItemTitles();
  }

  function openMobileSettings() {
    if (!mobileSettings.media?.matches) return;
    el("mobileSettingsDrawer")?.classList.add("is-open");
    el("mobileSettingsDrawer")?.setAttribute("aria-hidden", "false");
    el("mobileSettingsButton")?.setAttribute("aria-expanded", "true");
    const backdrop = el("mobileSettingsBackdrop");
    if (backdrop) {
      backdrop.hidden = false;
      backdrop.classList.add("is-open");
    }
    document.body.classList.add("is-mobile-settings-open");
  }

  function closeMobileSettings() {
    el("mobileSettingsDrawer")?.classList.remove("is-open");
    el("mobileSettingsDrawer")?.setAttribute("aria-hidden", "true");
    el("mobileSettingsButton")?.setAttribute("aria-expanded", "false");
    const backdrop = el("mobileSettingsBackdrop");
    if (backdrop) {
      backdrop.classList.remove("is-open");
      backdrop.hidden = true;
    }
    document.body.classList.remove("is-mobile-settings-open");
    setSidebarRailExpanded(false);
  }

  function toggleMobileSettings() {
    if (el("mobileSettingsDrawer")?.classList.contains("is-open")) {
      closeMobileSettings();
    } else {
      openMobileSettings();
    }
  }

  function installMobileSettings() {
    captureMobileAnchor("sectionNav");
    captureMobileAnchor("sidebarActions");
    mobileSettings.media = window.matchMedia(mobileSettings.query);
    const onChange = () => applyMobileSettingsMode();
    if (typeof mobileSettings.media.addEventListener === "function") {
      mobileSettings.media.addEventListener("change", onChange);
    } else if (typeof mobileSettings.media.addListener === "function") {
      mobileSettings.media.addListener(onChange);
    }
    applyMobileSettingsMode();
  }

  function installEvents() {
    // Dirty form tracking: mark containers dirty when the user edits a form.
    // Submit keeps the container protected until the mutation succeeds, so a
    // slow background refresh cannot replay stale config over in-progress input.
    document.addEventListener("input", _markContainerDirty, true);
    document.addEventListener("change", _markContainerDirty, true);
    document.addEventListener("submit", _clearContainerDirtyOnSubmit, true);

    // Flush any poll/capability updates that were deferred while the cursor
    // rested on an open drawer as soon as the pointer leaves.
    document.querySelectorAll(".drawer, .mobile-settings-drawer").forEach((drawerEl) => {
      drawerEl.addEventListener("mouseleave", () => {
        if (!_deferredRenderAllPending && !_deferredDrawerRenderPending) return;
        requestAnimationFrame(() => {
          if (pointerOverOpenDrawer()) return;
          if (_deferredRenderAllPending) {
            renderAll();
          } else if (_deferredDrawerRenderPending) {
            renderProviderDrawer();
          }
        });
      });
    });

    // Bind the settings drawer/tab controls immediately: the elements live in
    // static HTML, and waiting for the first data render left the "create key"
    // button inert for seconds on slow networks (perceived as drawer lag).
    bindSettingsTabs();

    window.addEventListener("hashchange", () => {
      const hashView = String(window.location.hash || "").replace(/^#/, "");
      if (views[hashView] && hashView !== state.view) setView(hashView);
    });

    qsa(".nav-item").forEach((button) => {
      button.addEventListener("click", () => setView(button.dataset.view || button.dataset.viewTarget));
    });

    el("confirmCancelButton")?.addEventListener("click", () => closeConfirmDialog(false));
    el("confirmAcceptButton")?.addEventListener("click", () => closeConfirmDialog(true));
    el("confirmBackdrop")?.addEventListener("click", () => closeConfirmDialog(false));
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && state.confirmResolve) {
        closeConfirmDialog(false);
      }
    });

    // Form modal (Add Provider etc.): close on backdrop / close button / Escape.
    el("formModalClose")?.addEventListener("click", closeFormModal);
    el("formModalBackdrop")?.addEventListener("click", closeFormModal);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && el("formModal")?.classList.contains("is-open")) {
        closeFormModal();
      }
    });
    el("openAddProviderModal")?.addEventListener("click", openAddProviderModal);

    // Cross-view navigation links (e.g. "use the Providers page" hint on config).
    document.addEventListener("click", (event) => {
      const link = event.target.closest("[data-goto-view]");
      if (!link) return;
      event.preventDefault();
      const view = link.dataset.gotoView;
      if (view) setView(view);
    });

    el("loginForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const nextKey = el("loginAdminKeyInput").value.trim();
      if (!nextKey) {
        setLoginError("Admin key is required.");
        return;
      }
      setLoginBusy(true, "Checking...");
      setLoginError("");
      await openConsoleWithKey(nextKey, { persist: true, checkingMessage: "Checking admin key." });
    });

    el("refreshButton")?.addEventListener("click", () => {
      refreshAll();
      closeMobileSettings();
    });

    el("pauseButton").addEventListener("click", () => {
      state.paused = !state.paused;
      updatePauseButtonState();
      if (!state.paused) refreshRuntimeData({ forceViewData: true });
    });

    qsa("[data-time-range]").forEach((button) => {
      button.addEventListener("click", () => {
        const nextRange = button.dataset.timeRange || "30m";
        if (!timeRanges[nextRange] || nextRange === state.timeRange) return;
        state.timeRange = nextRange;
        localStorage.setItem("proxyConsoleTimeRange", state.timeRange);
        renderTimeRangeControl();
        state.forceTimeseriesFetch = true;
        refreshRuntimeData({ forceViewData: true });
      });
    });

    qsa("[data-request-status]").forEach((button) => {
      button.addEventListener("click", () => {
        const nextStatus = button.dataset.requestStatus || "";
        if (state.requestFilters.status === nextStatus) return;
        state.requestFilters.status = nextStatus;
        state.requestsPage = 0;
        state.selectedRequestIds.clear();
        state.allMatchingSelected = false;
        syncRequestFilterUi();
        state.forceRequestsFetch = true;
        refreshRuntimeData({ forceViewData: true });
      });
    });

    ["filterModel", "filterProvider", "filterErrorType", "filterReason", "filterHttpStatus", "filterClientIp"].forEach((id) => {
      el(id)?.addEventListener("keydown", (event) => {
        if (event.key !== "Enter") return;
        state.requestsPage = 0;
        state.selectedRequestIds.clear();
        state.allMatchingSelected = false;
        state.forceRequestsFetch = true;
        refreshRuntimeData({ forceViewData: true });
        closeMobileSettings();
      });
    });

    el("applyFiltersButton").addEventListener("click", () => {
      state.requestsPage = 0;
      state.selectedRequestIds.clear();
      state.allMatchingSelected = false;
      state.forceRequestsFetch = true;
      refreshRuntimeData({ forceViewData: true });
      closeMobileSettings();
    });
    el("clearFiltersButton").addEventListener("click", () => {
      ["filterModel", "filterProvider", "filterErrorType", "filterReason", "filterHttpStatus", "filterClientIp", "filterStream", "filterClientFormat", "filterUpstreamFormat", "filterCostStatus"].forEach((id) => {
        el(id).value = "";
      });
      state.requestFilters.status = "";
      syncRequestFilterUi();
      state.requestsPage = 0;
      state.selectedRequestIds.clear();
      state.allMatchingSelected = false;
      state.forceRequestsFetch = true;
      refreshRuntimeData({ forceViewData: true });
      closeMobileSettings();
    });

    el("deleteRequestsButton")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedRequestIds);
      const filters = activeRequestFilters();
      const filterCount = Object.keys(filters).length;
      const mode = state.allMatchingSelected
        ? (filterCount ? "matching" : "all")
        : ids.length ? "selected" : filterCount ? "matching" : "all";
      const title = mode === "selected" ? t("confirm.delete_selected.title") : mode === "matching" ? t("confirm.delete_matching.title") : t("confirm.clear_history.title");
      const plural = (mode === "selected" ? ids.length : Number(state.data.requests?.total || 0)) === 1 ? "" : "s";
      const message = mode === "selected"
        ? t("confirm.delete_selected.msg", { count: fmtInt(ids.length), plural })
        : mode === "matching"
          ? t("confirm.delete_matching.msg", { count: fmtInt(state.data.requests?.total || 0), plural })
          : t("confirm.clear_history.msg");
      const confirmed = await openConfirmDialog({ title, message, acceptLabel: t("confirm.delete") });
      if (!confirmed) return;
      const button = el("deleteRequestsButton");
      button.disabled = true;
      try {
        let result;
        if (mode === "selected") {
          result = await apiPost("/-/admin/requests/delete", {
            confirm: "delete_request_records",
            request_ids: ids,
          });
          ids.forEach((id) => state.selectedRequestIds.delete(id));
        } else if (mode === "matching") {
          result = await apiPost("/-/admin/requests/delete-matching", {
            confirm: "delete_matching_request_records",
            filters,
          });
          state.allMatchingSelected = false;
          state.selectedRequestIds.clear();
        } else {
          result = await apiPost("/-/admin/requests/clear", {
            confirm: "clear_request_history",
            include_diagnostics: true,
          });
          state.allMatchingSelected = false;
          state.selectedRequestIds.clear();
        }
        state.requestsPage = 0;
        const deleted = result.history?.requests_deleted || result.memory?.recent_requests_deleted || 0;
        const plural = deleted === 1 ? "" : "s";
        setNotice(
          mode === "all"
            ? t("notice.request_history_cleared", { count: fmtInt(deleted) })
            : t("notice.requests_deleted", { count: fmtInt(deleted), plural }),
          "ok",
        );
        if (mode === "selected" && Array.isArray(state.data.requests?.items)) {
          const deletedIds = new Set(ids);
          state.data.requests.items = state.data.requests.items.filter((item) => !deletedIds.has(item.request_id || item.id));
          state.data.requests.total = Math.max(0, Number(state.data.requests.total || 0) - deletedIds.size);
          state.data.version = Number(state.data.version || 0) + 1;
          renderAll();
        } else {
          state.forceRequestsFetch = true;
          renderAll();
        }
        scheduleBackgroundRefresh({ quiet: true, preserveNotice: true });
      } catch (err) {
        setNotice(t("notice.delete_requests_failed", { error: err.message }));
      } finally {
        button.disabled = false;
        updateRequestSelectionUi();
        closeMobileSettings();
      }
    });

    document.addEventListener("click", (event) => {
      if (!event.target.closest("[data-probe-model-picker]")) {
        qsa("[data-probe-model-picker].is-open").forEach((picker) => {
          const menu = picker.querySelector("[data-probe-model-menu]");
          const trigger = picker.querySelector("[data-probe-model-trigger]");
          if (menu) menu.hidden = true;
          if (trigger) trigger.setAttribute("aria-expanded", "false");
          picker.classList.remove("is-open");
        });
      }
    });

    el("providerSearchInput")?.addEventListener("input", syncProviderFiltersFromControls);
    // Clearing is a field action, not a navigation: empty the search, keep the
    // caret in the input so the next query can be typed straight away.
    el("clearProviderSearchButton")?.addEventListener("click", () => {
      const input = el("providerSearchInput");
      if (!input) return;
      input.value = "";
      syncProviderFiltersFromControls();
      input.focus();
    });
    syncProviderSearchClear();
    ["providerFormatFilter", "providerStatusFilter", "providerKeyFilter"].forEach((id) => {
      el(id)?.addEventListener("change", syncProviderFiltersFromControls);
    });
    el("clearProviderFiltersButton")?.addEventListener("click", clearProviderFilters);

    // Providers cards/table toggle: restore the persisted mode once, bind the
    // static segmented control, then let renderProvidersTable follow state.
    try {
      const savedProvidersView = localStorage.getItem("proxyConsoleProvidersView");
      if (savedProvidersView === "cards" || savedProvidersView === "table") {
        state.providersViewMode = savedProvidersView;
      }
    } catch (_err) {}
    document.querySelectorAll("[data-providers-view]").forEach((button) => {
      button.addEventListener("click", () => setProvidersViewMode(button.dataset.providersView || "cards"));
    });
    syncProvidersViewToggle();

    // Model catalog view: same contract as the providers toggle above. Only an
    // explicit grid/list pick is restored; unset stays on the size heuristic.
    try {
      const savedModelsView = localStorage.getItem("proxyConsoleProviderModelsView");
      if (savedModelsView === "grid" || savedModelsView === "list") {
        state.providerModelViewMode = savedModelsView;
      }
    } catch (_err) {}

    el("reloadConfigButton").addEventListener("click", async () => {
      try {
        const result = await apiPost("/-/admin/config/reload");
        applyMutationResult(result);
        scheduleBackgroundRefresh({ quiet: true, staticData: true });
      } catch (err) {
        setNotice(t("notice.config_reload_failed", { error: err.message }));
      }
    });

    el("globalProxyForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const proxy = String(form.elements.proxy.value || "").trim();
      await runConfigMutation(form, async () => {
        const result = await apiPatch("/-/admin/proxy", { proxy });
        setNotice(t("notice.global_proxy_updated"), "ok");
        return result;
      }, {
        resourceKey: "global-proxy",
        apply: (config) => { config.proxy = proxy; },
        drawer: false,
      });
    });

    // --- Health Monitor ---
    function loadHealthMonitorForm() {
      const hm = (state.data.config || {}).health_monitor || {};
      el("hmIdleEnabled").checked = hm.idle_check_enabled !== false;
      el("hmIdleRecent").value = hm.idle_check_interval_recent_s ?? 30;
      el("hmIdleMedium").value = hm.idle_check_interval_medium_s ?? 60;
      el("hmIdleLong").value = hm.idle_check_interval_long_s ?? 300;
      el("hmIdleDeepMin").value = hm.idle_check_interval_deep_min_s ?? 10800;
      el("hmIdleDeepMax").value = hm.idle_check_interval_deep_max_s ?? 21600;
      el("hmPatrolEnabled").checked = hm.patrol_check_enabled !== false;
      el("hmPatrolMin").value = hm.patrol_interval_min_s ?? 21600;
      el("hmPatrolMax").value = hm.patrol_interval_max_s ?? 43200;
      el("hmPatrolDelay").value = hm.patrol_delay_s ?? 3;
      el("hmPatrolJitter").value = hm.patrol_delay_jitter_s ?? 2;
      el("hmPatrolTimeout").value = hm.patrol_first_byte_timeout_s ?? 15;
    }

    function collectHealthMonitorPatch() {
      return {
        idle_check_enabled: el("hmIdleEnabled").checked,
        idle_check_interval_recent_s: parseInt(el("hmIdleRecent").value, 10) || 30,
        idle_check_interval_medium_s: parseInt(el("hmIdleMedium").value, 10) || 60,
        idle_check_interval_long_s: parseInt(el("hmIdleLong").value, 10) || 300,
        idle_check_interval_deep_min_s: parseInt(el("hmIdleDeepMin").value, 10) || 10800,
        idle_check_interval_deep_max_s: parseInt(el("hmIdleDeepMax").value, 10) || 21600,
        patrol_check_enabled: el("hmPatrolEnabled").checked,
        patrol_interval_min_s: parseInt(el("hmPatrolMin").value, 10) || 21600,
        patrol_interval_max_s: parseInt(el("hmPatrolMax").value, 10) || 43200,
        patrol_delay_s: parseInt(el("hmPatrolDelay").value, 10) || 3,
        patrol_delay_jitter_s: parseInt(el("hmPatrolJitter").value, 10) || 2,
        patrol_first_byte_timeout_s: parseInt(el("hmPatrolTimeout").value, 10) || 15,
      };
    }

    // Load form when config data arrives
    const _origRenderAll = renderAll;
    renderAll = function () {
      _origRenderAll.apply(this, arguments);
      if (el("hmIdleEnabled") && state.data.config) {
        loadHealthMonitorForm();
      }
      updateHealthMonitorRuntime();
    };

    // --- Health Monitor runtime status display ---
    function fmtDuration(s) {
      if (!s || s <= 0) return "—";
      if (s < 60) return Math.round(s) + "s";
      if (s < 3600) return Math.floor(s / 60) + "m " + Math.round(s % 60) + "s";
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      return h + "h " + (m > 0 ? m + "m" : "");
    }

    function fmtAgo(s) {
      if (!s || s <= 0) return "never";
      if (s < 60) return Math.round(s) + "s ago";
      if (s < 3600) return Math.floor(s / 60) + "m ago";
      return Math.floor(s / 3600) + "h ago";
    }

    function updateHealthMonitorRuntime() {
      const metrics = state.data.metrics || {};

      // Idle checker state
      const idleState = metrics.idle_state;
      if (idleState) {
        const statusEl = el("hmIdleStatus");
        const nextEl = el("hmIdleNext");
        const tierEl = el("hmIdleTier");
        if (statusEl) {
          const enabled = el("hmIdleEnabled").checked;
          statusEl.textContent = enabled ? (idleState.tier || "active") : "disabled";
          statusEl.className = "hm-runtime-status " + (enabled ? "ok" : "off");
        }
        if (nextEl) {
          nextEl.textContent = idleState.next_probe_in_s > 0 ? fmtDuration(idleState.next_probe_in_s) : "—";
        }
        if (tierEl) {
          tierEl.textContent = idleState.tier || "—";
        }
      }

      // Patrol checker state
      const patrolState = metrics.patrol_state;
      if (patrolState) {
        const statusEl = el("hmPatrolStatus");
        const lastEl = el("hmPatrolLast");
        const resultEl = el("hmPatrolResult");
        const nextEl = el("hmPatrolNext");
        const runBtn = el("hmPatrolRunBtn");

        if (statusEl) {
          if (patrolState.running) {
            statusEl.textContent = "running...";
            statusEl.className = "hm-runtime-status running";
          } else if (!patrolState.enabled) {
            statusEl.textContent = "disabled";
            statusEl.className = "hm-runtime-status off";
          } else if (patrolState.last_result === "ok") {
            statusEl.textContent = "healthy";
            statusEl.className = "hm-runtime-status ok";
          } else if (patrolState.last_result === "partial") {
            statusEl.textContent = "partial";
            statusEl.className = "hm-runtime-status warn";
          } else if (patrolState.last_result === "failed") {
            statusEl.textContent = "failed";
            statusEl.className = "hm-runtime-status bad";
          } else if (patrolState.last_result === "postponed") {
            statusEl.textContent = t("cfg.hm_status_postponed");
            statusEl.className = "hm-runtime-status warn";
          } else if (patrolState.last_result === "interrupted") {
            statusEl.textContent = t("cfg.hm_status_interrupted");
            statusEl.className = "hm-runtime-status warn";
          } else {
            statusEl.textContent = "idle";
            statusEl.className = "hm-runtime-status";
          }
        }

        if (lastEl) {
          if (patrolState.last_run_at > 0) {
            const ago = fmtAgo(patrolState.last_run_ago_s);
            const dur = patrolState.last_run_duration_s > 0 ? ` (${fmtDuration(patrolState.last_run_duration_s)})` : "";
            lastEl.textContent = ago + dur;
          } else {
            lastEl.textContent = "never";
          }
        }

        if (resultEl) {
          const cursor = patrolState.cursor && patrolState.cursor.provider
            ? `${patrolState.cursor.provider}#${patrolState.cursor.key_index}`
            : "";
          if (patrolState.last_summary) {
            resultEl.textContent = cursor
              ? `${patrolState.last_summary} · ${t("cfg.hm_resume_from", { target: cursor })}`
              : patrolState.last_summary;
          } else if (patrolState.last_result === "skipped") {
            resultEl.textContent = "skipped";
          } else if (cursor) {
            resultEl.textContent = t("cfg.hm_resume_from", { target: cursor });
          } else {
            resultEl.textContent = "—";
          }
        }

        if (nextEl) {
          if (patrolState.running) {
            nextEl.textContent = "in progress";
          } else if (!patrolState.enabled) {
            nextEl.textContent = "—";
          } else if (patrolState.next_run_in_s > 0) {
            nextEl.textContent = fmtDuration(patrolState.next_run_in_s);
          } else {
            nextEl.textContent = "—";
          }
        }

        if (runBtn) {
          runBtn.disabled = patrolState.running || !patrolState.enabled;
          runBtn.textContent = patrolState.running ? t("cfg.running") : t("cfg.run_now");
        }
      }
    }

    // Run-now button handler
    if (el("hmPatrolRunBtn")) {
      el("hmPatrolRunBtn").addEventListener("click", async () => {
        const btn = el("hmPatrolRunBtn");
        const status = el("healthMonitorStatus");
        btn.disabled = true;
        btn.textContent = t("cfg.running");
        if (status) {
          status.textContent = t("cfg.triggering_patrol");
          status.className = "health-monitor-status info";
        }
        try {
          const result = await apiPost("/-/admin/health/patrol/trigger", {});
          if (status) {
            status.textContent = t("cfg.patrol_triggered");
            status.className = "health-monitor-status ok";
          }
          // Update state from the response
          if (result.patrol_state) {
            state.data.metrics = state.data.metrics || {};
            state.data.metrics.patrol_state = result.patrol_state;
            updateHealthMonitorRuntime();
          }
          // Poll for completion after a delay
          setTimeout(() => scheduleBackgroundRefresh({ quiet: true, staticData: true }), 5000);
        } catch (err) {
          if (status) {
            status.textContent = t("pg.error", { error: err.message });
            status.className = "health-monitor-status bad";
          }
        } finally {
          btn.disabled = false;
          btn.textContent = t("cfg.run_now");
          setTimeout(() => { if (status) { status.textContent = ""; status.className = "health-monitor-status"; } }, 5000);
        }
      });
    }

    el("saveHealthMonitorBtn").addEventListener("click", async () => {
      const btn = el("saveHealthMonitorBtn");
      const status = el("healthMonitorStatus");
      status.textContent = t("notice.saving");
      status.className = "health-monitor-status info";
      const patch = collectHealthMonitorPatch();
      await runOptimisticConfigAction(
        btn,
        () => apiPost("/-/admin/config/health-monitor", patch),
        {
          resourceKey: "health-monitor",
          apply: (config) => { Object.assign((config.health_monitor ||= {}), structuredClone(patch)); },
        },
        {
          drawer: false,
          locateRoot: () => el("saveHealthMonitorBtn"),
          onSuccess: () => {
            loadHealthMonitorForm();
            status.textContent = t("notice.saved");
            status.className = "health-monitor-status ok";
            setNotice(t("notice.health_monitor_saved"), "ok");
          },
          onError: (err) => {
            status.textContent = t("pg.error", { error: err.message });
            status.className = "health-monitor-status bad";
            setNotice(t("notice.health_monitor_failed", { error: err.message }));
          },
        },
      );
      setTimeout(() => { status.textContent = ""; status.className = "health-monitor-status"; }, 3000);
    });

    el("downloadConversionDiagnostics")?.addEventListener("click", async () => {
      const button = el("downloadConversionDiagnostics");
      button.disabled = true;
      try {
        const response = await fetch(withAdmin("/-/admin/conversion-diagnostics/export"), {
          headers: state.adminKey ? { "X-Admin-Key": state.adminKey } : {},
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const blob = await response.blob();
        const disposition = response.headers.get("Content-Disposition") || "";
        const filename = disposition.match(/filename="?([^";]+)"?/i)?.[1] || "conversion-errors.jsonl";
        const href = URL.createObjectURL(blob);
        const anchor = document.createElement("a");
        anchor.href = href;
        anchor.download = filename;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        URL.revokeObjectURL(href);
        setNotice(t("notice.diagnostics_downloaded"), "ok");
      } catch (err) {
        setNotice(t("notice.action_failed", { error: err.message }), "bad");
      } finally {
        button.disabled = false;
      }
    });

    el("clearConversionDiagnostics")?.addEventListener("click", async () => {
      const confirmed = await openConfirmDialog({
        title: t("confirm.clear_diagnostics.title"),
        message: t("confirm.clear_diagnostics.msg"),
        acceptLabel: t("confirm.clear"),
      });
      if (!confirmed) return;
      const button = el("clearConversionDiagnostics");
      button.disabled = true;
      try {
        await apiPost("/-/admin/conversion-diagnostics/clear", { confirm: "clear_conversion_diagnostics" });
        state.data.conversionDiagnostics = await apiGet("/-/admin/conversion-diagnostics");
        state.data.conversionDiagRecords = { items: [] };
        renderConversionDiagnostics();
        setNotice(t("notice.diagnostics_cleared"), "ok");
      } catch (err) {
        setNotice(t("notice.action_failed", { error: err.message }), "bad");
      } finally {
        button.disabled = false;
      }
    });

    el("exportOverlayButton").addEventListener("click", async () => {
      try {
        const overlay = await apiGet("/-/admin/config/overlay");
        state.data.overlay = overlay;
        state.data.overlayPreviewPinned = true;
        state.data.overlayPreviewStatus = overlay.has_overlay ? "exported" : "empty";
        el("overlayPreview").textContent = JSON.stringify(overlay.overlay || {}, null, 2);
        renderOverlaySafety(state.data.config || {});
        setNotice(t("notice.overlay_exported"), "ok");
      } catch (err) {
        setNotice(t("notice.overlay_export_failed", { error: err.message }));
      }
    });

    el("validateOverlayButton").addEventListener("click", async () => {
      try {
        const result = await apiPost("/-/admin/config/overlay/validate", {});
        state.data.overlayPreviewPinned = true;
        state.data.overlayPreviewStatus = result.preview?.valid ? "valid" : "invalid";
        el("overlayPreview").textContent = JSON.stringify(result.preview || {}, null, 2);
        renderOverlaySafety(state.data.config || {});
        setNotice(t("notice.overlay_validated"), "ok");
      } catch (err) {
        state.data.overlayPreviewStatus = "failed";
        renderOverlaySafety(state.data.config || {});
        setNotice(t("notice.overlay_validation_failed", { error: err.message }));
      }
    });

    el("clearOverlayButton").addEventListener("click", async () => {
      const confirmed = await openConfirmDialog({
        title: t("confirm.clear_overlay.title"),
        message: t("confirm.clear_overlay.msg"),
        acceptLabel: t("confirm.clear"),
      });
      if (!confirmed) return;
      try {
        const result = await apiPost("/-/admin/config/overlay/clear", { confirm: "clear_runtime_overlay" });
        state.data.overlayPreviewPinned = true;
        state.data.overlayPreviewStatus = "cleared";
        el("overlayPreview").textContent = JSON.stringify(
          { action: result.action, backup_path: result.backup_path || "", config: result.config || {} },
          null,
          2,
        );
        setNotice(result.backup_path ? t("notice.overlay_cleared_backup", { path: result.backup_path }) : t("notice.overlay_cleared"), "ok");
        applyMutationResult(result);
        scheduleBackgroundRefresh({
          quiet: true,
          preserveNotice: true,
          staticData: true,
          staticDomains: ["config", "overlay", "audit"],
        });
      } catch (err) {
        setNotice(t("notice.clear_overlay_failed", { error: err.message }));
      }
    });

    el("addProviderForm")?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const formEl = event.currentTarget;
      const form = new FormData(formEl);
      const format = String(form.get("format") || "chat_completions");
      const proxy = String(form.get("proxy") || "").trim();
      const key = String(form.get("key") || "").trim();
      const keyProxy = String(form.get("key_proxy") || "").trim();
      const siteUrl = String(form.get("site_url") || "").trim();
      const priority = Number(form.get("priority") || 0);
      const payload = {
        name: String(form.get("name") || "").trim(),
        base_url: String(form.get("base_url") || "").trim(),
        keys: [keyProxy ? { key, proxy: keyProxy } : key],
      };
      if (siteUrl) payload.site_url = siteUrl;
      // Only send priority if user explicitly set a non-zero value.
      // When omitted, the backend auto-assigns the highest priority.
      if (priority !== 0) payload.priority = priority;
      if (proxy) payload.proxy = proxy;
      if (format !== "auto") {
        payload.formats = {
          chat_completions: { enabled: format === "chat_completions", path: "/v1/chat/completions" },
          responses: { enabled: format === "responses", path: "/v1/responses" },
          anthropic_messages: { enabled: format === "anthropic_messages", path: "/v1/messages" },
          google_generate: { enabled: format === "google_generate", path: "/v1beta/models/{model}:generateContent" },
        };
      }
      const saved = await runConfigMutation(formEl, async () => {
        const result = await apiPost("/-/admin/providers", payload);
        setNotice(t("notice.provider_added", { name: payload.name }), "ok");
        return result;
      }, {
        resourceKey: `provider:${payload.name}`,
        apply: (config) => appendPendingProvider(config, payload),
        drawer: false,
      });
      if (saved) el("addProviderForm")?.reset();
    });

    el("modelRouteForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const payload = {
        model: String(form.elements.model.value || "").trim(),
        providers: String(form.elements.providers.value || "").trim(),
        provider_select: String(form.elements.provider_select.value || "priority_failover").trim(),
        format_preference: String(form.elements.format_preference.value || "").trim(),
        reasoning_effort: String(form.elements.reasoning_effort?.value || "").trim(),
      };
      await runConfigMutation(form, async () => {
        const result = await apiPatch("/-/admin/models/routes", payload);
        setNotice(t("notice.model_route_saved", { model: payload.model }), "ok");
        return result;
      }, {
        resourceKey: `model-route:${payload.model}`,
        apply: (config) => {
          const routes = ((config.models ||= {}).routes ||= {});
          routes[payload.model] = {
            providers: parseRouteProvidersInput(payload.providers),
            provider_select: payload.provider_select,
            ...(payload.format_preference ? { format_preference: payload.format_preference } : {}),
            ...(payload.reasoning_effort ? { reasoning_effort: payload.reasoning_effort } : {}),
          };
        },
        drawer: false,
      });
    });

    el("clearModelRouteFormButton").addEventListener("click", () => {
      el("modelRouteForm").reset();
      const editor = el("modelRouteEditor");
      if (editor) editor.open = false;
    });

    el("modelRoutes").addEventListener("click", async (event) => {
      const priorityButton = event.target.closest("[data-model-route-priority-apply]");
      const editButton = event.target.closest("[data-model-route-edit]");
      const deleteButton = event.target.closest("[data-model-route-delete]");
      if (priorityButton) {
        const model = priorityButton.dataset.model || "";
        const provider = priorityButton.dataset.provider || "";
        const route = routeByModel(model);
        const input = priorityButton.closest(".model-route-provider-priority")?.querySelector("[data-model-route-priority]");
        if (!route || !provider || !input) return;
        const rawPriority = String(input.value || "").trim();
        const priority = rawPriority === "" ? null : Number(rawPriority);
        if (priority !== null && (!Number.isInteger(priority) || priority < -1000 || priority > 1000)) {
          setNotice("Model priority must be an integer from -1000 to 1000.");
          return;
        }
        const providers = routeProviderItems(route.providers).map((item) => ({
          name: item.name,
          weight: item.weight || 1,
          ...(item.name === provider
            ? (priority === null ? {} : { priority })
            : (item.priority === null || item.priority === undefined ? {} : { priority: item.priority })),
        }));
        const requestPayload = {
          model,
          providers,
          provider_select: "priority_failover",
          format_preference: String(route.format_preference || ""),
          reasoning_effort: String(route.reasoning_effort || ""),
        };
        await runOptimisticConfigAction(
          priorityButton,
          () => apiPatch("/-/admin/models/routes", requestPayload),
          {
            resourceKey: `model-route:${model}`,
            apply: (config) => {
              const routes = ((config.models ||= {}).routes ||= {});
              routes[model] = {
                providers: structuredClone(providers),
                provider_select: "priority_failover",
                ...(requestPayload.format_preference ? { format_preference: requestPayload.format_preference } : {}),
                ...(requestPayload.reasoning_effort ? { reasoning_effort: requestPayload.reasoning_effort } : {}),
              };
            },
          },
          {
            drawer: false,
            locateRoot: () => el("modelRoutes")?.querySelector(
              `[data-model-route-priority-apply][data-model="${CSS.escape(model)}"][data-provider="${CSS.escape(provider)}"]`,
            ),
            onSuccess: () => {
              clearAllDirty();
              setNotice(
                priority === null
                  ? `${provider} now inherits its global priority for ${model}.`
                  : `${provider} model priority for ${model} updated to ${priority}.`,
                "ok",
              );
            },
            onError: (err) => {
              const restored = el("modelRoutes")?.querySelector(
                `[data-model-route-priority-apply][data-model="${CSS.escape(model)}"][data-provider="${CSS.escape(provider)}"]`,
              )?.closest(".model-route-provider-priority")?.querySelector("[data-model-route-priority]");
              if (restored) {
                restored.value = rawPriority;
                restored.focus();
              }
              setNotice(`Model priority update failed: ${err.message}`);
            },
          },
        );
        return;
      }
      if (editButton) {
        const model = editButton.dataset.modelRouteEdit || "";
        const route = routeByModel(model);
        if (!route) return;
        const form = el("modelRouteForm");
        const editor = el("modelRouteEditor");
        if (editor) editor.open = true;
        form.elements.model.value = model;
        form.elements.providers.value = routeProvidersText(route.providers);
        form.elements.provider_select.value = route.provider_select || "priority_failover";
        form.elements.format_preference.value = route.format_preference || "";
        if (form.elements.reasoning_effort) form.elements.reasoning_effort.value = route.reasoning_effort || "";
        (editor || form).scrollIntoView({ block: "nearest" });
        form.elements.providers.focus();
        return;
      }
      if (deleteButton) {
        const model = deleteButton.dataset.modelRouteDelete || "";
        if (!model) return;
        const confirmed = await openConfirmDialog({
          title: t("confirm.delete_route.title"),
          message: t("confirm.delete_route.msg", { model }),
          acceptLabel: t("confirm.delete"),
        });
        if (!confirmed) return;
        await runOptimisticConfigAction(
          deleteButton,
          () => apiPost("/-/admin/models/routes/delete", { model }),
          {
            resourceKey: `model-route:${model}`,
            apply: (config) => { delete config.models?.routes?.[model]; },
          },
          {
            drawer: false,
            locateRoot: () => el("modelRoutes")?.querySelector(`[data-model-route-delete="${CSS.escape(model)}"]`),
            onSuccess: () => setNotice(t("notice.model_route_deleted", { model }), "ok"),
            onError: (err) => setNotice(t("notice.delete_route_failed", { error: err.message })),
          },
        );
      }
    });

    el("closeDrawerButton").addEventListener("click", closeDrawer);
    el("closeProviderDrawerButton")?.addEventListener("click", closeProviderDrawer);
    el("closeModelDrawerButton")?.addEventListener("click", closeModelDrawer);
    DRAWER_RETURN_TARGETS.forEach(([drawerId, buttonId]) => {
      el(buttonId)?.addEventListener("click", () => returnToRequest(drawerId));
    });
    el("drawerBody")?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-request-stat-jump]");
      if (button) handleRequestStatJump(button.dataset.requestStatJump || "");
    });
    el("modelCapabilities")?.addEventListener("click", (event) => {
      const chip = event.target.closest(".model-map-chip");
      if (chip) {
        const modelName = chip.dataset.modelName;
        if (modelName) {
          openModelDrawer(modelName);
        }
      }
    });
    el("mobileSettingsButton").addEventListener("click", toggleMobileSettings);
    el("closeMobileSettingsButton").addEventListener("click", closeMobileSettings);
    el("mobileSettingsBackdrop").addEventListener("click", closeMobileSettings);
    el("sidebarRailToggle")?.addEventListener("click", (event) => {
      event.stopPropagation();
      setSidebarRailExpanded(!document.body.classList.contains("is-rail-expanded"));
    });
    document.querySelector(".sidebar .brand")?.addEventListener("click", (event) => {
      if (!window.matchMedia("(max-width: 1080px)").matches) return;
      if (event.target.closest("#sidebarRailToggle")) return;
      setSidebarRailExpanded(!document.body.classList.contains("is-rail-expanded"));
    });
    el("sidebarRailBackdrop")?.addEventListener("click", () => setSidebarRailExpanded(false));
    window.matchMedia("(max-width: 1080px)").addEventListener?.("change", (ev) => {
      if (!ev.matches) setSidebarRailExpanded(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeDrawer(false);
        closeProviderDrawer();
        closeModelDrawer();
        closeMobileSettings();
        setSidebarRailExpanded(false);
      }
    });
    // Click-outside-to-close: pressing anywhere outside an open drawer
    // dismisses every open drawer (provider / model / request detail / client
    // key / mobile settings). Modal-family overlays (form modal, confirm
    // dialog) own the pointer while open and are excluded. Runs on pointerdown
    // in the capture phase so it settles before the click's own handler runs —
    // clicking a provider card behind the drawer closes the old one and the
    // card handler then opens the new one in the same gesture.
    document.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      const target = event.target;
      if (!target || typeof target.closest !== "function") return;
      if (target.closest(".drawer.is-open, .mobile-settings-drawer.is-open, .form-modal.is-open, .confirm-dialog.is-open")) return;
      if (el("formModal")?.classList.contains("is-open")) return;
      if (el("confirmDialog")?.classList.contains("is-open")) return;
      if (el("providerDrawer")?.classList.contains("is-open")) closeProviderDrawer();
      if (el("detailDrawer")?.classList.contains("is-open")) closeDrawer(false);
      if (el("modelDrawer")?.classList.contains("is-open")) closeModelDrawer();
      if (el("keyDrawer")?.classList.contains("is-open")) closeKeyDrawer();
      if (el("mobileSettingsDrawer")?.classList.contains("is-open")) closeMobileSettings();
    }, true);

    // Proxy-test buttons are delegated on the document instead of bound per
    // node: re-renders (drawer bodies, key cards) replace button nodes
    // between renderAll passes, and a per-button listener on the old node
    // made clicks on the replacement silently no-op.
    document.addEventListener("click", (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== "function") return;
      const button = target.closest("[data-proxy-test]");
      if (!button || button.disabled) return;
      handleProxyTestRequest(button);
    });
  }

  function updatePauseButtonState() {
    const button = el("pauseButton");
    if (!button) return;
    const label = t("action.auto_refresh");
    button.setAttribute("aria-label", label);
    button.setAttribute("title", label);
    button.setAttribute("aria-pressed", state.paused ? "false" : "true");
    button.classList.toggle("is-paused", state.paused);
  }

  function closeDrawer(restoreReturn = true) {
    const drawer = el("detailDrawer");
    drawer.classList.remove("is-open");
    drawer.setAttribute("aria-hidden", "true");
    _currentRequestDetail = null;
    const returnTarget = restoreReturn ? state.detailDrawerReturn : null;
    state.detailDrawerReturn = null;
    if (returnTarget?.type === "provider" && returnTarget.name) {
      openProviderDrawer(returnTarget.name, returnTarget.tab || "overview");
    } else if (returnTarget?.type === "model" && returnTarget.name) {
      if (returnTarget.mode === "usage") openUsageModelDrawer(returnTarget.name);
      else openModelDrawer(returnTarget.name);
    }
  }

  async function openModelDrawer(modelName) {
    closeDrawer(false);
    closeProviderDrawer();
    const drawer = el("modelDrawer");
    const title = el("modelDrawerTitle");
    const subtitle = el("modelDrawerSubtitle");
    const body = el("modelDrawerBody");
    if (!drawer || !body) return;
    state.modelDrawerMode = "summary";

    title.innerHTML = `${modelBrandIconMarkup(modelName, iconSvg("boxes"))}<span>${escapeHtml(modelName)}</span>`;
    subtitle.textContent = "Loading benchmark data...";
    updateDOM(body, `
      <div class="loading-state pad" style="display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 40px 0;">
        <div class="auth-progress" style="width: 40px; height: 40px; border: 3px solid var(--accent-soft, #eff6ff); border-top-color: var(--accent-strong, #3b82f6); border-radius: 50%; animation: spin 1s linear infinite;"></div>
        <div style="margin-top: 16px; color: var(--muted); font-size: 13px; font-weight: 500;">Retrieving details from Artificial Analysis...</div>
      </div>
    `);
    drawer.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");

    const { seq, signal } = _modelDrawerLoader.start();
    try {
      const result = await apiGet(`/-/admin/model-summary/${encodeURIComponent(modelName)}`, { signal });
      if (!_modelDrawerLoader.isCurrent(seq)) return;
      _modelDrawerLoader.succeed(seq);
      if (result.error) {
        // suggestion 是 {slug, name, score} 对象（也可能在旧版本是纯字符串）
        const sugRaw = result.suggestion;
        const sugSlug = sugRaw && typeof sugRaw === "object" ? (sugRaw.slug || "") : (sugRaw || "");
        const sugLabel = sugRaw && typeof sugRaw === "object" ? (sugRaw.name || sugSlug) : sugSlug;
        updateDOM(body, `
          <div style="padding: 24px; text-align: center;">
            <div style="font-size: 32px; margin-bottom: 12px;">🔍</div>
            <strong style="display: block; font-size: 15px; color: var(--text); margin-bottom: 8px;">Model Not Found</strong>
            <p style="color: var(--muted); font-size: 13px; margin-bottom: 16px;">${escapeHtml(result.error)}</p>
            ${sugSlug ? `
              <div style="border-top: 1px solid var(--line-soft); padding-top: 16px; margin-top: 16px;">
                <span style="font-size: 12px; color: var(--muted); display: block; margin-bottom: 8px;">Did you mean?</span>
                <button class="button secondary pill-toggle" style="padding: 6px 12px; font-size: 12px; font-weight: bold;" onclick="window.LP_openModelDrawer('${escapeHtml(sugSlug)}')">
                  ${escapeHtml(sugLabel)}
                </button>
              </div>
            ` : ""}
          </div>
        `);
        subtitle.textContent = "Not Found";
      } else {
        const summary = result.summary || {};
        const url = result.source_url || `https://artificialanalysis.ai/models/${encodeURIComponent(result.model)}`;
        const approx = result.match && result.match.approximate;
        subtitle.textContent = (approx ? "≈ " : "") + result.model;
        if (approx) subtitle.title = `Approximate match for "${modelName}" (${result.match.kind})`;

        const fmtRank = (item) => item && item.rank ? `#${item.rank} of ${item.total}` : "-";

        updateDOM(body, `
          <div class="model-summary-details">
            <div style="display: grid); grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-bottom: 24px;">
              ${summary.intelligence ? `
                <div class="mini-metric" style="background: var(--surface-raised); border: 1px solid var(--line-soft); border-radius: 8px; padding: 12px;">
                  <span class="metric-label" style="display: block; font-size: 11px; text-transform: uppercase; color: var(--muted); margin-bottom: 4px;">Quality (AA Index)</span>
                  <strong style="font-size: 18px; font-weight: 800; font-family: var(--mono); color: var(--text);">${summary.intelligence.score}</strong>
                  <small style="display: block; font-size: 10px; color: var(--muted); margin-top: 2px;">Rank ${fmtRank(summary.intelligence)}</small>
                </div>
              ` : ""}
              ${summary.speed ? `
                <div class="mini-metric" style="background: var(--surface-raised); border: 1px solid var(--line-soft); border-radius: 8px; padding: 12px;">
                  <span class="metric-label" style="display: block; font-size: 11px; text-transform: uppercase; color: var(--muted); margin-bottom: 4px;">Output Speed</span>
                  <strong style="font-size: 18px; font-weight: 800; font-family: var(--mono); color: var(--text);">${summary.speed.tokens_per_second} <span style="font-size: 11px; font-weight: normal;">t/s</span></strong>
                  <small style="display: block; font-size: 10px; color: var(--muted); margin-top: 2px;">Rank ${fmtRank(summary.speed)}</small>
                </div>
              ` : ""}
              ${summary.price_blended ? `
                <div class="mini-metric" style="background: var(--surface-raised); border: 1px solid var(--line-soft); border-radius: 8px; padding: 12px;">
                  <span class="metric-label" style="display: block; font-size: 11px; text-transform: uppercase; color: var(--muted); margin-bottom: 4px;">Blended Cost</span>
                  <strong style="font-size: 18px; font-weight: 800; font-family: var(--mono); color: var(--text);">${fmtPricing(summary.price_blended.price_per_1m_tokens)}<span style="font-size: 11px; font-weight: normal;">/1M</span></strong>
                  <small style="display: block; font-size: 10px; color: var(--muted); margin-top: 2px;">Rank ${fmtRank(summary.price_blended)}</small>
                </div>
              ` : ""}
              ${summary.context_window ? `
                <div class="mini-metric" style="background: var(--surface-raised); border: 1px solid var(--line-soft); border-radius: 8px; padding: 12px;">
                  <span class="metric-label" style="display: block; font-size: 11px; text-transform: uppercase; color: var(--muted); margin-bottom: 4px;">Context Window</span>
                  <strong style="font-size: 18px; font-weight: 800; font-family: var(--mono); color: var(--text);">${fmtTokenCount(summary.context_window.tokens)}</strong>
                  <small style="display: block; font-size: 10px; color: var(--muted); margin-top: 2px;">Rank ${fmtRank(summary.context_window)}</small>
                </div>
              ` : ""}
            </div>

            <h3 class="drawer-section-title" style="font-size: 12px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 24px 0 8px; border-bottom: 1px solid var(--line-soft); padding-bottom: 6px;">Pricing per 1M Tokens</h3>
            <div class="kv-grid drawer-kv" style="display: grid; grid-template-columns: auto 1fr; gap: 8px 16px; font-size: 13px;">
              ${summary.pricing ? `
                <span style="color: var(--muted);">Input Price</span><span class="mono" style="font-family: var(--mono); font-weight: 600; text-align: right;">${fmtPricing(summary.pricing.input)}</span>
                <span style="color: var(--muted);">Output Price</span><span class="mono" style="font-family: var(--mono); font-weight: 600; text-align: right;">${fmtPricing(summary.pricing.output)}</span>
                <span style="color: var(--muted);">Cache Read Price</span><span class="mono" style="font-family: var(--mono); font-weight: 600; text-align: right;">${fmtPricing(summary.pricing.cache_hit)}</span>
              ` : "<span>Pricing data</span><span>Not available</span>"}
            </div>

            <h3 class="drawer-section-title" style="font-size: 12px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 24px 0 8px; border-bottom: 1px solid var(--line-soft); padding-bottom: 6px;">Latency Performance</h3>
            <div class="kv-grid drawer-kv" style="display: grid; grid-template-columns: auto 1fr; gap: 8px 16px; font-size: 13px;">
              ${summary.latency ? `
                <span style="color: var(--muted);">TTFT (Time To First Token)</span><span class="mono" style="font-family: var(--mono); font-weight: 600; text-align: right;">${summary.latency.input_time_s !== null ? `${summary.latency.input_time_s.toFixed(2)}s` : "-"}</span>
                <span style="color: var(--muted);">Reasoning Time</span><span class="mono" style="font-family: var(--mono); font-weight: 600; text-align: right;">${summary.latency.reasoning_time_s !== null ? `${summary.latency.reasoning_time_s.toFixed(2)}s` : "-"}</span>
                <span style="color: var(--muted);">Answer Generation</span><span class="mono" style="font-family: var(--mono); font-weight: 600; text-align: right;">${summary.latency.answer_time_s !== null ? `${summary.latency.answer_time_s.toFixed(2)}s` : "-"}</span>
              ` : "<span>Latency data</span><span>Not available</span>"}
            </div>

            <h3 class="drawer-section-title" style="font-size: 12px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 24px 0 8px; border-bottom: 1px solid var(--line-soft); padding-bottom: 6px;">Specifications & Openness</h3>
            <div class="kv-grid drawer-kv" style="display: grid; grid-template-columns: auto 1fr; gap: 8px 16px; font-size: 13px; margin-bottom: 24px;">
              ${summary.model_size ? `
                <span style="color: var(--muted);">Active Parameters</span><span style="font-weight: 600; text-align: right;">${summary.model_size.active_params_b !== null ? `${summary.model_size.active_params_b}B` : "-"}</span>
                <span style="color: var(--muted);">Total Parameters</span><span style="font-weight: 600; text-align: right;">${summary.model_size.total_params_b !== null ? `${summary.model_size.total_params_b}B` : "-"}</span>
              ` : ""}
              ${summary.openness ? `
                <span style="color: var(--muted);">Openness Score</span><span style="font-weight: 600; text-align: right;"><strong>${summary.openness.score}</strong>/10 <small class="muted">(${fmtRank(summary.openness)})</small></span>
              ` : ""}
            </div>

            <div style="margin-top: 32px; display: flex; justify-content: center;">
              <a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" class="button primary" style="display: inline-flex; align-items: center; gap: 8px; text-decoration: none; padding: 8px 16px; font-size: 13px; font-weight: bold;">
                View on Artificial Analysis ↗
              </a>
            </div>
          </div>
        `);
      }
    } catch (err) {
      if (!_modelDrawerLoader.fail(seq, err)) return;
      updateDOM(body, `
        <div class="notice danger pad" style="margin: 15px);">
          <strong>Fetch Failed</strong>
          <p>${escapeHtml(err.message)}</p>
        </div>
      `);
      subtitle.textContent = "Error";
    }
  }

  function closeModelDrawer() {
    const drawer = el("modelDrawer");
    if (drawer) {
      drawer.classList.remove("is-open");
      drawer.setAttribute("aria-hidden", "true");
    }
    state.modelDrawerMode = "summary";
    clearDrawerReturn("modelDrawer");
  }

  window.LP_openModelDrawer = openModelDrawer;

  function startTimer() {
    if (state.timer) window.clearInterval(state.timer);
    state.timer = window.setInterval(() => {
      if (!state.paused && !document.hidden) refreshRuntimeData();
    }, state.refreshMs);
  }

  function handleVisibilityChange() {
    if (document.hidden) {
      _runtimeViewAbortController?.abort();
      if (_capabilityFollowUpTimer) {
        clearTimeout(_capabilityFollowUpTimer);
        _capabilityFollowUpTimer = null;
      }
      return;
    }
    if (!state.paused && state.adminKey) refreshRuntimeData({ forceViewData: true });
    _maybeScheduleCapabilityFollowUp();
  }

  document.addEventListener("visibilitychange", handleVisibilityChange);

  function loadAdminKey() {
    const params = new URLSearchParams(window.location.search);
    const fromQuery = params.get("admin_key") || "";
    const fromStorage = localStorage.getItem("proxyConsoleAdminKey") || "";
    state.adminKey = String(fromQuery || fromStorage).trim();
    el("loginAdminKeyInput").value = state.adminKey;
    return { fromQuery: Boolean(fromQuery), hasKey: Boolean(state.adminKey) };
  }

  function loadTimeRange() {
    const saved = localStorage.getItem("proxyConsoleTimeRange") || "30m";
    state.timeRange = timeRanges[saved] ? saved : "30m";
  }

  function loadSavedView() {
    try {
      const hashView = String(window.location.hash || "").replace(/^#/, "");
      if (views[hashView]) return hashView;
      const savedView = localStorage.getItem("proxyConsoleView") || "overview";
      return views[savedView] ? savedView : "overview";
    } catch (err) {
      return "overview";
    }
  }

  // ---- Custom tooltip (Apple-style) -------------------------------------
  // Any element with a non-empty [data-tip] attribute shows a floating tooltip
  // on hover. This replaces native title="" tooltips with a frosted, rounded,
  // softly-shadowed popover that matches the rest of the dashboard. Single
  // delegated listener pair, single shared element.
  let _tipEl = null;
  let _tipHideTimer = null;
  let _tooltipReconcileCallback = null;

  function scheduleTooltipReconcile() {
    if (_tooltipReconcileCallback) _tooltipReconcileCallback();
  }

  function installTooltip() {
    if (_tipEl) return;
    _tipEl = document.createElement("div");
    _tipEl.className = "lp-tip";
    _tipEl.id = "lpGlobalTooltip";
    _tipEl.setAttribute("role", "tooltip");
    _tipEl.setAttribute("aria-hidden", "true");
    document.body.appendChild(_tipEl);

    // Track which element the tooltip is currently anchored to so we can react
    // only when it actually changes. This fixes the "stays open after mouse
    // leaves" bug caused by mouseout firing on child elements.
    let _currentTipTarget = null;
    let _lastPointer = null;
    let _reconcileRaf = 0;

    const setDescribedBy = (target, enabled) => {
      if (!target?.getAttribute) return;
      const ids = new Set(String(target.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
      if (enabled) ids.add(_tipEl.id);
      else ids.delete(_tipEl.id);
      if (ids.size) target.setAttribute("aria-describedby", [...ids].join(" "));
      else target.removeAttribute("aria-describedby");
    };

    const setCurrentTarget = (target) => {
      if (_currentTipTarget === target) return;
      setDescribedBy(_currentTipTarget, false);
      _currentTipTarget = target;
      setDescribedBy(_currentTipTarget, true);
    };

    // Suppress the browser's native tooltip by stashing the title into a data
    // attribute on first hover and keeping it suppressed. We do NOT restore on
    // mouseout, because the custom popover already mirrors the text and
    // restoring would let the native yellow box reappear on the next hover
    // (and churn title on every mousemove between parent/child). The original
    // text is preserved in data-original-title so it is never lost.
    const suppressNative = (target) => {
      if (target.dataset.tipTitleSuppressed === "1") return;
      const title = target.getAttribute("title");
      if (title) {
        target.setAttribute("data-original-title", title);
        target.removeAttribute("title");
      }
      target.dataset.tipTitleSuppressed = "1";
    };

    const show = (target) => {
      suppressNative(target);
      const text = target.getAttribute("data-tip") || target.getAttribute("data-original-title") || "";
      const trimmed = String(text).trim();
      if (!trimmed) {
        hideNow();
        return;
      }
      window.clearTimeout(_tipHideTimer);
      setCurrentTarget(target);
      _tipEl.textContent = trimmed;
      _tipEl.setAttribute("aria-hidden", "false");
      // Measure BEFORE making it visible so the transform: scale() transition
      // does not distort the rect used for positioning.
      positionTip(target);
      _tipEl.classList.add("is-visible");
    };
    const hideNow = () => {
      window.clearTimeout(_tipHideTimer);
      _tipEl.classList.remove("is-visible");
      _tipEl.setAttribute("aria-hidden", "true");
      setCurrentTarget(null);
    };
    const hide = () => {
      window.clearTimeout(_tipHideTimer);
      _tipHideTimer = window.setTimeout(() => {
        _tipEl.classList.remove("is-visible");
        _tipEl.setAttribute("aria-hidden", "true");
        setCurrentTarget(null);
      }, 80);
    };
    const positionTip = (target) => {
      if (!target?.isConnected) {
        hideNow();
        return;
      }
      const rect = target.getBoundingClientRect();
      // Temporarily place off-screen to measure natural size without the
      // transition transform skewing the bounding rect.
      _tipEl.style.left = "0px";
      _tipEl.style.top = "0px";
      const tipRect = _tipEl.getBoundingClientRect();
      const tipW = tipRect.width || _tipEl.offsetWidth || 0;
      const tipH = tipRect.height || _tipEl.offsetHeight || 0;
      const margin = 10;
      // Default: above and centered. Flip below if near top edge.
      let top = rect.top - tipH - margin;
      let placeBelow = false;
      if (top < margin) {
        top = rect.bottom + margin;
        placeBelow = true;
      }
      let left = rect.left + rect.width / 2 - tipW / 2;
      left = Math.max(margin, Math.min(left, window.innerWidth - tipW - margin));
      top = Math.max(margin, Math.min(top, window.innerHeight - tipH - margin));
      _tipEl.style.left = `${Math.round(left)}px`;
      _tipEl.style.top = `${Math.round(top)}px`;
      _tipEl.classList.toggle("is-below", placeBelow);
    };

    const selector = "[data-tip], [title], [data-original-title]";

    // mouseover/mouseout fire when crossing element boundaries (including
    // children), so we compare the resolved tooltip target before/after to
    // decide whether to show, move, or hide. This avoids both the "stuck open"
    // bug (mouseleave on a child incorrectly hiding) and the "never hides"
    // bug (mouseout on a child with no tooltip target leaving it open).
    const targetFromEvent = (event) => {
      const node = event.target;
      if (!node || !node.closest) return null;
      return node.closest(selector);
    };

    const targetAtPointer = () => {
      if (_lastPointer) {
        const node = document.elementFromPoint(_lastPointer.x, _lastPointer.y);
        if (node?.closest) return node.closest(selector);
      }
      const active = document.activeElement;
      return active?.closest ? active.closest(selector) : null;
    };

    const reconcile = () => {
      _reconcileRaf = 0;
      const nextTarget = targetAtPointer();
      if (nextTarget) {
        if (!_currentTipTarget || !_currentTipTarget.isConnected || nextTarget !== _currentTipTarget || !_tipEl.classList.contains("is-visible")) {
          show(nextTarget);
        } else {
          positionTip(nextTarget);
        }
      } else if (_currentTipTarget && (!_currentTipTarget.isConnected || !_lastPointer)) {
        hideNow();
      }
    };

    _tooltipReconcileCallback = () => {
      if (_reconcileRaf) return;
      _reconcileRaf = window.requestAnimationFrame(reconcile);
    };

    document.addEventListener("pointermove", (event) => {
      _lastPointer = { x: event.clientX, y: event.clientY };
    }, { passive: true });

    document.addEventListener("mouseover", (event) => {
      _lastPointer = { x: event.clientX, y: event.clientY };
      const target = targetFromEvent(event);
      if (target) {
        show(target);
      } else if (_currentTipTarget) {
        hide();
      }
    });
    document.addEventListener("mouseout", (event) => {
      // Only hide when the pointer actually leaves the current tooltip target
      // (moved to something that is NOT the target or its descendant).
      const next = event.relatedTarget;
      if (_currentTipTarget && next && _currentTipTarget.contains(next)) return;
      if (_currentTipTarget && next === _currentTipTarget) return;
      hide();
    });
    // Safety net: if the pointer leaves the window entirely, hide immediately.
    document.addEventListener("mouseleave", () => {
      _lastPointer = null;
      hideNow();
    });
    window.addEventListener("blur", hideNow);
    // Reposition on scroll/resize so the tooltip stays anchored correctly.
    window.addEventListener("scroll", scheduleTooltipReconcile, { passive: true });
    window.addEventListener("resize", scheduleTooltipReconcile);

    document.addEventListener("focusin", (event) => {
      const target = targetFromEvent(event);
      if (target) show(target);
    });
    document.addEventListener("focusout", (event) => {
      const target = targetFromEvent(event);
      if (target) hide();
    });
  }

  async function init() {
    initLang();
    installMobileSettings();
    installEvents();
    installTooltip();
    bindLangToggle();
    const adminKeySource = loadAdminKey();
    loadTimeRange();
    setView(loadSavedView());
    if (!state.adminKey) {
      renderTimeRangeControl();
      showLogin("");
      return;
    }
    await openConsoleWithKey(state.adminKey, {
      persist: adminKeySource.fromQuery,
      checkingMessage: t("auth.checking"),
    });
  }

  function bindLangToggle() {
    const btn = el("langToggleButton");
    if (!btn) return;
    btn.addEventListener("click", () => {
      setLang(getLang() === "en" ? "zh" : "en");
    });
    // Re-render all dynamic content when language changes
    onLangChange(() => {
      updateLangToggleLabel();
      updatePauseButtonState();
      renderAll();
      // Re-apply static HTML translations
      applyI18n();
      // Update view title/subtitle
      const meta = views[state.view] || views.overview;
      el("viewTitle").textContent = meta.title;
      el("viewSubtitle").textContent = meta.subtitle;
      // Re-render time range label
      renderTimeRangeControl();
      if (state.providerDrawerName) renderProviderDrawer({ force: true });
    });
    updateLangToggleLabel();
  }

  function updateLangToggleLabel() {
    const btn = el("langToggleButton");
    if (!btn) return;
    btn.textContent = getLang() === "en" ? "中" : "EN";
  }

  // ─────────────────────────────────────────────────────────────
  // Playground: interactive model testing with routing feedback
  // ─────────────────────────────────────────────────────────────

  const pg = {
    models: [],
    messages: [],
    format: "chat_completions",
    loading: false,
    abortCtrl: null,
    firstByteMs: null,
    startTime: null,
  };

function pgEsc(s) {
return String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

  /**
   * Lightweight Markdown renderer for playground assistant messages.
   *
   * Supports: headings (h1-h4), bold, italic, inline code, code blocks
   * (``` and ~~~), unordered/ordered lists, blockquotes, links, horizontal
   * rules, and paragraphs.  All raw HTML in the source is escaped first so
   * the output is safe to set via innerHTML.
   */
  function pgMarkdown(src) {
    const raw = String(src || "");
    // Escape everything first — we re-introduce HTML tags ourselves.
    let s = pgEsc(raw);

    // --- Code blocks (```lang\n...\n``` or ~~~lang\n...\n~~~) ---
    // Extract before other transforms so their content is untouched.
    const codeBlocks = [];
    s = s.replace(/(```|~~~)(\w*)\n([\s\S]*?)\1/g, (_m, _fence, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre class="pg-md-code"><code class="lang-${pgEsc(lang || "")}">${code.replace(/\n$/, "")}</code></pre>`);
      return `\x00CODEBLOCK${idx}\x00`;
    });

    // --- Inline code (single backtick) ---
    const inlineCodes = [];
    s = s.replace(/`([^`]+)`/g, (_m, code) => {
      const idx = inlineCodes.length;
      inlineCodes.push(`<code class="pg-md-inline">${code}</code>`);
      return `\x00INLINE${idx}\x00`;
    });

    // Split into lines for block-level transforms.
    const lines = s.split("\n");
    const out = [];
    let i = 0;
    let inList = null; // "ul" | "ol" | null
    let inQuote = false;

    function closeList() {
      if (inList) { out.push(`</${inList}>`); inList = null; }
    }
    function closeQuote() {
      if (inQuote) { out.push("</blockquote>"); inQuote = false; }
    }

    while (i < lines.length) {
      const line = lines[i];

      // Code block placeholder on its own line — emit as-is, close any open blocks.
      if (/^\x00CODEBLOCK\d+\x00$/.test(line.trim())) {
        closeList(); closeQuote();
        out.push(line);
        i++;
        continue;
      }

      // Horizontal rule
      if (/^(\s*[-*_]\s*){3,}$/.test(line) && line.trim().length >= 3) {
        closeList(); closeQuote();
        out.push('<hr class="pg-md-hr">');
        i++;
        continue;
      }

      // Headings
      const h = line.match(/^(#{1,4})\s+(.*)$/);
      if (h) {
        closeList(); closeQuote();
        const level = h[1].length;
        out.push(`<h${level} class="pg-md-h${level}">${h[2].trim()}</h${level}>`);
        i++;
        continue;
      }

      // Blockquote
      const bq = line.match(/^&gt;\s?(.*)$/);
      if (bq) {
        closeList();
        if (!inQuote) { out.push("<blockquote class=\"pg-md-quote\">"); inQuote = true; }
        out.push(bq[1]);
        i++;
        continue;
      } else {
        closeQuote();
      }

      // Unordered list item
      const ul = line.match(/^(\s*)[-*+]\s+(.*)$/);
      if (ul) {
        if (inList !== "ul") { closeList(); out.push("<ul class=\"pg-md-ul\">"); inList = "ul"; }
        out.push(`<li>${ul[2]}</li>`);
        i++;
        continue;
      }

      // Ordered list item
      const ol = line.match(/^(\s*)\d+\.\s+(.*)$/);
      if (ol) {
        if (inList !== "ol") { closeList(); out.push("<ol class=\"pg-md-ol\">"); inList = "ol"; }
        out.push(`<li>${ol[2]}</li>`);
        i++;
        continue;
      }

      closeList();

      // Empty line
      if (line.trim() === "") {
        i++;
        continue;
      }

      // Paragraph — collect consecutive non-empty, non-block lines.
      const para = [line];
      let j = i + 1;
      while (j < lines.length && lines[j].trim() !== "" &&
             !/^(#{1,4})\s/.test(lines[j]) &&
             !/^(\s*)[-*+]\s/.test(lines[j]) &&
             !/^(\s*)\d+\.\s/.test(lines[j]) &&
             !/^&gt;\s?/.test(lines[j]) &&
             !/^(\s*[-*_]\s*){3,}$/.test(lines[j]) &&
             !/^\x00CODEBLOCK\d+\x00$/.test(lines[j].trim())) {
        para.push(lines[j]);
        j++;
      }
      out.push(`<p class="pg-md-p">${para.join("<br>")}</p>`);
      i = j;
    }
    closeList(); closeQuote();

    let html = out.join("\n");

    // --- Inline transforms ---
    // Bold (**text** or __text__)
    html = html.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/__(.+?)__/g, "<strong>$1</strong>");
    // Italic (*text* or _text_) — but not inside ** ** (already consumed)
    html = html.replace(/(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)/g, "<em>$1</em>");
    html = html.replace(/(?<!_)_(?!_)(.+?)(?<!_)_(?!_)/g, "<em>$1</em>");
    // Strikethrough (~~text~~)
    html = html.replace(/~~(.+?)~~/g, "<del>$1</del>");
    // Links [text](url)
    html = html.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, '<a class="pg-md-link" href="$2" target="_blank" rel="noopener">$1</a>');

    // Restore code blocks and inline codes.
    html = html.replace(/\x00CODEBLOCK(\d+)\x00/g, (_m, idx) => codeBlocks[+idx] || "");
    html = html.replace(/\x00INLINE(\d+)\x00/g, (_m, idx) => inlineCodes[+idx] || "");

    return html;
  }

  /** Render assistant content as markdown; user/system content as plain text. */
  function pgRenderContent(m) {
    const text = m.content || "";
    if ((m.role || "") === "assistant" && text.trim()) {
      return pgMarkdown(text);
    }
    return pgEsc(text);
  }

  function pgEndpoint() {
    if (pg.format === "anthropic_messages") return "/v1/messages";
    if (pg.format === "responses") return "/v1/responses";
    return "/v1/chat/completions";
  }

  function pgBuildRequest(userText) {
    const model = el("pgModel")?.value || "";
    const temperature = parseFloat(el("pgTemperature")?.value || "0.7");
    const maxTokens = parseInt(el("pgMaxTokens")?.value || "4096", 10);
    const topP = parseFloat(el("pgTopP")?.value || "1");
    const stream = el("pgStream")?.checked !== false;
    const includeHistory = el("pgIncludeHistory")?.checked === true;
    const sysPrompt = (el("pgSystemPrompt")?.value || "").trim();

    const msgs = includeHistory ? [...pg.messages] : [];
    if (sysPrompt) {
      msgs.unshift({ role: "system", content: sysPrompt });
    }
    msgs.push({ role: "user", content: userText });

    if (pg.format === "anthropic_messages") {
      const body = {
        model,
        messages: msgs.filter((m) => m.role !== "system").map((m) => ({
          role: m.role,
          content: m.content,
        })),
        max_tokens: maxTokens,
        temperature,
        top_p: topP,
        stream,
      };
      if (sysPrompt) body.system = sysPrompt;
      return body;
    }

    if (pg.format === "responses") {
      return {
        model,
        input: msgs.map((m) => ({ role: m.role, content: m.content })),
        max_output_tokens: maxTokens,
        temperature,
        top_p: topP,
        stream,
      };
    }

    return {
      model,
      messages: msgs,
      temperature,
      max_tokens: maxTokens,
      top_p: topP,
      stream,
    };
  }

  function pgStatus(text) {
    const node = el("pgStatusText");
    if (node) node.textContent = text;
  }

  function pgNewRequestId() {
    try {
      if (window.crypto?.randomUUID) return `pg-${window.crypto.randomUUID()}`;
    } catch (_e) {}
    return `pg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }

  function pgShortText(text, limit = 44) {
    const value = String(text || "");
    return value.length > limit ? `${value.slice(0, limit - 1)}...` : value;
  }

  function pgTextFromAny(value) {
    if (value == null) return "";
    if (typeof value === "string") return value;
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    if (Array.isArray(value)) return value.map((item) => pgTextFromAny(item)).join("");
    if (typeof value === "object") {
      for (const key of ["text", "content", "summary", "thinking"]) {
        if (value[key] != null) return pgTextFromAny(value[key]);
      }
    }
    return "";
  }

  function pgAppendStreamText(current, incoming) {
    const base = String(current || "");
    const text = String(incoming || "");
    if (!text) return base;
    if (!base) return text;
    if (text.startsWith(base)) return text;
    return base + text;
  }

  function pgApplyTraceToMessage(message, trace) {
    if (!message || !trace) return;
    if (trace.requestId) message.requestId = trace.requestId;
    if (trace.clientFormat) message.clientFormat = trace.clientFormat;
    if (trace.provider) message.provider = trace.provider;
    if (trace.keyIndex != null) message.keyIndex = trace.keyIndex;
    if (trace.keyMasked) message.keyMasked = trace.keyMasked;
    if (trace.upstreamFormat) message.upstreamFormat = trace.upstreamFormat;
    if (trace.providerModel) message.providerModel = trace.providerModel;
    if (trace.routeHeadline) message.routeHeadline = trace.routeHeadline;
    if (trace.firstByteMs != null) message.firstByteMs = trace.firstByteMs;
    if (trace.totalMs != null) message.totalMs = trace.totalMs;
    if (trace.usage) message.usage = trace.usage;
  }

  function pgIsNearBottom(node, threshold = 80) {
    if (!node) return true;
    return node.scrollHeight - node.scrollTop - node.clientHeight <= threshold;
  }

  function pgRenderMessages({ scroll = "preserve" } = {}) {
    const chat = el("pgChat");
    if (!chat) return;
    const previousTop = chat.scrollTop;
    const wasNearBottom = pgIsNearBottom(chat);
    if (!pg.messages.length) {
      chat.innerHTML = `<div class="pg-empty"><span class="pg-empty-icon">${iconSvg("message")}</span><span class="pg-empty-text">Send a message to start testing.</span></div>`;
      return;
    }
    chat.innerHTML = pg.messages.map((m) => pgRenderMessage(m)).join("");
    if (scroll === "bottom" || (scroll === "follow" && wasNearBottom)) {
      chat.scrollTop = chat.scrollHeight;
    } else {
      chat.scrollTop = previousTop;
    }
  }

  function pgUpdateStreamingMessage(m) {
    const chat = el("pgChat");
    if (!chat) return;
    const nodes = chat.querySelectorAll(".pg-message");
    const node = nodes[nodes.length - 1];
    const content = node?.querySelector(".pg-message-content");
    const thinking = node?.querySelector(".pg-thinking");
    const thinkingText = node?.querySelector(".pg-thinking-text");
    const thinkingSummary = node?.querySelector(".pg-thinking summary");
    if (!content) {
      pgRenderMessages({ scroll: "follow" });
      return;
    }
    const shouldFollow = pgIsNearBottom(chat);
    if (thinking && thinkingText) {
      const reasoning = m.reasoning || "";
      thinking.hidden = !reasoning.trim();
      // Auto-collapse thinking when streaming ends; keep open while streaming.
      if (reasoning.trim()) thinking.open = Boolean(m.streaming);
      thinkingText.textContent = m.reasoning || "";
      if (thinkingSummary) thinkingSummary.textContent = `Thinking${reasoning ? ` · ${reasoning.length} chars` : ""}`;
    }
    // Use innerHTML for assistant (markdown), textContent for others.
    if ((m.role || "") === "assistant") {
      content.innerHTML = pgMarkdown(m.content || "");
    } else {
      content.textContent = m.content || "";
    }
    if (m.streaming) {
      const cursor = document.createElement("span");
      cursor.className = "pg-stream-cursor";
      content.appendChild(cursor);
    }
    if (shouldFollow) chat.scrollTop = chat.scrollHeight;
  }

  function pgRenderMessage(m) {
    const roleClass = `pg-role-${m.role || "user"}`;
    const roleLabel = (m.role || "user").replace("_", " ");
    let body = "";
    let meta = "";
    if (m.error) {
      body = `<div class="pg-message-error">${pgEsc(m.error)}</div>`;
    } else if (m.streaming) {
      body = `${pgRenderThinking(m)}<div class="pg-message-content">${pgRenderContent(m)}<span class="pg-stream-cursor"></span></div>`;
    } else {
      body = `${pgRenderThinking(m)}<div class="pg-message-content">${pgRenderContent(m)}</div>`;
    }
    if (m.provider) {
      const parts = [`provider:${pgEsc(m.provider)}`];
      if (m.keyMasked) parts.push(`key:${pgEsc(m.keyMasked)}`);
      else if (m.keyIndex != null) parts.push(`key:${m.keyIndex}`);
      if (m.clientFormat) parts.push(`client:${pgEsc(m.clientFormat)}`);
      if (m.upstreamFormat) parts.push(`upstream:${pgEsc(m.upstreamFormat)}`);
      if (m.firstByteMs != null) parts.push(`${m.firstByteMs}ms first byte`);
      if (m.totalMs != null) parts.push(`${(m.totalMs / 1000).toFixed(2)}s total`);
      if (m.usage) {
        const u = m.usage;
        const tin = u.input_tokens || u.prompt_tokens || 0;
        const tout = u.output_tokens || u.completion_tokens || 0;
        parts.push(`${tin} in / ${tout} out`);
      }
      meta = `<div class="pg-message-meta">${parts.map((p) => `<span class="badge tone-neutral">${p}</span>`).join("")}</div>`;
    }
    return `<div class="pg-message ${roleClass}">
      <div class="pg-message-head"><span class="pg-message-role">${roleLabel}</span></div>
      ${body}${meta}
    </div>`;
  }

  function pgRenderThinking(m) {
    if ((m.role || "") !== "assistant") return "";
    const text = String(m.reasoning || "");
    // Thinking is open during streaming, collapsed when finished.
    const isOpen = text.trim() && m.streaming;
    return `<details class="pg-thinking" ${text.trim() ? (isOpen ? "open" : "") : "hidden"}>
      <summary>Thinking${text ? ` · ${text.length} chars` : ""}</summary>
      <pre class="pg-thinking-text">${pgEsc(text)}</pre>
    </details>`;
  }

  function pgRenderTrace(trace) {
    const strip = el("pgTraceStrip");
    if (!strip) return;
    if (!trace) {
      strip.hidden = true;
      strip.innerHTML = "";
      return;
    }
    strip.hidden = false;
    const items = [];
    if (trace.requestId) items.push(["request", pgShortText(trace.requestId, 18)]);
    if (trace.provider) items.push(["provider", pgEsc(trace.provider)]);
    if (trace.keyMasked) items.push(["key", pgEsc(trace.keyMasked)]);
    else if (trace.keyIndex != null) items.push(["key", trace.keyIndex]);
    if (trace.upstreamFormat) items.push(["format", pgEsc(trace.upstreamFormat)]);
    if (trace.providerModel) items.push(["upstream model", pgEsc(trace.providerModel)]);
    if (trace.firstByteMs != null) items.push(["1st byte", `${trace.firstByteMs}ms`]);
    if (trace.totalMs != null) items.push(["total", `${(trace.totalMs / 1000).toFixed(2)}s`]);
    if (trace.usage) {
      const u = trace.usage;
      const tin = u.input_tokens || u.prompt_tokens || 0;
      const tout = u.output_tokens || u.completion_tokens || 0;
      items.push(["tokens", `${tin}in/${tout}out`]);
    }
    if (trace.sentText) items.push(["sent", `"${pgEsc(pgShortText(trace.sentText, 32))}"`]);
    strip.innerHTML = items.map(([k, v]) => `<div class="pg-trace-item"><span class="pg-trace-k">${k}</span><span class="pg-trace-v">${v}</span></div>`).join("");
  }

  function pgRouteTraceFromDetail(detail) {
    if (!detail || typeof detail !== "object") return null;
    const attempts = Array.isArray(detail.attempts) ? detail.attempts : [];
    const finalAttempt = attempts.find((a) => String(a?.outcome || "") === "success") || attempts[attempts.length - 1] || {};
    const summary = detail.routing_summary || {};
    return {
      requestId: detail.request_id || "",
      clientFormat: detail.client_format || "",
      provider: finalAttempt.provider || summary.final_provider || "",
      keyIndex: finalAttempt.key_index ?? null,
      keyMasked: finalAttempt.key_masked || "",
      upstreamFormat: finalAttempt.upstream_format || summary.final_upstream_format || "",
      providerModel: finalAttempt.provider_model || detail.model || "",
      firstByteMs: detail.first_byte_ms || null,
      totalMs: detail.duration_ms || null,
      usage: detail.usage || finalAttempt.usage || null,
      routeHeadline: summary.headline || "",
    };
  }

  async function pgFetchRouteTrace(requestId) {
    if (!requestId) return null;
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        const detail = await apiGet(`/-/admin/requests/${encodeURIComponent(requestId)}`);
        return pgRouteTraceFromDetail(detail);
      } catch (_err) {
        await new Promise((resolve) => setTimeout(resolve, 120 + attempt * 180));
      }
    }
    return null;
  }

  const PG_MODEL_DROPDOWN_LIMIT = 120;

  async function pgLoadModels() {
    if (pg.modelsLoading) return;
    pg.modelsLoading = true;
    const dropdown = el("pgModelDropdown");
    if (dropdown && !dropdown.hidden && !pg.models.length) {
      dropdown.innerHTML = `<div class="pg-model-empty">${escapeHtml(t("common.loading"))}</div>`;
    }
    try {
      const data = await apiGet("/v1/models", { timeoutMs: 15000 });
      const models = (data?.data || data?.models || []).map((m) => m.id || m).filter(Boolean);
      if (models.length) {
        pg.models = Array.from(new Set(models)).sort();
      } else {
        const fallback = state.data?.models?.union_model_ids || [];
        if (fallback.length) pg.models = Array.from(new Set(fallback)).sort();
      }
      pgPopulateModelSelect();
      if (dropdown && !dropdown.hidden) pgShowModelDropdown();
    } catch (err) {
      const fallback = state.data?.models?.union_model_ids || [];
      if (!pg.models.length && fallback.length) {
        pg.models = Array.from(new Set(fallback)).sort();
        pgPopulateModelSelect();
        if (dropdown && !dropdown.hidden) pgShowModelDropdown();
      } else {
        pgStatus(t("pg.load_failed", { error: err.message }));
      }
    } finally {
      pg.modelsLoading = false;
    }
  }

  function pgPopulateModelSelect() {
    const hidden = el("pgModel");
    const searchInput = el("pgModelSearch");
    if (!hidden || !searchInput) return;
    // Keep current selection if still valid
    if (!hidden.value || !pg.models.includes(hidden.value)) {
      hidden.value = pg.models[0] || "";
    }
    searchInput.value = hidden.value;
  }

  function pgFilterModels(query) {
    const q = (query || "").toLowerCase().trim();
    if (!q) return pg.models;
    return pg.models.filter((m) => m.toLowerCase().includes(q));
  }

  function pgShowModelDropdown() {
    const dropdown = el("pgModelDropdown");
    const searchInput = el("pgModelSearch");
    if (!dropdown || !searchInput) return;
    if (!pg.models.length && !pg.modelsLoading && state.adminKey) {
      pgLoadModels();
    }
    const filtered = pgFilterModels(searchInput.value);
    if (!filtered.length) {
      dropdown.innerHTML = pg.modelsLoading
        ? `<div class="pg-model-empty">${escapeHtml(t("common.loading"))}</div>`
        : '<div class="pg-model-empty">No models found</div>';
    } else {
      const current = el("pgModel").value;
      const visible = filtered.length > PG_MODEL_DROPDOWN_LIMIT
        ? filtered.slice(0, PG_MODEL_DROPDOWN_LIMIT)
        : filtered;
      const moreHtml = filtered.length > PG_MODEL_DROPDOWN_LIMIT
        ? `<div class="pg-model-empty">${escapeHtml(`${visible.length} / ${filtered.length}`)}</div>`
        : "";
      dropdown.innerHTML = visible.map((id) => `<div class="pg-model-option${id === current ? " selected" : ""}" data-model="${pgEsc(id)}">${pgEsc(id)}</div>`).join("") + moreHtml;
    }
    dropdown.hidden = false;
  }

  function pgHideModelDropdown() {
    const dropdown = el("pgModelDropdown");
    if (dropdown) dropdown.hidden = true;
  }

  function pgSelectModel(id) {
    const hidden = el("pgModel");
    const searchInput = el("pgModelSearch");
    if (hidden) hidden.value = id;
    if (searchInput) searchInput.value = id;
    pgHideModelDropdown();
  }

  function pgExtractDelta(chunk, format) {
    const out = { content: "", reasoning: "", done: false };
    if (format === "anthropic_messages") {
      if (chunk.type === "content_block_delta" && chunk.delta) {
        if (chunk.delta.type === "text_delta") out.content = chunk.delta.text || "";
        if (chunk.delta.type === "thinking_delta") out.reasoning = chunk.delta.thinking || "";
      }
      if (chunk.type === "message_stop") out.done = true;
      return out;
    }
    if (format === "responses") {
      if (chunk.type === "response.output_text.delta") out.content = chunk.delta || "";
      if (chunk.type === "response.reasoning_summary_text.delta" || chunk.type === "response.reasoning_summary.delta" || chunk.type === "response.reasoning_text.delta") {
        out.reasoning = chunk.delta || chunk.text || "";
      }
      if (chunk.type === "response.completed") out.done = true;
      return out;
    }
    const choice = chunk.choices?.[0];
    if (!choice) return out;
    out.content = choice.delta?.content || "";
    out.reasoning = pgTextFromAny(choice.delta?.reasoning_content ?? choice.delta?.reasoning ?? choice.delta?.thinking);
    if (choice.finish_reason) out.done = true;
    return out;
  }

  function pgExtractContent(chunk, format) {
    const delta = pgExtractDelta(chunk, format);
    return delta.done ? null : delta.content;
  }

  function pgExtractReasoning(chunk, format) {
    return pgExtractDelta(chunk, format).reasoning;
  }

  function pgExtractUsage(data, format) {
    if (format === "anthropic_messages") {
      if (data.usage) return { input_tokens: data.usage.input_tokens || 0, output_tokens: data.usage.output_tokens || 0 };
      if (data.message?.usage) return { input_tokens: data.message.usage.input_tokens || 0, output_tokens: data.message.usage.output_tokens || 0 };
    }
    if (format === "responses") {
      if (data.usage) return { input_tokens: data.usage.input_tokens || 0, output_tokens: data.usage.output_tokens || 0 };
    }
    if (data.usage) return { input_tokens: data.usage.prompt_tokens || 0, output_tokens: data.usage.completion_tokens || 0 };
    return null;
  }

  async function pgSend() {
    const input = el("pgChatInput");
    if (!input) return;
    const userText = input.value.trim();
    if (!userText || pg.loading) return;
    input.value = "";

    pg.messages.push({ role: "user", content: userText });
    const assistantMsg = { role: "assistant", content: "", reasoning: "", streaming: true };
    pg.messages.push(assistantMsg);
    pg.loading = true;
    pg.firstByteMs = null;
    pg.startTime = performance.now();
    pgRenderMessages({ scroll: "bottom" });

    const sendBtn = el("pgSendButton");
    const stopBtn = el("pgStopButton");
    if (sendBtn) sendBtn.hidden = true;
    if (stopBtn) stopBtn.hidden = false;
    pgStatus(t("pg.sending"));

    const body = pgBuildRequest(userText);
    const stream = body.stream !== false;
    const endpoint = pgEndpoint();
    const requestId = pgNewRequestId();
    assistantMsg.requestId = requestId;
    assistantMsg.sentText = userText;
    assistantMsg.clientFormat = pg.format;

    pg.abortCtrl = new AbortController();

    try {
      const resp = await fetch(withAdmin(endpoint), {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Request-Id": requestId,
          ...(state.adminKey ? { "X-Admin-Key": state.adminKey } : {}),
        },
        body: JSON.stringify(body),
        signal: pg.abortCtrl.signal,
      });

      if (!resp.ok) {
        const errData = await readJson(resp);
        throw new Error(errorMessage(errData, resp.status));
      }

      // Extract routing trace from response headers (injected by the proxy backend)
      const routeTrace = pgExtractRouteHeaders(resp);
      if (routeTrace) {
        pgApplyTraceToMessage(assistantMsg, { ...routeTrace, requestId, clientFormat: pg.format, sentText: userText });
      }

      if (stream && resp.body) {
        await pgHandleStream(resp, assistantMsg);
      } else {
        const data = await resp.json();
        assistantMsg.content = pgExtractNonStreamContent(data, pg.format);
        assistantMsg.reasoning = pgExtractNonStreamReasoning(data, pg.format);
        assistantMsg.usage = pgExtractUsage(data, pg.format);
      }

      assistantMsg.streaming = false;
      assistantMsg.totalMs = performance.now() - pg.startTime;
      const detailTrace = await pgFetchRouteTrace(requestId);
      if (detailTrace) pgApplyTraceToMessage(assistantMsg, { ...detailTrace, clientFormat: detailTrace.clientFormat || pg.format, sentText: userText });
      pgRenderMessages({ scroll: "follow" });

      const trace = {
        requestId,
        clientFormat: assistantMsg.clientFormat || pg.format,
        provider: assistantMsg.provider,
        keyIndex: assistantMsg.keyIndex,
        keyMasked: assistantMsg.keyMasked,
        upstreamFormat: assistantMsg.upstreamFormat || pg.format,
        providerModel: assistantMsg.providerModel,
        firstByteMs: assistantMsg.firstByteMs ?? pg.firstByteMs,
        totalMs: assistantMsg.totalMs,
        usage: assistantMsg.usage,
        sentText: userText,
      };
      pgRenderTrace(null);
      pgStatus(t("pg.done"));
    } catch (err) {
      if (err.name === "AbortError") {
        assistantMsg.content += "\n[stopped by user]";
        pgStatus(t("pg.stopped"));
      } else {
        assistantMsg.error = err.message;
        pgStatus(t("pg.error", { error: err.message }));
      }
      assistantMsg.streaming = false;
      pgRenderMessages({ scroll: "follow" });
    } finally {
      pg.loading = false;
      pg.abortCtrl = null;
      if (sendBtn) sendBtn.hidden = false;
      if (stopBtn) stopBtn.hidden = true;
    }
  }

  function pgDecodeRouteHeader(value) {
    // HTTP headers are latin-1; the proxy escapes non-ASCII provider/model
    // names as \uXXXX so a CJK name cannot corrupt the response body. Decode
    // that form back for display (JSON.parse also handles surrogate pairs).
    if (!value || value.indexOf("\\u") === -1) return value;
    try {
      return JSON.parse(`"${value}"`);
    } catch (_e) {
      return value;
    }
  }

  function pgExtractRouteHeaders(resp) {
    const provider = pgDecodeRouteHeader(resp.headers.get("x-route-provider"));
    if (!provider) return null;
    return {
      provider,
      keyIndex: null,
      keyMasked: resp.headers.get("x-route-key") || null,
      upstreamFormat: resp.headers.get("x-route-format") || null,
      providerModel: pgDecodeRouteHeader(resp.headers.get("x-route-model")) || null,
      attemptNo: resp.headers.get("x-route-attempt") || null,
    };
  }

  function pgExtractNonStreamContent(data, format) {
    if (format === "anthropic_messages") {
      const blocks = data.content || [];
      return blocks.filter((b) => b.type === "text").map((b) => b.text || "").join("");
    }
    if (format === "responses") {
      return data.output_text || (data.output || []).filter((b) => b.type === "message").map((b) => (b.content || []).map((c) => c.text || "").join("")).join("");
    }
    return data.choices?.[0]?.message?.content || "";
  }

  function pgExtractNonStreamReasoning(data, format) {
    if (format === "anthropic_messages") {
      const blocks = data.content || [];
      return blocks.filter((b) => b.type === "thinking").map((b) => b.thinking || "").join("");
    }
    if (format === "responses") {
      const parts = [];
      for (const item of data.output || []) {
        if (item.type !== "reasoning") continue;
        for (const summary of item.summary || []) {
          const text = pgTextFromAny(summary);
          if (text) parts.push(text);
        }
        if (item.text) parts.push(pgTextFromAny(item.text));
        if (item.content) parts.push(pgTextFromAny(item.content));
      }
      return parts.join("");
    }
    const message = data.choices?.[0]?.message || {};
    return pgTextFromAny(message.reasoning_content ?? message.reasoning ?? message.thinking);
  }

  async function pgHandleStream(resp, assistantMsg) {
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let gotFirstByte = false;

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";

      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith(":")) continue;
        if (!trimmed.startsWith("data:")) continue;
        const payload = trimmed.slice(5).trim();
        if (payload === "[DONE]") continue;
        try {
          const chunk = JSON.parse(payload);
          if (!gotFirstByte) {
            gotFirstByte = true;
            pg.firstByteMs = Math.round(performance.now() - pg.startTime);
          }
          const delta = pgExtractDelta(chunk, pg.format);
          if (delta.content) assistantMsg.content = pgAppendStreamText(assistantMsg.content, delta.content);
          if (delta.reasoning) assistantMsg.reasoning = pgAppendStreamText(assistantMsg.reasoning, delta.reasoning);
          if (delta.content || delta.reasoning) pgUpdateStreamingMessage(assistantMsg);
          // Capture usage from final chunk
          const usage = pgExtractUsage(chunk, pg.format);
          if (usage) assistantMsg.usage = usage;
          // Capture provider from response headers/metadata
          if (chunk.provider && !assistantMsg.provider) assistantMsg.provider = chunk.provider;
        } catch (_e) {
          // Skip non-JSON lines
        }
      }
    }
  }

  function pgStop() {
    if (pg.abortCtrl) {
      pg.abortCtrl.abort();
    }
  }

  function pgClear() {
    pg.messages = [];
    pgRenderTrace(null);
    pgStatus(t("pg.ready"));
    pgRenderMessages({ scroll: "bottom" });
  }

  function pgBindEvents() {
    const sendBtn = el("pgSendButton");
    const stopBtn = el("pgStopButton");
    const clearBtn = el("pgClearButton");
    const headerClearBtn = el("pgHeaderClearButton");
    const chat = el("pgChat");

    if (sendBtn && !sendBtn.dataset.pgBound) {
      sendBtn.dataset.pgBound = "1";
      sendBtn.addEventListener("click", pgSend);
    }
    if (stopBtn && !stopBtn.dataset.pgBound) {
      stopBtn.dataset.pgBound = "1";
      stopBtn.addEventListener("click", pgStop);
    }
    if (clearBtn && !clearBtn.dataset.pgBound) {
      clearBtn.dataset.pgBound = "1";
      clearBtn.addEventListener("click", pgClear);
    }
    if (headerClearBtn && !headerClearBtn.dataset.pgBound) {
      headerClearBtn.dataset.pgBound = "1";
      headerClearBtn.addEventListener("click", pgClear);
    }

    // Enter to send, Shift+Enter for newline
    const input = el("pgChatInput");
    if (input && !input.dataset.pgBound) {
      input.dataset.pgBound = "1";
      input.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          pgSend();
        }
      });
    }

    // Format segmented control
    qsa("[data-pg-format]").forEach((btn) => {
      if (btn.dataset.pgBound) return;
      btn.dataset.pgBound = "1";
      btn.addEventListener("click", () => {
        qsa("[data-pg-format]").forEach((b) => b.classList.remove("is-active"));
        btn.classList.add("is-active");
        pg.format = btn.dataset.pgFormat;
      });
    });

    // Model search combobox
    const modelSearch = el("pgModelSearch");
    if (modelSearch && !modelSearch.dataset.pgBound) {
      modelSearch.dataset.pgBound = "1";
      modelSearch.addEventListener("focus", pgShowModelDropdown);
      modelSearch.addEventListener("input", pgShowModelDropdown);
      modelSearch.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          const dropdown = el("pgModelDropdown");
          if (dropdown && !dropdown.hidden) {
            const first = dropdown.querySelector(".pg-model-option");
            if (first) pgSelectModel(first.dataset.model);
          }
        } else if (e.key === "Escape") {
          pgHideModelDropdown();
        }
      });
    }

    const modelDropdown = el("pgModelDropdown");
    if (modelDropdown && !modelDropdown.dataset.pgBound) {
      modelDropdown.dataset.pgBound = "1";
      modelDropdown.addEventListener("click", (e) => {
        const opt = e.target.closest(".pg-model-option");
        if (opt) pgSelectModel(opt.dataset.model);
      });
    }

    // Close dropdown when clicking outside
    document.addEventListener("click", (e) => {
      const combo = el("pgModelCombo");
      if (combo && !combo.contains(e.target)) pgHideModelDropdown();
    });
  }

  function renderPlayground() {
    pgRenderMessages({ scroll: "preserve" });
    pgBindEvents();
  }

  document.addEventListener("DOMContentLoaded", init);


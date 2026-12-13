const fs = require("fs");
const path = require("path");
const assert = require("assert");

const source = fs.readFileSync(path.join(__dirname, "..", "src", "app.js"), "utf8");
const styles = fs.readFileSync(path.join(__dirname, "..", "src", "styles.css"), "utf8");
const translations = fs.readFileSync(path.join(__dirname, "..", "src", "i18n.js"), "utf8");
// The render harness executes the shipped catalog functions, so the render
// limits they read from constants.js are taken from the real module too.
const constantsSource = fs.readFileSync(path.join(__dirname, "..", "src", "constants.js"), "utf8");
const modelListLimitMatch = /export const PROVIDER_MODEL_LIST_LIMIT = (\d+);/.exec(constantsSource);
assert.ok(modelListLimitMatch, "constants.js must export the model catalog list render limit");
const providerModelListLimit = Number(modelListLimitMatch[1]);

function bodyBetween(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, `missing source region: ${startMarker}`);
  return source.slice(start, end);
}

const keysPanel = bodyBetween("function providerDrawerKeys", "function providerDrawerModels");
const keyCardRegion = bodyBetween("function keyCard", "function actionButton");
const modelsPanel = bodyBetween("function providerDrawerModels", "function providerDrawerRouting");
const routingPanel = bodyBetween("function providerDrawerRouting", "function providerDrawerConfig");
const configPanel = bodyBetween("function providerDrawerConfig", "function providerRoutingRows");
const overviewPanel = bodyBetween("function providerDrawerOverview", "const _providerActivityEventsState");
const providerCard = bodyBetween("function providerRuntimeCard", "function providerHealthPill");
const drawerRender = bodyBetween("function renderProviderDrawer", "let _tabSwitchRaf");
const drawerTabSwitch = bodyBetween("function _renderProviderDrawerTabSwitchNow", "function bindProviderDrawerEvents");

for (const [name, region] of [["drawer render", drawerRender], ["drawer tab switch", drawerTabSwitch]]) {
  assert.match(region, /providerDrawerTabMeta\(tab\)/, `${name} must use translated tab metadata`);
  assert.match(region, /provider-drawer-tab-icon/, `${name} must keep tab icons`);
  assert.match(region, /aria-selected=/, `${name} must keep tab selection semantics`);
}

assert.match(
  keysPanel,
  /providerKeyConfiguration\(view\.name, view\.configKeys\)|view\.keys\.map\(\(key\) => keyCard\(view\.name, key, view\.keyStats\.total\)\)/,
  "the Keys tab must own configured key metadata and key creation",
);
assert.match(
  keysPanel,
  /config-key-form provider-key-add-form/,
  "the Keys tab must keep a dedicated add-key form",
);
assert.doesNotMatch(
  keysPanel,
  /data-key-test-provider|probeModelSelect|providerKeyConfiguration/,
  "per-key model testing and the probe model dropdown must stay removed",
);
assert.match(
  keysPanel,
  /provider-overview-kpis/,
  "the Keys tab must reuse the overview KPI row style",
);
assert.match(
  keyCardRegion,
  /key-card-details/,
  "per-key proxy/model overrides must collapse behind a disclosure",
);
assert.match(
  keyCardRegion,
  /key-card-ops/,
  "per-key actions must live in a dedicated ops container",
);
assert.match(
  keyCardRegion,
  /aria-label=/,
  "per-key icon buttons must carry accessible names",
);
assert.doesNotMatch(keyCardRegion, /iconOnly: true/, "per-key ops must not rely on English actionButton labels");
assert.doesNotMatch(keysPanel, /miniMetric\("Usable"/, "keys tab must not use untranslated mini metrics");
const keyTranslationKeys = [
  ...keysPanel.matchAll(/t\("(prov\.[^"]+)"/g),
  ...keyCardRegion.matchAll(/t\("(prov\.[^"]+)"/g),
].map((match) => match[1]);
for (const key of new Set(keyTranslationKeys)) {
  assert.ok(translations.includes(`"${key}":`), `missing provider keys translation: ${key}`);
}
assert.match(
  routingPanel,
  /providerFormatConfiguration\(view\.name, view\.formats\)/,
  "the Routing tab must own provider format routes",
);
assert.match(routingPanel, /provider-overview-kpis/, "the Routing tab must reuse the overview KPI row style");
assert.match(routingPanel, /providerRouteChainRows\(/, "route chains must render as ranked provider rows");
assert.match(routingPanel, /provider-route-rank-num/, "ranked chain rows must expose a position badge");
assert.match(routingPanel, /data-provider-pool-toggle/, "the default pool switch must be wired to the routing config");
assert.match(routingPanel, /provider-routing-pool-switch/, "the pool switch must use the capsule switch style");
assert.match(routingPanel, /aria-checked=/, "the pool switch must expose switch semantics");
assert.match(routingPanel, /data-routing-context-disclosure/, "the global routing context must be a persistent disclosure");
assert.match(routingPanel, /data-hot-priority-apply[^>]*aria-label=/, "the hot priority apply must be an icon button with an accessible name");
assert.doesNotMatch(routingPanel, /Quick priority|Instantly updates priority|"Default pool"|Max attempts|Route models|Provider select/, "routing tab must not leak untranslated legacy labels");
const formatConfigRegion = bodyBetween("function providerFormatConfiguration", "function providerRuntimeState");
const formatRouteItemsRegion = bodyBetween("function formatRouteItems", "function stateBadges");
assert.match(formatConfigRegion, /formatRouteItems\(formats, name, \{ poolRow: true \}\)/, "routing-tab format routes must request the pool-card capsule variant");
assert.match(formatRouteItemsRegion, /format-route-icon/, "pool-card format routes must render an icon tile");
const routingTranslationKeys = [...routingPanel.matchAll(/t\("(prov\.routing\.[^"]+)"/g)].map((match) => match[1]);
for (const key of new Set(routingTranslationKeys)) {
  assert.ok(translations.includes(`"${key}":`), `missing provider routing translation: ${key}`);
}
assert.match(
  configPanel,
  /providerConfigInspector\(view\.name, view\.config\)/,
  "the Config tab must render only the provider inspector",
);
assert.doesNotMatch(configPanel, /providerKeyConfiguration|providerFormatConfiguration/);
assert.match(overviewPanel, /provider-overview-workspace/, "Overview must expose a dedicated information hierarchy");
assert.match(overviewPanel, /provider-overview-readiness/, "Overview must lead with route readiness");
assert.match(overviewPanel, /provider-overview-kpis/, "Overview must group the four decision KPIs");
assert.strictEqual(
  (overviewPanel.match(/providerOverviewMetric\(/g) || []).length,
  4,
  "Overview must render exactly four primary KPIs",
);
assert.match(overviewPanel, /compatibilityCircuits\.length \?/, "routing exceptions must only render when active");
assert.match(overviewPanel, /provider-compatibility-clear/, "provider compatibility clear must have a dedicated warning action");
assert.match(overviewPanel, /data-compatibility-circuit/, "each compatibility circuit must expose traceable row metadata");
assert.match(overviewPanel, /data-provider-activity-list/, "Overview must preserve lazy activity loading");
assert.match(overviewPanel, /data-provider-probe-list/, "Overview must preserve lazy probe loading");
assert.match(
  overviewPanel,
  /provider-overview-activity-card[\s\S]*data-provider-activity-tab="calls"[\s\S]*data-provider-activity-tab="probes"[\s\S]*data-provider-activity-pane/,
  "health probes and recent calls must merge into one activity card with sub-panes",
);
assert.match(
  overviewPanel,
  /state\.providerOverviewActivityTab\s*\|\|\s*\(hasFailedProbe\s*\|\|\s*view\.runtimeState\.id === "cooldown" \? "probes" : "calls"\)/,
  "activity sub-pane must follow the user's choice, falling back to probes on failure evidence",
);
assert.doesNotMatch(overviewPanel, /config on|runtime on|0s cooldown|0 compat/, "Overview must not expose the old raw state chip dump");

for (const key of [
  "prov.overview_readiness",
  "prov.overview_key_coverage",
  "prov.overview_models",
  "prov.overview_recent_success",
  "prov.overview_avg_first_byte",
  "prov.overview_routing_exceptions",
  "prov.overview_activity_title",
  "prov.overview_tab_calls",
  "prov.overview_tab_probes",
  "prov.overview_view_all",
]) {
  assert.ok(translations.includes(`"${key}":`), `missing provider overview translation: ${key}`);
}

const inspector = bodyBetween("function providerConfigInspector", "function providerFormatConfiguration");
for (const fieldName of ["base_url", "site_url", "user_agent", "priority", "enabled"]) {
  assert.match(inspector, new RegExp(`name=["']${fieldName}["']`), `Config must preserve ${fieldName}`);
}
assert.match(inspector, /proxyControlInput\("proxy"/, "Config must preserve the proxy field");
assert.match(inspector, /data-skip-idle-toggle/, "Config must preserve the idle probe toggle");
assert.match(inspector, /data-skip-patrol-toggle/, "Config must preserve the patrol probe toggle");
assert.match(inspector, /type="reset"/, "Config must offer a reset action in the sticky footer");
assert.match(inspector, /type="submit"/, "Config must preserve one provider save action");
assert.match(inspector, /provider-overview-kpis/, "the Config tab must reuse the overview KPI row style");
assert.match(inspector, /provider-routing-card provider-config-card/, "config groups must reuse the routing card shell");
assert.match(inspector, /data-provider-flag="[^"]*" data-flag-field="enabled"/, "the enabled switch must hot-apply through the flag binding");
for (const flag of ["force_reasoning_content", "force_anthropic_thinking", "assume_supports_unknown_models"]) {
  assert.match(inspector, new RegExp(`providerFlagSwitch\\(name, "${flag}"`), `Config must expose the backend ${flag} switch`);
}
assert.match(inspector, /data-flag-field=/, "flag switches must carry their backend field name");
assert.match(inspector, /name="forward_client_headers"/, "Config must expose the forward client headers whitelist");
assert.match(inspector, /aria-label=/, "config switches must carry accessible names");
const configTranslationKeys = [...inspector.matchAll(/t\("(prov\.config\.[^"]+)"/g)].map((match) => match[1]);
for (const key of new Set(configTranslationKeys)) {
  assert.ok(translations.includes(`"${key}":`), `missing provider config translation: ${key}`);
}
assert.match(providerCard, /providerBrandIconMarkup\(view\.name, iconSvg\("server"\)\)/, "Provider cards must use the shared brand icon helper with the server fallback");
assert.match(providerCard, /provider-kpi-head[\s\S]*provider-kpi-name[\s\S]*providerHealthPill\(view\)[\s\S]*provider-kpi-meta[\s\S]*provider-kpi-stats/, "Provider card must follow the KPI anatomy (identity, health pill, meta line, big-number stats)");
assert.match(source, /function providerServerIconMarkup[\s\S]*iconSvg\("server"\)/, "Provider cards must render the fixed server SVG");
assert.match(source, /providerServerIconMarkup[\s\S]*noopener noreferrer/, "Provider site links must be safe for a new tab");
assert.match(source, /function providerSiteUrl[\s\S]*\["http:", "https:"\]\.includes\(parsed\.protocol\)/, "Provider site links must only allow HTTP(S)");
assert.match(source, /if \(!enabled\) return \{ id: "disabled", label: "disabled", tone: "is-disabled", badge: "disabled" \}/, "Disabled providers must use the neutral badge color");
assert.match(source, /return \{ id: "unavailable", label: "unavailable", tone: "is-unavailable", badge: "bad" \}/, "Unavailable providers must use the red badge color");
assert.match(drawerRender, /providerDrawerIconSlot/, "Provider drawer title must preserve the fixed server icon");
const catalogIndex = modelsPanel.indexOf('t("prov.models.catalog")');
assert.ok(catalogIndex >= 0, "Models must expose the model catalog as the primary task");
assert.doesNotMatch(modelsPanel, /t\("prov\.models\.by_key"\)/, "per-key catalog testing must stay removed from the models workspace");
assert.match(modelsPanel, /<details class="provider-model-disclosure/, "advanced model tasks must use progressive disclosure");
assert.match(modelsPanel, /t\("prov\.models\.canonical_aliases"\)/, "canonical variants must be presented as aliases");
assert.match(modelsPanel, /data-provider-variant-model/, "alias editor must offer discovered models as selectable variants");
assert.match(modelsPanel, /data-provider-variant-search/, "large discovered catalogs must be searchable inside the alias editor");
assert.match(modelsPanel, /data-provider-variant-edit/, "configured aliases must be editable without retyping model ids");
assert.match(modelsPanel, /data-provider-variant-delete/, "configured aliases must have an explicit delete action");
assert.match(modelsPanel, /provider-variant-custom-input/, "alias editor must retain an advanced custom-id fallback");
assert.match(modelsPanel, /t\("prov\.models\.advanced_fallback"\)/, "static models must be presented as advanced fallback configuration");
assert.match(modelsPanel, /const largeCatalog = visibleItems\.length > 24/, "large model catalogs must switch to dense mode");
assert.match(modelsPanel, /provider-model-catalog \$\{largeCatalog \? "is-large-catalog" : ""\}/, "large model catalogs must expose a layout hook");
assert.match(modelsPanel, /role="list"/, "model catalog must expose list semantics");
assert.match(modelsPanel, /role="listitem"/, "model chips must expose list item semantics");
assert.match(modelsPanel, /provider-overview-kpis/, "the Models tab must reuse the overview KPI row style");
assert.match(modelsPanel, /providerModelRow\(/, "small model catalogs must render detailed rows");
assert.match(modelsPanel, /provider-model-rows/, "small-catalog model rows must have a dedicated container");
assert.match(modelsPanel, /provider-model-draft-bar[\s\S]*?data-provider-model-apply[^>]*aria-label=/, "the draft bar's apply action must be an icon button with an accessible name");
assert.doesNotMatch(modelsPanel, /data-provider-model-reset[^>]*>[\s\S]{0,300}?<span>/, "the draft bar's reset action must be icon-only");
assert.doesNotMatch(modelsPanel, /data-provider-model-apply[^>]*>[\s\S]{0,300}?<span>/, "the draft bar's apply action must be icon-only");
assert.match(modelsPanel, /data-models-disclosure/, "models disclosures must persist their open state across polls");
assert.match(modelsPanel, /aria-label=/, "model row icon ops must carry accessible names");
assert.match(modelsPanel, /provider-model-catalog-head/, "the catalog must keep a compact head with the refresh action");

for (const hardcodedLabel of ["Models by key", "Model catalog", "Key coverage", "Canonical aliases", "Advanced fallback"]) {
  assert.doesNotMatch(modelsPanel, new RegExp(hardcodedLabel), `${hardcodedLabel} must come from i18n`);
}
const modelTranslationKeys = [...modelsPanel.matchAll(/t\("(prov\.models\.[^"]+)"/g)].map((match) => match[1]);
for (const key of new Set(modelTranslationKeys)) {
  assert.ok(translations.includes(`"${key}":`), `missing provider model translation: ${key}`);
}
assert.doesNotMatch(translations, /"prov\.models\.by_key"/, "cancelled per-key catalog feature must not keep drawer translations");

assert.match(styles, /\.provider-drawer-models\s*\{[\s\S]*grid-template-columns: repeat\(auto-fill, minmax\(176px, 1fr\)\)/, "all model catalogs must use readable responsive columns by default");
assert.match(styles, /\.provider-drawer-models \.provider-model-chip\s*\{[\s\S]*min-height: 44px/, "default model chips must have comfortable readable height");
assert.match(styles, /\.provider-model-catalog\.is-large-catalog \.provider-drawer-models/, "large model catalogs must have dedicated scroll styles");
assert.match(styles, /grid-template-columns: repeat\(auto-fill, minmax\(168px, 1fr\)\)/, "large model catalogs must keep readable responsive columns");
assert.match(styles, /\.provider-model-catalog \.provider-model-toolbar\.has-group-filter\s*\{[\s\S]*grid-template-columns:/, "grouped model catalogs must allocate 5 toolbar tracks so the eye action does not wrap");
assert.doesNotMatch(styles, /\.model-chip-toggle b::before/, "model catalog chips must use crisp icons instead of circular status dots");
assert.match(styles, /overflow-y: auto/, "large model catalogs must scroll internally");
assert.match(styles, /overscroll-behavior: contain/, "large model catalog scrolling must stay inside the drawer");
assert.match(styles, /\.provider-model-rows\s*\{/, "small-catalog model rows must have dedicated styles");
assert.match(styles, /\.provider-routing-card\s*\{/, "routing tab cards must have dedicated styles");
assert.match(styles, /\.provider-route-rank\.is-me/, "the current provider must be highlighted in ranked route chains");
assert.match(styles, /\.provider-routing-context\[open\] \.provider-routing-chev/, "the routing context chevron must rotate when open");
assert.match(styles, /\.provider-drawer-section \.provider-formats-group \.format-route\.is-interactive\s*\{/, "routing-tab format routes must read as capsule rows");
assert.match(styles, /\.provider-routing-pool-switch/, "the pool switch must have explicit capsule sizing");
assert.match(styles, /\.provider-config-row\s*\{/, "config tab switch rows must have dedicated styles");
assert.match(styles, /\.toggle-switch input:checked \+ \.slider\s*\{\s*background: var\(--accent\)/, "capsule switches must use the accent color when on");
assert.match(styles, /\.format-route-switch\.is-on\s*\{[^}]*background: var\(--accent\)/, "routing capsule switches must use the accent color when on");
assert.doesNotMatch(styles, /\.format-route-switch\.is-on \{[^}]*--success/, "routing capsule switches must not fall back to the success green");
assert.match(styles, /\.provider-model-row\.is-pending/, "staged model rows must read as pending until applied");
assert.match(styles, /\.provider-model-draft-bar\s*\{[\s\S]*?color-mix\(in srgb, var\(--warning\)/, "the draft bar must read as a pending-write warning");
assert.match(styles, /\.provider-model-disclosure-chev/, "disclosure summaries must keep an explicit chevron");
assert.match(styles, /\.model-chip-pending-flag/, "staged chips must carry a visible pending flag");
assert.match(styles, /\.provider-overview-readiness/, "provider overview must style route readiness");
assert.match(styles, /\.provider-overview-state-icon/, "provider overview must keep a visible state icon on the readiness ribbon");
assert.doesNotMatch(source, /provider-overview-state-dot/, "provider UI must use semantic icons instead of circular state dots");
assert.match(styles, /\.provider-overview-kpis/, "provider overview must provide a compact KPI grid");
assert.match(styles, /\.provider-activity-tab:focus-visible/, "activity sub-tabs must keep keyboard focus feedback");
assert.match(styles, /\.provider-compatibility-clear/, "compatibility clear action must have a distinct visual treatment");
assert.match(styles, /\.key-card-details\[open\] \.key-card-chev/, "the overrides disclosure must rotate its chevron when open");
assert.match(styles, /\.key-card-ops \.key-op-btn\s*\{/, "per-key icon ops must get slimmer sizing so the head row stays quiet");
assert.match(styles, /\.provider-key-add-form\s*\{[\s\S]*?border: 1\.5px dashed/, "the add-key form must read as a distinct drop-zone card");
assert.match(source, /providerCompatibilityToolbar/, "providers view must expose a global compatibility-circuit summary and clear action");
assert.match(styles, /#providersView \.provider-kpi-card\s*\{/, "provider cards must use the unified KPI anatomy");

assert.match(providerCard, /prov\.restore_routing/, "provider card clear action must be labeled as routing restore, not cooldown clearing");
assert.doesNotMatch(source, /prov\.clear_cooldown/, "the misleading clear-cooldown label must be fully retired");
assert.match(providerCard, /cooldown\/clear[^>]*data-tip="\$\{escapeHtml\(t\("prov\.restore_routing_tip"\)\)\}"/, "the restore action must carry a tooltip explaining its key-level scope");
assert.match(translations, /"prov\.restore_routing"\s*:\s*\{[^}]*zh:/, "restore routing label must be bilingual");
assert.match(translations, /"prov\.restore_routing_tip"[\s\S]{0,300}zh:/, "restore routing tooltip must be bilingual");


// --- Runtime render guard -------------------------------------------------
// Every assertion above greps source text. That let a ReferenceError ship:
// `allItems` was referenced by the toolbar before its `const` declaration, so
// the Models tab threw at runtime while all regex checks stayed green. Extract
// the real render functions and execute them so scope errors fail the suite.
const os = require("os");
const { execFileSync } = require("child_process");

function sourceRegion(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, `missing source region: ${startMarker}`);
  return source.slice(start, end);
}

const catalogHelper = sourceRegion(
  "  function providerDrawerCatalogItems(",
  "  function providerRouteModels(",
);
const modelRowRenderFn = sourceRegion(
  "  function providerModelRow(",
  "  function providerDrawerRouting(",
);
const modelsRenderFn = sourceRegion(
  "  function providerDrawerModels(",
  "  function providerModelRow(",
);

// Extract the real provider-model-config helpers so the render guard runs the
// same merge/conflict logic the console ships (stubbing it would hide exactly
// the regressions this guard exists to catch).
const configSource = fs.readFileSync(path.join(__dirname, "..", "src", "provider-model-config.mjs"), "utf8");
function configRegion(startMarker, endMarker) {
  const start = configSource.indexOf(startMarker);
  const end = configSource.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, `missing provider model config region: ${startMarker}`);
  return configSource.slice(start, end).replace(/^export /gm, "");
}
const modelIdFn = configRegion("function modelId(", "export function normalizeStaticModelIds");
const variantPlanFns = configRegion("export function normalizeVariantGroups(", "export function mergeProviderModelCatalogItems");
const idHelpers = configRegion("export function providerModelSourceId(", "export function clearLiveFormField");
const groupConfigHelpers = configSource.slice(configSource.indexOf("export function collectProviderStaticModels(")).replace(/^export /gm, "");
const memberRowFn = sourceRegion("  function providerModelMemberRowHtml(", "  // Discovered upstream ids");
const escapeHtmlFn = sourceRegion("  function escapeHtml(value) {", "\n  function ");
const renderHarness = `
const state = { data: { config: { providers: {}, models: { provider_model_variants: { p: { "grok-4.3": [{ model: "xai/grok-4", priority: 10 }] } } } } }, providerModelFilters: {}, providerModelsDisclosuresOpen: new Set() };
const t = (key) => key;
// Imported by app.js from constants.js; the harness runs outside the module graph.
const PROVIDER_MODEL_LIST_LIMIT = ${providerModelListLimit};
// escapeHtml comes from app.js itself (extracted below): the member-row guard
// asserts that a typed upstream id cannot break out of its attribute.
const iconSvg = () => "<i></i>";
const badge = (label, tone) => '<span class="badge' + (tone ? " " + tone : "") + '">' + label + "</span>";
const fmtInt = (value) => String(value);
const fmtDate = (value) => String(value);
const normalizeStaticModelIds = (value) => (Array.isArray(value) ? value.filter(Boolean) : []);
const normalizeVariantEntries = (entries) => (Array.isArray(entries) ? entries.filter((entry) => entry && entry.model).map((entry) => ({ model: String(entry.model), priority: Number(entry.priority) || 0 })) : []);
const filteredProviderModelItems = (value) => (Array.isArray(value) ? value : []);
const providerModelStatusLabel = () => "";
const messageMarkup = () => "";
const refreshSpinner = () => "";
const providerOverviewMetric = () => "";
const providerModelDraftCount = () => 0;
const modelCapabilityItems = () => [];
// The catalog planner is pure and shared with the unit tests below, so it is
// executed rather than stubbed: a regression in the merge or conflict logic
// must fail here, not only in the source-regex assertions.
const providerModelDisabledMap = () => ({});
const providerModelDraft = () => ({});
const isProviderModelDisabled = () => false;
const discovered = (count, prefix) => Array.from({ length: count }, (_, index) => ({
  label: prefix + index,
  sourceModel: prefix + index,
  raw: prefix + index,
  disabled: false,
  pending: false,
  manual: false,
}));
const catalogOf = (html) => {
  const start = html.indexOf("provider-model-catalog");
  const end = html.indexOf("provider-model-disclosure provider-model-aliases");
  return start < 0 ? "" : html.slice(start, end < 0 ? html.length : end);
};
const inspect = (label, html) => ({
  label,
  count: catalogOf(html).split(">s1<").length - 1,
  isStaticClass: catalogOf(html).includes("is-static"),
  staticBadge: catalogOf(html).includes("model-chip-static-badge"),
});
const results = [];
try {
  results.push(inspect("rowsMode", providerDrawerModels({ name: "p", config: { static_models: ["s1"] }, capability: {}, modelItems: discovered(1, "a") })));
  results.push(inspect("chipMode", providerDrawerModels({ name: "p", config: { static_models: ["s1"] }, capability: { status: "ok" }, modelItems: discovered(30, "m") })));
  results.push(inspect("staticOnly", providerDrawerModels({ name: "p", config: { static_models: ["s1"] }, capability: {}, modelItems: [] })));
  results.push(inspect("empty", providerDrawerModels({ name: "p", config: {}, capability: {}, modelItems: [] })));
  const deduped = catalogOf(providerDrawerModels({ name: "p", config: { static_models: ["a0"] }, capability: {}, modelItems: discovered(1, "a") }));
  results.push({ label: "dedupe", count: deduped.split(">a0<").length - 1, isStaticClass: deduped.includes("is-static"), staticBadge: false });
  const ordered = catalogOf(providerDrawerModels({ name: "p", config: { static_models: ["s1"] }, capability: {}, modelItems: discovered(1, "a") }));
  results.push({ label: "ordering", staticFirst: ordered.indexOf(">s1<") >= 0 && ordered.indexOf(">s1<") < ordered.indexOf(">a0<") });
  const aliasHtml = providerDrawerModels({ name: "p", config: {}, capability: {}, modelItems: [] });
  const aliasStart = aliasHtml.indexOf("provider-model-alias-card");
  const aliasArticle = aliasStart < 0 ? "" : aliasHtml.slice(aliasStart, aliasHtml.indexOf("</article>", aliasStart));
  results.push({
    label: "alias",
    children: (aliasArticle.match(/<div|<button|class="badge/g) || []).length,
    countBadgeTone: aliasArticle.includes("badge route-info"),
  });
  const variantChip = catalogOf(providerDrawerModels({ name: "p", config: {}, capability: { status: "ok" }, modelItems: discovered(30, "m") }));
  results.push({
    label: "variant",
    chipMode: variantChip.includes("is-variant"),
    badge: variantChip.includes("model-chip-variant-badge"),
    chain: variantChip.includes("grok-4.3 → xai/grok-4 (10)"),
    disableKey: variantChip.includes('data-provider-model-disable-model="grok-4.3"'),
    leads: variantChip.indexOf(">grok-4.3<") >= 0 && variantChip.indexOf(">grok-4.3<") < variantChip.indexOf(">m0<"),
  });
  const variantRowHtml = catalogOf(providerDrawerModels({ name: "p", config: {}, capability: {}, modelItems: discovered(1, "a") }));
  results.push({
    label: "variantRow",
    rowMode: variantRowHtml.includes("is-variant"),
    icon: variantRowHtml.includes("provider-model-state-icon state-icon-badge tone-variant"),
    badge: variantRowHtml.includes("badge variant"),
    summary: variantRowHtml.includes("prov.models.variant_group_summary"),
    tooltip: variantRowHtml.includes("grok-4.3 → xai/grok-4 (10)"),
  });
  results.push({ label: "memberRow", html: providerModelMemberRowHtml({ model: 'x"y<script>', priority: 7 }) });
  // Catalog presentation override. These run last because they mutate the
  // harness state the earlier probes rely on for the size-based default.
  const countRows = (html) => html.split("provider-model-row ").length - 1;
  state.providerModelViewMode = "list";
  const forcedList = catalogOf(providerDrawerModels({ name: "p", config: { static_models: ["s1"] }, capability: { status: "ok" }, modelItems: discovered(30, "m") }));
  results.push({
    label: "forcedList",
    rows: countRows(forcedList),
    chips: forcedList.includes("provider-drawer-models"),
    overflow: forcedList.includes("provider-model-overflow-note"),
  });
  state.providerModelViewMode = "grid";
  const forcedGrid = catalogOf(providerDrawerModels({ name: "p", config: { static_models: ["s1"] }, capability: {}, modelItems: discovered(1, "a") }));
  results.push({ label: "forcedGrid", rows: countRows(forcedGrid), chips: forcedGrid.includes("provider-drawer-models") });
  state.providerModelViewMode = "list";
  const cappedList = catalogOf(providerDrawerModels({ name: "p", config: {}, capability: { status: "ok" }, modelItems: discovered(PROVIDER_MODEL_LIST_LIMIT + 5, "m") }));
  results.push({ label: "cappedList", rows: countRows(cappedList), overflow: cappedList.includes("provider-model-overflow-note") });
  state.providerModelViewMode = "auto";
  const groupedHtml = catalogOf(providerDrawerModels({
    name: "p",
    config: { key_groups: Array.from({ length: 5 }, (_, index) => ({
      id: "g" + index,
      name: "Group " + (index + 1),
      key_ids: ["k" + index],
    })) },
    capability: { status: "ok", keys: Array.from({ length: 5 }, (_, index) => ({
      key_id: "k" + index,
      models: ["a0"],
    })) },
    modelItems: discovered(1, "a"),
  }));
  const summaryStart = groupedHtml.indexOf('<small class="provider-model-group-count"');
  const titleStart = groupedHtml.indexOf('title="', summaryStart) + 7;
  const titleEnd = groupedHtml.indexOf('"', titleStart);
  const summaryEnd = groupedHtml.indexOf("</small>", titleEnd);
  results.push({ label: "groupSummary", title: groupedHtml.slice(titleStart, titleEnd), visibleText: groupedHtml.slice(titleEnd, summaryEnd) });
  // Heterogeneous 4-group normalized share, single-row catalog with batch -fast + scoped static, and partial disable.
  const heteroCfg = {
    group_mode: "weighted",
    static_models: [],
    key_groups: [
      { id: "g1", name: "K1", weight: 25, priority: 1, key_ids: ["k1"] },
      { id: "g2", name: "K2", weight: 25, priority: 2, key_ids: ["k2"], alias_suffix: "-fast", disabled_models: ["m-shared"] },
      { id: "g3", name: "K3", weight: 25, priority: 3, key_ids: ["k3"], static_models: ["g3-only"] },
      { id: "g4", name: "K4", weight: 25, priority: 4, key_ids: ["k4"] },
    ],
  };
  const heteroByKey = new Map([
    ["k1", new Set(["m-shared", "m-k1k2"])],
    ["k2", new Set(["m-shared", "m-k1k2"])],
    ["k3", new Set(["m-k3k4", "m-shared"])],
    ["k4", new Set(["m-k3k4"])],
  ]);
  const k3k4Sum = computeModelGroupSummary(heteroCfg, { label: "m-k3k4", raw: "m-k3k4" }, heteroByKey, 4);
  const k1k2Sum = computeModelGroupSummary(heteroCfg, { label: "m-k1k2", raw: "m-k1k2" }, heteroByKey, 4, new Set(["m-k1k2-fast"]));
  const sharedSum = computeModelGroupSummary(heteroCfg, { label: "m-shared", raw: "m-shared" }, heteroByKey, 4);
  const batchCatalogHtml = catalogOf(providerDrawerModels({
    name: "p-hetero",
    config: heteroCfg,
    capability: { status: "ok", keys: [
      { key_id: "k1", status: "ok", models: ["m-shared"] },
      { key_id: "k2", status: "ok", models: ["m-shared"] },
      { key_id: "k3", status: "ok", models: ["m-shared"] },
    ] },
    modelItems: [{ label: "m-shared", sourceModel: "m-shared", raw: "m-shared", disabled: false, pending: false, manual: false }],
  }));
  results.push({
    label: "hetero",
    k3k4Shares: k3k4Sum.defaultServers.map((s) => [s.id, s.sharePct]),
    k1k2Collision: k1k2Sum.groupRows.find((r) => r.id === "g2").ruleCollision,
    sharedPartial: sharedSum.partialDisabled,
    sharedEnabledCount: sharedSum.enabledGroups.length,
    sharedSupportedCount: sharedSum.supportingGroups.length,
    sharedAliases: sharedSum.exposedNames.map((n) => n.id),
    singleRowCount: batchCatalogHtml.split("provider-model-row ").length - 1,
    hasFastDuplicateRow: batchCatalogHtml.includes(">m-shared-fast<"),
    hasPartialBadge: batchCatalogHtml.includes("provider-model-group-state is-partial"),
    hasStaticScopeRow: batchCatalogHtml.includes(">g3-only<"),
    hasToolbarGroupFilter: batchCatalogHtml.includes("provider-model-toolbar has-group-filter"),
  });
  console.log("RENDER_RESULT " + JSON.stringify(results));
} catch (error) {
  console.log("RENDER_THREW " + error.constructor.name + ": " + error.message);
  process.exit(1);
}
`;

const probePath = path.join(os.tmpdir(), `provider-drawer-render-${process.pid}.js`);
// The pure helpers load first: their module-level constants must be initialised
// before the harness below executes the render functions at the top level.
fs.writeFileSync(probePath, `${escapeHtmlFn}\n${modelIdFn}\n${variantPlanFns}\n${idHelpers}\n${groupConfigHelpers}\n${memberRowFn}\n${renderHarness}\n${catalogHelper}\n${modelRowRenderFn}\n${modelsRenderFn}\n`, "utf8");
let renderOutput = "";
try {
  renderOutput = execFileSync(process.execPath, [probePath], { encoding: "utf8" });
} catch (error) {
  assert.fail(`providerDrawerModels threw at runtime: ${error.stdout || error.message}`);
} finally {
  fs.rmSync(probePath, { force: true });
}

const renderResults = Object.fromEntries(
  JSON.parse(renderOutput.split("RENDER_RESULT ")[1].trim()).map((item) => [item.label, item]),
);
for (const label of ["rowsMode", "chipMode", "staticOnly"]) {
  assert.equal(renderResults[label].count, 1, `${label}: the catalog must list the static model exactly once`);
  assert.equal(renderResults[label].isStaticClass, true, `${label}: static fallback entries must be marked`);
}
assert.equal(renderResults.empty.count, 0, "a provider without static models must not invent catalog entries");
assert.equal(renderResults.groupSummary.title, "Group 1 · Group 2 · Group 3 · Group 4 · Group 5");
assert.match(renderResults.groupSummary.visibleText, /prov\.models\.group_count/);
assert.doesNotMatch(renderResults.groupSummary.visibleText, /Group [1-5]/);
assert.deepStrictEqual(renderResults.hetero.k3k4Shares, [["g3", 50], ["g4", 50]], "heterogeneous model only on k3/k4 must normalize 25/25 to 50%/50%");
assert.equal(renderResults.hetero.k1k2Collision, true, "batch suffix colliding with reserved name must be flagged as collision");
assert.equal(renderResults.hetero.sharedPartial, true, "disabling m-shared in g2 must mark partialDisabled");
assert.equal(renderResults.hetero.sharedEnabledCount, 2);
assert.equal(renderResults.hetero.sharedSupportedCount, 3);
assert.deepStrictEqual(renderResults.hetero.sharedAliases, ["m-shared"]);
assert.equal(renderResults.hetero.singleRowCount, 2, "catalog must show 1 row for g3-only static and 1 row for m-shared");
assert.equal(renderResults.hetero.hasFastDuplicateRow, false, "batch -fast alias must never duplicate catalog rows");
assert.equal(renderResults.hetero.hasPartialBadge, true, "partial group disable must render partial state badge");
assert.equal(renderResults.hetero.hasStaticScopeRow, true, "group-scoped static model must appear in merged catalog");
assert.equal(renderResults.hetero.hasToolbarGroupFilter, true, "grouped catalog toolbar must emit has-group-filter");
assert.match(keyCardRegion, /key-card-group|keyGroupPill/, "key cards must display key group membership");
assert.match(keyCardRegion, /requestKeyNumber\(key\.index\)/, "key cards must use unified 1-based Key N numbering");
assert.match(source, /function groupAliasFields[\s\S]*toggle-switch is-sm[\s\S]*data-group-enabled/, "group enable switches must use capsule switches");
assert.match(source, /function groupAliasFields[\s\S]*toggle-switch is-sm[\s\S]*name="showDefault"/, "showDefault toggle must use capsule switches");
assert.match(source, /function openKeyGroups[\s\S]*toggle-switch is-sm[\s\S]*data-hide-default/, "key-group alias-only switch must use capsule switches");
assert.equal(renderResults.chipMode.staticBadge, true, "large catalogs must carry the visible static badge");
assert.equal(renderResults.dedupe.count, 1, "a static model that discovery already returned must not render twice");
assert.equal(renderResults.dedupe.isStaticClass, true, "a declared static id keeps its static marker on the row discovery returned");
assert.equal(renderResults.ordering.staticFirst, true, "static fallback models must lead the catalog so operators see their own additions first");

// The alias card renders four children (identity, variant count, edit, delete),
// so its grid template must declare four tracks; with three the delete button
// wrapped onto its own row and the card doubled in height.
assert.equal(renderResults.alias.children, 4, "an alias card must render identity, variant count, edit and delete");
assert.equal(renderResults.alias.countBadgeTone, true, "the variant count badge must carry the alias/mapping tone");
assert.match(styles, /\.provider-model-disclosure \.provider-model-alias-card\s*\{[^}]*grid-template-columns:\s*minmax\(0, 1fr\) auto 32px 32px/, "the alias card grid must declare one track per rendered control");

// The toolbar enablement and the bulk handler must resolve the same catalog,
// otherwise the buttons enable while staging nothing.
assert.match(source, /providerDrawerCatalogItems\(view, filteredProviderModelItems\(view\.modelItems\)\)/, "the bulk enable/disable handler must stage the catalog the drawer renders");

// Variant groups must reach the catalog in both render modes, carry the violet
// marker, and stage the canonical id when switched off.
assert.equal(renderResults.variant.chipMode, true, "a variant group must appear in the dense model catalog");
assert.equal(renderResults.variant.badge, true, "a variant chip must carry the variant badge");
assert.equal(renderResults.variant.chain, true, "the variant chip must carry the effective resolution chain");
assert.equal(renderResults.variant.disableKey, true, "the variant row switch must stage the canonical id, not a raw upstream");
assert.equal(renderResults.variant.leads, true, "variant groups must lead the catalog");
assert.equal(renderResults.variantRow.rowMode, true, "the detailed row mode must mark variant groups");
assert.equal(renderResults.variantRow.icon, true, "variant rows must use the dedicated state icon");
assert.equal(renderResults.variantRow.badge, true, "variant rows must use the dedicated badge tone");
assert.equal(renderResults.variantRow.summary, true, "variant rows must describe the group in their sub line");
assert.equal(renderResults.variantRow.tooltip, true, "detailed rows must carry the same chain tooltip as the chips");

// The catalog view switch must actually change what the shipped renderer emits:
// an explicit pick wins over the size heuristic in both directions, and a large
// catalog still bounds the detailed list it renders.
assert.equal(
  renderResults.forcedList.rows,
  32,
  "list mode must render every catalog row (30 discovered + 1 variant group + 1 static declaration)",
);
assert.equal(renderResults.forcedList.chips, false, "list mode must not fall back to the chip wall");
assert.equal(renderResults.forcedList.overflow, false, "a catalog under the limit must not claim hidden models");
assert.equal(renderResults.forcedGrid.rows, 0, "an explicit grid pick must render chips even for a small catalog");
assert.equal(renderResults.forcedGrid.chips, true, "an explicit grid pick must keep the chip container");
assert.equal(
  renderResults.cappedList.rows,
  providerModelListLimit,
  "a large catalog's list must render at most PROVIDER_MODEL_LIST_LIMIT rows",
);
assert.equal(renderResults.cappedList.overflow, true, "truncated lists must point at the models they did not render");
assert.match(
  styles,
  /\.provider-drawer-models \.provider-model-chip\.is-variant \.model-chip-variant-badge\s*\{[^}]*grid-column: 2/,
  "the variant badge must occupy the chip's own grid track",
);
assert.match(
  styles,
  /\.model-chip-variant-badge\s*\{[^}]*background: color-mix\(in srgb, var\(--model-variant\)/,
  "the variant badge must use the violet variant token",
);
assert.match(
  styles,
  /\.provider-model-row\.is-variant\.is-off \.provider-model-row-main b\s*\{[^}]*var\(--muted\)/,
  "a disabled variant row must still read as disabled",
);
for (const code of [
  "variant_shadows_manual_map",
  "variant_shadows_discovered",
  "same_name_static",
  "shared_upstream",
  "case_only_duplicate",
  "stale_upstream_disabled",
  "empty_variant_group",
]) {
  assert.ok(translations.includes(`"prov.models.warn_${code}":`), `missing variant warning translation: ${code}`);
}

// The catalog pencil is type-aware: a variant group and a static declaration are
// not 1:1 mappings, so they must open their own editor instead of the mapping
// modal, which used to save a rename that could never take effect for them.
assert.match(
  source,
  /if \(kind === "variant"\) \{\n\s*openProviderVariantGroupModal/,
  "the catalog pencil must open the variant-group editor for variant rows",
);
assert.match(
  source,
  /if \(kind === "static"\) \{\n\s*openProviderStaticModelModal/,
  "the catalog pencil must open the static editor for static rows",
);
assert.match(
  source,
  /const item = providerCatalogEntry\(provider, oldModel\)/,
  "the pencil must resolve the same merged catalog row the drawer rendered",
);
assert.match(
  source,
  /function providerModelKindStrip[\s\S]{0,1200}prov\.models\.kind_/,
  "every catalog edit modal must state which source owns the id",
);
assert.match(
  source,
  /canonical: form\.dataset\.editingCanonical \|\| canonicalModel/,
  "the alias editor must rename through the same write plan as the catalog editor",
);
assert.match(
  source,
  /for \(const write of plan\.writes\)/,
  "a variant rename must issue the planned writes in order",
);
assert.match(
  source,
  /variantGroupOwner[\s\S]{0,600}modal\.mapping_variant_owner_msg/,
  "renaming onto a variant group must warn that the rename cannot take effect",
);
assert.ok(
  renderResults.memberRow.html.includes('value="x&quot;y&lt;script&gt;"'),
  "a typed upstream id must not break out of its input attribute",
);
assert.match(
  renderResults.memberRow.html,
  /data-model-map-member-row[\s\S]*model-map-member-priority[\s\S]*value="7"/,
  "a member row must pair the upstream id with its priority",
);
assert.match(
  renderResults.memberRow.html,
  /data-model-map-member-remove/,
  "a member row must offer a remove action",
);

// The mapping modal behind the same pencil must be bilingual too: its labels
// used to be hardcoded English.
assert.match(
  source,
  /t\("prov\.models\.client_model"\)/,
  "the mapping modal must translate its client-model label",
);
assert.match(
  source,
  /t\("prov\.models\.upstream_model"\)/,
  "the mapping modal must translate its provider label",
);
assert.match(
  source,
  /t\("prov\.models\.save_mapping"\)/,
  "the mapping modal must translate its save action",
);
assert.doesNotMatch(source, />Client model</, "the mapping modal must not keep hardcoded English labels");
// Import-consistency guard. The console bundle is not checked strictly enough
// to catch a missing named import: a binding that app.js references but never
// imports is treated as a global, so the build stays green and the failure
// only surfaces as a runtime ReferenceError inside a handler that no UI test
// executes. Diff every local module's exports against the `import { ... }`
// list app.js actually declares and fail on any used-but-unimported export.
const localImportPattern = /import\s*\{([\s\S]*?)\}\s*from\s*"\.\/([^"]+)";/g;
const importGaps = [];
for (let entry = localImportPattern.exec(source); entry; entry = localImportPattern.exec(source)) {
  const importedNames = entry[1]
    .split(",")
    .map((name) => name.trim().split(/\s+as\s+/)[0])
    .filter(Boolean);
  const modulePath = path.join(__dirname, "..", "src", entry[2]);
  if (!fs.existsSync(modulePath)) {
    importGaps.push(`${entry[2]} is imported by app.js but does not exist`);
    continue;
  }
  const moduleSource = fs.readFileSync(modulePath, "utf8");
  const exportedNames = new Set(
    [...moduleSource.matchAll(/^export\s+(?:async\s+)?(?:function|const|let|class)\s+(\w+)/gm)].map(
      (match) => match[1],
    ),
  );
  for (const name of exportedNames) {
    if (!importedNames.includes(name) && new RegExp(`\\b${name}\\b`).test(source)) {
      importGaps.push(`${entry[2]} exports ${name} but app.js uses it without importing it`);
    }
  }
}
assert.deepStrictEqual(
  importGaps,
  [],
  `app.js must import every local export it uses:\n${importGaps.join("\n")}`,
);
console.log("provider drawer layout tests passed");

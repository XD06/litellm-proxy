import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const testDir = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(testDir, "..");
const appSource = fs.readFileSync(path.join(rootDir, "src", "app.js"), "utf8");
const stateSource = fs.readFileSync(path.join(rootDir, "src", "state.js"), "utf8");

function bodyBetween(startMarker, endMarker) {
  const start = appSource.indexOf(startMarker);
  assert.notEqual(start, -1, `missing marker: ${startMarker}`);
  const end = appSource.indexOf(endMarker, start + startMarker.length);
  assert.notEqual(end, -1, `missing end marker: ${endMarker}`);
  return appSource.slice(start, end);
}

// 1. interactiveElementHasFocus must ONLY block on editable inputs, never focused buttons/tabs.
const focusFn = bodyBetween("function interactiveElementHasFocus(root)", "const _dirtyContainers");
assert.doesNotMatch(
  focusFn,
  /if \(!root\) return false;\s*return Boolean\(active\.closest/,
  "interactiveElementHasFocus must not block auto-renders for non-input focused elements like buttons",
);

const sandbox = {
  document: { activeElement: null },
};
vm.runInNewContext(focusFn, sandbox);
const makeEl = (tagName, type, { inside = true, safe = false, editable = false } = {}) => ({
  tagName,
  type,
  isContentEditable: editable,
  closest: (sel) => (inside && sel === "#providerDrawer" ? {} : null),
  matches: (sel) => (safe && sel === "[data-refresh-safe-control]"),
});

sandbox.document.activeElement = makeEl("BUTTON", "button");
assert.equal(sandbox.interactiveElementHasFocus("#providerDrawer"), false, "focused button must not block drawer re-render");

sandbox.document.activeElement = makeEl("INPUT", "checkbox");
assert.equal(sandbox.interactiveElementHasFocus("#providerDrawer"), false, "focused checkbox toggle must not block drawer re-render");

sandbox.document.activeElement = makeEl("INPUT", "text");
assert.equal(sandbox.interactiveElementHasFocus("#providerDrawer"), true, "focused text input must protect drawer form");

sandbox.document.activeElement = makeEl("INPUT", "text", { safe: true });
assert.equal(sandbox.interactiveElementHasFocus("#providerDrawer"), false, "refresh-safe control must not block drawer re-render");

// 2. _markContainerDirty must skip checkboxes/radios and runOptimisticConfigAction must clear dirty state.
const dirtyFn = bodyBetween("function _markContainerDirty(e)", "function _clearContainerDirtyOnSubmit");
assert.match(dirtyFn, /"checkbox".*"radio"|"radio".*"checkbox"/, "_markContainerDirty must ignore checkbox/radio toggles");

const optimisticFn = bodyBetween("async function runOptimisticConfigAction(", "function mergeRefreshArgs(");
assert.match(optimisticFn, /clearDirty\(["']#providerDrawer["']\)/, "runOptimisticConfigAction must clear drawer dirty state");

// 3. Hover deferral must track pending state, bypass on pending->ready transition, and flush on mouseleave.
assert.match(appSource, /_deferredRenderAllPending\s*=\s*true/, "renderAll must record deferred render while hovering");
const drawerRenderFn = bodyBetween("function renderProviderDrawer(", "let _tabSwitchRaf");
assert.match(drawerRenderFn, /leavingPendingCap/, "renderProviderDrawer must bypass hover deferral when discovery completes");
assert.match(drawerRenderFn, /_deferredDrawerRenderPending\s*=\s*true/, "renderProviderDrawer must record deferred render while hovering");
assert.match(appSource, /addEventListener\("mouseleave"/, "drawers must flush hover-deferred renders on mouseleave");

// 4. Refresh capabilities must update an open provider drawer even outside the providers view.
const capsRefreshFn = bodyBetween("async function refreshCapabilitiesOnly(", "function _maybeScheduleCapabilityFollowUp(");
assert.match(capsRefreshFn, /state\.providerDrawerName[\s\S]{0,60}renderProviderDrawer\(\)/, "refreshCapabilitiesOnly must refresh open drawer from any view");

// 5. Provider drawer overview activity must not get stuck on loading after completion/error.
const overviewFn = bodyBetween("function providerDrawerOverview(", "const _providerActivityEventsState");
assert.match(overviewFn, /_providerActivityEventsState\.status\s*===\s*"ready"/, "providerDrawerOverview must render empty state when activity load is settled");
assert.doesNotMatch(
  overviewFn,
  /recent\.length\s*\?\s*recent\.map\(providerActivityRow\)\.join\(""\)\s*:\s*`<div class="empty pad-slim">\$\{escapeHtml\(t\("prov\.overview_activity_loading"\)\)\}/,
  "providerDrawerOverview must not hardcode loading placeholder when events length is 0",
);

const activityLoaderFn = bodyBetween("async function loadProviderActivityEvents(", "function resetProviderActivityEventsCache(");
assert.match(activityLoaderFn, /new AbortController\(\)/, "loadProviderActivityEvents must support aborting stale requests");
assert.match(activityLoaderFn, /_syncProviderActivityDOM\(/, "loadProviderActivityEvents must sync DOM through updateDOM even on cached empty array");
assert.match(activityLoaderFn, /_providerActivityEventsState\.status\s*=\s*"error"/, "loadProviderActivityEvents must transition to error state on failure");

// 6. On-demand loaders (modelUsage, pricingCatalog, clientKeys, drawers) use unified resource loader & status.
assert.match(appSource, /function createResourceLoader\(/, "shared createResourceLoader primitive must exist");
assert.match(stateSource, /modelUsageStatus:\s*"idle"/, "state must track explicit modelUsageStatus");
assert.match(stateSource, /settingsPricingStatus:\s*"idle"/, "state must track explicit settingsPricingStatus");

const modelUsageFn = bodyBetween("async function loadModelUsage(", "function tokenCompositionBar(");
assert.doesNotMatch(modelUsageFn, /if \(state\.configTab !== "models" \|\| state\.modelUsageLoading\) return/, "force modelUsage reloads must supersede instead of dropping");
assert.match(modelUsageFn, /_modelUsageLoader\.start\(\)/, "loadModelUsage must use shared resource loader");

const pricingCatalogStart = appSource.indexOf("function renderSettingsPricingCatalog(");
assert.notEqual(pricingCatalogStart, -1, "missing renderSettingsPricingCatalog");
const pricingCatalogFn = appSource.slice(pricingCatalogStart, pricingCatalogStart + 900);
assert.match(pricingCatalogFn, /state\.settingsPricingStatus === "error"/, "pricing catalog must show error instead of permanent loading when failed");

console.log("provider loading fix tests passed");

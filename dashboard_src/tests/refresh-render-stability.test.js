const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const source = fs.readFileSync(
  path.join(__dirname, "..", "src", "app.js"),
  "utf8",
);
const stateSource = fs.readFileSync(
  path.join(__dirname, "..", "src", "state.js"),
  "utf8",
);

function bodyBetween(start, end) {
  const startAt = source.indexOf(start);
  assert.notEqual(startAt, -1, `missing ${start}`);
  const endAt = source.indexOf(end, startAt + start.length);
  assert.notEqual(endAt, -1, `missing ${end}`);
  return source.slice(startAt, endAt);
}

const requestsRenderer = bodyBetween("function renderRequestsTable", "function requestPageVisuals");
assert.doesNotMatch(
  requestsRenderer,
  /target\.innerHTML\s*=/,
  "request polling must reconcile the existing table instead of replacing it",
);

const configRenderer = bodyBetween("function renderConfig()", "async function loadModelUsage");
assert.match(
  configRenderer,
  /configRenderSignature|lastRenderedConfig/,
  "config polling needs a render guard for unchanged static data",
);

assert.match(source, /getNodeKey\s*\(/, "DOM reconciliation must use stable keys");
assert.match(
  source,
  /_lastRuntimeCoreSignature|runtimeSignature\(/,
  "runtime polling needs a render signature so unchanged polls are DOM no-ops",
);
assert.match(
  source,
  /if \(coreChanged && !viewEntries\.length\) renderAll\(\)/,
  "runtime core and view refreshes must not unconditionally render twice",
);
assert.match(
  source,
  /if \(changed && state\.view === \"providers\"\)/,
  "unchanged capability snapshots must not repaint the providers view",
);
assert.match(
  source,
  /_renderedHtmlByTarget|get\(target\) === nextHtml/,
  "identical generated markup should bypass morphdom",
);
assert.match(
  stateSource,
  /staticDataState:\s*"idle"/,
  "static admin data needs an explicit initial loading state",
);
const onboardingRenderer = bodyBetween("function renderOnboardingBanner", "function renderHealthOverview");
assert.match(
  onboardingRenderer,
  /staticDataState !== "ready"/,
  "onboarding must not interpret missing initial config as an empty config",
);
assert.match(
  source,
  /state\.staticDataState = "loading"/,
  "the initial static refresh must publish a loading state",
);
assert.match(
  source,
  /state\.staticDataState = "ready"/,
  "a confirmed config response must publish a ready state",
);

// Run the production helpers against a changing snapshot and a stable table.
const state = { data: { version: 1, config: { models: { routes: {
  z: { providers: ["alpha:2", { name: "alpha" }] },
  a: { providers: ["alpha", "beta"] },
} } } } };
const modelsFor = new Function("state", [
  bodyBetween("function routeProviderItems(", "function parseRouteProvidersInput("),
  bodyBetween("let routeIndex;", "function providerActivity("),
  "return providerRouteModels;",
].join("\n"))(state);
assert.deepEqual(modelsFor("alpha"), ["a", "z"]);
assert.deepEqual(modelsFor("beta"), ["a"]);
state.data.config.models.routes = { b: { providers: ["alpha"] } };
assert.deepEqual(modelsFor("alpha"), ["b"]);
state.data.config.models.routes.c = { providers: ["beta"] };
state.data.version++;
assert.deepEqual(modelsFor("beta"), ["c"]);

const opened = [];
const bindRows = new Function("openRequestDetail",
  bodyBetween("function bindRequestRowInteractions(", "function updateRequestSelectionUi(")
  + "return bindRequestRowInteractions;"
)((id) => opened.push(id));
const clicks = [];
const table = { dataset: {}, addEventListener(type, listener) {
  if (type === "click") clicks.push(listener);
} };
bindRows(table);
bindRows(table);
const click = (matches) => clicks.forEach((fn) => fn({ target: { closest: (selector) => matches[selector] } }));
click({ "[data-request-open]": { dataset: { requestOpen: "first" } } });
click({ "[data-request-row]": { dataset: { requestRow: "second" } } });
click({ "input, button, a": {}, "[data-request-row]": { dataset: { requestRow: "ignored" } } });
assert.deepEqual(opened, ["first", "second"]);

console.log("refresh-render-stability tests passed");

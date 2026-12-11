const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function createViewer() {
  const elements = new Map();
  function element() {
    return {
      dataset: {},
      children: [],
      append(...children) { this.children.push(...children); },
      replaceChildren() { this.children = []; },
      addEventListener() {},
      removeAttribute() {},
    };
  }
  const map = { setView() { return this; }, on() {} };
  const context = vm.createContext({
    L: { map: () => map, tileLayer: () => ({ addTo() {} }) },
    document: {
      querySelector(selector) {
        if (!elements.has(selector)) elements.set(selector, element());
        return elements.get(selector);
      },
      createElement: element,
    },
    fetch: () => new Promise(() => {}),
  });
  const script = fs.readFileSync(
    path.join(__dirname, "../src/tilewarden/web/viewer.js"), "utf8",
  );
  vm.runInContext(script, context);
  return { context, elements };
}

test("formats byte values and retains ordinary summary numbers", () => {
  const { context } = createViewer();
  const decimal = (value) => value.toLocaleString(undefined, {
    minimumFractionDigits: 1, maximumFractionDigits: 1,
  });
  for (const [value, expected] of [
    [0, "0 Bytes"], [1, "1 Byte"], [1023, `${(1023).toLocaleString()} Bytes`],
    [1024, `${decimal(1)} KiB`], [1536, `${decimal(1.5)} KiB`],
    [1048576, `${decimal(1)} MiB`], [1073741824, `${decimal(1)} GiB`],
  ]) {
    assert.equal(vm.runInContext(`formatSummaryValue("size_bytes", ${value})`, context), expected);
  }
  assert.equal(vm.runInContext('formatSummaryValue("size_bytes", null)', context), "Not available");
  assert.equal(
    vm.runInContext('formatSummaryValue("tile_count", 1536)', context),
    (1536).toLocaleString(),
  );
});

test("renders inventory and cleanup sizes and tile details", () => {
  const { context, elements } = createViewer();
  vm.runInContext(`
    state.level = 2;
    state.metadata = {
      mode: "inventory",
      summary: { levels_summary: [{ level: 2, size_bytes: 1048576, tile_count: 1234 }] }
    };
    renderLevelSummary();
  `, context);
  const summary = elements.get("#level-summary-list");
  assert.deepEqual(summary.children.map((item) => item.textContent), [
    "level", "2", "size", `${(1).toLocaleString(undefined, { minimumFractionDigits: 1 })} MiB`,
    "tile count", (1234).toLocaleString(),
  ]);
  vm.runInContext(`
    state.metadata = {
      mode: "cleanup",
      summary: { summary: { candidate_size_bytes: 1073741824, total_size_bytes: 0 } }
    };
    renderLevelSummary();
  `, context);
  assert.deepEqual(summary.children.slice(0, 4).map((item) => item.textContent), [
    "candidate size", `${(1).toLocaleString(undefined, { minimumFractionDigits: 1 })} GiB`,
    "total size", "0 Bytes",
  ]);
  vm.runInContext(`
    openDetails(
      { level: 2, column: 0, row: 0, size_bytes: 1536 },
      { setStyle() {}, bringToFront() {} },
      {}
    );
  `, context);
  const details = elements.get("#details-list").children;
  const sizeIndex = details.findIndex((item) => item.textContent === "Size");
  assert.equal(
    details[sizeIndex + 1].textContent,
    `${(1.5).toLocaleString(undefined, { minimumFractionDigits: 1 })} KiB`,
  );
  vm.runInContext(`
    openDetails(
      { level: 2, column: 0, row: 0, size_bytes: null },
      { setStyle() {}, bringToFront() {} },
      {}
    );
  `, context);
  assert.equal(elements.get("#details-list").children[sizeIndex + 1].textContent, "Not available");
});

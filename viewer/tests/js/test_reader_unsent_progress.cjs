const assert = require("node:assert/strict");
const test = require("node:test");
const { createUnsentStore, positionAhead, createWriter } = require("../../static/reader-progress.js");

function memoryStorage() {
  const items = new Map();
  return { getItem: (k) => (items.has(k) ? items.get(k) : null), setItem: (k, v) => items.set(k, String(v)),
    removeItem: (k) => items.delete(k), items };
}
const order = (id) => ["c1", "c2", "c3"].indexOf(id);

test("an unsent position survives until the same body is cleared", () => {
  const storage = memoryStorage();
  const store = createUnsentStore(() => storage, "k");
  const first = { chapter_id: "c2", page_index: 3, completed: false };
  const later = { chapter_id: "c2", page_index: 5, completed: false };
  store.keep(first);
  store.keep(later);
  store.clear(first); // an older reply must not erase a newer unsent position
  assert.deepEqual(store.read(), later);
  store.clear(later);
  assert.equal(store.read(), null);
});

test("unreadable storage or malformed records are ignored", () => {
  const broken = createUnsentStore(() => { throw new Error("blocked"); }, "k");
  broken.keep({ chapter_id: "c1", page_index: 0 });
  assert.equal(broken.read(), null);
  const storage = memoryStorage();
  storage.setItem("k", "{not json");
  assert.equal(createUnsentStore(() => storage, "k").read(), null);
  storage.setItem("k", JSON.stringify({ chapter_id: "c1" }));
  assert.equal(createUnsentStore(() => storage, "k").read(), null);
});

test("only a position past the server resume point is resent", () => {
  const server = { chapter_id: "c2", page_index: 4, page_offset: 0.5 };
  assert.equal(positionAhead({ chapter_id: "c3", page_index: 0 }, server, order), true);
  assert.equal(positionAhead({ chapter_id: "c1", page_index: 9 }, server, order), false);
  assert.equal(positionAhead({ chapter_id: "c2", page_index: 5 }, server, order), true);
  assert.equal(positionAhead({ chapter_id: "c2", page_index: 4, page_offset: 0.7 }, server, order), true);
  assert.equal(positionAhead({ chapter_id: "c2", page_index: 4, page_offset: 0.5 }, server, order), false);
  assert.equal(positionAhead({ chapter_id: "c2", page_index: 4, completed: true }, server, order), true);
  assert.equal(positionAhead({ chapter_id: "gone", page_index: 9 }, server, order), false);
});

test("the writer reports the HTTP status so rejected bodies can be dropped", async () => {
  const writer = createWriter({ clientSessionId: "00000000-0000-4000-8000-000000000001",
    send: async () => ({ ok: false, status: 422 }) });
  const result = await writer.write({ chapter_id: "c1", page_index: 0 });
  assert.equal(result.ok, false);
  assert.equal(result.status, 422);
});

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const html = fs.readFileSync(path.join(__dirname, "../../static/reader.html"), "utf8");
const resend = html.match(/async function sendUnsentProgress\(\) \{[^]*?\n\}/)[0];

function opening({ unsent, server, write }) {
  const storage = memoryStorage();
  const writes = [];
  const c = {
    seriesId: "s", encodeURIComponent, Promise,
    WebtoonReaderProgress: { positionAhead },
    unsentProgress: createUnsentStore(() => storage, "k"),
    fetch: async (url) => ({ ok: true, json: async () => (url.endsWith("/continue") ? server
      : { chapters: [{ id: "c1" }, { id: "c2" }, { id: "c3" }] }) }),
    progressWriter: { write: async (body) => { writes.push(body); return write(); } },
  };
  c.unsentProgress.keep(unsent);
  vm.createContext(c);
  vm.runInContext(resend, c);
  return { c, writes, stored: () => c.unsentProgress.read() };
}

test("opening the reader resends a position the server never got", async () => {
  const f = opening({ unsent: { chapter_id: "c3", page_index: 2 }, server: { chapter_id: "c2", page_index: 0 },
    write: () => ({ ok: true, saved: true }) });
  await f.c.sendUnsentProgress();
  assert.equal(f.writes.length, 1);
  assert.equal(f.stored(), null);
});

test("a position the server already passed is dropped without writing", async () => {
  const f = opening({ unsent: { chapter_id: "c1", page_index: 2 }, server: { chapter_id: "c2", page_index: 0 },
    write: () => assert.fail("must not overwrite newer progress") });
  await f.c.sendUnsentProgress();
  assert.equal(f.stored(), null);
});

test("a still-failing network keeps the position; a rejected body is dropped", async () => {
  const offline = opening({ unsent: { chapter_id: "c3", page_index: 2 }, server: { chapter_id: "c2", page_index: 0 },
    write: () => ({ ok: false, saved: false }) });
  await offline.c.sendUnsentProgress();
  assert.ok(offline.stored());
  const rejected = opening({ unsent: { chapter_id: "c3", page_index: 2 }, server: { chapter_id: "c2", page_index: 0 },
    write: () => ({ ok: false, status: 409, saved: false }) });
  await rejected.c.sendUnsentProgress();
  assert.equal(rejected.stored(), null);
});

import test from "node:test";
import assert from "node:assert/strict";
import worker, { getNewYorkParts, planCronActions } from "../src/index.mjs";

const WEEKDAY_CRON = "*/10 11-23 * * MON-FRI";
const SATURDAY_CRON = "0 14 * * SAT";

test("getNewYorkParts uses 00..23 hours across EST and midnight", () => {
  // 2026-12-07T05:00:00Z is 2026-12-07 00:00 EST (Mon)
  const ny = getNewYorkParts(new Date("2026-12-07T05:00:00Z"));
  assert.equal(ny.weekday, "Mon");
  assert.equal(ny.dateStr, "2026-12-07");
  assert.equal(ny.hour, 0);
  assert.equal(ny.minute, 0);
  assert.equal(ny.isWeekday, true);
});

test("keeps Render awake during 07:00-18:59 NY in both EST and EDT", () => {
  // 07:00 EST = 12:00 UTC on 2026-12-07 (Mon)
  const estStart = planCronActions(WEEKDAY_CRON, Date.parse("2026-12-07T12:00:00Z"));
  assert.deepEqual(estStart.actions, [{ type: "wake_render" }]);

  // 07:00 EDT = 11:00 UTC on 2026-07-15 (Wed)
  const edtStart = planCronActions(WEEKDAY_CRON, Date.parse("2026-07-15T11:00:00Z"));
  assert.deepEqual(edtStart.actions, [{ type: "wake_render" }]);

  // 06:50 EST = 11:50 UTC on 2026-12-07 -> outside window
  const estBefore = planCronActions(WEEKDAY_CRON, Date.parse("2026-12-07T11:50:00Z"));
  assert.deepEqual(estBefore.actions, []);

  // 19:00 EDT = 23:00 UTC on 2026-07-15 -> outside window
  const edtAfter = planCronActions(WEEKDAY_CRON, Date.parse("2026-07-15T23:00:00Z"));
  assert.deepEqual(edtAfter.actions, []);
});

test("triggers EOD report at 17:30 NY and daily research at 18:40 NY across DST", () => {
  // 17:30 EST = 22:30 UTC on 2026-12-07
  const estReport = planCronActions(WEEKDAY_CRON, Date.parse("2026-12-07T22:30:00Z"));
  assert.equal(estReport.actions.length, 2);
  assert.equal(estReport.actions[0].type, "wake_render");
  assert.equal(estReport.actions[1].workflow, "trading_bot.yml");
  assert.deepEqual(estReport.actions[1].inputs, { mode: "report" });

  // 17:30 EDT = 21:30 UTC on 2026-07-15
  const edtReport = planCronActions(WEEKDAY_CRON, Date.parse("2026-07-15T21:30:00Z"));
  assert.equal(edtReport.actions.length, 2);
  assert.equal(edtReport.actions[1].workflow, "trading_bot.yml");

  // 18:40 EST = 23:40 UTC on 2026-12-07
  const estResearch = planCronActions(WEEKDAY_CRON, Date.parse("2026-12-07T23:40:00Z"));
  assert.equal(estResearch.actions.length, 2);
  assert.equal(estResearch.actions[1].workflow, "research_isolated.yml");
  assert.deepEqual(estResearch.actions[1].inputs, { weekly: "false" });
});

test("triggers weekly research on Saturday 14:00 UTC", () => {
  // 2026-12-12 is Saturday, 14:00 UTC = 09:00 EST
  const sat = planCronActions(SATURDAY_CRON, Date.parse("2026-12-12T14:00:00Z"));
  assert.equal(sat.actions.length, 1);
  assert.equal(sat.actions[0].workflow, "research_isolated.yml");
  assert.deepEqual(sat.actions[0].inputs, { weekly: "true" });
});

test("scheduled runs Render keepalive and safely skips GitHub dispatch when secret is absent", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url) => {
    calls.push(String(url));
    return new Response(JSON.stringify({ status: "ok" }), { status: 200 });
  };
  try {
    const waited = [];
    await worker.scheduled(
      { cron: WEEKDAY_CRON, scheduledTime: Date.parse("2026-12-07T22:30:00Z") },
      { RENDER_URL: "https://autonomous-stock-trader.onrender.com" },
      { waitUntil: (p) => waited.push(p) }
    );
    assert.equal(waited.length, 1);
    await Promise.all(waited);
    assert.deepEqual(calls, ["https://autonomous-stock-trader.onrender.com/health"]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scheduled dispatches GitHub workflow_dispatch when token is configured", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), method: init?.method || "GET", body: init?.body });
    return new Response(null, { status: 204 });
  };
  try {
    const waited = [];
    await worker.scheduled(
      { cron: WEEKDAY_CRON, scheduledTime: Date.parse("2026-12-07T22:30:00Z") },
      {
        RENDER_URL: "https://autonomous-stock-trader.onrender.com",
        GITHUB_OWNER: "Shashwat-911",
        GITHUB_REPO: "Autonomous-Stock-Trading-System",
        GITHUB_DISPATCH_TOKEN: "test-placeholder-token",
      },
      { waitUntil: (p) => waited.push(p) }
    );
    await Promise.all(waited);
    assert.equal(requests.length, 2);
    assert.equal(
      requests[1].url,
      "https://api.github.com/repos/Shashwat-911/Autonomous-Stock-Trading-System/actions/workflows/trading_bot.yml/dispatches"
    );
    assert.equal(requests[1].method, "POST");
    assert.deepEqual(JSON.parse(requests[1].body), {
      ref: "main",
      inputs: { mode: "report" },
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("fetch serves /health and returns 404 for unknown paths", async () => {
  const okRes = await worker.fetch(new Request("https://example.workers.dev/health"));
  assert.equal(okRes.status, 200);
  const notFound = await worker.fetch(new Request("https://example.workers.dev/"));
  assert.equal(notFound.status, 404);
});

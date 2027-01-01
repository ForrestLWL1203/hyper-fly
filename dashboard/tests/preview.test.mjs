import assert from "node:assert/strict";
import test from "node:test";
import {createDemo} from "../scripts/fixtures.mjs";
import {demoApi, previewPlugin, readOnlyProxy} from "../scripts/preview.mjs";

const now = Date.parse("2026-12-29T12:00:00Z");
const api = demoApi(createDemo("aggressive", now));
const host = "127.0.0.1:5173";
const request = (url, headers = {}, method = "GET") => ({
  url, method, headers:{host, ...headers}, socket:{localPort:5173},
});

test("preview pages match the small read contract and omit withdrawn entries", () => {
  const status = api("/demo-api/status");
  assert.equal(status.now, now);
  assert.equal(status.control, undefined);
  const page = api("/demo-api/positions");
  assert.equal(page.rows.length, 8);
  assert.deepEqual(page.counts, {all:21, active:1, closed:20});
  assert.equal(page.summary.opens, page.counts.all);
  assert.ok(!page.rows.some(p => p.orders || p.detail || p.events));
  const detail = api("/demo-api/position?id=" + page.rows[0].id);
  assert.equal(detail.orders.length, 2);
  assert.equal(detail.fills.length, 3);
  assert.ok(detail.fills.every(f => f.id));
  assert.ok(detail.fills.every(f => !("source" in f) && !("note" in f)));
  const last = api("/demo-api/positions?page=99");
  assert.equal(last.page, 3);
  assert.deepEqual(api("/demo-api/positions?focus=" + last.rows.at(-1).id), last);
  const shorts = api("/demo-api/positions?side=SHORT&kind=active");
  assert.deepEqual(shorts.counts, {all:9, active:0, closed:9});
  assert.equal(shorts.rows.length, 0);
});

test("preview decisions support stable history, filters and bidirectional links", () => {
  const page = api("/demo-api/decisions");
  assert.equal(page.rows.length, 20);
  assert.ok(page.rows.every(d => d.summary.length <= 24 && !("reason" in d) && !("qty" in d)));
  const until = page.rows.at(-1).at;
  const rest = api("/demo-api/decisions?until=" + until);
  assert.equal(rest.counts.all, page.counts.all - 20);
  assert.ok(rest.rows.every(d => d.at < until));
  const waiting = api("/demo-api/decisions?kind=WAIT&days=1").rows;
  assert.ok(waiting.some(d => d.action === "HOLD" && d.symbol === "BTC"));
  assert.ok(waiting.some(d => d.action === "WAIT" && d.symbol == null));
  const failures = api("/demo-api/decisions?kind=issues").rows;
  assert.ok(failures.length && failures.every(d => !d.success));
  const {id} = api("/demo-api/positions").rows[0];
  const {decisionId} = api("/demo-api/position?id=" + id).fills[0];
  const d = api("/demo-api/decision?id=" + decisionId);
  assert.equal(d.positionId, id);
  assert.ok(d.reason && d.result);
  assert.equal(d.inputTokens + d.outputTokens, d.tokens);
});

test("preview filters and page jumps stay within the latest 100 decisions", () => {
  const data = createDemo("aggressive", now);
  const sample = data.decisions[0];
  data.decisions = Array.from({length:131}, (_, i) => ({
    ...sample, id:String(i), time:now-i, action:i<100?"WAIT":"OPEN",
  }));
  const read = demoApi(data);
  const last = read("/demo-api/decisions?page=7");
  assert.equal(last.counts.all, 100);
  assert.equal(last.page, 5);
  assert.equal(last.rows.at(-1).id, "99");
  assert.equal(read("/demo-api/decisions?kind=trades").rows.length, 0);
  assert.equal(read("/demo-api/decisions?until=" + (now-99)).counts.all, 0);
});

test("four call stages share one window, outcomes remain independently filterable", () => {
  const load = kind => api("/demo-api/decisions?kind=" + kind);
  const {counts} = load("all");
  const stages = ["PLAN","HOLD","CLOSE","REVIEW"];
  assert.equal(stages.reduce((sum,k)=>sum+counts[k],0),counts.all);
  for (const stage of stages) {
    const {rows} = load(stage);
    assert.ok(rows.length && rows.every(d=>d.stage===stage));
  }
  const trial = load("PLAN").rows.find(d=>d.action==="PREVIEW");
  assert.equal(trial.method,"突破延续");
  assert.equal(trial.horizonMin,undefined);
  const quote = api("/demo-api/decision?id="+trial.id);
  assert.equal(quote.positionId,undefined);
  assert.equal(quote.horizonMin,180);
  assert.match(quote.result,/尚未授权/);
  const [skip] = load("SKIP").rows;
  assert.equal(skip.success,null);
  assert.equal(skip.action,"SKIP");
  assert.equal(skip.symbol,undefined);
  for (const group of ["issues","trades"]) assert.ok(!load(group).rows.some(d=>d.id===skip.id));
  const detail = api("/demo-api/decision?id="+skip.id);
  assert.equal(detail.success,null);
  assert.match(detail.result,/未提交交易/);
  assert.equal(detail.tokens,skip.tokens);
});

test("Vite preview middleware has no SSE, write, or live fallback", () => {
  let middleware;
  previewPlugin().configureServer({middlewares:{use(handler) { middleware = handler; }}});
  function run(req) {
    let status;
    middleware(req, {writeHead(code){status = code;}, end() {}}, () => {status = "next";});
    return status;
  }
  assert.equal(run(request("/demo-api/status")), 200);
  assert.equal(run(request("/demo-api/settings")), 200);
  assert.equal(run(request("/demo-api/settings", {}, "POST")), 404);
  assert.equal(run(request("/demo-api/root-prompt?strategy=aggressive")), 404);
  assert.equal(run(request("/demo-api/position?id=unknown")), 404);
  assert.equal(run(request("/demo-api/events")), 404);
  assert.equal(run(request("/demo-api/status", {}, "POST")), 404);
  assert.equal(run(request("/api/status")), "next");
});

test("settings preview has a separate version and no paper controls or prompt text", () => {
  const status = api("/demo-api/status?view=settings");
  const page = api("/demo-api/settings");
  assert.deepEqual(status.versions, {settings:0});
  assert.equal(status.control, undefined);
  assert.equal(status.versions.settings, page.revision);
  assert.equal(page.equity, String(api("/demo-api/positions").summary.equity));
  assert.deepEqual(Object.keys(page).sort(), ["equity","general","maxLeverage","revision","risk","waveMode"]);
  assert.equal(page.waveMode,"ASSIST");
  assert.equal(page.maxLeverage, "40");
  for (const profile of Object.values(page.risk)) assert.equal("leverage" in profile, false);
});

test("development proxy forwards only local same-origin GETs, including the SSE stream", () => {
  for (const path of ["status", "dashboard", "positions", "position", "decisions", "decision", "events", "exposure", "settings", "root-prompt?strategy=conservative"]) {
    const req = request("/api/" + path, {origin:"http://" + host, cookie:"local", authorization:"local"});
    assert.equal(readOnlyProxy.bypass(req), undefined);
    assert.equal(req.headers.origin, readOnlyProxy.target);
    assert.equal(req.headers.cookie, undefined);
    assert.equal(req.headers.authorization, undefined);
  }
  for (const req of [
    request("/api/control"), request("/api/status", {}, "POST"),
    request("/api/settings", {}, "POST"),
    request("/api/root-prompt?strategy=conservative", {origin:"http://localhost:4999"}),
    request("/api/events", {origin:"http://localhost:4999"}),
    request("/api/status", {host:"other.test:5173"}),
    request("/api/status", {"sec-fetch-site":"cross-site"}),
    request("/api/status", {"x-hyperfly-origin":"https://example.com"}),
  ]) assert.equal(readOnlyProxy.bypass(req), false);
});

import assert from "node:assert/strict";
import test from "node:test";
import {
  actionColors, compact, decisionOutcome, direction, labels, money, monthlyUsage, number, orderType,
  percent, price, quantity, seconds, stamp,
} from "../src/data.js";
import {indexPositions, indexDecisions, simulateManual} from "./fixtureActions.mjs";
import { createDemo, inRange, isIssue } from "../scripts/fixtures.mjs";

const NOW = Date.parse("2026-12-29T06:30:00Z");
const DAY = 86_400_000;
const example = (strategy = "aggressive") => createDemo(strategy, NOW);
const total = (rows, key) => rows.reduce((sum, row) => sum + (row[key] ?? 0), 0);
test("monthly usage keeps confirmed tokens visible when a call lacks usage", () => {
  const partial = monthlyUsage({confirmedTokens:469814, missingUsage:1});
  assert.equal(partial.main, "469,814");
  assert.equal(partial.sub, "整月预估 —");
  assert.equal(monthlyUsage({confirmedTokens:0, missingUsage:2}).main, "0");
  assert.equal(monthlyUsage({monthTokens:0}).main, "0");
  assert.equal(monthlyUsage({}).main, "—");
  const settled = monthlyUsage({monthTokens:472500, projected:525000});
  assert.equal(settled.main, "472,500");
  assert.equal(settled.sub, "整月预估 52.5 万");
});
test("a skipped decision remains distinct from success and failure", () => {
  assert.equal(labels.SKIP, "跳过");
  assert.equal(actionColors.SKIP, "gray");
  assert.deepEqual(decisionOutcome(null), {label:"未执行", color:"muted"});
  assert.deepEqual(decisionOutcome(false), {label:"失败", color:"negative"});
  assert.deepEqual(decisionOutcome(true), {label:"成功", color:"positive"});
});

test("plan receipts never suggest that an approved order has filled", () => {
  const outcome = (action,success=true) => decisionOutcome(success, {stage:"PLAN",action}).label;
  assert.equal(outcome("OPEN"), "已授权");
  assert.equal(outcome("OPEN", false), "失败");
  assert.equal(outcome("PREVIEW"), "未授权");
  assert.equal(outcome("REVISE"), "未授权");
  assert.equal(outcome("SKIP", null), "未执行");
});
function close(actual, expected) {
  assert.ok(Number.isFinite(actual) && Math.abs(actual - expected) < 1e-7, `${actual} ≠ ${expected}`);
}

test("missing values, zero, signs, precision and execution labels remain distinct", () => {
  for (const format of [money, number, price, percent, seconds, quantity, compact, stamp]) {
    assert.equal(format(null), "—");
  }
  assert.equal(number("0"), "0");
  assert.equal(number("invalid"), "—");
  assert.equal(money(0, true), "$0.00");
  assert.equal(money("-1204.369", true), "-$1,204.37");
  assert.equal(money(5, true), "+$5.00");
  assert.equal(price(87000.1), "$87,000.1");
  assert.equal(quantity("0.00001"), "0.00001");
  assert.equal(seconds(1234), "1.23 s");
  assert.equal(direction("SHORT"), "空");
  assert.equal(direction("LONG"), "多");
  assert.equal(orderType("IOC"), "Taker");
  assert.equal(orderType("ALO"), "Maker");
});

test("day boundaries use the displayed Beijing date, including midnight and year changes", () => {
  const midnight = Date.parse("2026-12-31T16:00:00Z");
  assert.equal(stamp(midnight, "time"), "00:00:00");
  assert.equal(stamp(midnight - 1, "time"), "23:59:59");
  assert.equal(inRange(midnight - 1, 1, midnight), false);
  assert.equal(inRange(midnight - 6 * DAY, 7, midnight + 3600000), true);
  assert.equal(inRange(midnight - 6 * DAY - 1, 7, midnight), false);
  assert.equal(inRange(null, 7, midnight), false);
  assert.equal(inRange(midnight - 100 * DAY, 0, midnight), true);
});

test("token totals include reviews, count and latency describe decisions only", () => {
  const month = Date.parse("2027-01-01T00:00:00+08:00");
  for (const now of [month + 3600000, month + 2 * DAY, month + 20 * DAY]) {
    const { usage, decisions } = createDemo("aggressive", now);
    const current = decisions.filter(d => d.time >= month);
    const trades = decisions.filter(d => d.action !== "REVIEW");
    assert.equal(usage.count, trades.length);
    assert.equal(usage.reviews, decisions.length - trades.length);
    assert.equal(usage.avgLatency, Math.round(total(trades, "latency") / trades.length));
    assert.equal(usage.tokens, usage.inputTokens + usage.outputTokens);
    assert.equal(usage.tokens, total(decisions, "tokens"));
    assert.equal(usage.monthTokens, total(current, "tokens"));
    const elapsed = now - Math.max(month, decisions.at(-1).time);
    const remaining = month + 31 * DAY - now;
    const forecast = elapsed < DAY ? null : usage.monthTokens + Math.round(usage.monthTokens * remaining / elapsed);
    assert.equal(usage.projected, forecast);
  }
});

for (const strategy of ["aggressive", "conservative"]) {
  test(`${strategy} reconciles round totals, underlying fills and decision links`, () => {
    const { summary: s, positions, decisions } = example(strategy);
    const byId = new Map(decisions.map(d => [d.id, d]));
    assert.equal(byId.size, decisions.length);
    assert.equal(new Set(positions.map(p => p.id)).size, positions.length);
    assert.ok(positions.every((p, i) => !i || p.opened <= positions[i - 1].opened));
    assert.ok(decisions.every((d, i) => !i || d.time <= decisions[i - 1].time));
    assert.ok(decisions.every(d => !d.planId || positions.some(p => p.id === d.planId)));
    const filled = positions.filter(p => p.events.some(e => e.action === "OPEN" && e.role));
    assert.equal(s.opens, filled.length);
    assert.equal(s.longs, filled.filter(p => p.side === "LONG").length);
    assert.equal(s.shorts, s.opens - s.longs);
    assert.equal(s.holding + s.closed, s.opens);
    assert.equal(s.wins, filled.filter(p => p.status === "closed" && p.pnl > 0).length);
    assert.equal(s.pending, positions.flatMap(p => p.orders).filter(o => o.active).length);
    close(s.realized, total(filled, "realized"));
    close(s.fees, total(filled, "fees"));
    close(s.funding, total(filled, "funding"));
    close(s.unrealized, total(filled.filter(p => p.status === "held"), "pnl"));
    close(s.equity, s.initial + s.realized + s.unrealized);
    for (const p of positions) {
      assert.ok(p.events.every((e, i) => !i || e.at <= p.events[i - 1].at));
      close(total(p.events, "pnl"), p.realized);
      close(total(p.events, "fee"), p.fees);
      const entries = p.events.filter(e => ["OPEN", "ADD"].includes(e.action) && e.role);
      const exits = p.events.filter(e => ["CLOSE", "REDUCE", "TP", "STOP"].includes(e.action) && e.role);
      close(total(entries, "qty") - total(exits, "qty"), p.status === "held" ? p.qty : 0);
      for (const order of p.orders) {
        if (order.decisionId) assert.equal(byId.get(order.decisionId)?.planId, p.id);
        const fills = p.events.filter(e => e.orderId === order.id && e.role);
        close(total(fills, "qty"), order.filled);
        for (const fill of fills) {
          assert.ok(fill.at >= order.at);
          close(fill.fee, fill.qty * fill.price * (fill.role === "Maker" ? 0.00015 : 0.00045));
        }
      }
      for (const event of p.events) {
        if (event.decisionId) assert.equal(byId.get(event.decisionId)?.planId, p.id);
        if (event.orderId) assert.ok(p.orders.some(o => o.id === event.orderId));
      }
    }
  });
}

test("partial fills share an opening order, one round and the same decision", () => {
  const { positions: [p] } = example();
  const partials = p.events.filter(e => e.action === "OPEN");
  assert.ok(partials.length > 1);
  assert.equal(new Set(partials.map(e => e.orderId)).size, 1);
  assert.equal(new Set(partials.map(e => e.decisionId)).size, 1);
  close(total(partials, "qty"), p.orders.find(o => o.action === "OPEN").qty);
  const increases = p.events.filter(e => ["OPEN", "ADD"].includes(e.action));
  close(p.entry, increases.reduce((sum, e) => sum + e.price * e.qty, 0) / total(increases, "qty"));
  close(p.pnl, (p.price - p.entry) * p.qty);
});

test("position filters keep pending orders on their parent and archive zero-fill cancellations", () => {
  const data = example();
  const [held] = data.positions;
  assert.deepEqual(indexPositions(data, "held", "LONG", 0), [held]);
  assert.deepEqual(indexPositions(data, "pending", "", 0), [held]);
  assert.equal(held.orders.filter(o => o.active).length, 2);
  assert.equal(indexPositions(data, "held", "SHORT", 0).length, 0);
  assert.ok(indexPositions(data, "cancelled", "", 0).length > 0);
  assert.ok(indexPositions(data, "all", "", 0).every(p => p.status !== "cancelled"));
  assert.deepEqual(indexPositions(data, "closed", "SHORT", 7), data.positions.filter(
    p => p.status === "closed" && p.side === "SHORT" && inRange(p.opened, 7, NOW)));
  held.status = "exiting";
  assert.deepEqual(indexPositions(data, "held", "", 0), [held]);
  assert.deepEqual(indexPositions(null, "all", "", 0), []);
});

test("decision search combines status, translated action, model, detail and date", () => {
  const data = example();
  const select = (filter, search = "", days = 0) => indexDecisions(data, filter, days, search);
  assert.deepEqual(select("all", "  dEEpSeEk  "), data.decisions);
  assert.deepEqual(select("all", "复盘"), select("REVIEW"));
  assert.equal(select("REVIEW").length, data.usage.reviews);
  assert.ok(select("REVIEW", "已更新").every(d => d.before !== d.after));
  assert.ok(select("trades").every(d => !["WAIT", "REVIEW"].includes(d.action)));
  assert.equal(select("issues", "首仓上限")[0].outcome, "已拒绝");
  assert.deepEqual(select("all", "", 7), data.decisions.filter(d => inRange(d.time, 7, NOW)));
  assert.ok(isIssue({action:"ERROR"}));
  assert.ok(isIssue({outcome:"超时"}));
  assert.ok(!isIssue({action:"WAIT", outcome:"已执行"}));
  assert.deepEqual(indexDecisions(null, "all", 0, ""), []);
});

test("withdrawing an unfilled opening order preserves the audit trail with no win or loss", () => {
  const data = example("conservative");
  const [p] = data.positions;
  const next = simulateManual(data, p.id, p.orders[0].id, NOW);
  assert.equal(p.status, "pending");
  assert.equal(next.positions[0].status, "cancelled");
  assert.equal(next.positions[0].events[0].source, "手动");
  assert.equal(next.positions[0].events[0].action, "CANCEL");
  assert.equal(next.summary.pending, 0);
  close(next.summary.available, next.summary.equity);
  assert.ok(!indexPositions(next, "all", "", 0).some(row => row.id === p.id));
  assert.ok(indexPositions(next, "cancelled", "", 0).some(row => row.id === p.id));
  for (const key of ["opens","closed","wins","realized","fees","equity"]) {
    assert.equal(next.summary[key], data.summary[key]);
  }
  assert.strictEqual(simulateManual(next, p.id, p.orders[0].id, NOW), next);
});

test("withdrawing a planned target preserves its opening authorization and add reserves", () => {
  const data = example();
  const [p] = data.positions;
  const tp = p.orders.find(o => o.active && o.action === "TP");
  const next = simulateManual(data, p.id, tp.id, NOW);
  const [held] = next.positions;
  assert.equal(held.status, "held");
  assert.equal(held.tp, null);
  assert.equal(held.stop, p.stop);
  assert.equal(next.summary.pending, 1);
  assert.equal(held.orders.find(o=>o.id===tp.id).status, "已撤单");
  assert.equal(next.decisions.find(d => d.id === tp.decisionId).action, "OPEN");
  assert.deepEqual(next.decisions, data.decisions);
  close(next.summary.available, data.summary.available);
});

test("cancelling a partially filled order revokes only the unfilled remainder", () => {
  const data = example();
  const [p] = data.positions;
  const add = p.orders.find(o => o.active && o.action === "ADD");
  add.filled = 0.003;
  const next = simulateManual(data, p.id, add.id, NOW + 1000);
  const [held] = next.positions;
  assert.equal(held.qty, p.qty);
  close(held.events[0].qty, add.qty - add.filled);
  assert.equal(held.events[0].source, "手动");
  assert.equal(held.orders.find(o=>o.id===add.id).status, "已撤单");
  assert.deepEqual(next.decisions, data.decisions);
  close(next.summary.available, next.summary.equity - held.notional / held.leverage);
  assert.equal(held.tp, p.tp);
});

test("manual exit closes the residual once, accounts for partial exits and charges a single fee", () => {
  const data = example();
  const [p] = data.positions;
  const next = simulateManual(data, p.id, null, NOW - 1000);
  const [closed] = next.positions;
  assert.equal(closed.status, "closed");
  assert.ok(next.now > data.now);
  assert.equal(closed.closed, next.now);
  assert.equal(closed.tp, null);
  assert.equal(closed.events[0].source, "手动");
  assert.equal(closed.events[0].action, "CLOSE");
  assert.equal(closed.events[0].qty, p.qty);
  assert.ok(!closed.orders.some(o => o.active));
  assert.equal(closed.events.filter(e => e.action === "CANCEL").length, data.summary.pending);
  assert.equal(next.summary.holding, 0);
  assert.equal(next.summary.pending, 0);
  assert.equal(next.summary.closed, data.summary.closed + 1);
  assert.equal(next.summary.wins, data.summary.wins + 1);
  close(next.summary.unrealized, 0);
  const fee = p.qty * p.price * 0.00045;
  close(next.summary.equity, data.summary.equity - fee);
  close(next.summary.available, next.summary.equity);
  close(next.summary.fees, data.summary.fees + fee);
  close(next.summary.realized, data.summary.realized + p.pnl - fee);
  close(closed.pnl, total(closed.events, "pnl"));
  const partial = p.events.find(e => e.action === "REDUCE");
  close(closed.qty, p.qty + partial.qty);
  close(closed.price, (p.price * p.qty + partial.price * partial.qty) / closed.qty);
  assert.deepEqual(next.usage, data.usage);
  assert.strictEqual(simulateManual(next, p.id, null, next.now + 1), next);
  assert.deepEqual(data, example());
});

test("stale controls and missing prices cannot mutate an unrelated ledger", () => {
  const data = example();
  const [p] = data.positions;
  assert.strictEqual(simulateManual(data, "missing", null, NOW), data);
  assert.strictEqual(simulateManual(data, p.id, "missing", NOW), data);
  p.price = null;
  assert.strictEqual(simulateManual(data, p.id, null, NOW), data);
});

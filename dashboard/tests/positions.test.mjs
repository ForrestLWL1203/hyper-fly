import assert from "node:assert/strict";
import test from "node:test";
import {simulateManual} from "./fixtureActions.mjs";
import {createDemo} from "../scripts/fixtures.mjs";
import {demoPosition} from "../scripts/fixtures.mjs";
import {fillProgress, positionStatus} from "../src/positionData.js";

const now = Date.parse("2026-12-29T12:00:00Z");

test("conditional entries distinguish waiting for a price from waiting for a fill", () => {
  assert.equal(positionStatus({status:"pending", awaiting:true}), "待触发");
  assert.equal(positionStatus({status:"pending"}), "待成交");
  assert.equal(positionStatus({status:"held"}), "持仓中");
});

test("fill progress distinguishes tiny partials from zero or complete execution", () => {
  assert.equal(fillProgress("0", "0.1").label, "0%");
  assert.equal(fillProgress(0.00001, 1).label, "<1%");
  assert.equal(fillProgress(0.04, 0.10).label, "40%");
  assert.equal(fillProgress(0.99999, 1).label, ">99%");
  assert.equal(fillProgress(1, 1).label, "100%");
  for (const [filled, requested] of [[1, 0], [null, 1], [2, 1], [-1, 1], [0, undefined]]) {
    assert.equal(fillProgress(filled, requested), null);
  }
});

test("one entry filled twice is one row, separate from active orders and the stop", () => {
  const [p] = createDemo("aggressive", now).positions;
  const {detail, pending, progress, stop} = demoPosition(p);
  assert.equal(pending, 2);
  assert.equal(stop, 88020);
  assert.equal(progress, undefined);
  assert.deepEqual(detail.orders.map(o => o.action), ["ADD", "TP"]);
  assert.deepEqual(detail.fills.map(f => f.action), ["REDUCE", "ADD", "OPEN"]);
  const entry = detail.fills.at(-1);
  assert.equal(entry.qty, 0.04);
  assert.equal(entry.requested, entry.qty);
  assert.equal(entry.decisionId, p.orders.find(o => o.action === "OPEN").decisionId);
  assert.equal(entry.price, 86520);
  const realized = detail.fills.reduce((n, f) => n + f.pnl, detail.funding);
  assert.ok(Math.abs(realized - detail.realized) < 1e-7);
});

test("unfilled entry has zero exposure, cancelling its remainder preserves original progress", () => {
  const data = createDemo("conservative", now);
  const [p] = data.positions;
  const [order] = p.orders;
  const pending = demoPosition(p);
  assert.equal(pending.qty, 0);
  assert.equal(pending.notional, 0);
  assert.deepEqual(pending.progress, {filled:0, qty:order.qty});
  assert.deepEqual(pending.detail.fills, []);

  order.qty = 0.10;
  order.filled = p.qty = 0.04;
  p.status = "held";
  p.events.unshift({orderId:order.id, at:now, action:"OPEN", qty:p.qty, role:"Maker"});
  assert.deepEqual(demoPosition(p).progress, {filled:0.04, qty:0.10});
  const state = simulateManual(data, p.id, order.id, now + 1);
  const row = demoPosition(state.positions[0]);
  assert.equal(row.qty, 0.04);
  assert.equal(row.pending, 0);
  assert.equal(row.progress, undefined);
  const [entry] = row.detail.fills;
  assert.equal(entry.cancelled, true);
  assert.equal(fillProgress(entry.qty, entry.requested).label, "40%");
});

test("a manual close has its own action and no AI decision link", () => {
  const data = createDemo("aggressive", now);
  const state = simulateManual(data, data.positions[0].id, null, now + 1);
  const {pending, detail} = demoPosition(state.positions[0]);
  assert.equal(pending, 0);
  assert.equal(detail.fills[0].action, "MANUAL");
  assert.equal(detail.fills[0].decisionId, undefined);
});

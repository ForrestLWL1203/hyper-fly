import assert from "node:assert/strict";
import test from "node:test";
import {fileURLToPath} from "node:url";
import {createElement} from "react";
import {renderToStaticMarkup} from "react-dom/server";
import {createServer} from "vite";
import {simulateManual} from "./fixtureActions.mjs";
import {createDemo} from "../scripts/fixtures.mjs";
import {demoPosition} from "../scripts/fixtures.mjs";
import {fillProgress, orderRows, orderStatus, positionStatus} from "../src/positionData.js";
import {decisionOutcome} from "../src/data.js";

const now = Date.parse("2026-12-29T12:00:00Z");

test("program receipts report the execution outcome independently of the original authorization", () => {
  const event = {stage:"PROGRAM",action:"CANCEL",orderState:"EXPIRED"};
  assert.deepEqual(decisionOutcome(true,event),{label:"未成交",color:"muted"});
  assert.equal(decisionOutcome(true,{...event,orderState:"PARTIAL"}).label,"余量已撤");
});

test("conditional authority and execution remain separate, ended orders never offer cancellation", () => {
  const receipt = {action:"OPEN", stage:"PLAN", conditional:true};
  assert.equal(decisionOutcome(true,receipt).label, "已授权");
  for (const [orderState,label] of Object.entries({EXPIRED:"已过期",REVOKED:"已撤销",UNFILLED:"未成交"})) {
    const item = {...receipt,orderState};
    assert.equal(decisionOutcome(true,item).label,label);
    assert.equal(decisionOutcome(false,item).label,"失败");
    assert.equal(positionStatus({status:"cancelled",orderState}),label);
    const [{order,fill}] = orderRows({orders:[],fills:[],ended:[{orderState,condition:"test",cancelable:true}]});
    assert.equal(fill,undefined);
    assert.equal(order.cancelable,false);
    assert.equal(orderStatus(order,fill),label);
  }
  assert.equal(decisionOutcome(true,{...receipt,orderState:"ARMED"}).label,"待触发");
  assert.equal(decisionOutcome(true,{...receipt,orderState:"FILLED"}).label,"已成交");
});

test("conditional entries distinguish waiting for a price from waiting for a fill", () => {
  assert.equal(positionStatus({status:"pending", awaiting:true}), "待触发");
  assert.equal(positionStatus({status:"pending"}), "待成交");
  assert.equal(positionStatus({status:"held"}), "持仓中");
});

test("only untriggered entries show a future execution bound in both price cells", async t => {
  const vite = await createServer({
    root:fileURLToPath(new URL("../", import.meta.url)), configFile:false,
    server:{middlewareMode:true, ws:false, watch:null}, optimizeDeps:{noDiscovery:true},
  });
  t.after(() => vite.close());
  const {Positions} = await vite.ssrLoadModule("/src/Positions.jsx");
  const render = (side, awaiting, filled=0) => {
    const row = {id:"p", side, symbol:"BTC", status:filled ? "held" : "pending", awaiting,
      entry:46885, price:46939, opened:now, qty:filled};
    const order = {id:"o", action:"OPEN", price:46885, qty:0.1, filled, at:now, cancelable:true,
      execution:awaiting ? "IOC" : "GTC", ...(awaiting && {condition:"≤$46900", expires:now+60000})};
    const fills = filled ? [{id:"o", action:"OPEN", qty:filled, requested:0.1, at:now, price:46885, role:"Maker"}] : [];
    return renderToStaticMarkup(createElement(Positions, {
      rows:[row], expanded:row.id, detail:{orders:[order], fills},
    })).replace(/<[^>]+>/g, "");
  };
  for (const [side, label] of [["SHORT","触发后最低卖价"], ["LONG","触发后最高买价"]]) {
    const text = render(side, true);
    assert.equal(text.split(label + "$46,885").length, 3);
    assert.equal(text.split("待触发未挂单").length, 3);
    assert.ok(text.includes("$46,939") && text.includes("触发后 IOC"));
  }
  for (const filled of [0, 0.04]) {
    const text = render("SHORT", false, filled);
    assert.doesNotMatch(text, /触发后|未挂单/);
    assert.ok(text.includes(filled ? "部分成交" : "挂单中"));
    assert.ok(text.includes("GTC") && text.includes("撤单"));
  }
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

test("orders and aggregate executions share a single activity list, excluding the program stop", () => {
  const [p] = createDemo("aggressive", now).positions;
  const {detail, pending, progress, stop} = demoPosition(p);
  assert.equal(pending, 2);
  assert.equal(stop, 88020);
  assert.equal(progress, undefined);
  assert.deepEqual(detail.orders.map(o => o.action), ["ADD", "TP"]);
  assert.deepEqual(detail.fills.map(f => f.action), ["REDUCE", "ADD", "OPEN"]);
  const rows = orderRows(detail);
  assert.deepEqual(rows.map(({order, fill}) => (order ?? fill).action), ["ADD", "TP", "REDUCE", "ADD", "OPEN"]);
  assert.deepEqual(rows.map(({order, fill}) => orderStatus(order, fill)), ["挂单中", "挂单中", "已成交", "已成交", "已成交"]);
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
  assert.equal(orderStatus(null, entry), "余量已撤");
});

test("a live remainder joins only its own fills, even at identical prices and times", () => {
  const order = {id:"a", at:12, price:"49000", qty:"0.10000", filled:"0.04000", cancelable:true};
  const other = {...order, id:"b", filled:0, at:10};
  const fill = {id:"a", at:15, qty:"0.04", requested:"0.1", price:"48999", fee:"0.50", decisionId:"d1"};
  const completed = {...fill, id:"c", qty:"0.1"};
  const rows = orderRows({orders:[other, order], fills:[completed, fill]});
  assert.deepEqual(rows, [{order,fill}, {order:other}, {fill:completed}]);
  assert.equal(orderStatus(rows[0].order, rows[0].fill), "部分成交");
  assert.equal(orderStatus({...order, cancelling:true}, fill), "撤单中");
  assert.equal(orderStatus({...other, condition:"≥ 49000"}), "待触发");
  assert.equal(orderStatus({...other, submitting:true}), "提交中");
  assert.equal(orderStatus(null, completed), "已成交");
  assert.equal(orderRows({orders:[order], fills:[{...fill, id:undefined}]}).length, 2);
});

test("a manual close has its own action and no AI decision link", () => {
  const data = createDemo("aggressive", now);
  const state = simulateManual(data, data.positions[0].id, null, now + 1);
  const {pending, detail} = demoPosition(state.positions[0]);
  assert.equal(pending, 0);
  assert.equal(detail.fills[0].action, "MANUAL");
  assert.equal(detail.fills[0].decisionId, undefined);
});

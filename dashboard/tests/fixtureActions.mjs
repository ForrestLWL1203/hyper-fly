// Historical ledger fixtures only. Deployed UI never mutates orders locally.
import {labels} from "../src/data.js";
import {inRange, isIssue} from "../scripts/fixtures.mjs";

export function indexPositions(data, filter, side, days) {
  const rows = data?.positions || [];
  return rows.filter(p => (!side || p.side === side) && inRange(p.opened, days, data.now) &&
    (filter === "all" ? p.status !== "cancelled" :
     filter === "held" ? ["held", "exiting"].includes(p.status) :
     filter === "pending" ? (p.status === "pending" || p.orders.some(o => o.active)) : p.status === filter));
}
export function indexDecisions(data, filter, days, query) {
  return (data?.decisions || []).filter(d => (
    (filter === "all" || (filter === "trades" && ["OPEN", "ADD", "CLOSE", "REDUCE", "CANCEL", "PROTECT", "MANAGE"].includes(d.action)) ||
      (filter === "issues" && isIssue(d)) || (filter === "WAIT" && d.action === "SKIP") || d.action === filter) &&
    inRange(d.time, days, data.now) &&
    (!query.trim() || [d.reason, d.trigger, labels[d.action], d.outcome, d.model, d.detail].join(" ").toLowerCase().includes(query.trim().toLowerCase()))
  ));
}


export function simulateManual(data, planId, orderId, time) {
  const copy = structuredClone(data);
  const p = copy.positions.find(item => item.id === planId);
  if (!p) return data;
  const now = Math.max(copy.now + 1, time);
  const summary = copy.summary;
  const cancel = order => {
    order.active = false;
    order.status = "已撤单";
    p.events.unshift({at:now,action:"CANCEL",source:"手动",price:order.price,
      qty:order.qty-order.filled,orderId:order.id,note:"撤销" + (labels[order.action] || "") + "余量"});
    const d = copy.decisions.find(row => row.id === order.decisionId && (row.action === order.action || (order.action === "TP" && row.action === "CLOSE")));
    if (d) d.outcome = order.filled ? "部分成交后撤单" : "已撤单";
  };
  if (orderId != null) {
    const order = p.orders.find(o => o.id === orderId && o.active);
    if (!order) return data;
    cancel(order);
    if (order.action === "TP") p.tp = null;
    if (p.status === "pending" && !p.orders.some(o => o.active)) {
      p.status = "cancelled"; p.closed = now; p.reason = "手动撤单";
    }
  } else {
    if (p.status !== "held" || p.price == null) return data;
    p.orders.filter(o => o.active).forEach(cancel);
    const fee = p.qty * p.price * 0.00045;
    const net = p.pnl - fee;
    const id = "manual-" + now;
    p.events.unshift({at:now,action:"CLOSE",source:"手动",role:"Taker",price:p.price,
      qty:p.qty,fee,pnl:net,orderId:id,note:"手动市价平仓"});
    p.orders.unshift({at:now,id,action:"CLOSE",price:p.price,qty:p.qty,filled:p.qty,
      status:"已成交",execution:"IOC",active:false});
    p.status = "closed"; p.tp = null; p.closed = now; p.reason = "手动平仓";
    p.fees += fee; p.realized += net; p.pnl = p.realized;
    const amounts = p.events.filter(e => ["OPEN","ADD"].includes(e.action) && e.role);
    const exits = p.events.filter(e => ["CLOSE","REDUCE","TP","STOP"].includes(e.action) && e.role);
    const value = arr => arr.reduce((sum,e) => sum + e.qty * e.price,0);
    const total = arr => arr.reduce((sum,e) => sum + e.qty,0);
    if (total(amounts)) {
      p.qty=total(amounts); p.notional=value(amounts); p.entry=p.notional/p.qty;
    }
    p.price = value(exits)/total(exits); p.exposure=null;
    summary.holding=0; summary.closed++; summary.wins+=p.pnl>0?1:0;
    summary.realized+=net; summary.unrealized=0; summary.fees+=fee;
    summary.equity=summary.initial+summary.realized;
  }
  summary.pending = copy.positions.reduce((n,item) => n+item.orders.filter(o => o.active).length,0);
  const margin = copy.positions.reduce((sum,item) => sum +
      (item.status === "held" ? item.notional/item.leverage : 0) +
      item.orders.filter(o=>o.active && ["OPEN","ADD"].includes(o.action))
        .reduce((n,o) => n+(o.qty-o.filled)*(item.price/item.leverage + o.price*0.00015),0),0);
  summary.available=Number((summary.equity-margin).toFixed(8));
  copy.now=now;
  return copy;
}

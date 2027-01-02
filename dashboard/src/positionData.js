import {entryLabels, statuses} from "./data.js";

export function positionStatus(p) {
  if (p.status === "cancelled") return entryLabels[p.orderState] || statuses.cancelled;
  if (p.status !== "pending") return statuses[p.status];
  return p.awaiting ? "待触发" : "待成交";
}

// Both arrays belong to the same inventory revision. A resting remainder
// and its aggregated fills share one order ID, even across multiple matches.
export function orderRows({orders, fills, ended=[]}) {
  const live = new Map(orders.map(order => [order.id, {order}]));
  const history = [];
  for (const fill of fills) {
    // An older dashboard API can omit fill IDs. Never guess by price or time.
    const row = fill.id && live.get(fill.id);
    if (row) row.fill = fill;
    else history.push({fill});
  }
  const active = [...live.values()].sort((a, b) => b.order.at - a.order.at);
  return active.concat(history, ended.map(o => ({order:{...o, ended:true, cancelable:false}})));
}

export function orderStatus(order, fill) {
  if (order?.ended) return entryLabels[order.orderState] || "未成交";
  if (order?.cancelling) return "撤单中";
  if (order?.condition) return "待触发";
  if (order?.submitting) return "提交中";
  if (order) return Number(order.filled) > 0 ? "部分成交" : "挂单中";
  if (fill.cancelled) return "余量已撤";
  return Number(fill.qty) < Number(fill.requested) ? "部分成交" : "已成交";
}

// Never round a live remainder to "100%" or hide a very small partial fill.
export function fillProgress(filled, requested) {
  const done = Number(filled), size = Number(requested);
  if (filled == null || filled === "" || !Number.isFinite(done) || !Number.isFinite(size) ||
      size <= 0 || done < 0 || done > size) return null;
  const percentage = done / size * 100;
  const label = done === 0 ? "0%" : done === size ? "100%"
    : percentage < 1 ? "<1%" : percentage > 99 ? ">99%" : Math.round(percentage) + "%";
  return {percentage, label};
}

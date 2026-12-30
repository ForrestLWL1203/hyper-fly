import {statuses} from "./data.js";

export function positionStatus(p) {
  if (p.status !== "pending") return statuses[p.status];
  return p.awaiting ? "待触发" : "待成交";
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

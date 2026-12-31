export const number = (v, places = 0, minimum = places) =>
  v == null || v === "" || !Number.isFinite(Number(v))
    ? "—"
    : Number(v).toLocaleString("en-US", { maximumFractionDigits: places, minimumFractionDigits: minimum });
export const money = (v, signed = false) =>
  v == null ? "—" : (v < 0 ? "-" : signed && v > 0 ? "+" : "") + "$" + number(Math.abs(v), 2);
export const price = v => v == null ? "—" : "$" + number(v, 2, 0);
export const quantity = v => number(v, 5, 0);
export const percent = v => v == null ? "—" : number(v, 2) + "%";
export const seconds = ms => ms == null ? "—" : number(ms / 1000, 2) + " s";
export const decisionOutcome = success => success === null
  ? { label: "未执行", color: "muted" }
  : success ? { label: "成功", color: "positive" } : { label: "失败", color: "negative" };
export const direction = v => v === "LONG" ? "多" : v === "SHORT" ? "空" : "—";
export const tone = v => v > 0 ? "positive" : v < 0 ? "negative" : "";
export const orderType = v => ({ ALO: "Maker", IOC: "Taker" }[v] || v || "—");
export const compact = v => v == null ? "—" : v < 10000 ? number(v) : number(v / 10000, 2, 1) + " 万";
export function monthlyUsage({monthTokens, projected, confirmedTokens, missingUsage}) {
  if (missingUsage > 0) return {
    main: confirmedTokens > 0 ? "≥ " + number(confirmedTokens) : "待确认",
    sub: number(missingUsage) + " 笔用量未知",
    info: "本月累计只包含已确认的 Token。用量不全时暂停整月预估，收到迟到的回执后自动补计。",
  };
  return {
    main: number(monthTokens),
    sub: "整月预估 " + compact(projected),
    info: "按北京时间统计本月决策和复盘用量。用量完整且观测满 24 小时后，按已观测时段估算整月用量。",
  };
}
export const strategyName = s => s === "aggressive" ? "激进派" : s === "conservative" ? "保守派" : "—";
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit",
  minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
export const stamp = (t, kind = "short") => {
  if (t == null) return "—";
  const text = clock.format(new Date(Number(t)));
  if (kind === "time") return text.slice(-8);
  if (kind === "date") return text.slice(0, 5);
  if (kind === "full") return text;
  return text.slice(0, -3);
};
export const statuses = { held: "持仓中", pending: "挂单中", closed: "已平仓", cancelled: "已撤单", exiting: "退出中" };
export const labels = {
  OPEN: "开仓", ADD: "加仓", REDUCE: "减仓", CLOSE: "平仓", CANCEL: "撤单",
  HOLD:"持有", MANAGE: "调仓", PROTECT: "止损", STOP: "止损", TP: "止盈", FUNDING: "资金费", WAIT: "等待",
  REVIEW: "复盘", PENDING: "思考中", ERROR: "异常",
};
export const actionColors = {
  OPEN: "green", ADD: "green", REDUCE: "orange", CLOSE: "red", PROTECT: "blue", MANAGE: "blue",
  CANCEL: "sand", HOLD:"hold", WAIT: "gray", REVIEW: "purple", PENDING: "blue", STOP: "red", TP: "green", ERROR: "red",
};

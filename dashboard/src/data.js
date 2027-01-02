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
export const stages = {PLAN:"交易规划", HOLD:"持仓管理", CLOSE:"平仓反馈", REVIEW:"策略复盘", PROGRAM:"程序判定"};
export const entryLabels = {ARMED:"待触发", SUBMITTING:"提交中", FILLED:"已成交", PARTIAL:"部分成交",
  EXPIRED:"已过期", REVOKED:"已撤销", UNFILLED:"未成交"};
export function decisionOutcome(success, row) {
  if (success === null) return {label:"未执行", color:"muted"};
  if (!success) return {label:"失败", color:"negative"};
  if (row?.stage === "PROGRAM") return {label:row.orderState === "PARTIAL" ? "余量已撤" : "未成交",color:"muted"};
  if (!row?.stage) return {label:"成功", color:"positive"};
  if (row.action === "OPEN" && row.conditional && entryLabels[row.orderState]) {
    return {label:entryLabels[row.orderState], color:["FILLED","PARTIAL"].includes(row.orderState) ? "positive" : "muted"};
  }
  if (["PREVIEW","REVISE"].includes(row.action)) return {label:"未授权", color:"muted"};
  const label = row.action === "OPEN" ? "已授权" :
    ["REDUCE","CLOSE","ADD","CANCEL","MANAGE"].includes(row.action) ? "已受理" : "已完成";
  return {label, color:"positive"};
}
export const direction = v => v === "LONG" ? "多" : v === "SHORT" ? "空" : "—";
export const tone = v => v > 0 ? "positive" : v < 0 ? "negative" : "";
export const orderType = v => ({ ALO: "Maker", IOC: "Taker" }[v] || v || "—");
export const compact = v => v == null ? "—" : v < 10000 ? number(v) : number(v / 10000, 2, 1) + " 万";
export function monthlyUsage({monthTokens, projected, confirmedTokens}) {
  return {
    main: number(monthTokens ?? confirmedTokens),
    sub: "整月预估 " + compact(projected),
    info: "按北京时间累计已知的决策和复盘 Token，未返回用量的调用不计入。观测满 24 小时后按已知用量估算整月消耗。",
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
  REVIEW: "复盘", PENDING: "思考中", SKIP: "跳过", ERROR: "异常",
  PREVIEW:"试算", REVISE:"待补充", ACK:"确认",
};
export const actionColors = {
  OPEN: "green", ADD: "green", REDUCE: "orange", CLOSE: "red", PROTECT: "blue", MANAGE: "blue",
  CANCEL: "sand", HOLD:"hold", WAIT: "gray", SKIP: "gray", REVIEW: "purple", PENDING: "blue", STOP: "red", TP: "green", ERROR: "red",
  PREVIEW:"blue", REVISE:"sand", ACK:"gray",
};

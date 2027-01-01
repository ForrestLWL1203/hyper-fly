// Vite-only preview. Fixtures never enter the client bundle or paper ledger.
import {createDemo, demoPosition, inRange, isIssue} from "./fixtures.mjs";
import {example} from "../src/settings-preview/example.js";

const target = "http://127.0.0.1:8786";
const reads = /^\/api\/(?:dashboard|status|events|exposure|position|positions|decision|decisions|settings|root-prompt)(?:\?|$)/;

function localRequest(req) {
  const {host, origin, "sec-fetch-site": site} = req.headers;
  const port = req.socket.localPort;
  return ["127.0.0.1", "localhost", "terminal.local"].some(name => host === name + ":" + port)
    && (origin === undefined || origin === "http://" + host)
    && (site === undefined || site === "none" || site === "same-origin")
    && !req.headers["x-hyperfly-origin"] && !req.headers["x-hyperfly-token"];
}

export const readOnlyProxy = {
  target, changeOrigin: true,
  bypass(req) {
    // Vite returns 404 for false. Never rewrite a foreign Origin into a trusted one.
    if (req.method !== "GET" || !reads.test(req.url) || !localRequest(req)) return false;
    req.headers.origin = target;
    delete req.headers.cookie;
    delete req.headers.authorization;
  },
};

const pick = (obj, keys) => Object.fromEntries(keys.split(" ").filter(k=>obj[k]!=null).map(k => [k, obj[k]]));
const positionFields = "id symbol side leverage status qty entry price pnl opened closed pending";
function positionRow(p) {
  const row = pick(p, positionFields);
  if (p.status !== "closed") Object.assign(row, pick(p, "notional tp stop progress"));
  return row;
}
function positionDetail({detail}) {
  return {
    inventory:"demo", ...(detail.fills.length ? pick(detail, "realized fees funding") : {}),
    orders: detail.orders.map(o => pick(o, "id action price qty filled at execution cancelable cancelling submitting condition expires")),
    fills: detail.fills.map(f => pick(f, "id action at qty requested price role fee pnl decisionId cancelled")),
  };
}

function decisionRow(d) {
  const action = d.action === "WAIT" && d.side ? "HOLD" : d.action;
  const symbol = ["WAIT", "SKIP", "REVIEW", "ERROR", "PREVIEW", "REVISE", "ACK"].includes(action) ? null : "BTC";
  const success = action === "SKIP" ? null : !isIssue(d);
  const row = {...pick(d, "id stage trigger method conditional side leverage tokens latency"), at:d.time, action, ...(symbol?{symbol}:{}), success};
  return row;
}

function decisionDetail(d, positions) {
  const row = decisionRow(d);
  const results = {
    HOLD:"保持已有仓位，未提交新指令。",
    WAIT:d.stage==="CLOSE"?"已反馈上一回合结果，暂不开启新仓。":"继续观察，未提交新指令。",
    ACK:"已反馈平仓结果，本次未申请开仓。",
    PREVIEW:"仅核算成本与风险，尚未授权交易。", REVISE:"本轮允许补充一次，尚未授权交易。",
    PROTECT:"已更新止损条件。", CANCEL:"已受理撤单指令。",
    OPEN:d.conditional?d.detail:"已受理开仓指令。", ADD:"已受理加仓指令。",
    REDUCE:"已受理减仓指令。", CLOSE:"已受理平仓指令。",
    REVIEW:d.outcome + "交易准则。" + (d.after || ""),
  };
  return {
    ...pick(row, "at stage trigger method conditional action symbol side leverage tokens latency"), success:row.success,
    ...pick(d, "model inputTokens outputTokens reason basis horizonMin"),
    result: row.success ? results[row.action] : d.detail || d.outcome,
    ...(positions.some(p => p.id === d.planId) ? {positionId:d.planId} : {}),
  };
}

function page(rows, params, filters, size, render) {
  const groups = Object.fromEntries(Object.entries(filters).map(([k, test]) => [k, rows.filter(test)]));
  const counts = Object.fromEntries(Object.entries(groups).map(([k, items]) => [k, items.length]));
  const kind = params.get("kind") || "all";
  if (!Object.hasOwn(groups, kind)) return null;
  const list = groups[kind];
  const focus = params.get("focus");
  const requested = focus ? 1 + Math.floor(list.findIndex(r => r.id === focus) / size) : Number(params.get("page") || 1);
  const page = Math.max(1, Math.min(Math.ceil(list.length / size), requested));
  return {page, counts, rows:list.slice((page - 1) * size, page * size).map(render)};
}

export function demoApi(data = createDemo()) {
  const positions = data.positions.filter(p => p.status !== "cancelled").map(demoPosition);
  const usage = pick(data.usage, "count reviews monthTokens projected confirmedTokens missingUsage");
  const summary = pick(data.summary, "initial realized opens longs shorts closed wins holding pending equity available unrealized");
  const status = {...pick(data,"strategy now model running"),health:pick(data.health,"book mark binance ai calendar")};

  return function route(url) {
    const {pathname, searchParams:q} = new URL(url, "http://localhost");
    const recent = at => inRange(at, Number(q.get("days")), data.now);
    switch (pathname) {
      case "/demo-api/settings":
        return {...example,equity:String(data.summary.equity)};
      case "/demo-api/status":
        if(q.get("view")==="account")return {...status,versions:{account:"readonly"}};
        if(q.get("view")==="settings")return {...status,versions:{settings:example.revision}};
        return {...status,versions:q.get("view")==="decisions"?{decisions:"demo"}:{positions:"demo",inventory:"demo"}};
      case "/demo-api/positions": {
        const rows = positions.filter(p => recent(p.opened) && (!q.has("side") || p.side === q.get("side")));
        const result = page(rows, q, {
          all:() => true, active:p => p.status !== "closed", closed:p => p.status === "closed",
        }, 8, positionRow);
        return result && {...result, summary, usage, inventory:"demo", seq:0};
      }
      case "/demo-api/position": {
        const p = positions.find(p => p.id === q.get("id"));
        return p && positionDetail(p);
      }
      case "/demo-api/decisions": {
        const rows = data.decisions.slice(0, 100).filter(d => recent(d.time) && (!q.has("until") || d.time < Number(q.get("until"))));
        return page(rows, q, {
          all:() => true, trades:d => ["OPEN","CLOSE","REDUCE","ADD","PROTECT","CANCEL","MANAGE"].includes(d.action),
          WAIT:d => ["WAIT","SKIP","ACK"].includes(d.action), REVIEW:d => d.action === "REVIEW", issues:isIssue,
          PLAN:d => d.stage==="PLAN", HOLD:d => d.stage==="HOLD", CLOSE:d => d.stage==="CLOSE",
          SKIP:d => d.action==="SKIP",
        }, 20, d => ({...decisionRow(d), summary:d.reason.length <= 24 ? d.reason : d.reason.slice(0,23) + "…"}));
      }
      case "/demo-api/decision": {
        const d = data.decisions.find(d => d.id === q.get("id"));
        return d && decisionDetail(d, positions);
      }
    }
  };
}

export function previewPlugin() {
  return {
    name:"hyperfly-dev-preview", apply:"serve",
    configureServer(server) {
      const route = demoApi();
      server.middlewares.use((req, res, next) => {
        if (!req.url.startsWith("/demo-api/")) return next();
        const response = req.method === "GET" && localRequest(req) && route(req.url);
        res.writeHead(response ? 200 : 404, {
          "Content-Type":"application/json; charset=utf-8", "Cache-Control":"no-store",
          "Cross-Origin-Resource-Policy":"same-origin",
        });
        res.end(JSON.stringify(response || {error:"NOT_FOUND"}));
      });
    },
  };
}

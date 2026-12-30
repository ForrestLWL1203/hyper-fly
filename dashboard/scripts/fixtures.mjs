// Local, deterministic sample ledger. No prices, credentials or controls from a real account.
const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const MARK = 88_864;
const MODEL = 'DeepSeek';
const round = (n, digits = 8) => Number(n.toFixed(digits));
const sum = (rows, key) => round(rows.reduce((n, row) => n + row[key], 0));
const newest = (a, b) => b.at - a.at;

// Minutes ago, entry, exit, side, duration in minutes and exit mechanism.
// A limit-only attempt has no exit price, fills, fees or PnL.
const history = [
  [278, 88918, 88027, 'SHORT', 92, 'TP'],
  [488, 88720, null, 'LONG', 12, 'CANCEL'],
  [715, 87916, 87422, 'LONG', 61, 'STOP'],
  [1558, 86104, 87816, 'LONG', 161, 'CLOSE'],
  [2297, 87121, 86418, 'SHORT', 84, 'CLOSE'],
  [2762, 86354, 86892, 'SHORT', 49, 'STOP'],
  [3452, 85071, 86385, 'LONG', 145, 'TP'],
  [4135, 85326, 85047, 'LONG', 46, 'CLOSE'],
  [5310, 84683, 85502, 'LONG', 89, 'CLOSE'],
  [5991, 86947, 85126, 'SHORT', 206, 'TP'],
  [6690, 87486, null, 'SHORT', 16, 'CANCEL'],
  [7306, 85925, 86594, 'SHORT', 74, 'STOP'],
  [8376, 87075, 85964, 'SHORT', 133, 'CLOSE'],
  [9442, 84356, 86084, 'LONG', 174, 'TP'],
  [10826, 84692, 84266, 'LONG', 33, 'CLOSE'],
  [11539, 86143, 84995, 'SHORT', 88, 'CLOSE'],
  [12810, 86728, 85961, 'LONG', 105, 'STOP'],
  [14113, 84838, 86704, 'LONG', 244, 'TP'],
  [15725, 85876, 84925, 'SHORT', 118, 'CLOSE'],
  [17192, 85103, 85733, 'LONG', 52, 'CLOSE'],
  [18657, 84772, 85126, 'SHORT', 45, 'CLOSE'],
  [19903, 83357, 84495, 'LONG', 136, 'TP'],
];

const reasons = {
  LONG: [
    '回踩前高后买盘补回，主动买入量连续两轮放大。',
    '下探时卖单被吸收，价格重新站上区间上沿。',
    '突破后价格守住前高，买方成交占比继续上升。',
  ],
  SHORT: [
    '反弹未能收复前低，主动卖单再次占优。',
    '上方卖盘持续补量，追买成交逐步减弱。',
    '放量跌破区间下沿，反抽时成交量明显缩小。',
  ],
};

const reviews = [
  ['放量突破后，等价格再次回到原来的挂单价。',
   '突破有持续成交支持时，可在回踩企稳后小仓试单。若点差扩大，继续等待。',
   '两次回踩都在限价前反弹，改为同时观察主动成交和回踩深度。'],
  ['持仓后，成交量下降时优先减仓。',
   '缩量时先看价格能否守住原支撑。若主动卖盘增强，再评估减仓。',
   '两次减仓后趋势继续，保留原有保护，减少单凭缩量退出。'],
  ['下一轮复核时检查挂单与盘口的距离。',
   '下一轮复核时检查挂单与盘口的距离。',
   '近两次挂单样本不足，暂时保留现有准则。'],
];

function usageOf(rows, now) {
  const calls = rows.filter(d => d.source === 'AI');
  const trades = calls.filter(d => d.action !== 'REVIEW');
  const offset = 8 * HOUR;
  const date = new Date(now + offset);
  const start = Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), 1) - offset;
  const end = Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 1) - offset;
  const monthTokens = sum(calls.filter(d => d.time >= start), 'tokens');
  const elapsed = now - Math.max(start, calls.at(-1).time);
  return {
    count: trades.length, reviews: calls.length - trades.length, tokens: sum(calls, 'tokens'),
    inputTokens: sum(calls, 'inputTokens'), outputTokens: sum(calls, 'outputTokens'),
    monthTokens, projected: elapsed >= DAY ? monthTokens + Math.round(monthTokens * (end - now) / elapsed) : null,
    avgLatency: Math.round(sum(trades, 'latency') / trades.length),
  };
}

export function createDemo(strategy = 'aggressive', now = Date.now()) {
  const fast = strategy === 'aggressive';
  const positions = [];
  const decisions = [];
  const ago = m => now - Math.round(m * MINUTE);
  const prefix = fast ? 'A' : 'C';
  let orderNumber = 0;

  function decision(p, time, trigger, action, outcome, reason, extra = {}) {
    const i = decisions.length + (fast ? 1 : 4);
    const review = action === 'REVIEW';
    const inputTokens = (review ? 3138 : 1736) + (i * 173) % 617;
    const outputTokens = (review ? 1182 : 289) + (i * 79) % 346;
    const row = {
      id: prefix + '-D' + (4100 + i), time, action, trigger, outcome, reason,
      planId: p?.id ?? null, side: p?.side ?? null, qty: null, price: null,
      execution: null, stop: p?.stop ?? null, leverage: p?.leverage ?? null,
      tokens: inputTokens + outputTokens, inputTokens, outputTokens,
      latency: (review ? 6300 : 1680) + (i * 823) % 3230, model: MODEL,
      nextMin: review ? null : [5, 8, 12, 15][i % 4],
      fee: round((inputTokens * 2 + outputTokens * 8) / 1e6, 6), currency: 'CNY',
      detail: null, source: 'AI', before: null, after: null, ...extra,
    };
    decisions.push(row);
    return row;
  }

  function position(status, side, opened, entry, qty, stop, price = MARK) {
    const p = {
      id: prefix + '-' + (1024 - positions.length), symbol: 'BTC', side, status, leverage: 5,
      opened, closed: null, entry, price, qty, pnl: null, realized: 0, fees: 0, funding: 0,
      notional: round(qty * (status === 'held' ? price : entry)), exposure: null, stop, tp: null,
      reason: '', orders: [], events: [],
    };
    positions.push(p);
    return p;
  }

  function order(p, action, price, qty, execution, d, at, status = '已成交') {
    const o = {
      id: prefix + '-O' + (5700 + orderNumber++), action, price, qty, execution,
      at: at ?? d.time + d.latency + 100, status, active: status === '挂单中',
      filled: status === '已成交' ? qty : 0, decisionId: d?.id ?? null,
    };
    p.orders.push(o);
    return o;
  }

  function event(p, at, action, source, note, details = {}) {
    p.events.push({
      at, action, source, role: null, price: null, qty: null, fee: null, pnl: null, note,
      decisionId: null, orderId: null, ...details,
    });
  }

  function fill(p, o, at, source, note, qty = o.qty, price = o.price) {
    const maker = o.execution === 'ALO';
    const fee = round(qty * price * (maker ? 0.00015 : 0.00045));
    const reducing = ['CLOSE', 'TP', 'STOP', 'REDUCE'].includes(o.action);
    const delta = (price - p.entry) * (p.side === 'LONG' ? 1 : -1);
    const gross = reducing ? round(delta * qty) : 0;
    p.fees = round(p.fees + fee);
    p.realized = round(p.realized + gross - fee);
    event(p, at, o.action, source, note, {
      role: maker ? 'Maker' : 'Taker', price, qty, fee, pnl: round(gross - fee),
      decisionId: o.decisionId, orderId: o.id,
    });
  }

  function settleFunding(p, at, qty) {
    const amount = round(qty * p.entry * 0.0000125 * (p.side === 'LONG' ? -1 : 1));
    p.funding = round(p.funding + amount);
    p.realized = round(p.realized + amount);
    event(p, at, 'FUNDING', '程序', amount < 0 ? '支付资金费' : '收取资金费', { pnl: amount, qty });
  }

  if (fast) {
    // Two partial fills share the same initial intent. All amounts use the weighted entry.
    const p = position('held', 'LONG', ago(86), 87240, 0.075, 85420);
    p.reason = '突破回踩后主动买盘恢复，分批建立多仓。';
    const start = decision(p, ago(87.25), '价格提醒', 'OPEN', '已成交', p.reason,
      { qty: 0.04, price: 86520, execution: 'ALO', detail: '以 4 小时突破为依据，回踩跌破前低时退出。' });
    const initial = order(p, 'OPEN', 86520, 0.04, 'ALO', start);
    fill(p, initial, p.opened, 'AI', '首单部分成交', 0.025);
    fill(p, initial, p.opened + 6800, 'AI', '首单余量成交', 0.015);
    decision(p, ago(73.25), '定时唤醒', 'WAIT', '已执行', '短时缩量，价格仍在突破位上方。', {
      detail: '关注下一次回踩时买单能否继续承接。', nextMin: 12,
    });
    p.stop = 87480;
    const add = decision(p, ago(59.75), '成交放量', 'ADD', '已成交',
      '主动买入放量，抬高保护价后加仓。', { qty: 0.05, price: 87816, execution: 'IOC' });
    event(p, add.time + add.latency, 'PROTECT', '程序', '加仓前同步收紧保护', { price: p.stop, decisionId: add.id });
    const addOrder = order(p, 'ADD', add.price, add.qty, add.execution, add);
    fill(p, addOrder, addOrder.at, 'AI', '突破后顺势加仓');
    const take = decision(p, ago(38.5), '价格提醒', 'REDUCE', '已成交',
      '接近前高，追买放缓，先兑现部分利润。', { qty: 0.015, price: 88510, execution: 'IOC' });
    const reduceOrder = order(p, 'REDUCE', take.price, take.qty, take.execution, take);
    fill(p, reduceOrder, reduceOrder.at, 'AI', '部分止盈');
    for (let at = Math.ceil(p.opened / HOUR) * HOUR; at <= now; at += HOUR) {
      settleFunding(p, at, at < addOrder.at ? 0.04 : at < reduceOrder.at ? 0.09 : 0.075);
    }
    p.stop = 87860;
    const protect = decision(p, ago(26.75), '定时唤醒', 'PROTECT', '已执行',
      '回踩低点抬高，上移止损保护浮盈。', { detail: '标记价保护从 87,480 收紧至 87,860，覆盖剩余多仓。' });
    event(p, protect.time + protect.latency, 'PROTECT', 'AI', '上移止损保护浮盈', { price: p.stop, decisionId: protect.id });
    p.tp = 89680;
    const tp = decision(p, ago(18.25), '定时唤醒', 'CLOSE', '已挂单',
      '前高附近卖单集中，在阻力下沿挂出止盈单。', { qty: p.qty, price: p.tp, execution: 'ALO' });
    order(p, 'TP', p.tp, p.qty, 'ALO', tp, undefined, '挂单中');
    p.stop = 88020;
    const bid = decision(p, ago(7.25), '价格提醒', 'ADD', '已挂单',
      '回踩时买盘仍有承接，在支撑上方等限价成交。', {
        qty: 0.012, price: 88420, execution: 'ALO', nextMin: 6,
        detail: '保护价已上移至 88,020。若买盘撤退且卖出加速，撤回加仓委托。',
      });
    order(p, 'ADD', bid.price, bid.qty, 'ALO', bid, undefined, '挂单中');
    event(p, bid.time + bid.latency, 'PROTECT', '程序', '挂单前同步收紧保护', { price: p.stop, decisionId: bid.id });
    decision(p, ago(1.25), '定时唤醒', 'WAIT', '已执行',
      '主动买盘仍占优，维持多仓和现有委托。', {
        detail: '近 15 分钟成交量较前一窗口增加 18%，上方卖压尚未突破。继续观察回踩时支撑能否守住。', nextMin: 8,
      });
    p.pnl = round((MARK - p.entry) * p.qty);
  } else {
    const p = position('pending', 'SHORT', ago(6.2), 89180, 0.009, 90260);
    p.reason = '反弹接近上方阻力，等待挂空成交。';
    const d = decision(p, p.opened - 3800, '价格提醒', 'OPEN', '已挂单', p.reason, {
      qty: p.qty, price: p.entry, execution: 'ALO', nextMin: 8,
      detail: '卖盘在前高附近持续补量。若价格未触及限价，不主动追空。',
    });
    p.opened = order(p, 'OPEN', p.entry, p.qty, 'ALO', d, undefined, '挂单中').at;
  }

  history.forEach(([minutes, open, exit, side, duration, kind], i) => {
    const sign = side === 'LONG' ? 1 : -1;
    const entry = open + (fast ? 0 : sign * (i % 3 - 1) * 28);
    const qty = (fast ? [0.045, 0.032, 0.048, 0.04, 0.026] : [0.008, 0.009, 0.01, 0.006, 0.011])[i % 5];
    const stop = kind === 'STOP' ? exit + sign * 7 : entry - sign * (840 + 40 * (i % 6));
    const opened = ago(minutes + (fast ? 0 : 5) + (i * 13 % 59) / 60);
    const cancelled = kind === 'CANCEL';
    const p = position(cancelled ? 'cancelled' : 'closed', side, opened, entry, qty, stop, cancelled ? null : exit);
    p.closed = opened + duration * MINUTE;
    const method = cancelled || i % 3 !== 2 ? 'ALO' : 'IOC';
    const d = decision(p, opened - (method === 'ALO' ? 51400 : 8000), '定时唤醒', 'OPEN',
      cancelled ? '已撤单' : '已成交', reasons[side][i % 3], { qty, price: entry, execution: method });
    const o = order(p, 'OPEN', entry, qty, method, d, undefined, cancelled ? '已撤单' : '已成交');
    if (cancelled) {
      p.opened = o.at;
      p.reason = '价格偏离委托区间，撤回未成交限价单。';
      const cancel = decision(p, p.closed - 8000, '挂单偏离', 'CANCEL', '已撤单', p.reason, { qty, price: entry });
      event(p, p.closed, 'CANCEL', 'AI', '未成交，撤回全部数量', { orderId: o.id, decisionId: cancel.id });
      return;
    }
    fill(p, o, opened, 'AI', '首笔开仓');
    for (let at = Math.ceil(opened / HOUR) * HOUR; at < p.closed; at += HOUR) settleFunding(p, at, qty);
    decision(p, opened + 10 * MINUTE, '定时唤醒', 'WAIT', '已执行',
      sign === 1 ? '回踩未破支撑，保留原有多仓。' : '反弹未收复前低，继续持有空单。', { nextMin: 10 });
    const manual = i === 4;
    let intent = null;
    if (kind === 'TP') {
      p.tp = exit;
      p.reason = '限价止盈成交';
      intent = decision(p, opened + 18 * MINUTE, '价格提醒', 'CLOSE', '已成交',
        '价格靠近目标区间，挂限价单兑现收益。', { price: exit, qty, execution: 'ALO' });
    } else if (kind === 'STOP') {
      p.reason = '标记价触发保护止损';
      decision(p, opened + 23 * MINUTE, '定时唤醒', 'WAIT', '已执行',
        '短时波动加剧，暂不加仓，保留原止损。', { nextMin: 5 });
    } else if (manual) {
      p.reason = '手动平仓';
    } else {
      p.reason = sign * (exit - entry) > 0 ? '主动止盈' : '主动止损';
      intent = decision(p, p.closed - 8000, '价格提醒', 'CLOSE', '已成交',
        sign * (exit - entry) > 0 ? '动能衰减，市价兑现剩余收益。' : '成交方向反转，原入场依据失效，提前退出。',
        { price: exit, qty, execution: 'IOC' });
    }
    const close = order(p, kind === 'STOP' ? 'CLOSE' : kind, exit, qty, kind === 'TP' ? 'ALO' : 'IOC',
      intent, intent ? undefined : p.closed - 100);
    fill(p, close, p.closed, manual ? '手动' : kind === 'CLOSE' ? 'AI' : '程序', p.reason);
    if (kind === 'STOP') p.events.at(-1).action = 'STOP';
    p.pnl = p.realized;
  });

  reviews.forEach(([before, after, reason], i) => {
    decision(null, ago([137, 7855, 15288][i]), '周期复盘', 'REVIEW', before === after ? '已保留' : '已更新', reason,
      { before, after, nextMin: null, detail: before === after ? '保留当前交易准则。' : '本次变更仅影响后续判断，仓位和风控上限保持不变。' });
  });
  decision(null, ago(320), '定时唤醒', 'WAIT', '已执行', '买卖成交接近平衡，等待方向更明确。');
  decision(null, ago(366), '定时唤醒', 'OPEN', '已拒绝', '突破后主动买量回升，尝试回踩做多。',
    { side: 'LONG', qty: fast ? 0.072 : 0.018, price: 88296, stop: 87340, execution: 'ALO', leverage: 5,
      detail: '委托名义金额超过首仓上限，程序未提交订单。' });

  let cash = 5000, high = cash, drawdown = 0;
  for (const p of [...positions].reverse()) {
    p.orders.sort((a, b) => b.at - a.at);
    p.events.sort(newest);
    cash = round(cash + p.realized);
    const equity = cash + (p.status === 'held' ? p.pnl : 0);
    high = Math.max(high, equity);
    drawdown = Math.max(drawdown, (high - equity) / high * 100);
    if (p.status !== 'cancelled') p.exposure = round(p.notional / equity, 4);
  }
  const held = positions.find(p => p.status === 'held');
  const filled = positions.filter(p => p.status === 'held' || p.status === 'closed');
  const active = positions.flatMap(p => p.orders.filter(o => o.active));
  const reserve = active.filter(o => ['OPEN', 'ADD'].includes(o.action))
    .reduce((n, o) => n + o.qty * (MARK / 5 + o.price * 0.00015), 0);
  const realized = sum(filled, 'realized');
  const unrealized = held?.pnl ?? 0;
  const equity = round(5000 + realized + unrealized);
  const summary = {
    initial: 5000, equity, available: round(equity - (held?.notional || 0) / 5 - reserve), realized, unrealized,
    fees: sum(filled, 'fees'), funding: sum(filled, 'funding'), drawdown: round(drawdown, 3),
    opens: filled.length, longs: filled.filter(p => p.side === 'LONG').length, shorts: filled.filter(p => p.side === 'SHORT').length,
    closed: filled.filter(p => p.status === 'closed').length, wins: filled.filter(p => p.status === 'closed' && p.pnl > 0).length,
    holding: held ? 1 : 0, pending: active.length,
  };
  decisions.sort((a, b) => b.time - a.time);
  return {
    strategy, now, model: MODEL, running: true, summary, positions, decisions, usage: usageOf(decisions, now),
    health: { book: '正常', mark: '正常', binance: '正常', ai: '正常', calendar: '正常' },
  };
}

export function inRange(at, days, now) {
  if (!days) return true;
  const day = n => Math.floor((Number(n) + 8 * 3600000) / 86400000);
  return at != null && day(at) >= day(now) - days + 1;
}

export function isIssue(d) {
  return d.action === "ERROR" || /拒绝|失败|超时|异常|被拒|未通过|过期|无效|中断/.test(d.outcome);
}

// Only the Vite preview uses a raw journal.
export function demoPosition(p) {
  const orders = p.orders.filter(o => o.active).map(o => ({...o, cancelable: o.status !== "撤单中"}));
  const all = new Map(p.orders.map(o => [o.id, o]));
  const fills = new Map();
  for (const e of p.events) {
    if (!e.role) continue;
    const order = all.get(e.orderId);
    const row = fills.get(e.orderId);
    if (row) {
      const qty = row.qty + e.qty;
      row.price = (row.price * row.qty + e.price * e.qty) / qty;
      row.qty = qty;
      row.fee += e.fee;
      row.pnl += e.pnl;
      row.at = Math.max(row.at, e.at);
    } else {
      fills.set(e.orderId, {
        ...e, id: e.orderId, action: e.source === "手动" ? "MANUAL" : e.action,
        requested: order.qty, cancelled: !order.active && order.filled < order.qty,
      });
    }
  }
  const entry = orders.find(o => o.action === "OPEN");
  const pending = p.status === "pending";
  return {
    ...p, pending: orders.length, qty: pending ? 0 : p.qty, notional: pending ? 0 : p.notional,
    progress: entry && {filled: entry.filled, qty: entry.qty},
    detail: {
      orders, fills: [...fills.values()].sort((a,b) => b.at - a.at),
      realized: p.realized, fees: p.fees, funding: p.funding,
    },
  };
}

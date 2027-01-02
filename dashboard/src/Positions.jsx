import React, {Fragment, useMemo} from "react";
import {FiArrowUpRight, FiChevronRight, FiShield} from "react-icons/fi";
import {Chip, Contract, Info, Pnl, Side} from "./shared";
import {actionColors, labels, money, orderType, price, quantity, stamp} from "./data";
import {fillProgress, orderRows, orderStatus, positionStatus} from "./positionData.js";
import "./positions.css";

const statusColors = {held:"green", pending:"amber", closed:"gray", cancelled:"gray", exiting:"orange"};

function Columns({widths, phone}) {
  return <colgroup>{widths.map((width, i) => <col key={i}
    style={{"--col-width":width + "%", "--phone-width":phone[i] + "%"}}/>)}</colgroup>;
}

function Tag({action, resting}) {
  if (action === "MANUAL") return <Chip color="red">手动平仓</Chip>;
  return <Chip color={resting && action === "TP" ? "blue" : actionColors[action]}>
    {labels[action] || action}
  </Chip>;
}

function Progress({filled, requested}) {
  const ratio = fillProgress(filled, requested);
  if (!ratio) return <span className="muted">—</span>;
  return <span className="pos-progress" title={quantity(filled) + " / " + quantity(requested) + " BTC"}>
    <progress max="100" value={ratio.percentage} aria-label="成交进度" aria-valuetext={ratio.label}/>
    <span className={ratio.percentage === 100 ? "positive" : ""}>{ratio.label}</span>
  </span>;
}

function Amount({p}) {
  const progress = p.progress;
  // A later reduction can leave a net holding different from the entry's filled quantity.
  if (!progress || Number(progress.filled) !== Number(p.qty)) return quantity(p.qty);
  return <span className="pos-amount">
    <span>{quantity(p.qty)} <span className="muted">/ {quantity(progress.qty)}</span></span>
    <Progress filled={progress.filled} requested={progress.qty}/>
  </span>;
}

function EntryStatus({awaiting, children}) {
  if (!awaiting) return children;
  return <span className="pos-pair">{children}<small className="muted">未挂单</small></span>;
}

function TriggerLimit({side, value}) {
  return <span className="stack">
    <span className="muted">{side === "SHORT" ? "触发后最低卖价" : "触发后最高买价"}</span>
    <span>{price(value)}</span>
  </span>;
}

function Protection({p}) {
  if (p.status === "closed" || p.status === "cancelled") return null;
  const pending = p.status === "pending";
  const status = pending ? "首笔成交后生效" : p.status === "exiting" ? "退出中" :
    p.stop == null ? "待确认" : "待触发 · 覆盖 " + quantity(p.qty) + " " + p.symbol;
  return <span className="pos-protection">
    <FiShield size={14}/>程序止损 {price(p.stop)}<span>·</span>{status}
  </span>;
}

function OrderQuantity({order, fill}) {
  const filled = order?.filled ?? fill.qty;
  const requested = order?.qty ?? fill.requested;
  const partial = Number(filled) > 0 && Number(filled) < Number(requested);
  return <div className="pos-size">
    <span>{quantity(filled)}{(order || partial) && <span className="muted"> / {quantity(requested)}</span>}</span>
    {partial && <div className="pos-remainder">
      <Progress filled={filled} requested={requested}/>
      {order && <small>剩 {quantity(requested - filled)}</small>}
    </div>}
  </div>;
}

function OrderLine({p, order, fill, ask, locked, showDecision}) {
  const status = orderStatus(order, fill);
  const awaiting = order?.condition && !order.ended && !order.cancelling && !fill;
  const cancel = order?.cancelable && !order.cancelling;
  const decision = fill?.decisionId ?? order?.decisionId;
  return <tr className={order && !order.ended ? "working" : undefined}>
    <td><Tag action={fill?.action ?? order.action} resting={!!order}/></td>
    <td><EntryStatus awaiting={awaiting}>
      <span className="pos-state">{status}</span>
    </EntryStatus></td>
    <td><div className="pos-pair">
      {awaiting ? <TriggerLimit side={p.side} value={order.price}/> :
        order && <span><small>委</small>{price(order.price)}</span>}
      {fill && <span><small>均</small>{price(fill.price)}</span>}
    </div></td>
    <td><OrderQuantity order={order} fill={fill}/></td>
    <td><div className="pos-pair">
      {order && <span>{awaiting ? "触发后 IOC" : order.execution}</span>}
      {fill && <span>{orderType(fill.role)}</span>}
    </div></td>
    <td className="pos-fee">{money(fill?.fee)}</td>
    <td>{fill ? <Pnl v={fill.pnl}/> : "—"}</td>
    <td className="pos-when"><div className="pos-pair">
      {order && <span>{fill && <small>委</small>}{stamp(order.at,"full")}</span>}
      {fill && <span>{order && <small>成</small>}{stamp(fill.at,"full")}</span>}
    </div></td>
    <td><div className="pos-actions">
      {decision && <button className="link" aria-label="查看关联决策"
        onClick={() => showDecision(decision)}>决策<FiArrowUpRight size={13}/></button>}
      {cancel && <button className="link negative" disabled={locked}
        onClick={() => ask(p, order)}>{awaiting ? "撤销" : "撤单"}</button>}
      {!decision && !cancel && "—"}
    </div></td>
  </tr>;
}

function OrderTable({p, detail, ...props}) {
  const rows = useMemo(() => orderRows(detail), [detail]);
  return <>
    <div className="pos-heading">
      <b>订单明细</b>
      <Protection p={p}/>
      {!!detail.fills.length && <span className="pos-totals">
        <span>已实现 <Pnl v={detail.realized}/></span>
        <span>手续费 {money(detail.fees)}</span><span>资金费 {money(detail.funding,true)}</span>
      </span>}
    </div>
    {detail.orders.filter(o => o.condition).map(o =>
      <div key={o.id} className="pos-condition">触发条件 · HL 成交价{o.condition} · {stamp(o.expires,"full")} 到期</div>)}
    {detail.ended?.map((o,i) =>
      <div key={i} className="pos-condition">{o.reason} · {o.condition} · 原定到期 {stamp(o.expires,"full")}</div>)}
    <table className="pos-lines" aria-label="订单明细">
      <Columns widths={[8,9,13,16,11,9,11,14,9]} phone={[6.6,6.4,9.3,12.2,15,14,11,15,10.5]}/>
      <thead><tr>
        <th>类型</th><th>状态</th><th><span className="pos-long">委托价 / 成交均价</span><span className="pos-short">价格</span></th>
        <th>已成交 / 委托量<span className="pos-long"> ({p.symbol})</span></th><th>执行方式</th>
        <th>手续费</th><th>净盈亏变动</th><th>委托 / 成交时间</th><th>操作</th>
      </tr></thead>
      <tbody>{rows.map(({order, fill}, i) =>
        <OrderLine key={order?.id ?? fill?.id ?? i} {...{p,order,fill,...props}}/>)}</tbody>
    </table>
  </>;
}

function Details({detail, detailError, retryDetail, ...props}) {
  if (detailError) return <div className="pos-info" role="alert">
    {detailError}{retryDetail && <button className="link" onClick={retryDetail}>重试</button>}
  </div>;
  if (!detail) return <div className="pos-info" role="status">正在读取明细…</div>;
  if (!detail.orders.length && !detail.fills.length && !detail.ended?.length) return <div className="pos-info">暂无委托或成交明细</div>;
  return <OrderTable detail={detail} {...props}/>;
}

function RowAction({p, show, shown, ask, locked}) {
  if (p.status === "held") return <button className="link negative" disabled={locked || p.price == null}
    title={p.price == null ? "暂无有效标记价" : undefined} onClick={() => ask(p)}>平仓</button>;
  return <button className="link" onClick={show}>{shown ? "收起" : "详情"}</button>;
}

function Position({p, shown, toggle, ...props}) {
  const show = () => toggle(p.id);
  const ended = p.status === "cancelled", closed = p.status === "closed" || ended, pending = p.status === "pending";
  const awaiting = pending && p.awaiting;
  return <Fragment>
    <tr className={"main-row position-row" + (shown ? " expanded" : "")}
      onClick={e => {if (!e.target.closest("button")) show()} }>
      <td className="col-caret">
        <button className="iconbtn" aria-expanded={shown} onClick={show}
          aria-label={(shown ? "收起" : "展开") + p.symbol + " " + stamp(p.opened)}><FiChevronRight/></button>
      </td>
      <td className="pos-contract"><Contract symbol={p.symbol}/></td>
      <td className="pos-side"><Side side={p.side} leverage={p.leverage}/></td>
      <td className="pos-status"><EntryStatus awaiting={awaiting}>
        <Chip color={statusColors[p.status]}>{positionStatus(p)}</Chip>
      </EntryStatus></td>
      <td className="pos-qty"><Amount p={p}/></td>
      <td className="pos-entry">
        {awaiting ? <TriggerLimit side={p.side} value={p.entry}/> :
          pending || ended ? <><span className="muted">委 </span>{price(p.entry)}</> : <b>{price(p.entry)}</b>}
      </td>
      <td className="pos-price"><b>{price(p.price)}</b></td>
      <td className="pos-notional">{closed ? <span className="muted">—</span> : <b>{money(p.notional)}</b>}</td>
      <td className="pos-protect">
        {closed ? <span className="muted">—</span> : <span className="stack">
          <span title={p.tp == null ? undefined : "多档止盈显示下一档，展开可查看各档委托。"}><small className="positive">盈</small>{p.tp == null ? "未设置" : price(p.tp)}</span>
          <span><small className="negative">损</small>{price(p.stop)}</span>
        </span>}
      </td>
      <td className="pos-pnl"><Pnl v={p.pnl}/></td>
      <td className="pos-times">
        <span className="stack">
          <span><small>{p.awaiting || ended ? "登记" : pending ? "挂" : "开"}</small>{stamp(p.opened)}</span>
          {p.closed != null && <span className="muted"><small>平</small>{stamp(p.closed)}</span>}
        </span>
      </td>
      <td className="pos-action"><RowAction {...{p,show,shown,...props}}/></td>
    </tr>
    {shown && <tr className="detail-row"><td colSpan={12}>
      <div className="pos-detail"><Details p={p} {...props}/></div>
    </td></tr>}
  </Fragment>;
}

export function Positions({rows, expanded, ...props}) {
  return <table className="main-grid inventory" aria-label="持仓记录">
    <Columns widths={[2.7,6.3,8,7,10,9.5,9.5,10,10,9,12,6]}
      phone={[3,6.5,8,7.5,11.5,9.5,9,9.5,10,8.5,11,6]}/>
    <thead><tr>
      <th aria-label="展开"></th><th>合约</th><th>方向 / 杠杆</th><th>状态</th>
      <th>数量 (BTC)<Info text="持仓显示实际数量，已平仓显示累计入场量。开仓挂单未完成时，进度按已成交量与原委托量计算。"/></th>
      <th>委托 / 开仓均价</th><th>标记 / 平仓价</th>
      <th>名义敞口<Info text="按实际持仓数量和标记价计算。未成交的委托不计入。"/></th>
      <th>止盈 / 止损</th>
      <th>盈亏<Info text="持仓显示浮动盈亏，已平仓显示扣除手续费并计入资金费的回合净盈亏。"/></th>
      <th>开 / 平仓时间</th><th>操作</th>
    </tr></thead>
    <tbody>{rows.map(p => <Position key={p.id} p={p} shown={expanded === p.id} {...props}/>)}</tbody>
  </table>;
}

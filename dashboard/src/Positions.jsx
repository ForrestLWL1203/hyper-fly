import React, {Fragment, useRef} from "react";
import {FiArrowUpRight, FiChevronRight, FiShield} from "react-icons/fi";
import {Chip, Contract, Info, Pnl, Side} from "./shared";
import {actionColors, labels, money, orderType, price, quantity, stamp} from "./data";
import {fillProgress, positionStatus} from "./positionData.js";
import "./positions.css";

const statusColors = {held:"green", pending:"amber", closed:"gray", exiting:"orange"};

function Columns({widths}) {
  return <colgroup>{widths.map((width, i) => <col key={i} style={{width: width + "%"}}/>)}</colgroup>;
}

function Tag({action, resting}) {
  if (action === "MANUAL") return <Chip color="red">手动平仓</Chip>;
  return <Chip color={resting && action === "TP" ? "blue" : actionColors[action]}>
    {labels[action] || action}
  </Chip>;
}

function Progress({filled, requested, cancelled}) {
  const ratio = fillProgress(filled, requested);
  if (!ratio) return <span className="muted">—</span>;
  return <span className="pos-progress" title={quantity(filled) + " / " + quantity(requested) + " BTC"}>
    <progress max="100" value={ratio.percentage} aria-label="成交进度" aria-valuetext={ratio.label}/>
    <span className={ratio.percentage === 100 ? "positive" : ""}>{ratio.label}</span>
    {cancelled && ratio.percentage < 100 && <small>余量已撤</small>}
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

function Protection({p}) {
  if (p.status === "closed") return null;
  const pending = p.status === "pending";
  const status = pending ? "首笔成交后生效" : p.status === "exiting" ? "退出中" :
    p.stop == null ? "待确认" : "待触发 · 覆盖 " + quantity(p.qty) + " " + p.symbol;
  return <span className="pos-protection">
    <FiShield size={14}/>程序止损 {price(p.stop)}<span>·</span>{status}
  </span>;
}

function Cancel({p, order, ask, locked}) {
  return <button className="link negative" disabled={locked || !order.cancelable}
    title={!order.cancelable ? "当前委托不可撤销" : undefined}
    onClick={() => ask(p, order)}>撤单</button>;
}

function Orders({p, orders, ask, locked}) {
  const pending = orders.find(o => o.condition);
  return <>
    <div className="pos-heading">
      <b>活动委托</b>
      {pending && <span className="muted">本地待触发 · HL 成交价{pending.condition} · {stamp(pending.expires,"full")} 到期</span>}
      <Protection p={p}/>
    </div>
    <table className="pos-lines pos-orders" aria-label="活动委托">
      <Columns widths={[14,8,11,14,16,14,14,9]}/>
      <thead><tr>
        <th>委托时间</th><th>类型</th><th>委托价</th><th>已成交 / 委托量 ({p.symbol})</th>
        <th>成交进度</th><th>剩余数量 ({p.symbol})</th><th>执行方式</th><th>操作</th>
      </tr></thead>
      <tbody>{orders.map(o => <tr key={o.id}>
        <td className="pos-when">{stamp(o.at,"full")}</td>
        <td className="pos-kind"><Tag action={o.action} resting/></td>
        <td className="pos-value">{price(o.price)}</td>
        <td className="pos-fill-qty">
          <span className="pos-mobile">已成交 </span>{quantity(o.filled)}
          <span className="muted"> / {quantity(o.qty)}</span><span className="pos-mobile"> {p.symbol}</span>
        </td>
        <td className="pos-rate"><Progress filled={o.filled} requested={o.qty}/></td>
        <td className="pos-left">
          <span className="pos-mobile">剩余 </span>{quantity(o.qty - o.filled)}<span className="pos-mobile"> {p.symbol}</span>
        </td>
        <td className="pos-execution" title={o.execution === "GTC" ? "限价内立即吃单，余量挂单。按每次实际成交方式计费。" : undefined}>{o.condition ? "触发后 IOC" : orderType(o.execution)}</td>
        <td className="pos-command"><Cancel {...{p,order:o,ask,locked}}/></td>
      </tr>)}</tbody>
    </table>
  </>;
}

function Fills({p, detail, showDecision}) {
  return <>
    <div className="pos-heading">
      <b>成交明细</b>
      {!detail.orders.length && <Protection p={p}/>}
      <span className="pos-totals">
        <span>已实现 <Pnl v={detail.realized}/></span>
        <span>手续费 {money(detail.fees)}</span><span>资金费 {money(detail.funding,true)}</span>
      </span>
    </div>
    <table className="pos-lines pos-fills" aria-label="成交明细">
      <Columns widths={[14,8,11,14,16,9,8,11,9]}/>
      <thead><tr>
        <th>成交时间</th><th>操作</th><th>成交均价</th><th>成交量 ({p.symbol})</th><th>成交进度</th>
        <th>成交方式</th><th>手续费</th><th>净盈亏变动</th><th>关联决策</th>
      </tr></thead>
      <tbody>{detail.fills.map((f,i) => <tr key={f.at+"-"+i}>
        <td className="pos-when">{stamp(f.at,"full")}</td>
        <td className="pos-kind"><Tag action={f.action}/></td>
        <td className="pos-value"><span className="pos-mobile">× </span>{price(f.price)}</td>
        <td className="pos-fill-qty">{quantity(f.qty)}<span className="pos-mobile"> {p.symbol}</span></td>
        <td className="pos-rate"><Progress filled={f.qty} requested={f.requested} cancelled={f.cancelled}/></td>
        <td className="pos-execution">{orderType(f.role)}</td>
        <td className="pos-fee"><span className="pos-mobile">手续费 </span>{money(f.fee)}</td>
        <td className="pos-net"><Pnl v={f.pnl}/></td>
        <td className="pos-command">
          {f.decisionId ? <button className="link" aria-label="查看关联决策"
            onClick={() => showDecision(f.decisionId)}>查看<FiArrowUpRight size={13}/></button> : "—"}
        </td>
      </tr>)}</tbody>
    </table>
  </>;
}

function Details({p, detail, detailError, retryDetail, ...props}) {
  if (detailError) return <div className="pos-info" role="alert">
    {detailError}{retryDetail && <button className="link" onClick={retryDetail}>重试</button>}
  </div>;
  if (!detail) return <div className="pos-info" role="status">正在读取明细…</div>;
  if (!detail.orders.length && !detail.fills.length) return <div className="pos-info">暂无委托或成交明细</div>;
  return <>
    {!!detail.orders.length && <Orders orders={detail.orders} p={p} {...props}/>}
    {!!detail.fills.length && <Fills detail={detail} p={p} showDecision={props.showDecision}/>}
  </>;
}

function RowAction({p, show, shown, detail, ask, locked}) {
  if (p.status === "held") return <button className="link negative" disabled={locked || p.price == null}
    title={p.price == null ? "暂无有效标记价" : undefined} onClick={() => ask(p)}>平仓</button>;
  if (p.status === "pending" && shown && detail?.orders.length === 1) {
    return <Cancel p={p} order={detail.orders[0]} ask={ask} locked={locked}/>;
  }
  return <button className="link" onClick={show}>{shown ? "收起" : "详情"}</button>;
}

function Position({p, shown, toggle, ...props}) {
  const details = useRef(null);
  const show = () => toggle(p.id);
  const showOrders = () => {
    if (!shown) show();
    else details.current?.scrollIntoView({block:"nearest"});
  };
  const closed = p.status === "closed", pending = p.status === "pending";
  return <Fragment>
    <tr className={"main-row position-row" + (shown ? " expanded" : "")}
      onClick={e => {if (!e.target.closest("button")) show()} }>
      <td className="col-caret">
        <button className="iconbtn" aria-expanded={shown} onClick={show}
          aria-label={(shown ? "收起" : "展开") + p.symbol + " " + stamp(p.opened)}><FiChevronRight/></button>
      </td>
      <td className="pos-contract"><Contract symbol={p.symbol}/></td>
      <td className="pos-side"><Side side={p.side} leverage={p.leverage}/></td>
      <td className="pos-status"><Chip color={statusColors[p.status]}>{positionStatus(p)}</Chip></td>
      <td className="pos-qty" data-label={"数量 (" + p.symbol + ")"}><Amount p={p}/></td>
      <td className="pos-entry" data-label={pending ? "委托价" : "开仓均价"}>
        {pending ? <><span className="pos-desktop muted">委 </span>{price(p.entry)}</> : <b>{price(p.entry)}</b>}
      </td>
      <td className="pos-price" data-label={closed ? "平仓均价" : "标记价"}><b>{price(p.price)}</b></td>
      <td className="pos-notional" data-label="名义敞口">{closed ? <span className="muted">—</span> : <b>{money(p.notional)}</b>}</td>
      <td className="pos-associated" data-label="关联挂单">
        {p.pending > 0 ? <button className="pos-count" aria-label={"查看 " + p.pending + " 笔关联挂单"}
          onClick={showOrders}>{p.pending}</button> : <span className="muted">0</span>}
      </td>
      <td className={"pos-protect" + (closed ? " pos-desktop" : "")}>
        {closed ? <span className="muted">—</span> : <span className="stack">
          <span title={p.tp == null ? undefined : "多档止盈显示下一档，展开可查看活动委托。"}><small className="positive"><span className="pos-mobile">止</span>盈</small>{p.tp == null ? "未设置" : price(p.tp)}</span>
          <span><small className="negative"><span className="pos-mobile">止</span>损</small>{price(p.stop)}</span>
        </span>}
      </td>
      <td className="pos-pnl" data-label={closed ? "已实现盈亏" : "浮动盈亏"}><Pnl v={p.pnl}/></td>
      <td className="pos-times">
        <span className="stack">
          <span><small>{p.awaiting ? "登记" : pending ? "挂" : "开"}<span className="pos-mobile">{p.awaiting ? "于" : pending ? "单于" : "仓于"}</span></small>{stamp(p.opened)}</span>
          {p.closed != null && <span className="muted"><small>平<span className="pos-mobile">仓于</span></small>{stamp(p.closed)}</span>}
        </span>
      </td>
      <td className="pos-action"><RowAction {...{p,show,shown,...props}}/></td>
    </tr>
    {shown && <tr className="detail-row"><td colSpan={13}>
      <div className="pos-detail" ref={details}><Details p={p} {...props}/></div>
    </td></tr>}
  </Fragment>;
}

export function Positions({rows, expanded, ...props}) {
  return <table className="main-grid inventory" aria-label="持仓记录">
    <Columns widths={[2.6,6,7.3,6.3,10,8.6,9,9.2,6.8,9.3,8,11.3,5]}/>
    <thead><tr>
      <th aria-label="展开"></th><th>合约</th><th>方向 / 杠杆</th><th>状态</th>
      <th>数量 (BTC)<Info text="持仓显示实际数量，已平仓显示累计入场量。开仓挂单未完成时，进度按已成交量与原委托量计算。"/></th>
      <th>委托 / 开仓均价</th><th>标记 / 平仓价</th>
      <th>名义敞口<Info text="按实际持仓数量和标记价计算。未成交的委托不计入。"/></th>
      <th>关联挂单</th><th>止盈 / 止损</th>
      <th>盈亏<Info text="持仓显示浮动盈亏，已平仓显示扣除手续费并计入资金费的回合净盈亏。"/></th>
      <th>开 / 平仓时间</th><th>操作</th>
    </tr></thead>
    <tbody>{rows.map(p => <Position key={p.id} p={p} shown={expanded === p.id} {...props}/>)}</tbody>
  </table>;
}

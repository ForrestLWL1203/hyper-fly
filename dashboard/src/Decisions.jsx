import React from "react";
import {FiArrowUpRight,FiChevronRight} from "react-icons/fi";
import {Action,Dialog,Side} from "./shared";
import {decisionOutcome,number,seconds,stages,stamp} from "./data";
import {useResource} from "./useBoard";

const time=ms=>ms==null?"—":new Date(Number(ms)+8*3600000).getUTCFullYear()+"/"+stamp(ms,"full");
function outcome(d) {
  const {label,color}=decisionOutcome(d.success,d);
  if (d.action==="OPEN" && d.conditional && d.orderState && d.success) {
    return <b className={color} title={label}>已授权{d.result && " · "+label}</b>;
  }
  return <b className={color}>{label}</b>;
}

export function Decisions({rows,planning,show}){
  return <table className={"main-grid logbook"+(planning?" by-stage":"")} aria-label="决策记录">
    <thead><tr><th>决策时间</th><th>{planning?"决策阶段":"唤醒原因"}</th><th>{planning?"动作":"AI 动作"}</th>
      <th>{planning?"交易方法":"标的"}</th><th>{planning?"合约 / 方向 / 杠杆":"方向 / 杠杆"}</th>
      <th className="basis">判断依据 / 复盘摘要</th><th>处理结果</th><th>Token</th><th>耗时</th><th>详情</th></tr></thead>
    <tbody>{rows.map(d=><tr key={d.id} className="main-row" onClick={()=>show(d.id)}>
      <td className="log-time">{time(d.at)}</td>
      <td className="log-trigger">{planning?stages[d.stage]||"—":d.trigger}</td>
      <td className="log-action"><Action row={d}/></td>
      <td>{planning?d.method||"—":d.symbol||"—"}</td>
      <td className="log-side">{planning&&d.symbol&&<b>{d.symbol}</b>}<Side side={d.side} leverage={d.leverage}/></td>
      <td className="basis">{d.summary||"—"}</td>
      <td className="log-result">{outcome(d)}</td>
      <td className="log-cost">{number(d.tokens)}</td>
      <td className="log-cost">{seconds(d.latency)}</td>
      <td className="log-go"><button className="iconbtn" aria-label={"查看决策 "+time(d.at)}><FiChevronRight/></button></td>
    </tr>)}</tbody>
  </table>
}

export function DecisionDialog({id,close,goTo,version,show}){
  const {data:d,error,refresh}=useResource("decision?id="+encodeURIComponent(id),version);
  const review=d?.action==="REVIEW";
  const program=d?.stage==="PROGRAM";
  return <Dialog title={program?"程序判定详情":review?"复盘详情":"决策详情"} close={close} footer={<>
    {program&&d.originalId&&<button className="link" onClick={()=>show(d.originalId)}>原授权<FiArrowUpRight/></button>}
    {d?.positionId&&goTo&&<button className="link" onClick={()=>goTo(d.positionId)}>{program||d.conditional?"查看关联委托":"查看关联持仓"}<FiArrowUpRight/></button>}
    <button className="subtle push" onClick={close}>关闭</button>
  </>}>
    {error?<p role="alert">{error} <button className="link" onClick={refresh}>重试</button></p>:!d?<p>正在读取决策…</p>:<>
      <div className="dialog-meta log-info">
        <Action row={d}/><span>{time(d.at)}</span><span>{stages[d.stage]||d.trigger}</span>
        {d.symbol&&<><b>{d.symbol}</b><Side side={d.side} leverage={d.leverage}/></>}
        <span className="push">{outcome(d)}</span>
      </div>
      {d.stage&&!review&&<dl className="decision-context">
        <dt>触发原因</dt><dd>{d.trigger}</dd>
        {d.method&&<><dt>交易方法</dt><dd>{d.method} · 依据 {d.basis} · 计划持有 {d.horizonMin} 分钟</dd></>}
      </dl>}
      <h3>{program?"撤单原因":review?"复盘摘要":d.action==="SKIP"?"跳过原因":d.action==="ERROR"?"失败原因":"判断依据"}</h3>
      <p>{d.reason||"未记录判断依据"}</p>
      <h3>处理结果</h3><p>{d.result||"—"}</p>
      {!program&&<div className="kv costs">
        <div><small>模型</small><b>{d.model||"—"}</b></div>
        <div><small>Token</small><b>{number(d.tokens)}</b></div>
        <div><small>输入 / 输出</small><b>{number(d.inputTokens)} / {number(d.outputTokens)}</b></div>
        <div><small>耗时</small><b>{seconds(d.latency)}</b></div>
      </div>}
    </>}
  </Dialog>
}

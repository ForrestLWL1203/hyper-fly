import React from "react";
import {FiArrowUpRight,FiChevronRight} from "react-icons/fi";
import {Action,Dialog,Side} from "./shared";
import {decisionOutcome,number,seconds,stamp} from "./data";
import {useResource} from "./useBoard";

const time=ms=>ms==null?"—":new Date(Number(ms)+8*3600000).getUTCFullYear()+"/"+stamp(ms,"full");
function outcome(d) {
  const {label,color}=decisionOutcome(d.success);
  return <b className={color}>{label}</b>;
}

export function Decisions({rows,show}){
  return <table className="main-grid logbook" aria-label="决策记录">
    <thead><tr><th>决策时间</th><th>唤醒原因</th><th>AI 动作</th><th>标的</th><th>方向 / 杠杆</th>
      <th className="basis">判断依据 / 复盘摘要</th><th>执行结果</th><th>Token</th><th>耗时</th><th>详情</th></tr></thead>
    <tbody>{rows.map(d=><tr key={d.id} className="main-row" onClick={()=>show(d.id)}>
      <td className="log-time">{time(d.at)}</td>
      <td className="log-trigger">{d.trigger}</td>
      <td className="log-action"><Action row={d}/></td>
      <td className="log-symbol">{d.symbol?<b>{d.symbol}</b>:"—"}</td>
      <td className="log-side"><Side side={d.side} leverage={d.leverage}/></td>
      <td className="basis">{d.summary||"—"}</td>
      <td className="log-result">{outcome(d)}</td>
      <td className="log-cost">{number(d.tokens)}</td>
      <td className="log-cost">{seconds(d.latency)}</td>
      <td className="log-go"><button className="iconbtn" aria-label={"查看决策 "+time(d.at)}><FiChevronRight/></button></td>
    </tr>)}</tbody>
  </table>
}

export function DecisionDialog({id,close,goTo}){
  const {data:d,error,refresh}=useResource("decision?id="+encodeURIComponent(id),id);
  const review=d?.action==="REVIEW";
  return <Dialog title={review?"复盘详情":"决策详情"} close={close} footer={<>
    {d?.positionId&&goTo&&<button className="link" onClick={()=>goTo(d.positionId)}>查看关联持仓<FiArrowUpRight/></button>}
    <button className="subtle push" onClick={close}>关闭</button>
  </>}>
    {error?<p role="alert">{error} <button className="link" onClick={refresh}>重试</button></p>:!d?<p>正在读取决策…</p>:<>
      <div className="dialog-meta log-info">
        <Action row={d}/><span>{time(d.at)}</span><span>{d.trigger}</span>
        {d.symbol&&<><b>{d.symbol}</b><Side side={d.side} leverage={d.leverage}/></>}
        <span className="push">{outcome(d)}</span>
      </div>
      <h3>{review?"复盘摘要":"判断依据"}</h3><p>{d.reason||"未记录判断依据"}</p>
      <h3>执行结果</h3><p>{d.result||"—"}</p>
      <div className="kv costs">
        <div><small>模型</small><b>{d.model||"—"}</b></div>
        <div><small>Token</small><b>{number(d.tokens)}</b></div>
        <div><small>输入 / 输出</small><b>{number(d.inputTokens)} / {number(d.outputTokens)}</b></div>
        <div><small>耗时</small><b>{seconds(d.latency)}</b></div>
      </div>
    </>}
  </Dialog>
}

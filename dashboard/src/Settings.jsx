import React,{useEffect,useMemo,useRef,useState} from "react";
import {FiAlertCircle,FiChevronRight,FiDownload,FiEdit,FiRotateCcw,FiSliders} from "react-icons/fi";
import {Dialog,Empty,Info} from "./shared";
import {preview,useResource} from "./useBoard";
import {
  canSaveSettings,changeMode,defaults,exposureLabel,invalidRisk,invalidReview,money,names,parseSettings,
  promptURL,sendSettings,settingsChanges,settingsSnapshot,
} from "./settingsData";

const all=Object.keys(names);
function Tabs({title,options,value,onChange}){
  return <div className="set-tabs" role="group" aria-label={title}>
    {Object.entries(options).map(([key,text])=><button key={key} type="button" aria-pressed={value===key} onClick={()=>onChange(key)}>{text}</button>)}
  </div>;
}
function Switch({label,on,toggle,disabled}){
  return <button role="switch" disabled={disabled} aria-label={label} aria-checked={on} onClick={toggle} className="toggle"><span/></button>
}
function Prompt({styleId,select,download}){
  return <section className="prompt-block" aria-label="Root Prompt">
    <div className="section-head">
      <h2>Root Prompt</h2>
      <Tabs title="选择参数和 Root Prompt 的风格" options={names} value={styleId} onChange={select}/>
      <a className="subtle prompt-download" href={download(styleId)}
        download={"HyperFly-"+names[styleId]+"-Root-Prompt.md"} aria-label={"下载最新版 · "+names[styleId]}>
        <FiDownload/>下载最新版
      </a>
    </div>
  </section>
}
const cols=[
  ["首仓上限","首笔名义金额占回合起始权益的比例，包含入场挂单预占。"],
  ["最大名义敞口","以当前权益为基数。被动超出后禁止继续加仓。"],
  ["回合计划亏损上限","程序按回合起始权益计算，首仓和加仓共用，含费用和压力滑点。AI 决定止损价，实际亏损仍可能超出计划。"],
  ["逆势加仓","每回合逆势加仓的次数上限。同一笔委托分次成交只计一次，不限制止盈档数。"],
  ["强制减仓线","敞口因行情变化超过主动上限的 110% 时，程序强制减仓。"]
];
function Risks({styleId,limits,edit,equity,disabled}){
  const {first,exposure,risk,adds}=limits;
  const values=[
    [first+"%",money(equity*first/100)],[exposureLabel(exposure),money(equity*exposure)],
    [risk+"%",money(equity*risk/100)],[adds+" 次"],[exposureLabel(exposure,true)]
  ];
  return <section className="risk-block">
    <div className="section-head"><h2>风险上限</h2><span className="section-note">按权益 {money(equity)} 试算</span>
      <span className="push section-note">BTC 永续 · 全仓</span>
    </div>
    <div className="risk-table">
      <div className="risk-head risk-line"><span>交易风格</span>{cols.map(([title,hint])=><span key={title}>{title}<Info text={hint}/></span>)}<span>操作</span></div>
      <div className="risk-line risk-item">
        <strong>{names[styleId]}</strong>
        {values.map(([main,extra],i)=><span className="risk-value" key={cols[i][0]}>
          <b>{main}</b>{extra&&<small>{extra}</small>}
        </span>)}
        <button className="link" disabled={disabled} onClick={()=>edit(styleId)} aria-label={"调整"+names[styleId]+"风险上限"}><FiEdit/>调整</button>
      </div>
    </div>
  </section>
}
function General({v,patch,open,disabled}){
  const mode=v.mode==="fixed"?"每 "+v.hours+" 小时":"混合模式 · "+v.rounds+" 个已平回合 · 观察 "+v.hours+" 小时 · 最短间隔 "+v.min+" 小时";
  return <section>
    <div className="section-head"><h2>通用设置</h2><span className="section-note">两种风格共用</span>
      <button className="link push" onClick={()=>open("rules")}>查看运行规则<FiChevronRight/></button></div>
    <div className="common-row">
      <label><span>自动复盘</span><Switch label="自动复盘" disabled={disabled} on={v.review} toggle={()=>patch({review:!v.review})}/></label>
      <span className="explain">{mode}{v.ask?" · AI 先判断是否需要复盘":""}</span>
      <button className="link" disabled={disabled} onClick={()=>open("review")}><FiSliders/>复盘条件</button>
    </div>
  </section>
}
function Field({label,value,onChange,unit,note}){
  return <label className="value-field"><span>{label}{note&&<small>{note}</small>}</span>
    <span className="number-field"><input aria-label={label} value={value} onChange={e=>onChange(e.target.value)} inputMode="decimal"/><span>{unit}</span></span></label>
}
function RiskEdit({styleId,values,close,apply,equity,exposureLimit}){
  const [draft,set]=useState(values);
  const issue=invalidRisk(draft,exposureLimit);
  const update=key=>next=>set({...draft,[key]:next});
  const hint=(key,basis)=>/^\d+(?:\.\d+)?$/.test(draft[key])&&draft[key].length<=24?
    basis+" · "+money(equity*draft[key]/(key==="exposure"?1:100)):basis;
  return <Dialog title={names[styleId]+" · 风险上限"} close={close} footer={<>
    <button className="quiet" onClick={()=>set({...defaults[styleId],adds:values.adds})}><FiRotateCcw/>恢复预设</button>
    <button className="subtle push" onClick={close}>取消</button>
    <button className="primary" disabled={!!issue} onClick={()=>apply(draft)}>完成</button>
  </>}>
    <p className="muted">按权益 {money(equity)} 试算。首仓和加仓共用回合预算，AI 决定仓位和止损价。</p>
    <Field label="首仓上限" value={draft.first} unit="%" onChange={update("first")} note={hint("first","回合起始权益")}/>
    <Field label="最大名义敞口" value={draft.exposure} unit="×" onChange={update("exposure")} note={hint("exposure","当前权益")}/>
    <Field label="回合计划亏损上限" value={draft.risk} unit="%" onChange={update("risk")} note={hint("risk","回合起始权益")}/>
    {issue?<p role="alert" className="negative">{issue}</p>:<p className="fine">逆势加仓最多 {draft.adds} 次，敞口被动超过 {exposureLabel(draft.exposure,true)} 时程序强制减仓。实际成交可能有滑点，亏损可能超过计划。</p>}
  </Dialog>
}
function ReviewEdit({values,close,apply}){
  const [v,set]=useState(values);
  const patch=fields=>set({...v,...fields});
  const mixed=v.mode==="hybrid",error=invalidReview(v);
  return <Dialog title="复盘条件" close={close} footer={<>
    <button className="subtle push" onClick={close}>取消</button>
    <button className="primary" disabled={!!error} onClick={()=>apply(v)}>完成</button>
  </>}>
    <div className="value-field">复盘模式<Tabs title="复盘模式" options={{hybrid:"混合模式",fixed:"固定周期"}} value={v.mode} onChange={mode=>set(changeMode(v,mode))}/></div>
    {mixed?<><Field label="已平仓回合数" value={v.rounds} unit="个" onChange={rounds=>patch({rounds})}/>
      <Field label="观察时长" value={v.hours} unit="小时" onChange={hours=>patch({hours})}/>
      <Field label="最短复盘间隔" value={v.min} unit="小时" onChange={min=>patch({min})}/></>:
      <label className="value-field">固定周期<select aria-label="固定周期" value={v.hours} onChange={e=>patch({hours:e.target.value,min:String(Math.min(Number(v.min)||4,Number(e.target.value)))})}>
        {[1,2,3,4,6,8,12,24].map(n=><option key={n} value={n}>每 {n} 小时</option>)}</select></label>}
    {error?<p className="negative" role="alert">{error}</p>:<p className="fine">{mixed?
      "至少间隔 "+v.min+" 小时。满 "+v.rounds+" 个已平回合，或连续 "+v.hours+" 小时无成交时检查。只有少量已平回合时最多等待 "+Number(v.hours)*2+" 小时。未平仓的回合只分析持仓过程。":
      "从北京时间零点起，按固定周期检查。没有可分析的决策或交易时跳过。"}</p>}
    <div className="value-field"><span>先让 AI 判断是否需要复盘<small>到期后通过下一次正常决策询问，必要时才发起深度复盘。</small></span>
      <Switch label="先让 AI 判断是否需要复盘" on={v.ask} toggle={()=>patch({ask:!v.ask})}/></div>
    {!v.review&&<p className="fine">自动复盘当前关闭。可先保存条件，开启后使用。</p>}
  </Dialog>
}
function Rules({close}){
  return <Dialog title="运行规则" close={close} footer={<button className="subtle push" onClick={close}>关闭</button>}>
    <div className="rule-list">{[
      ["决策唤醒","空仓无挂单时预约 15 至 60 分钟。首次满足指定价格或完整的触价顺序可提前复核，若仍等待，15 分钟内不再因价格唤醒。持仓或有挂单时每 3 至 15 分钟复核。重要日历、成交或挂单错失可提前唤醒。"],
      ["首仓成交","首个成交的开仓档位达到 90% 就撤余，不再补单。否则从首笔成交起等 30 秒，撤妥后按实际差额尝试一次市价补单。原挂单更早到期则按原约定处理。成交结果确认后立即请求 AI 复核。"],
      ["经济日历","CPI、非农、利率决议和美联储主席发布会提前 4 小时提示，最后 15 分钟升级。公布后观察 30 分钟，发布会观察 60 分钟。解除提示后由 AI 重新判断。"],
      ["仓位止损","AI 在开仓前设定一个止损价，首笔成交时立即生效。程序按实际余仓保护。标记价触发止损时，程序尝试市价平掉全部余仓。"],
      ["分档止盈与市价退出","AI 可分档挂单止盈，未成交量合计不超过持仓量。即使止盈已挂满，无论盈亏，AI 仍可市价减仓或全平，无需先撤止损。"],
      ["杠杆与敞口","AI 开仓时在合约允许范围内选择杠杆，程序按实际倍数计算保证金。增仓挂单合并计算风险。敞口超过上限后禁止继续增仓，超过强制减仓线时由程序减仓。"],
      ["强平后恢复","仓位、委托与回执全部结清后至少等待 30 分钟，再根据盘口恢复情况决定是否允许开仓。"],
      ["数据维护","系统自动清理超过 72 小时且无需回放的行情，压缩归档超过 30 天且已核对的已平交易和决策。当前持仓、挂单和累计统计始终保留。"]
    ].map(([name,text])=><div key={name}><h3>{name}</h3><p>{text}</p></div>)}</div>
  </Dialog>
}


function Warning({children,action,label="重试"}){
  return <div className="warning" role="alert"><FiAlertCircle/>{children}
    {action&&<button className="link" onClick={action}>{label}</button>}</div>
}

export function SettingsForm({data,active,download,demo=false,readOnly=false,locked=false,onSave,leave}){
  const [tab,select]=useState(active);
  const [saved,save]=useState(data);
  const [draft,update]=useState(data);
  const [modal,open]=useState("");
  const [toast,notify]=useState("");
  const [failure,fail]=useState("");
  const [sending,send]=useState(false);
  const [destination,navigate]=useState("");
  const pending=useRef(false);
  const {risks,changed,groups,labels}=settingsChanges(saved,draft);
  const dirty=labels.length>0;
  const conflict=!demo&&saved.revision!==data.revision;
  const blocked=locked||sending||readOnly||conflict;
  const close=()=>{open("");navigate("")};
  const patch=fields=>{update(settingsSnapshot({...draft,...fields}));fail("");close()};
  const general=values=>patch({general:{...draft.general,...values}});
  const editing=modal==="review"||all.includes(modal);
  useEffect(()=>select(active),[active]);
  // Push updates must never silently replace an unfinished draft or modal.
  useEffect(()=>{
    if(!demo&&!dirty&&!editing&&!sending){
      save(data);update(data);
    }
  },[demo,data,dirty,editing,sending]);
  useEffect(()=>{
    if(!dirty&&!editing&&!sending)return;
    const guard=e=>{e.preventDefault();e.returnValue=""};
    window.addEventListener("beforeunload",guard);
    if(leave)leave.current=name=>{
      // A browser Back while a modal owns a local draft must not unmount it.
      if(!editing&&!pending.current){navigate(name);open("discard")}
    };
    return ()=>{
      if(leave)leave.current=null;
      window.removeEventListener("beforeunload",guard);
    };
  },[dirty,editing,sending,leave]);
  useEffect(()=>{
    if(!toast)return;
    const timer=setTimeout(()=>notify(""),3200);
    return ()=>clearTimeout(timer);
  },[toast]);
  function revert(){
    const latest=demo?saved:data;
    save(latest);update(latest);fail("");close();
    if(destination?.logout)destination.logout();
    else if(destination){leave.current=null;location.hash=destination}
  }
  async function commit(){
    if(blocked||pending.current||!dirty)return;
    pending.current=true;
    send(true);fail("");close();
    try{
      const latest=demo?{...saved,...draft}:await onSave({...saved,exposureLimits:data.exposureLimits},draft);
      save(latest);update(latest);
      notify(demo?"已保存到本页预览，交易账户未变更":"参数设置已保存");
    }catch(e){
      fail(e?.constructor===Error?e.message:"无法确认保存结果，请核对最新设置。");
    }finally{pending.current=false;send(false)}
  }
  return <div className="set-content">
    <div className="set-title"><h1>参数设置</h1>
      <span className="push section-note">{dirty?"有 "+labels.length+" 项更改未保存":demo?"设计预览 · 仅本页有效":readOnly?"只读":""}</span>
      {dirty&&<button className="quiet" disabled={sending} onClick={()=>open("discard")}>放弃更改</button>}
      <button className="primary" disabled={!dirty||blocked} onClick={()=>open("save")}>{sending?"保存中…":"保存设置"}</button>
    </div>
    {conflict&&dirty&&!sending?<Warning action={()=>open("discard")} label="载入最新设置">
      设置已在其他页面更新。当前草稿已保留，载入最新设置后可重新调整。
    </Warning>:failure&&<Warning>{failure}</Warning>}
    <Prompt styleId={tab} select={select} download={download}/>
    <Risks styleId={tab} limits={draft.risk[tab]} edit={open} equity={data.equity} disabled={blocked}/>
    <General v={draft.general} patch={general} open={open} disabled={blocked}/>
    {modal==="review"&&<ReviewEdit values={draft.general} close={close} apply={general}/>}
    {modal==="rules"&&<Rules close={close}/>}
    {all.includes(modal)&&<RiskEdit styleId={modal} values={draft.risk[modal]} close={close}
      equity={data.equity} exposureLimit={data.exposureLimits[modal]} apply={v=>patch({risk:{...draft.risk,[modal]:v}})}/>}
    {modal==="discard"&&<Dialog small title="放弃未保存的更改？" close={close} footer={<>
      <button className="subtle push" onClick={close}>取消</button>
      <button className="danger" onClick={revert}>{destination?"放弃并离开":"放弃更改"}</button></>}>
      <p>将恢复两套风格和通用设置上次保存的内容。</p>
    </Dialog>}
    {modal==="save"&&<Dialog small title="保存设置" close={close} footer={<>
      <button className="subtle push" onClick={close}>返回</button>
      <button className="primary" disabled={blocked} onClick={commit}>确认保存</button></>}>
      {labels.map(label=><div className="change-list" key={label}>
        <b>{label}</b>
        {groups[label].map(({name,from,to})=><div key={name}>
          <span>{name}</span><span>{from} → {to}</span>
        </div>)}
      </div>)}
      {risks.length>0&&<p>风控设置在对应风格的新回合生效。保存不会切换风格或平仓。</p>}
      {changed.length>0&&<p>复盘设置从下一轮检查开始生效。</p>}
      {changed.includes("review")&&<p className="caution">{draft.general.review?"自动复盘可能产生额外的模型调用费用。":"关闭后保留已生效的准则，未生效的复盘建议将被清除。"}</p>}
      {demo&&<p className="fine">仅演示保存流程，刷新页面后还原样例。</p>}
      {blocked&&<p className="negative" role="alert">设置或连接状态已变化，请返回核对。</p>}
    </Dialog>}
    {toast&&<div role="status" className="toast">{toast}</div>}
  </div>
}

// Let the status stream invalidate the settings snapshot. Neither quote
// updates nor heartbeat frames need a fresh read of the configuration.
export function Settings({account,leave}){
  const {data:status,error,posting,cycle}=account;
  const version=status?.versions?.settings;
  const token=status?.control?.token;
  const [receipt,remember]=useState(null);
  const [retry,setRetry]=useState(0);
  const confirmed=receipt&&receipt.token===token?receipt.data:null;
  const need=version!=null&&(!confirmed||version>confirmed.revision||cycle!==receipt.cycle||retry>0);
  const resource=useResource(need?"settings":null,[version,cycle,token,retry].join("/"));
  const snapshot=useMemo(()=>parseSettings(resource.data),[resource.data]);
  // A retry can temporarily expose the GET from before our most recent save.
  // Keep the confirmed data until an equally new or newer read arrives.
  const latest=confirmed&&(!snapshot||snapshot.revision<confirmed.revision)?confirmed:snapshot;
  const refresh=()=>setRetry(n=>n+1);
  const invalid=resource.error||(resource.data&&!snapshot?"设置数据不完整，无法展示。":null);
  const save=async(saved,draft)=>{
    const controller=new AbortController();
    const deadline=setTimeout(()=>controller.abort(),10000);
    try{
      const data=await sendSettings(status,saved,draft,controller.signal);
      remember({data,token,cycle});
      setRetry(0);
      return data;
    }catch(err){
      refresh();
      throw err;
    }finally{clearTimeout(deadline)}
  };
  const readOnly=!preview&&!status?.control;
  const locked=!preview&&(!canSaveSettings(status)||!!posting||!!error||!!invalid||latest?.revision!==version);
  const download=preview?id=>"/src/settings-preview/"+id+".md":promptURL;
  return <>
    {invalid&&<Warning action={refresh}>{invalid}</Warning>}
    {latest?<SettingsForm data={latest} active={status.strategy} demo={preview} download={download}
      readOnly={readOnly} locked={locked} onSave={save} leave={leave}/>:
      <Empty>{error||invalid?"暂无可用的参数设置":"正在读取参数设置…"}</Empty>}
  </>
}

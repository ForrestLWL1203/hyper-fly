import React,{useEffect,useMemo,useRef,useState} from "react";
import {FiAlertCircle,FiDownload,FiEdit,FiRotateCcw,FiSliders} from "react-icons/fi";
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
  ["首仓上限","首笔委托占回合起始权益的比例，包含尚未成交的部分。"],
  ["最大名义敞口","持仓与增仓挂单的名义金额合计，以当前权益为基数。"],
  ["计划亏损上限","按回合起始权益计算。程序合计首仓和计划内加仓在止损时的压力损失，含费用和预估滑点。实际损失可能超出预估。"]
];
function Risks({styleId,limits,edit,equity,disabled}){
  const {first,exposure,risk}=limits;
  const values=[
    [first+"%",money(equity*first/100)],[exposureLabel(exposure),money(equity*exposure)],
    [risk+"%",money(equity*risk/100)]
  ];
  return <section className="risk-block">
    <div className="section-head"><h2>{names[styleId]}风险上限</h2><span className="section-note">按权益 {money(equity)} 试算</span>
      <button className="link push" disabled={disabled} onClick={()=>edit(styleId)} aria-label={"调整"+names[styleId]+"风险上限"}><FiEdit/>调整</button>
    </div>
    <dl className="risk-limits">
      {cols.map(([title,hint],i)=><div key={title}>
        <dt>{title}<Info text={hint}/></dt>
        <dd><b>{values[i][0]}</b><small>{values[i][1]}</small></dd>
      </div>)}
    </dl>
  </section>
}
function General({v,patch,open,disabled,waveMode,onWave}){
  const mode=v.mode==="fixed"?"每 "+v.hours+" 小时":"混合模式 · "+v.rounds+" 个已平回合 · 观察 "+v.hours+" 小时 · 最短间隔 "+v.min+" 小时";
  const assist=waveMode==="ASSIST";
  return <section>
    <div className="section-head"><h2>通用设置</h2><span className="section-note">两种风格共用</span></div>
    {waveMode!==undefined&&<div className="common-row">
      <label>波浪辅助<Switch label="波浪辅助" disabled={disabled} on={assist} toggle={onWave}/></label>
      <span className="explain">{assist?"在已有决策中提供波浪结构供 AI 参考，不单独唤醒 AI。":
        waveMode==="RECORD"?"仅记录波浪结构，AI 决策不使用。":"AI 决策不使用波浪结构。"}</span>
    </div>}
    <div className="common-row">
      <label>自动复盘<Switch label="自动复盘" disabled={disabled} on={v.review} toggle={()=>patch({review:!v.review})}/></label>
      {v.review&&<>
        <span className="explain">{mode}{v.ask?" · AI 先判断是否需要复盘":""}</span>
        <button className="link" disabled={disabled} onClick={()=>open("review")}><FiSliders/>复盘条件</button>
      </>}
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
    <button className="quiet" onClick={()=>set(defaults[styleId])}><FiRotateCcw/>恢复预设</button>
    <button className="subtle push" onClick={close}>取消</button>
    <button className="primary" disabled={!!issue} onClick={()=>apply(draft)}>完成</button>
  </>}>
    <p className="muted">AI 按交易计划选择仓位和止损价。程序校验首仓与全部加仓的合计风险。</p>
    <Field label="首仓上限" value={draft.first} unit="%" onChange={update("first")} note={hint("first","回合起始权益")}/>
    <Field label="最大名义敞口" value={draft.exposure} unit="×" onChange={update("exposure")} note={hint("exposure","当前权益")}/>
    <Field label="计划亏损上限" value={draft.risk} unit="%" onChange={update("risk")} note={hint("risk","回合起始权益")}/>
    {issue?<p role="alert" className="negative">{issue}</p>:<p className="fine">计划亏损上限用于下单前试算。跳价或滑点可能使实际亏损超出上限。</p>}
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
  const {risks,changed,waveChanged,groups,labels}=settingsChanges(saved,draft);
  const changes=labels.reduce((n,label)=>n+groups[label].length,0);
  const dirty=changes>0;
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
      <span className="push section-note">{dirty?"有 "+changes+" 项更改未保存":demo?"设计预览 · 仅本页有效":readOnly?"只读":""}</span>
      {dirty&&<button className="quiet" disabled={sending} onClick={()=>open("discard")}>放弃更改</button>}
      <button className="primary" disabled={!dirty||blocked} onClick={()=>open("save")}>{sending?"保存中…":"保存设置"}</button>
    </div>
    {conflict&&dirty&&!sending?<Warning action={()=>open("discard")} label="载入最新设置">
      设置已在其他页面更新。当前草稿已保留，载入最新设置后可重新调整。
    </Warning>:failure&&<Warning>{failure}</Warning>}
    <Prompt styleId={tab} select={select} download={download}/>
    <Risks styleId={tab} limits={draft.risk[tab]} edit={open} equity={data.equity} disabled={blocked}/>
    <General v={draft.general} patch={general} open={open} disabled={blocked} waveMode={draft.waveMode}
      onWave={()=>patch({waveMode:draft.waveMode==="ASSIST"?(saved.waveMode==="RECORD"?"RECORD":"OFF"):"ASSIST"})}/>
    {modal==="review"&&<ReviewEdit values={draft.general} close={close} apply={general}/>}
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
      {waveChanged&&<p>波浪辅助从后续决策生效，已授权的交易计划保持不变。</p>}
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

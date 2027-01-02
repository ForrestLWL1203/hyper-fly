import React,{useCallback,useEffect,useRef,useState} from "react";
import { FiAlertCircle,FiCalendar,FiFilter,FiRefreshCw,FiX } from "react-icons/fi";
import {Positions} from "./Positions";
import {Decisions,DecisionDialog} from "./Decisions";
import {Empty,Info,Pager,Pnl,Select} from "./shared";
import {pageURL,withQuote} from "./resources";
import {preview,useAccount,useResource} from "./useBoard";
import {canRequest,confirmationKey,modelAlert} from "./control";
import {money,monthlyUsage,number,percent,stages,strategyName} from "./data";

import {TradingControls,ManualDialog} from "./Controls";
import {Settings} from "./Settings.jsx";
import {AccountSettings} from "./AccountSettings.jsx";


const periods=[[0,"全部时间"],[1,"今天"],[7,"近 7 天"],[30,"近 30 天"]];
const decisionPeriods=[[0,"最近 100 条"],...periods.slice(1)];
const sides=[["","全部方向"],["LONG","做多"],["SHORT","做空"]];
const nav=[["positions","持仓记录"],["decisions","决策记录"],["settings","参数设置"],["account","账户设置"]];
const pageKey=()=>nav.find(([key])=>location.hash==="#"+key)?.[0]||"positions";
const posTabs=[["all","全部记录"],["active","进行中"],["closed","已平仓"]];
const decTabs=[["all","全部记录"],...Object.entries(stages),["SKIP","跳过"],["issues","失败"]];
const legacyTabs=[["all","全部记录"],["trades","交易操作"],["WAIT","等待与持有"],["REVIEW","复盘"],["issues","失败"]];
function Header({view,account,auth,leave}){
  const alert=!account.error && modelAlert(account.data);
  const exit=()=>leave.current?leave.current({logout:auth.logout}):auth.logout();
  return <>
    <header className="topbar">
      <a href="#positions" className="brand"><img src="/hyper-mark.svg" alt=""/>HyperFly</a>
      <nav>{nav.map(([k,n])=><a key={k} href={"#"+k} aria-current={view===k?"page":undefined}>{n}</a>)}</nav>
      <TradingControls account={account} preview={!!preview} logout={auth&&exit} exiting={auth?.busy}/>
    </header>
    {auth?.error&&<div className="warning model-alert" role="alert"><FiAlertCircle/>{auth.error}</div>}
    {alert&&<div className="warning model-alert" role={alert.level==="error"?"alert":"status"}>
      <FiAlertCircle aria-hidden="true"/><span>{alert.message}</span>
      {view!=="account"&&<a href="#account">账户设置</a>}
    </div>}
  </>
}
function Stat({label,main,sub,info}){
  return <div className="stat"><span className="stat-label">{label}{info&&<Info text={info}/>}</span>
    <div className="stat-main">{main}</div><span className="stat-note">{sub}</span></div>
}
const count=(n,unit="笔")=><>{number(n)} <em>{unit}</em></>;
function Metrics({data}){
  const a=data?.summary||{},u=data?.usage||{};
  const {main,sub,info}=monthlyUsage(u);
  const signed=a.equity!=null&&a.initial>0?(a.equity/a.initial-1)*100:null;
  return <section aria-label="账户统计" className="stats">
    <Stat label="初始资金" main={money(a.initial)} sub={preview?"演示数据":"模拟账户"}/>
    <Stat label="账户权益" main={money(a.equity)} sub={"可用 "+money(a.available)}/>
      <Stat label="累计开仓" main={count(a.opens)} sub={<><span className="positive">多 {number(a.longs)}</span><i>·</i><span className="negative">空 {number(a.shorts)}</span></>} info="按实际成交回合统计。部分成交或加仓不重复计数。"/>
      <Stat label="当前持仓" main={count(a.holding)} sub={"挂单及待触发 "+number(a.pending)+" 笔"}/>
      <Stat label="已实现盈亏" main={<Pnl v={a.realized}/>} sub={<>胜率 <span className="positive">{a.closed?percent(a.wins/a.closed*100):"—"}</span></>} info="含已实现的交易盈亏、已付手续费和已结资金费。胜率按已平回合计算。"/>
      <Stat label="浮动盈亏" main={<Pnl v={a.unrealized}/>} sub={<>总收益率 <span className={signed>0?"positive":signed<0?"negative":""}>{signed>0?"+":""}{percent(signed)}</span></>}/>
      <Stat label="AI 决策" main={count(u.count,"次")} sub={"复盘 "+number(u.reviews)+" 次"}/>
    <Stat label="本月 Token" main={<span className="token-count" style={{"--chars":main.length}}>{main}</span>} sub={sub} info={info}/>
  </section>
}

function AccountNotice({account}){
  const {data,error,notice,dismiss,refresh}=account;
  const c=data?.control;
  if(error)return <div className="warning" role="alert"><FiAlertCircle/>{error}{data&&" 当前保留上次快照。"}<button className="link" onClick={refresh}>重试</button></div>;
  if(c&&!c.online)return <div className="warning" role="alert"><FiAlertCircle/>引擎服务离线，暂停交易控制。请在 Launcher 检查引擎状态。<button className="link" onClick={refresh}>刷新</button></div>;
  if(notice)return <div className="warning" role="alert"><FiAlertCircle/>{notice}<button aria-label="关闭提示" className="iconbtn push" onClick={dismiss}><FiX/></button></div>;
  if(c?.error)return <div className="warning" role="alert"><FiAlertCircle/>{c.error}</div>;
  if(c?.pending==="switch")return <div className="warning" role="status"><FiAlertCircle/>正在切换至{strategyName(c.target)}。程序将先清理持仓和挂单，确认清零后启用新风格。</div>;
  if(c?.mode==="STOPPING"||c?.pending==="stop")return <div className="warning" role="status"><FiAlertCircle/>清仓中，程序将持续核对持仓和委托，不再发起新的 AI 请求。</div>;
  if(c?.mode==="PAUSED")return <div className="warning" role="status"><FiAlertCircle/>已暂停开仓和加仓。保留现有持仓的减仓、平仓及止损保护。</div>;
  return null;
}

const initial={kind:"all",side:"",days:0,page:1};

export function App({auth}){
  const [view,setView]=useState(pageKey);
  const account=useAccount(view);
  const {data,error,posting,cycle}=account;
  const [filters,setFilters]=useState(initial);
  const [expansion,setExpansion]=useState(null);
  const [dialog,setDialog]=useState(null);
  const [manual,setManual]=useState(null);
  const [anchor,setAnchor]=useState(null);
  const body=useRef(null);
  const target=useRef(null);
  const leave=useRef(null);
  const current=view==="positions";
  const size=current?8:20;
  const version=data?.versions?.[view];
  const path=(current||view==="decisions")&&version?pageURL(view,filters):null;
  // A history page remains anchored until the user asks for new records.
  const records=useResource(path,(filters.frozen||version)+"."+cycle);
  const page=current?withQuote(records.data,data):records.data;
  const rows=page?.rows||[];
  const expanded=current && expansion;
  const selected=expanded && rows.find(p=>p.id===expanded);
  const detail=useResource(selected?"position?id="+encodeURIComponent(expanded):null,
    data?.versions.inventory+"."+cycle);
  // A fill may land between the list and detail reads. Only combine matching cuts.
  const lines=detail.data?.inventory===page?.inventory ? detail.data : null;
  const locked=!!(posting || error || records.error || detail.error || (selected && !lines) ||
    !canRequest(data?.control,"close") || page?.inventory!==data?.versions.inventory);
  const ask=(position,order)=>{if(!locked)setManual({position,order,key:confirmationKey(data)})};
  const planning=page?.counts.PLAN!=null;
  const tabs=current?posTabs:planning||!page?decTabs.filter(([k])=>k!=="PROGRAM"||page?.counts.PROGRAM!=null):legacyTabs;
  const reset=useCallback((next=initial,expand=null)=>{
    setFilters(next);setExpansion(expand);setManual(null);setDialog(null);
    setAnchor(null);body.current?.scrollTo(0,0);
  },[]);
  const filter=patch=>reset({...initial,side:filters.side,kind:filters.kind,days:filters.days,...patch});
  const jump=next=>{
    const until=!current && next>1?(filters.until||page?.until||rows[0]?.at+1):null;
    const frozen=until?(filters.frozen||version):null;
    reset({...filters,page:next,focus:null,until,frozen},null);
  };
  const toggle=id=>{
    const next=expanded===id?null:id;
    setExpansion(next);setAnchor(next);
  };
  useEffect(()=>{
    const changed=()=>{
      const name=pageKey(),id=target.current;
      if(name!==view&&leave.current){
        history.replaceState(history.state,"","#"+view);
        leave.current(name);
        return;
      }
      setView(name);
      if(id && name==="positions"){
        reset({...initial,focus:id},id);setAnchor(id);
      }else reset();
      target.current=null;
    };
    window.addEventListener("hashchange",changed);
    return ()=>window.removeEventListener("hashchange",changed);
  },[reset,view]);
  useEffect(()=>{document.title=nav.find(([key])=>key===view)[1]+" · HyperFly"},[view]);
  useEffect(()=>{
    if(!anchor || !selected || !lines)return;
    const node=body.current?.querySelector(".position-row.expanded");
    if(node)body.current.scrollTop=Math.max(0,node.offsetTop-43);
    setAnchor(null);
  },[anchor,selected,lines]);
  const goTo=id=>{
    setDialog(null);
    if(current)return;
    target.current=id;
    location.hash="positions";
  };
  const refresh=()=>{
    if(filters.until)jump(1);
    account.refresh();
  };
  const count=(name)=>page?.counts[name]??"—";
  if(view==="settings"||view==="account")return <div className={"app settings-page"+(view==="account"?" account-page":"")}>
    <Header view={view} account={account} auth={auth} leave={leave}/>
    <main id={view}>
      <AccountNotice account={account}/>
      {view==="settings"?<Settings account={account} leave={leave}/>:<AccountSettings account={account} leave={leave}/>}
    </main>
  </div>;
  return <div className={"app "+view+"-page"}>
    <Header view={view} account={account} auth={auth} leave={leave}/>
    <main>
      {current&&<Metrics data={page}/>}
      <AccountNotice account={account}/>
      {records.error&&<div className="warning" role="alert"><FiAlertCircle/>{records.error}
        {page&&" 保留上次记录。"}<button className="link" onClick={records.refresh}>重试</button></div>}
      <div className="toolbar">
        <div className="filters" aria-label="记录分类">
          {tabs.map(([k,text])=><button key={k} aria-pressed={filters.kind===k}
            className={k==="SKIP"?"outcome-filter":undefined}
            onClick={()=>filter({kind:k})}>{text}<span>{count(k)}</span></button>)}
        </div>
        <div className="tools">
          <Select title="记录分类" kind="mobile-tabs" align="left" value={filters.kind}
            options={tabs.map(([k,text])=>[k,text+" "+count(k)])} onChange={kind=>filter({kind})}/>
          {current&&<Select title="筛选方向" icon={<FiFilter/>} options={sides} value={filters.side} onChange={side=>filter({side})}/>}
          <Select title={current?"筛选时间":"筛选时间（仅最近 100 条）"} icon={<FiCalendar/>} options={current?periods:decisionPeriods} value={filters.days} onChange={days=>filter({days})}/>
          <button className="iconbtn refresh" aria-label="刷新记录" title="刷新记录" onClick={refresh}>
            <FiRefreshCw className={!page&&!records.error?"spin":""}/></button>
        </div>
      </div>
      {filters.frozen&&filters.frozen!==version&&<button className="new-records" onClick={()=>jump(1)}>记录已更新，返回最新</button>}
      {filters.focus&&page&&!selected&&<div className="warning">关联持仓已不在保留范围内。</div>}
      <div className="grid-scroll" ref={body}>
        {!page?<Empty>{records.error||error?"暂无可用快照":"正在读取模拟账本…"}</Empty>:
          !rows.length?<Empty clear={filters.kind!=="all"||filters.days||filters.side?()=>reset():null}>
            {current?"暂无符合条件的持仓或委托":"暂无符合条件的决策记录"}</Empty>:
          current?<Positions rows={rows} {...{expanded,toggle,locked,ask,showDecision:setDialog}}
            detail={lines} detailError={detail.error} retryDetail={detail.refresh}/>:
          <Decisions rows={rows} planning={planning} show={setDialog}/>}
      </div>
      <Pager count={page?.counts[filters.kind]||0} page={page?.page||1} size={size} go={jump}/>
    </main>
    {dialog&&<DecisionDialog id={dialog} version={version} show={setDialog} close={()=>setDialog(null)} goTo={current?null:goTo}/>}
    {manual&&<ManualDialog intent={manual} account={account} close={()=>setManual(null)} locked={locked}/>}
  </div>
}

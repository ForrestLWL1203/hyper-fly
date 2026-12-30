import React,{useState} from "react";
import {FiActivity,FiCpu,FiLoader,FiLogOut,FiRadio} from "react-icons/fi";
import {Dialog,Menu,Pnl,Select,Side} from "./shared";
import {useResource} from "./useBoard";
import {money,price,number,quantity,stamp,strategyName} from "./data";
import {actionLabels,canRequest,confirmationKey,modeLabels,pendingLabels,strategies} from "./control";

const healthLabels={book:"Hyperliquid 盘口",mark:"标记价格",binance:"币安参考行情",ai:"AI 决策服务",calendar:"经济日历"};
const statusClass=t=>t==="正常"?"positive":/仅风控|断流|异常|失败|过期|失联|离线/.test(t)?"negative":"muted";
const strategyOptions=strategies.map(key=>[key,strategyName(key)]);
const afterSwitch={
  RUNNING:"切换完成后继续运行，立即唤醒 AI。",
  PAUSED:"切换完成后仍保持暂停。",
  STOPPED:"切换完成后仍保持停止。",
};



function Health({data,stale,preview}) {
  const c=data?.control;
  const health=data?.health||{};
  const offline=stale || (c ? !c.online : health.book==="失联");
  const ws=offline?"未知":!health.book||!health.mark?"未知":[health.book,health.mark].find(v=>v!=="正常")||
    (/断流|过期|失联/.test(health.binance)?"降级":"正常");
  const ai=offline?"未知":health.ai||"未知";
  const status=offline?"离线":!data?"待连接":c?pendingLabels[c.pending]||modeLabels[c.mode]:data.running?"运行中":"已停止";
  const tone=offline?"negative":status==="运行中"?"positive":/已暂停|清仓中|切换中/.test(status)?"caution":"muted";
  return <Menu title="系统健康状态" kind="health" align="right" chevron={false} label={<>
    <span className={tone}><span className="dot"/><span className="paper-label">{preview?"演示":data&&!c?"只读":"Paper"} · </span>{status}<FiRadio/></span>
    <span className={"wide-status "+statusClass(ws)}>WSS · {ws}</span>
    <span className={"wide-status "+statusClass(ai)}>AI · {ai}</span>
  </>}>
    <strong><FiActivity/>系统健康状态</strong>
    <div className="health-item">模型<b className="model-info">{data?.model||"—"}</b></div>
    <div className="health-item">模拟引擎<b className={tone}>{status}</b></div>
    {Object.entries(healthLabels).map(([key,name])=><div className="health-item" key={key}>{name}
      <b className={statusClass(offline?"未知":health[key])}>{offline?"未知":(health[key]||"未知")}</b></div>)}
    <small>账本更新于 {stamp(data?.now,"full")} · 北京时间</small>
  </Menu>
}

function RunButton({kind,children,...props}) {
  return <button className={"run-button "+kind} {...props}>
    <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true" fill="currentColor">
      {kind==="start" ? <path d="M4 3.3a.8.8 0 0 1 1.2-.7l6.1 3.7a.8.8 0 0 1 0 1.4l-6.1 3.7a.8.8 0 0 1-1.2-.7Z"/> :
        <rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/>}
    </svg>
    {children}
  </button>
}

function ConfirmCommand({data,action,target,changed,close,confirm}) {
  const {data:exposure,error,refresh}=useResource(action==="start"?null:"exposure",data.accountVersion);
  const positions=exposure?.position?[exposure.position]:[];
  const ready=action==="start" || (exposure && exposure.accountVersion===data.accountVersion && !error);
  const stop=action==="stop";
  const switching=action==="switch";
  const empty=!positions.length && exposure?.pending===0;
  const clear=switching && !empty;
  return <Dialog small title={actionLabels[action]} close={close} footer={<>
    <button className="subtle push" onClick={close}>取消</button>
    <RunButton kind={stop||clear?"stop":"start"} disabled={changed || !ready} onClick={confirm}>
      {switching ? (clear?"确认清仓并切换":"确认切换") : "确认"+actionLabels[action]}
    </RunButton>
  </>}>
    <div className="dialog-meta">{strategyName(data.strategy)}{switching && " → "+strategyName(target)} · {data.model} · 模拟交易</div>
    {!ready && !changed && <p>{error || "正在核对仓位和委托…"}{error && <button className="link" onClick={refresh}>重试</button>}</p>}
    {ready && (stop || clear) &&
      <dl className="stop-info">
        {positions.map(p=><React.Fragment key={p.symbol}>
          <dt>当前持仓</dt><dd>{p.symbol} <Side side={p.side} leverage={p.leverage}/></dd>
          <dt>持仓数量</dt><dd>{quantity(p.qty)} {p.symbol}</dd>
          <dt>名义敞口</dt><dd>{money(p.notional)}</dd>
          <dt>浮动盈亏</dt><dd><Pnl v={p.pnl}/></dd>
        </React.Fragment>)}
        {!positions.length && <><dt>当前持仓</dt><dd>空仓</dd></>}
        <dt>活动委托</dt><dd>{number(exposure.pending)} 笔</dd>
      </dl>
    }
    {!ready?null:switching ? <>
      {empty ? <p>当前空仓，无活动委托。</p> : <p>程序将直接撤单并按最新盘口模拟市价全平，无需等待 AI。成交可能有滑点。</p>}
      {empty && data.control?.mode==="RUNNING" && <p>确认期间如有新成交，仍会按市价平仓，可能产生滑点。</p>}
      <p>确认空仓且无挂单后，才会启用{strategyName(target)}的 Root Prompt。资金和历史记录保留在同一账本。</p>
      <p className="muted">{afterSwitch[data.control?.mode]}</p>
    </> : stop ? <>
      <p>程序将停止发送新的 AI 请求，直接撤单并按最新盘口市价平掉所有模拟持仓。</p>
      <p className="muted">成交可能有滑点。若未能全部成交，系统将继续尝试清仓，直至确认仓位和挂单已清零。</p>
    </> :
      <p>将按当前配置监听行情、管理已有仓位并调用模型。API 调用可能产生费用。</p>}
    {changed && <p className="negative" role="alert">账户状态或连接已变化，请关闭弹窗后重新核对。</p>}
  </Dialog>
}

export function TradingControls({account,preview,logout,exiting}) {
  const {data,error,request,posting}=account;
  const c=data?.control;
  const [intent,setIntent]=useState(null);
  const busy=posting||c?.pending;
  const disabled=!!error || !!busy || !c?.online;
  const begin=(action,target)=>{
    if(disabled || !canRequest(c,action)) return;
    if(action==="switch" && target===data.strategy) return;
    if(action==="stop" || action==="start" || action==="switch") {
      setIntent({action,target,key:confirmationKey(data,target)});
    } else request(action);
  };
  const command=action=><RunButton kind={action==="resume"?"start":action}
    title={["start","resume"].includes(action)&&c?.online&&!c.canStart?"请先在账户设置验证 API Key 并启用模型":undefined}
    disabled={disabled || !canRequest(c,action)} onClick={()=>begin(action)}>
    {actionLabels[action]}
  </RunButton>;
  const changed=intent && (disabled || intent.key!==confirmationKey(data,intent.target) || !canRequest(c,intent.action));
  return <div className="header-actions">
    <div className="account-identity">
      <FiCpu/><span title={data?.model}>{data?.model||"—"}</span><i>·</i>
      {!disabled && canRequest(c,"switch") ?
        <Select title="切换交易风格" kind="strategy" value={data.strategy}
          options={strategyOptions} onChange={target=>begin("switch",target)}/> :
        <b className="strategy-label">{strategyName(data?.strategy)}</b>}
    </div>
    <Health data={data} stale={!!error} preview={preview}/>
    {data&&!c?<span className="readonly">{preview?"演示数据":"只读"}</span>:
      busy || c?.mode==="STOPPING" ?
        <button className="run-button" disabled aria-live="polite"><FiLoader className="spin"/>{posting?"提交中":pendingLabels[busy]||"清仓中"}</button>:
      c?.mode==="PAUSED" ? <>{command("resume")}{command("stop")}</> :
      c?.mode==="RUNNING" ? command("pause") : command("start")}
    {logout&&<button type="button" className="logout" aria-label="退出登录" title="退出登录"
      disabled={exiting} onClick={logout}><FiLogOut/><span>退出</span></button>}
    {intent&&data&&<ConfirmCommand data={data} action={intent.action} target={intent.target} changed={changed}
      close={()=>setIntent(null)}
      confirm={()=>{if(!changed){setIntent(null);request(intent.action,intent.key,intent.target)}}}/>}
  </div>
}

export function ManualDialog({intent,account,close,locked}){
  const {position:p,order,key}=intent;
  const {data}=account;
  const action=order?"cancel":"close";
  const changed=locked || !canRequest(data?.control,action) || key!==confirmationKey(data)
    || data.accountVersion!==p.accountVersion;
  const submit=()=>{
    if(changed)return;
    close();
    account.request(action,key,undefined,{planId:p.id,accountVersion:p.accountVersion,orderId:order?.id});
  };
  return <Dialog small title={order?"撤销委托":"手动平仓"} close={close} footer={<>
    <button className="subtle push" onClick={close}>返回</button>
    <RunButton kind="stop" disabled={changed} onClick={submit}>{order?"确认撤单":"确认市价平仓"}</RunButton>
  </>}>
    <div className="dialog-meta">模拟交易 · {p.symbol}<Side side={p.side} leverage={p.leverage}/></div>
    <dl className="stop-info">
      {order?<><dt>委托价</dt><dd>{price(order.price)}</dd>
        <dt>已成交</dt><dd>{quantity(order.filled)} {p.symbol}</dd>
        <dt>待撤数量</dt><dd>{quantity(order.qty-order.filled)} {p.symbol}</dd></>:
        <><dt>持仓数量</dt><dd>{quantity(p.qty)} {p.symbol}</dd>
          <dt>标记价</dt><dd>{price(p.price)}</dd>
          <dt>浮动盈亏</dt><dd><Pnl v={p.pnl}/></dd></>}
    </dl>
    <p>{order?.condition?"撤销这笔本地条件开仓计划。确认撤销后，触价也不会再提交该委托。":
      order?"仅撤销这笔委托的剩余数量。已成交部分和现有仓位的止损保留。":
      "程序将撤销关联挂单，按最新盘口市价平掉该仓位。成交可能有滑点，当前运行或暂停状态保持不变。"}</p>
    {changed&&<p className="negative" role="alert">账户状态或连接已变化，请返回后重新核对。</p>}
  </Dialog>
}

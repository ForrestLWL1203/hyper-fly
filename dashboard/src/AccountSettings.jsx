import React,{useEffect,useMemo,useRef,useState} from "react";
import {FiAlertCircle,FiLoader} from "react-icons/fi";
import {AccountRows} from "./AccountRows";
import {AccountError,canCancelEnable,canEditAccount,parseAccount,sendAccount} from "./accountData";
import {sealCredential} from "./sealCredential.js";
import {stamp} from "./data";
import {Dialog,Empty} from "./shared";
import {useResource} from "./useBoard";

const expiry=new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit"});
const conflict="账户配置或连接已变化，请关闭弹窗后重新核对。";
const ignore=()=>{};

function Problem({children}){
  return <p role="alert" className="negative"><FiAlertCircle/>{children}</p>
}

function CredentialDialog({dialog,close,busy,blocked,failure,submit}){
  const {kind,id,data}=dialog;
  const item=data.models[id];
  const agent=kind==="wallet";
  const wallet=data.wallet;
  const title=((agent?wallet:item.tail)?"更换":"设置")+(agent?" Agent":" "+item.name+" API Key");
  const secret=useRef(null),main=useRef(null),address=useRef(null);
  const [complete,setComplete]=useState(false);
  useEffect(()=>{
    const clear=()=>{if(secret.current)secret.current.value="";setComplete(false)};
    window.addEventListener("pagehide",clear);
    return ()=>window.removeEventListener("pagehide",clear);
  },[]);
  function input(){
    setComplete(!!secret.current.value.trim()&&(!agent||!!main.current.value.trim()&&!!address.current.value.trim()));
  }
  function verify(){
    if(blocked||busy||!complete)return;
    const value=secret.current.value;
    secret.current.value="";
    setComplete(false);
    submit(agent?{action:"saveAgent",main:main.current.value,agent:address.current.value,secret:value}:
      {action:"saveKey",provider:id,secret:value});
  }
  // Keep raw credentials out of React state, form navigation, URLs and storage.
  const props={disabled:busy||blocked,spellCheck:false,autoCapitalize:"none",autoCorrect:"off",onInput:input};
  return <Dialog title={title} close={busy?ignore:close} footer={<>
    <button className="subtle push" disabled={busy} onClick={close}>取消</button>
    <button className="primary" disabled={busy||blocked||!complete} onClick={verify}>
      {busy?<><FiLoader className="spin"/>验证中</>:"验证并保存"}
    </button>
  </>}>
    <div className="credential-fields">
      {agent?<><label>主账户地址<input {...props} autoComplete="off" ref={main} defaultValue={wallet?.main||""}
        readOnly={!!wallet} placeholder="0x…"/></label>
        <label>Agent 地址<input {...props} autoComplete="off" ref={address} placeholder="0x…"/></label>
      </>:<p>验证模型 <strong>{item.model}</strong></p>}
      <label>{agent?"Agent 私钥":"API Key"}<input {...props} ref={secret} type="password" autoComplete="new-password"
        placeholder={agent?"仅填写已授权的 Agent 私钥":"请输入 "+item.name+" API Key"}/></label>
      <p className="fine">{agent?"请使用 Unified 主账户已授权的具名 Agent。请勿填写主钱包私钥或助记词。":"验证会发送一次简短的模型请求，可能产生少量费用。"}</p>
      {failure?<Problem>{failure}</Problem>:blocked&&!busy&&<Problem>{conflict}</Problem>}
    </div>
  </Dialog>
}

function EnableDialog({dialog,close,busy,blocked,failure,submit}){
  const {id,data}=dialog;
  const item=data.models[id];
  const withdraw=dialog.kind==="cancelEnable";
  const allowed=withdraw?canCancelEnable(data):item.verified&&item.tail;
  const action=withdraw?{action:"cancelEnable",confirmed:true}:{action:"enable",provider:id,confirmed:true};
  return <Dialog small title={withdraw?"撤回模型切换？":"启用 "+item.name+"？"} close={busy?ignore:close} footer={<>
    <button className="subtle push" disabled={busy} onClick={close}>取消</button>
    <button className="primary" disabled={blocked||busy||!allowed}
      onClick={()=>submit(action)}>{busy?"提交中…":withdraw?"确认撤回":"确认启用"}</button>
  </>}>
    {withdraw?<p>撤回切换到 {data.models[data.pending].name} 的计划。下次重启模拟引擎时，将继续使用 {data.models[data.active]?.name||"本地 WAIT"}。已保存的密钥会保留。</p>:<>
      <p>在 Launcher 重启模拟引擎后，将使用 {item.model} 决策和复盘。模型调用可能产生费用。</p>
      {data.pending&&<p className="fine">将替换之前待生效的 {data.models[data.pending].name} 设置。</p>}
    </>}
    {failure?<Problem>{failure}</Problem>:blocked&&!busy&&<Problem>{conflict}</Problem>}
  </Dialog>
}

function displayWallet(wallet){
  if(!wallet)return null;
  const expired=wallet.expires<=Date.now();
  return {
    main:wallet.main.slice(0,6)+"…"+wallet.main.slice(-4),agent:wallet.agent,
    expires:expiry.format(wallet.expires),expired,verified:wallet.verified&&!expired
  };
}

export function AccountSettings({account,leave}){
  const {data:status,error,posting,cycle}=account;
  const token=status?.control?.token;
  const version=status?.versions?.account;
  const readOnly=import.meta.env.DEV||!token;
  const secure=window.isSecureContext&&!!window.crypto?.subtle;
  const [selected,select]=useState(null);
  const [receipt,remember]=useState(null);
  const [dialog,show]=useState(null);
  const [busy,check]=useState("");
  const [failure,fail]=useState("");
  const [message,notify]=useState("");
  const request=useRef(null);
  // SSE sends a small opaque account revision. A quote or heartbeat must never
  // trigger another credentials read. Don't let an old GET win over a receipt.
  const committed=receipt&&receipt.token===token&&receipt.cycle===cycle&&
    (receipt.previous===version||receipt.data.revision===version)?receipt.data:null;
  const source=useResource(!readOnly&&version&&!committed?"account":null,[version,token,cycle].join("/"));
  const snapshot=useMemo(()=>parseAccount(source.data),[source.data]);
  const data=committed||snapshot;
  const protecting=status?.health?.ai==="仅风控"||status?.model==="仅风控 · AI 不可用";
  const invalid=source.error||(source.data&&!snapshot?"账户设置不完整，请刷新后重试。":"");
  const locked=readOnly||!secure||!!error||!!posting||!!invalid||!canEditAccount(status,data);
  const id=selected||data?.active||data?.pending||"deepseek";
  const models=useMemo(()=>data&&Object.fromEntries(Object.entries(data.models).map(([k,item])=>[
    k,{...item,at:item.at?stamp(item.at):null}
  ])),[data]);
  useEffect(()=>()=>{request.current?.abort();request.current=null},[]);
  useEffect(()=>{
    if((!dialog&&!busy)||readOnly||!version)return;
    const guard=e=>{e.preventDefault();e.returnValue=""};
    leave.current=ignore;
    window.addEventListener("beforeunload",guard);
    return ()=>{leave.current=null;window.removeEventListener("beforeunload",guard)};
  },[busy,dialog,leave,readOnly,version]);
  useEffect(()=>{
    if(!message)return;
    const timer=setTimeout(()=>notify(""),3000);
    return ()=>clearTimeout(timer);
  },[message]);
  function close(){if(!request.current){show(null);fail("")}}
  function open(kind){
    if(locked||request.current)return;
    fail("");
    show({kind,data,id,token});
  }
  const blocked=locked||dialog?.token!==token||dialog?.data.revision!==data?.revision;
  async function submit(event){
    if(locked||request.current||dialog&&blocked)return;
    const controller=new AbortController();
    request.current=controller;
    check(event.action==="cancelEnable"?"cancelEnable":event.provider||"wallet");fail("");notify("");
    const deadline=setTimeout(()=>controller.abort(),40000);
    try{
      const result=await sendAccount(status,data,event,controller.signal,sealCredential);
      if(request.current!==controller)return;
      remember({data:result,token,cycle,previous:data.revision});
      show(null);
      if(event.action==="cancelEnable")select(result.active||data.pending);
      notify({
        saveKey:"API Key 已验证并保存",verifyKey:"API Key 验证通过",enable:"模型设置已保存",
        cancelEnable:"已撤回模型切换",
        saveAgent:"Agent 已验证并保存，实盘未启用",verifyAgent:"Agent 验证通过"
      }[event.action]);
    }catch(e){
      if(request.current!==controller)return;
      fail(e instanceof AccountError?e.message:"未能确认操作结果，请核对最新账户设置。");
      remember(null);
      source.refresh();
    }finally{
      clearTimeout(deadline);
      if(request.current===controller){request.current=null;check("")}
    }
  }
  const modalProps={dialog,close,busy:!!busy,blocked,failure,submit};
  return <div className="set-content">
    <div className="set-title"><h1>账户设置</h1></div>
    {!version?<Empty>{error?"暂无可用的账户设置":"正在读取账户设置…"}</Empty>:
      readOnly?<Empty>当前为只读模式，无法查看或管理凭据。</Empty>:<>
        {!secure&&<div className="warning" role="alert"><FiAlertCircle/>请通过 HTTPS 或本机地址管理账户凭据。</div>}
        {(failure&&!dialog||invalid)&&<div className="warning" role="alert"><FiAlertCircle/>{invalid||failure}
          <button className="link push" onClick={()=>{remember(null);fail("");source.refresh()}}>刷新</button></div>}
        {data?<AccountRows models={models} active={data.active} pending={data.pending}
          id={id} select={value=>{select(value);if(!busy)fail("")}} open={open} offline={!status.control.online}
          wallet={displayWallet(data.wallet)} checking={busy} locked={locked}
          protecting={protecting} withdraw={!protecting&&canCancelEnable(data)?()=>open("cancelEnable"):null}
          recheck={target=>submit(target==="wallet"?{action:"verifyAgent"}:{action:"verifyKey",provider:target})}/>:
          !invalid&&<Empty>正在读取账户设置…</Empty>}
        {dialog&&(dialog.kind==="enable"||dialog.kind==="cancelEnable"?<EnableDialog {...modalProps}/>:<CredentialDialog {...modalProps}/>)}
        {message&&<div role="status" className="toast">{message}</div>}
      </>}
  </div>
}

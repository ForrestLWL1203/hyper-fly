// This standalone review page never accepts credentials or connects to an account.
import React,{useEffect,useReducer,useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {FiLoader,FiAlertCircle} from "react-icons/fi";
import {Header} from "../settings-preview/Header";
import {defaultStyle} from "../settingsData";
import {Dialog} from "../shared";
import {AccountRows} from "../AccountRows.jsx";
import {canEnable,catalog,initialModels,updateModels} from "./model";
import "../styles.css";
import "../settings.css";
import "../account.css";

const replacementTail=key=>key?.tail==="4X8P"?"9N2B":"4X8P";
const demoWallet={main:"0x39ba…7e10",agent:"0x841e…12b4",expires:"2027/06/28"};
const stamp=()=>new Intl.DateTimeFormat("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}).format(new Date());
function CredentialDialog({provider,existing,wallet,close,save}){
  const [sample,fill]=useState("");
  const [phase,set]=useState("");
  const agent=!provider;
  const keyName=agent?"Agent 私钥":"API Key";
  const title=(existing?"更换":"设置")+(agent?" Agent":" "+provider.name+" API Key");
  const busy=phase==="busy";
  const invalid=sample==="bad";
  const timer=useRef();
  useEffect(()=>()=>clearTimeout(timer.current),[]);
  function verify(){
    if(!sample||busy)return;
    set("busy");
    timer.current=setTimeout(()=>invalid?set("error"):save(),550);
  }
  const display=(title,example,fixed=false)=><label>
    {title}<input readOnly autoComplete="off" value={sample||fixed?example:""} placeholder="请使用示例数据"/>
  </label>;
  return <Dialog title={title} close={busy?()=>{}:close} footer={<>
    <button className="subtle push" disabled={busy} onClick={close}>取消</button>
    <button className="primary" disabled={busy||!sample} onClick={verify}>
      {busy?<><FiLoader className="spin"/>验证中</>:"验证并保存"}
    </button>
  </>}>
    <div className="credential-fields">
      <div className="sample-tools">
        <span>仅限示例</span>
        <button className="link" disabled={busy} onClick={()=>{fill("ok");set("")}}>填入示例</button>
        <button className="quiet" disabled={busy} onClick={()=>{fill("bad");set("")}}>无效示例</button>
      </div>
      {agent?<>{display("主账户地址",demoWallet.main,!!wallet)}
        {display("Agent 地址",invalid?"0x47be…8840":wallet?.agent===demoWallet.agent?"0x51ae…73ff":demoWallet.agent)}
      </>:<p>验证模型 <strong>{provider.model}</strong></p>}
      {display(keyName,invalid?"•••••••• ERR1":agent?"••••••••••••":"•••••••• "+replacementTail(existing))}
      <p className="fine">{agent?"仅限 Unified 主账户。请勿填写主钱包私钥或助记词。":"仅模拟验证，不连接模型服务，也不会产生费用。"}</p>
      {phase==="error"&&<p role="alert" className="negative"><FiAlertCircle/>{agent?"该 Agent 未获主账户授权。":"API Key 验证失败，请检查密钥。"}{existing&&"原配置已保留。"}</p>}
    </div>
  </Dialog>
}

function Accounts(){
  const [strategy,change]=useState(defaultStyle);
  const [state,dispatch]=useReducer(updateModels,initialModels);
  const [wallet,bind]=useState(null);
  const [modal,open]=useState("");
  const [checking,check]=useState("");
  const [message,notify]=useState("");
  const timer=useRef();
  useEffect(()=>()=>clearTimeout(timer.current),[]);
  useEffect(()=>{
    if(!message)return;
    const t=setTimeout(()=>notify(""),2500);
    return ()=>clearTimeout(t);
  },[message]);
  const {active,keys,selected:id,pending}=state;
  const provider=catalog[id], key=keys[id];
  const close=()=>open("");
  const models=Object.fromEntries(Object.entries(catalog).map(([k,item])=>[k,{...item,...keys[k]}]));
  function recheck(target){
    if(checking)return;
    check(target);
    timer.current=setTimeout(()=>{
      if(target==="wallet")notify("模拟验证通过，Agent 授权有效");
      else{
        const ok=key.tail!=="DEMO";
        dispatch({type:"verify",id,previous:key,ok,at:stamp()});
        notify(ok?"模拟验证通过":"示例密钥已失效，请更换 API Key");
      }
      check("");
    },550);
  }
  function saveKey(){
    dispatch({type:"verify",id,previous:key,ok:true,newTail:replacementTail(key),at:stamp()});
    close();
    notify(provider.name+" 示例密钥已验证并保存");
  }
  function saveWallet(){
    bind(wallet?.agent===demoWallet.agent?{...demoWallet,agent:"0x51ae…73ff"}:demoWallet);
    close();
    notify("Agent 模拟验证通过，实盘未启用");
  }
  return <div className="app settings-page account-page">
    <Header account active={strategy} change={change} model={catalog[active].name}/>
    <main><div className="set-content">
      <div className="set-title"><h1>账户设置</h1><span className="preview-note">设计预览 · 仅使用示例数据</span></div>
      <AccountRows models={models} active={active} pending={pending} id={id} select={id=>dispatch({type:"select",id})}
        wallet={wallet&&{...wallet,verified:true}} checking={checking} open={open} recheck={recheck}
        pendingAction={pending&&<button className="link" disabled={!!checking||!keys[pending]?.verified}
          onClick={()=>{dispatch({type:"restart"});notify("已模拟重启，当前使用 "+catalog[pending].name)}}>模拟重启</button>}/>
      {(modal==="key"||modal==="wallet")&&<CredentialDialog wallet={wallet} existing={modal==="key"?key:wallet}
        provider={modal==="key"?provider:null} close={close} save={modal==="key"?saveKey:saveWallet}/>}
      {modal==="enable"&&<Dialog small title={"启用 "+provider.name+"？"} close={close} footer={<>
        <button className="subtle push" onClick={close}>取消</button>
        <button className="primary" disabled={!canEnable(state,id)||!!checking} onClick={()=>{dispatch({type:"enable",id});close()}}>确认启用</button>
      </>}>
        <p>模拟引擎重启后将使用 {provider.model}，重启前仍由 {catalog[active].name} 决策。</p>
        {pending&&<p className="fine">将替换之前待生效的 {catalog[pending].name} 设置。</p>}
      </Dialog>}
      {message&&<div role="status" className="toast">{message}</div>}
    </div></main>
  </div>
}

createRoot(document.getElementById("root")).render(<Accounts/>);

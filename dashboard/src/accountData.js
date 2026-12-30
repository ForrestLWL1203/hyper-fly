import {validSnapshot} from "./control.js";
import {apiFetch} from "./session.js";

export const providerNames={deepseek:"DeepSeek",qwen:"Qwen",gpt:"OpenAI",gemini:"Gemini"};
const address=/^0x[a-f0-9]{40}$/i;
const provider=id=>typeof id==="string"&&Object.hasOwn(providerNames,id);
const timestamp=n=>Number.isSafeInteger(n)&&n>0&&n<=8_640_000_000_000_000;
const changed="账户配置已变化，请刷新后重新核对。";
const unconfirmed="未能确认操作结果，请核对最新账户设置。";

export class AccountError extends Error{}

// Project only public display fields. Incomplete data cannot authorize a switch.
export function parseAccount(raw){
  if(typeof raw?.revision!=="string"||!raw.revision||
    ![raw.active,raw.pending].every(id=>id===null||provider(id)))return null;
  const models={};
  for(const [id,name] of Object.entries(providerNames)){
    const item=raw.models?.[id];
    if(typeof item?.model!=="string"||!item.model.trim())return null;
    const {model,tail,verified,at}=item;
    if(tail!=null&&(typeof tail!=="string"||!/^[!-~]{1,4}$/.test(tail)))return null;
    if(verified!=null&&typeof verified!=="boolean")return null;
    if(at!=null&&!timestamp(at))return null;
    if(!tail&&(verified||at!=null))return null;
    models[id]={name,model,tail,verified:verified===true,at};
  }
  const wallet=raw.wallet;
  if(wallet!==null&&(!wallet||typeof wallet.main!=="string"||!address.test(wallet.main)||
    typeof wallet.agent!=="string"||!wallet.agent||wallet.agent.length>=42||
    typeof wallet.verified!=="boolean"||!timestamp(wallet.expires)))return null;
  return {
    revision:raw.revision,active:raw.active,pending:raw.pending,models,
    wallet:wallet&&{main:wallet.main,agent:wallet.agent,expires:wallet.expires,verified:wallet.verified}
  };
}

export function canEditAccount(status,data){
  return validSnapshot(status,"account")&&!!status.control&&
    status.versions.account===data?.revision;
}

const canRestore=({active,models})=>active===null||
  (provider(active)&&!!models[active]?.tail&&models[active].verified===true);
export function canCancelEnable(data){
  return provider(data?.pending)&&data.pending!==data.active&&canRestore(data);
}

export function accountAction(data,event){
  const {action,provider:id}=event;
  const body={revision:data.revision,action};
  if(["saveKey","verifyKey","enable"].includes(action)){
    const model=provider(id)&&data.models[id];
    if(!model)throw new AccountError("未知模型。");
    body.provider=id;
    if(action==="verifyKey"&&!model.tail)throw new AccountError("请先设置 API Key。");
    if(action==="enable"){
      if(event.confirmed!==true||data.pending===id||data.active===id)throw new AccountError(changed);
      if(!model.tail||model.verified!==true)throw new AccountError("API Key 通过验证后才可启用。");
      body.confirmed=true;
    }
  }else if(action==="cancelEnable"){
    if(event.confirmed!==true||!canCancelEnable(data))throw new AccountError(changed);
    body.confirmed=true;
  }else if(action==="saveAgent"){
    const main=event.main?.trim().toLowerCase();
    const agent=event.agent?.trim().toLowerCase();
    if(!address.test(main)||!address.test(agent)||main===agent)
      throw new AccountError("请填写有效且不同的主账户和 Agent 地址。");
    if(data.wallet&&main!==data.wallet.main.toLowerCase())throw new AccountError(changed);
    body.main=main;
    body.agent=agent;
  }else if(action!=="verifyAgent"||!data.wallet){
    throw new AccountError(changed);
  }
  return body;
}

function success(result,body,previous){
  if(!result)return false;
  const item=result.models[body.provider];
  switch(body.action){
    case "enable":return item.verified&&(result.pending===body.provider||result.active===body.provider);
    case "cancelEnable":return result.active===previous.active&&canRestore(result)&&
      (result.pending===null||result.pending===result.active);
    case "saveKey":
    case "verifyKey":return !!item.tail&&item.verified;
    case "saveAgent":return result.wallet?.verified&&result.wallet.main.toLowerCase()===body.main;
    case "verifyAgent":return !!result.wallet?.verified;
    default:return false;
  }
}

// Limit UI error output to deliberate server messages. Never surface exceptions
// from a transport, a key provider, or the envelope implementation.
export async function sendAccount(status,data,event,signal,sealCredential){
  if(!canEditAccount(status,data))throw new AccountError(changed);
  const body=accountAction(data,event);
  if(body.action==="saveAgent"||body.action==="saveKey"){
    const secret=typeof event.secret==="string"?event.secret.trim():"";
    if(body.action==="saveKey"&&!/^[!-~]{1,4096}$/.test(secret))
      throw new AccountError("请检查 API Key，密钥中不能包含空白字符。");
    if(body.action==="saveAgent"&&!/^(0x)?[a-f0-9]{64}$/i.test(secret))
      throw new AccountError("请输入 64 位十六进制 Agent 私钥。");
    try{
      const {wrapped,iv,ciphertext}=await sealCredential(secret,{...body},signal);
      if(![wrapped,iv,ciphertext].every(s=>typeof s==="string"&&s))throw new Error();
      body.envelope={wrapped,iv,ciphertext};
    }catch{
      throw new AccountError("无法安全提交凭据，请检查 HTTPS 或本机连接后重试。");
    }
  }
  const response=await apiFetch("/api/account",{
    method:"POST",cache:"no-store",signal,redirect:"error",mode:"same-origin",
    headers:{"Content-Type":"application/json","X-HyperFly-Token":status.control.token},
    body:JSON.stringify(body)
  });
  if(response.status===409)throw new AccountError(changed);
  if(response.status===403)throw new AccountError("操作权限已失效，请刷新后重试。");
  const result=await response.json();
  if(response.status!==200){
    const message=result?.error;
    throw new AccountError(typeof message==="string"&&message.length<=160&&/[\u4e00-\u9fff]/.test(message)
      &&!/[A-Za-z0-9_-]{18,}/.test(message)?message:unconfirmed);
  }
  const parsed=parseAccount(result);
  if(!success(parsed,body,data))throw new AccountError(unconfirmed);
  return parsed;
}

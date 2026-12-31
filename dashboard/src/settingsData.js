import {strategies,validSnapshot} from "./control.js";
import {apiFetch} from "./session.js";
import {strategyName} from "./data.js";

// Reset values and form units match the two paper presets. Live reads never
// substitute these defaults for a missing or invalid response.
export const defaults={
  conservative:{first:"20",exposure:"0.6",risk:"0.5",adds:2},
  aggressive:{first:"100",exposure:"5",risk:"2",adds:5}
};
const btcExposureFallback="40";
export const common={review:true,ask:false,mode:"hybrid",rounds:"5",hours:"12",min:"4"};
export const names=Object.fromEntries(strategies.map(id=>[id,strategyName(id)]));
export const defaultStyle="conservative";
export const money=n=>"$"+Number(n).toLocaleString("en-US",{maximumFractionDigits:2});

// The editing model contains only visible fields. Keep percentages and
// multiples as decimal strings all the way to the server.
export function settingsSnapshot({risk,general}){
  const {review,ask,mode,rounds,hours,min}=general;
  const profile=style=>{
    const {first,exposure,risk:loss,adds}=risk[style];
    return {first,exposure,risk:loss,adds};
  };
  return {
    risk:{conservative:profile("conservative"),aggressive:profile("aggressive")},
    general:{review,ask,mode,rounds:String(rounds),hours:String(hours),min:String(min)}
  };
}
const positiveInt=n=>/^[1-9]\d*$/.test(n)&&Number.isSafeInteger(Number(n));
const decimal=n=>typeof n==="string"&&/^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(n)&&Number.isFinite(Number(n));
const positiveDecimal=n=>decimal(n)&&Number(n)>0;
// The edit boundary is decimal, including a first order exactly at the cap.
function units(raw){
  const [whole,fraction=""]=raw.split(".");
  return BigInt(whole+fraction.padEnd(24,"0"));
}
export function exposureLabel(value,hard=false){
  // 110% may require one more significant digit than the submitted limit.
  const fixed=String(units(value)*(hard?11n:10n)).padStart(26,"0");
  const decimals=fixed.slice(-25).replace(/0+$/,"").padEnd(2,"0");
  return fixed.slice(0,-25)+"."+decimals+"×";
}
function invalidProfile({first,exposure,risk}){
  if(![first,exposure,risk].every(positiveDecimal))return "各项上限都需要填写大于零的数值。";
  if([first,exposure,risk].some(v=>v.length>24))return "每个数值最多填写 24 个字符。";
  if(units(first)>units(exposure)*100n)return "首仓上限不能超过最大名义敞口。";
  if(units(risk)>units("100"))return "计划亏损上限不能超过回合起始权益的 100%。";
}
export function invalidRisk(values,limit=btcExposureFallback){
  const error=invalidProfile(values);
  if(error)return error;
  if(units(values.exposure)>units(limit))return "最大名义敞口不能超过合约上限 "+limit+"×。";
}
export function invalidReview(v){
  if(typeof v.review!=="boolean"||typeof v.ask!=="boolean"||!["fixed","hybrid"].includes(v.mode))return "复盘设置无效。";
  if(!positiveInt(v.hours)||Number(v.hours)>24)return "观察时长应为 1 至 24 的整小时数。";
  if(v.mode==="fixed"&&24%Number(v.hours))return "请选择能整除 24 小时的周期。";
  if(!positiveInt(v.rounds))return "已平仓回合数应为正整数。";
  if(!positiveInt(v.min)||Number(v.min)>Number(v.hours))return "最短间隔应为正整数，且不能长于观察时长。";
}

export function changeMode(v,mode){
  if(mode!=="fixed")return {...v,mode};
  const hours=positiveInt(v.hours)&&24%Number(v.hours)===0?v.hours:common.hours;
  const min=String(Math.min(positiveInt(v.min)?Number(v.min):Number(common.min),Number(hours)));
  return {...v,mode,hours,min,rounds:positiveInt(v.rounds)?v.rounds:common.rounds};
}

export function parseSettings(raw){
  const g=raw?.general;
  if(!Number.isSafeInteger(raw?.revision)||raw.revision<0||
    !decimal(raw.equity)||!g||
    ![g.hours,g.rounds,g.min].every(Number.isSafeInteger)||invalidReview(g))return null;
  // A reduced contract limit must not hide saved settings or block edits
  // to unrelated sections. Legacy servers used a per-profile limit or
  // accepted up to 5× when there was no leverage field.
  const exposureLimits={};
  for(const id of strategies){
    const profile=raw.risk?.[id];
    if(!Number.isSafeInteger(profile?.adds)||profile.adds<0||invalidProfile(profile))return null;
    const limit=raw.maxLeverage===undefined?profile.leverage??"5":raw.maxLeverage;
    if(typeof limit!=="string"||!positiveInt(limit))return null;
    exposureLimits[id]=limit;
  }
  return {revision:raw.revision,equity:raw.equity,exposureLimits,...settingsSnapshot(raw)};
}

const riskKeys=["first","exposure","risk"];
const fields={
  first:["首仓上限","%"],exposure:["最大名义敞口","×"],risk:["回合计划亏损上限","%"],
  review:["自动复盘"],ask:["AI 预判复盘"],mode:["复盘模式"],rounds:["已平仓回合数"," 个"],
  hours:["观察时长"," 小时"],min:["最短间隔"," 小时"]
};
function changeRow(key,before,after){
  const [name,unit=""]=fields[key];
  const format=v=>typeof v==="boolean"?(v?"开启":"关闭"):key==="mode"?(v==="fixed"?"固定周期":"混合模式"):v+unit;
  return {name,from:format(before[key]),to:format(after[key])};
}
export function settingsChanges(saved,draft){
  const risks=[],groups={};
  for(const id of strategies){
    const before=saved.risk[id],after=draft.risk[id];
    const keys=riskKeys.filter(k=>units(before[k])!==units(after[k]));
    if(!keys.length)continue;
    risks.push(id);
    groups[names[id]+"风险上限"]=keys.map(k=>changeRow(k,before,after));
  }
  const changed=Object.keys(common).filter(k=>saved.general[k]!==draft.general[k]);
  if(changed.length)groups["通用设置"]=changed.map(k=>changeRow(k,saved.general,draft.general));
  return {risks,changed,groups,labels:Object.keys(groups)};
}
export function settingsPatch(saved,draft){
  const error=invalidReview(draft.general)||strategies.map(id=>invalidProfile(draft.risk[id])).find(Boolean);
  if(error)throw new Error(error);
  const {risks,changed,labels}=settingsChanges(saved,draft);
  if(!labels.length)throw new Error("没有可保存的更改。");
  const patch={revision:saved.revision};
  if(risks.length)patch.risk=Object.fromEntries(risks.map(id=>{
    const issue=invalidRisk(draft.risk[id],saved.exposureLimits?.[id]);
    if(issue)throw new Error(names[id]+" · "+issue);
    const {first,exposure,risk}=draft.risk[id];
    return [id,{first,exposure,risk}];
  }));
  if(changed.length){
    const {review,ask,mode,hours,min,rounds}=draft.general;
    patch.general={review,ask,mode,hours:Number(hours),min:Number(min),rounds:Number(rounds)};
  }
  return patch;
}
export function promptURL(style){
  if(!strategies.includes(style))throw new Error("未知交易风格。");
  return "/api/root-prompt?strategy="+style;
}
export function canSaveSettings(status){
  return validSnapshot(status,"settings") && status.control?.online===true &&
    status.control.pending===null && status.control.mode!=="STOPPING";
}
export async function sendSettings(status,saved,draft,signal){
  if(!canSaveSettings(status)||saved.revision!==status.versions.settings){
    throw new Error("设置或账户状态已变化，请核对后重新保存。");
  }
  const response=await apiFetch("/api/settings",{
    method:"POST",cache:"no-store",signal,redirect:"error",mode:"same-origin",
    headers:{"Content-Type":"application/json","X-HyperFly-Token":status.control.token},
    body:JSON.stringify(settingsPatch(saved,draft))
  });
  if(response.status===409){
    const conflict=await response.json().catch(()=>null);
    if(conflict?.error==="请先升级模拟引擎，再提高最大名义敞口")
      throw new Error("请先升级模拟引擎，再提高最大名义敞口。");
    throw new Error("设置已在其他页面更新，请核对最新设置。");
  }
  if(response.status===403)throw new Error("保存权限已失效，请刷新页面后重试。");
  if(response.status===400){
    const failure=await response.json().catch(()=>null);
    if(failure?.error==="最大名义敞口超过合约上限，请核对最新设置")
      throw new Error("最大名义敞口超过合约上限，请核对最新设置。");
    throw new Error("参数未通过校验，请检查修改内容。");
  }
  const result=response.status===200?parseSettings(await response.json()):null;
  if(!result||result.revision!==saved.revision+1||settingsChanges(result,draft).labels.length){
    throw new Error("暂时无法确认保存结果，请核对最新设置。");
  }
  return result;
}

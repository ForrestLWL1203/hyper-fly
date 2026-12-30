import {apiFetch} from "./session.js";

// Only the control service can acknowledge a transition. A POST receipt is not
// a substitute for the next authoritative snapshot.
const allowed = {
  STOPPED: ["start","switch"],
  RUNNING: ["pause","switch","close","cancel"],
  PAUSED: ["resume", "stop","switch","close","cancel"],
  STOPPING: [],
};
export const strategies = ["conservative","aggressive"];
export const actionLabels = {start:"启动", pause:"暂停", resume:"恢复", stop:"停止并清仓", switch:"切换交易风格",close:"平仓",cancel:"撤单"};
export const modeLabels = {STOPPED:"已停止", RUNNING:"运行中", PAUSED:"已暂停", STOPPING:"清仓中"};
export const pendingLabels = {start:"启动中", pause:"暂停中", resume:"恢复中", stop:"清仓中", switch:"切换中",close:"平仓中",cancel:"撤单中"};

export function validSnapshot(data,view) {
  const versions=data?.versions;
  if(!versions || !strategies.includes(data.strategy))return false;
  const positions=typeof versions.inventory==="string" && typeof versions.positions==="string";
  const decisions=typeof versions.decisions==="string";
  const settings=Number.isSafeInteger(versions.settings)&&versions.settings>=0;
  const account=typeof versions.account==="string"&&!!versions.account;
  const ready={positions,decisions,settings,account};
  if(view==null?!Object.values(ready).some(Boolean):ready[view]!==true)return false;
  const c=data.control;
  if(c==null)return true;
  if(!Number.isSafeInteger(data.accountVersion)||data.accountVersion<0)return false;
  return Object.hasOwn(allowed,c.mode) && typeof c.online === "boolean" &&
    Number.isSafeInteger(c.revision) && c.revision >= 0 &&
    (c.pending === null || Object.hasOwn(actionLabels,c.pending)) &&
    (c.pending === "switch" ? strategies.includes(c.target) : c.target == null) &&
    (c.error == null || typeof c.error === "string") &&
    typeof c.token === "string" && !!c.token;
}

// Alert delivery is advisory. A malformed alert must never disable a valid
// manual exit, nor can any alert grant permission to submit an order.
export function modelAlert(data) {
  const value=data?.modelAlert, c=data?.control;
  if(!value || !["error","warning"].includes(value.level) ||
     typeof value.message!=="string" || !value.message.trim() || value.message.length>128)return null;
  if(c ? !c.online || !["RUNNING","PAUSED"].includes(c.mode) || ["stop","switch"].includes(c.pending)
       : !data.running)return null;
  return {level:value.level,message:value.message};
}

export function canRequest(c, action) {
  return c?.online === true && c.pending === null &&
    (!["start","resume"].includes(action) || c.canStart===true) &&
    (action!=="switch" || c.canSwitch===true) &&
    (!["close","cancel"].includes(action)||c.canManage===true) &&
    Object.hasOwn(allowed,c.mode) && allowed[c.mode].includes(action);
}

// Ignore mark movement when confirming a stop, but invalidate the confirmation
// on a new position, different quantity, changed open orders or service restart.
export function confirmationKey(data,target) {
  const c=data?.control;
  if (!c) return null;
  return JSON.stringify([c.token,c.revision,c.mode,data.strategy,data.model,target,data.accountVersion]);
}

export async function sendCommand(data,action,key,{signal,target,manual}={}) {
  const c=data?.control;
  const switching=action==="switch";
  const scoped=action==="close" || action==="cancel";
  if (!validSnapshot(data) || !canRequest(c,action) ||
      (switching && (!strategies.includes(target) || target===data.strategy)) ||
      (scoped && (!manual?.planId || !Number.isSafeInteger(manual.accountVersion) ||
        manual.accountVersion!==data.accountVersion || (action==="cancel")!==!!manual.orderId)) ||
      (["start","stop","switch","close","cancel"].includes(action) && confirmationKey(data,target)!==key)) {
    throw new Error("账户状态已变化，请核对后重新操作。");
  }
  const response=await apiFetch("/api/control", {
    method:"POST", cache:"no-store", signal, redirect:"error", mode:"same-origin",
    headers:{"Content-Type":"application/json","X-HyperFly-Token":c.token},
    body:JSON.stringify({action,revision:c.revision,
      ...(action==="stop" || switching || scoped ? {confirmed:true} : {}),
      ...(scoped ? {planId:manual.planId,accountVersion:manual.accountVersion,orderId:manual.orderId}:{}),
      ...(switching ? {strategy:target} : {})}),
  });
  const receipt=await response.json();
  if (response.status!==202 || receipt?.ok!==true) {
    throw new Error(typeof receipt?.error==="string" && receipt.error
      ? receipt.error : "指令未获确认，请核对最新运行状态。");
  }
  const pending=receipt.control;
  if (pending?.pending!==action || pending.token!==c.token ||
      (switching && pending.target!==target) ||
      pending.mode!==c.mode || pending.revision!==c.revision+1) {
    throw new Error("指令回执与当前状态不符，请核对最新运行状态。");
  }
}

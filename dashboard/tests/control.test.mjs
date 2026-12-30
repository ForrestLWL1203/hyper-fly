import assert from "node:assert/strict";
import {test} from "node:test";
import {canRequest, confirmationKey, modelAlert, sendCommand, validSnapshot} from "../src/control.js";
import {applyFrame} from "../src/resources.js";
import {strategyName} from "../src/data.js";

const sample = (mode = "PAUSED") => ({
  versions:{positions:"p",inventory:"i"},strategy:"aggressive",model:"mock",now:123,
  accountVersion:9,quote:{row:{price:48000,pnl:42}},
  control:{mode,canStart:true,online:true,revision:18,pending:null,error:null,token:"test-session"},
});

test("start requires a verified active model even on a connected service",()=>{
  const c=sample("STOPPED").control;
  assert.equal(canRequest(c,"start"),true);
  for(const canStart of [undefined,false,null,"true"]) {
    const blocked={...c,canStart,canSwitch:true};
    assert.equal(canRequest(blocked,"start"),false);
    assert.equal(canRequest(blocked,"switch"),true);
    assert.equal(canRequest({...blocked,mode:"PAUSED"},"resume"),false);
    assert.equal(canRequest({...blocked,mode:"PAUSED"},"stop"),true);
    assert.equal(canRequest({...blocked,mode:"PAUSED",canManage:true},"close"),true);
  }
});

test("model warnings clear on SSE recovery without locking manual exits or switching page versions",()=>{
  const alert={level:"error",message:"当前仅风控。仍可手动平仓和撤单。"};
  for(const [view,versions] of Object.entries({
    positions:{positions:"p",inventory:"i"}, decisions:{decisions:"d"}, settings:{settings:0}, account:{account:"a"}
  })){
    const initial=applyFrame(null,{...sample(),sequence:1,versions},true);
    initial.control.canManage=true;
    const warning=applyFrame(initial,{sequence:2,modelAlert:alert});
    assert.deepEqual(modelAlert(warning),alert);
    assert.equal(validSnapshot(warning,view),true);
    assert.equal(canRequest(warning.control,"close"),true);
    assert.equal(canRequest(warning.control,"cancel"),true);
    assert.equal(confirmationKey(initial),confirmationKey(warning));
    assert.equal(modelAlert(applyFrame(warning,{sequence:3,modelAlert:null})),null);
    assert.equal(modelAlert(applyFrame(warning,initial,true)),null);
    for(const patch of [{online:false},{pending:"switch"},{pending:"stop"},{mode:"STOPPED"}])
      assert.equal(modelAlert({...warning,control:{...warning.control,...patch}}),null);
  }
});

test("low balance is advisory, malformed alert content never affects control validity",()=>{
  const data=sample("RUNNING");
  const low={level:"warning",message:"DeepSeek 余额偏低，剩余 0.30 CNY。"};
  assert.deepEqual(modelAlert({...data,modelAlert:low}),low);
  for(const value of [{},null,{...low,level:"other"},{...low,message:[]},{...low,message:" "}]){
    const snapshot={...data,modelAlert:value};
    assert.equal(validSnapshot(snapshot),true);
    assert.equal(modelAlert(snapshot),null);
  }
});

test("account reads require the current page version and never synthesize a writable control", () => {
  assert.equal(validSnapshot({...sample(),control:undefined},"positions"),true);
  assert.equal(validSnapshot(sample(),"decisions"),false);
  assert.equal(validSnapshot({...sample(),versions:undefined,positions:[],decisions:[]}),false);
  assert.equal(canRequest(undefined,"start"), false);
  assert.equal(validSnapshot(sample()), true);
  for (const change of [
    {mode:"starting"}, {token:""}, {revision:-1}, {revision:"2"}, {revision:null},
    {online:1}, {pending:"invalid"}, {error:{}},
  ]) {
    const data=sample();
    Object.assign(data.control,change);
    assert.equal(validSnapshot(data),false);
  }
  assert.equal(strategyName("aggressive"),"激进派");
  assert.equal(strategyName("conservative"),"保守派");
  assert.equal(strategyName(undefined),"—");
});

test("each mode allows only its own controls, with no actions during clearing or pending writes", () => {
  const actions=["start","pause","resume","stop","switch"];
  const matrix={STOPPED:["start"],RUNNING:["pause"],PAUSED:["resume","stop"],STOPPING:[]};
  for(const [mode, expected] of Object.entries(matrix)) {
    const {control}=sample(mode);
    assert.deepEqual(actions.filter(a=>canRequest(control,a)),expected);
    control.canSwitch=true;
    assert.deepEqual(actions.filter(a=>canRequest(control,a)),mode==="STOPPING"?[]:[...expected,"switch"]);
    assert.deepEqual(actions.filter(a=>canRequest({...control,online:false},a)),[]);
    for(const pending of actions) {
      assert.deepEqual(actions.filter(a=>canRequest({...control,pending},a)),[]);
    }
  }
});

test("style switch is opt-in, locked to the confirmed target and invalidated by fills", async t=>{
  const send=t.mock.method(globalThis,"fetch",()=>{throw new Error("unexpected request")});
  const data=sample("RUNNING");
  const target="conservative";
  const key=confirmationKey(data,target);
  const reject=(to=target,confirmation=key)=>assert.rejects(
    sendCommand(data,"switch",confirmation,{target:to}),/状态已变化/
  );
  for(const enabled of [undefined,false,"true",1]) {
    data.control.canSwitch=enabled;
    await reject();
  }
  data.control.canSwitch=true;
  await reject(target,null);
  await reject(target,confirmationKey(data,"aggressive"));
  await reject(data.strategy,confirmationKey(data,data.strategy));
  await reject("unknown",confirmationKey(data,"unknown"));
  data.accountVersion++;
  await reject();
  assert.equal(send.mock.callCount(),0);
});

test("switch preserves account and source mode, posts only target and confirmation, validates receipt",async t=>{
  const calls=[];
  let data;
  const send=t.mock.method(globalThis,"fetch",async (path,options)=>{
    const body=JSON.parse(options.body);
    calls.push({path,body});
    const control={...data.control,pending:"switch",revision:19,target:body.strategy};
    return Response.json({ok:true,control},{status:202});
  });
  for(const mode of ["STOPPED","RUNNING","PAUSED"]) {
    for(const target of ["conservative","aggressive"]) {
      data=sample(mode);
      data.control.canSwitch=true;
      data.strategy=target==="aggressive"?"conservative":"aggressive";
      await sendCommand(data,"switch",confirmationKey(data,target),{target});
      assert.deepEqual(calls.at(-1),{path:"/api/control",body:{action:"switch",revision:18,confirmed:true,strategy:target}});
      assert.notEqual(data.strategy,target);
      assert.equal(data.control.mode,mode);
      assert.equal(data.control.pending,null);
    }
  }
  send.mock.mockImplementation(async ()=>Response.json(
    {ok:true,control:{...data.control,pending:"switch",target:"conservative",revision:19}},{status:202}
  ));
  await assert.rejects(sendCommand(data,"switch",confirmationKey(data,"aggressive"),{target:"aggressive"}),/回执/);
  assert.equal(send.mock.callCount(),7);
});

test("a clearing switch remains visible, but never accepts another action",()=>{
  const data=sample("STOPPING");
  Object.assign(data.control,{pending:"switch",canSwitch:true,target:"conservative"});
  assert.equal(validSnapshot(data),true);
  for (const action of ["start","pause","resume","stop","switch"]) {
    assert.equal(canRequest(data.control,action),false);
  }
  for (const target of [null,undefined,"other"]) {
    data.control.target=target;
    assert.equal(validSnapshot(data),false);
  }
});

test("a price tick keeps the modal valid, but fill, order, strategy and session changes invalidate it", () => {
  const data=sample(), key=confirmationKey(data);
  data.quote.row.price += 100;
  data.quote.row.pnl += 5;
  data.now += 1000;
  assert.equal(confirmationKey(data),key);
  for(const change of [
    d=>d.control.revision++,
    d=>d.control.token="other",
    d=>d.model="other-model",
    d=>d.strategy="conservative",
    d=>d.accountVersion++, // Partial fills, withdrawals and replacements are ledger mutations.
  ]) {
    const copy=structuredClone(data);
    change(copy);
    assert.notEqual(confirmationKey(copy),key);
  }
});

test("stop and start require explicit current confirmations, including before the first round",async t=>{
  const send=t.mock.method(globalThis,"fetch",()=>{throw new Error("unexpected request")});
  for(const [mode,action] of [["PAUSED","stop"],["STOPPED","start"]]) {
    const data=sample(mode);
    await assert.rejects(sendCommand(data,action),/状态已变化/);
    const key=confirmationKey(data);
    data.control.revision++;
    await assert.rejects(sendCommand(data,action,key),/状态已变化/);
  }
  assert.equal(send.mock.callCount(),0);
});

test("writes send no order, quantity or trading inputs, and accepted receipt cannot advance client state", async t=>{
  const calls=[];
  t.mock.method(globalThis,"fetch",async (path,options)=>{
    calls.push({path,options});
    const {action,revision}=JSON.parse(options.body);
    const mode={start:"STOPPED",pause:"RUNNING",resume:"PAUSED",stop:"PAUSED"}[action];
    const control={...sample(mode).control,pending:action,revision:revision+1};
    return Response.json({ok:true,control},{status:202});
  });
  for(const [mode,action] of [["STOPPED","start"],["RUNNING","pause"],["PAUSED","stop"],["PAUSED","resume"]]) {
    const data=sample(mode);
    await sendCommand(data,action,confirmationKey(data));
    const {path,options}=calls.at(-1);
    assert.equal(path,"/api/control");
    assert.equal(options.method,"POST");
    assert.equal(options.mode,"same-origin");
    assert.equal(options.redirect,"error");
    assert.equal(options.headers["X-HyperFly-Token"],data.control.token);
    assert.deepEqual(JSON.parse(options.body),{action,revision:18,...(action==="stop"?{confirmed:true}:{})});
    assert.equal(data.control.mode,mode);
    assert.equal(data.control.revision,18);
  }
  assert.equal(calls.length,4);
});

test("a conflict or disconnected POST is surfaced without retries", async t=>{
  const send=t.mock.method(globalThis,"fetch",async ()=>Response.json(
    {ok:false,error:"状态已变更"},{status:409}
  ));
  const data=sample();
  await assert.rejects(sendCommand(data,"resume"),/状态已变更/);
  assert.equal(send.mock.callCount(),1);
  send.mock.mockImplementation(async ()=>{throw new TypeError("network error")});
  await assert.rejects(sendCommand(data,"resume"),TypeError);
  assert.equal(send.mock.callCount(),2);
  send.mock.mockImplementation(async ()=>Response.json(
    {ok:true,control:{...data.control,pending:"stop",revision:19}},{status:202}
  ));
  await assert.rejects(sendCommand(data,"resume"),/回执与当前状态不符/);
  assert.equal(send.mock.callCount(),3);
});

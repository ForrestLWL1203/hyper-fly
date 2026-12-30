import assert from "node:assert/strict";
import test from "node:test";
import {
  canSaveSettings, changeMode, common, defaults, exposureLabel, invalidReview, invalidRisk,
  parseSettings, promptURL, sendSettings, settingsChanges, settingsPatch, settingsSnapshot
} from "../src/settingsData.js";
import {validSnapshot} from "../src/control.js";
import {example} from "../src/settings-preview/example.js";

test("settings expose review preferences and risk ceilings without order-count controls", () => {
  assert.deepEqual(common, {review:true, ask:false, mode:"hybrid", rounds:"5", hours:"12", min:"4"});
  assert.deepEqual(Object.keys(defaults).sort(), ["aggressive", "conservative"]);
  for (const profile of Object.values(defaults)) {
    assert.deepEqual(Object.keys(profile).sort(), ["adds", "exposure", "first", "risk"]);
  }
  assert.deepEqual(settingsSnapshot({general:common, risk:defaults}), {general:common, risk:defaults});
});

test("edits preserve both styles and omit legacy switches from the saved preview", () => {
  const legacy = {allow_multiple_resting_orders:false, multiple:false, maxOrders:1, cleanup:false};
  const snapshot = settingsSnapshot({
    general:{...common, ...legacy, review:false, ask:true},
    risk:{
      conservative:{...defaults.conservative, ...legacy, first:"15"},
      aggressive:{...defaults.aggressive, ...legacy, exposure:"4"},
    },
  });
  assert.deepEqual(snapshot, {
    general:{...common, review:false, ask:true},
    risk:{
      conservative:{...defaults.conservative, first:"15"},
      aggressive:{...defaults.aggressive, exposure:"4"},
    },
  });
});

const status={
  strategy:"aggressive",accountVersion:0,versions:{settings:0},
  control:{online:true,revision:17,token:"demo-control",pending:null,mode:"STOPPED"}
};
const saved=parseSettings(example);
const riskEdit={...saved,risk:{...saved.risk,aggressive:{...saved.risk.aggressive,first:"85.50"}}};

test("settings accept revision zero without touching inventory or decision versions",()=>{
  assert.equal(validSnapshot(status,"settings"),true);
  assert.equal(validSnapshot(status,"positions"),false);
  assert.equal(validSnapshot(status,"decisions"),false);
  assert.equal(canSaveSettings(status),true);
  assert.equal(canSaveSettings({...status,control:undefined}),false);
  for(const settings of [null,-1,"0",1.1,Number.MAX_SAFE_INTEGER+1]){
    assert.equal(validSnapshot({...status,versions:{settings}},"settings"),false);
  }
  for(const control of [{online:false},{pending:"start"},{mode:"STOPPING"}]){
    assert.equal(canSaveSettings({...status,control:{...status.control,...control}}),false);
  }
});

test("settings parse only complete wire snapshots without adding preview defaults",()=>{
  assert.deepEqual(saved,{revision:0,equity:"5000",risk:defaults,general:common});
  for(const patch of [
    {revision:"0"},{equity:null},{equity:""},{equity:"NaN"},{equity:"0x100"},
    {risk:{aggressive:defaults.aggressive}},
    {risk:{...defaults,aggressive:{...defaults.aggressive,adds:-1}}},
    {general:{...example.general,ask:"false"}},{general:{...example.general,min:"4"}},
    {general:{...example.general,mode:"test"}},{general:{...example.general,hours:25}},
  ])assert.equal(parseSettings({...example,...patch}),null);
  assert.equal(parseSettings(null),null);
});

test("risk decimal validation uses exact bounds, including near-equal percentages",()=>{
  const profile=defaults.conservative;
  assert.equal(invalidRisk({...profile,first:"60"}),undefined);
  assert.equal(invalidRisk({...profile,first:"500",exposure:"5",risk:"100"}),undefined);
  for(const patch of [
    {first:"60.000000000000000000001"},{exposure:"5.0000000000000000000001"},
    {risk:"100.00000000000000001"},{risk:"0"},{risk:"0.12345678901234567890123"},
    {risk:"02"},{first:"-2"},{risk:"2e-4"},{exposure:""},{first:20},
  ])assert.ok(invalidRisk({...profile,...patch}));
  assert.equal(exposureLabel("0.6"),"0.60×");
  assert.equal(exposureLabel("0.6",true),"0.66×");
  assert.equal(exposureLabel("5",true),"5.50×");
  assert.equal(exposureLabel("0.0035",true),"0.00385×");
  const padded={...saved,risk:{...saved.risk,aggressive:{...defaults.aggressive,risk:"2.00"}}};
  assert.equal(settingsChanges(saved,padded).labels.length,0);
  assert.throws(()=>settingsPatch(saved,padded),/没有可保存/);
});

test("only changed styles are submitted, without fixed add counts, prompts or archive flags",()=>{
  const draft={...riskEdit,general:{...common,cleanup:false},risk:{...riskEdit.risk,
    aggressive:{...riskEdit.risk.aggressive,adds:99,body:"omit"},
  }};
  assert.deepEqual(settingsPatch(saved,draft),{
    revision:0,risk:{aggressive:{first:"85.50",exposure:"5",risk:"2"}}
  });
  assert.deepEqual(settingsPatch(saved,{...saved,general:{...common,review:false,cleanup:true}}),{
    revision:0,general:{...example.general,review:false}
  });
  const both={general:{...common,ask:true},risk:{...riskEdit.risk,conservative:{...defaults.conservative,first:"10"}}};
  const patch=settingsPatch(saved,both);
  assert.deepEqual(Object.keys(patch.risk),["conservative","aggressive"]);
  assert.deepEqual(patch.general,{...example.general,ask:true});
});

test("a short fixed cycle normalizes the hidden minimum and accepts only valid whole hours",()=>{
  const fixed=changeMode({...common,hours:"1",min:"4"},"fixed");
  assert.equal(invalidReview(fixed),undefined);
  assert.deepEqual(settingsPatch(saved,{...saved,general:fixed}),{
    revision:0,general:{...example.general,mode:"fixed",hours:1,min:1}
  });
  assert.equal(changeMode({...common,hours:"7"},"fixed").hours,"12");
  for(const patch of [
    {hours:"0"},{hours:"25"},{rounds:"9007199254740992"},{rounds:"5.2"},{min:"13"},
    {mode:"fixed",hours:"7"},{mode:"fixed",hours:"1",min:"4"}
  ])assert.ok(invalidReview({...common,...patch}));
});

test("prompt links are local direct downloads and never control the active style",()=>{
  for(const style of ["aggressive","conservative"]){
    assert.equal(promptURL(style),"/api/root-prompt?strategy="+style);
  }
  assert.throws(()=>promptURL("conservative&v=9"));
});

test("settings writes use the settings revision, the control token and the committed response",async t=>{
  const controller=new AbortController();
  const next={...example,revision:1,risk:{...defaults,aggressive:{...defaults.aggressive,first:"85.5"}}};
  const requests=t.mock.method(globalThis,"fetch",async(url,init)=>{
    assert.equal(url,"/api/settings");
    assert.equal(init.method,"POST");
    assert.equal(init.cache,"no-store");
    assert.equal(init.mode,"same-origin");
    assert.equal(init.redirect,"error");
    assert.equal(init.signal,controller.signal);
    assert.equal(init.headers["X-HyperFly-Token"],status.control.token);
    assert.equal(init.headers["Content-Type"],"application/json");
    assert.deepEqual(JSON.parse(init.body),settingsPatch(saved,riskEdit));
    return Response.json(next);
  });
  assert.deepEqual(await sendSettings(status,saved,riskEdit,controller.signal),parseSettings(next));
  assert.equal(requests.mock.callCount(),1);
});

test("stale, disconnected or read-only settings never send a write",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  for(const value of [null,{...status,versions:{settings:1}},{...status,control:null},
    {...status,control:{...status.control,online:false}}]){
    await assert.rejects(sendSettings(value,saved,riskEdit),/状态已变化/);
  }
  assert.equal(request.mock.callCount(),0);
});

test("failed settings writes and stale receipts are never retried or presented as success",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  for(const [code,msg] of [[409,/已在其他页面更新/],[403,/权限/],[400,/校验/],[500,/核对/],[200,/核对/]]){
    request.mock.mockImplementationOnce(async()=>Response.json(example,{status:code}));
    await assert.rejects(sendSettings(status,saved,riskEdit),msg);
  }
  request.mock.mockImplementationOnce(async()=>Response.json({...example,revision:1}));
  await assert.rejects(sendSettings(status,saved,riskEdit),/核对/);
  assert.equal(request.mock.callCount(),6);
});

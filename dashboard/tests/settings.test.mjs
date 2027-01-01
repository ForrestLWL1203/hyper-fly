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
    assert.deepEqual(Object.keys(profile).sort(), ["exposure", "first", "risk"]);
  }
  assert.deepEqual(settingsSnapshot({general:common, risk:defaults}), {general:common, risk:defaults});
});

test("edits preserve both styles and omit legacy switches from the saved preview", () => {
  const legacy = {adds:5,leverage:"25", allow_multiple_resting_orders:false, multiple:false, maxOrders:1, cleanup:false};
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
  assert.deepEqual(saved,{revision:0,waveMode:"ASSIST",equity:"5000",risk:defaults,general:common,exposureLimits:{conservative:"40",aggressive:"40"}});
  for(const patch of [
    {revision:"0"},{equity:null},{equity:""},{equity:"NaN"},{equity:"0x100"},
    {risk:{aggressive:defaults.aggressive}},
    {waveMode:null},{waveMode:"BAD"},{waveMode:"__proto__"},{waveMode:["OFF"]},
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
    {first:"60.000000000000000000001"},{exposure:"40.000000000000000000001"},
    {risk:"100.00000000000000001"},{risk:"0"},{risk:"0.12345678901234567890123"},
    {risk:"02"},{first:"-2"},{risk:"2e-4"},{exposure:""},{first:20},
  ])assert.ok(invalidRisk({...profile,...patch}));
  assert.equal(exposureLabel("0.6"),"0.60×");
  assert.equal(exposureLabel("5"),"5.00×");
  assert.equal(exposureLabel("0.0035"),"0.0035×");
  const padded={...saved,risk:{...saved.risk,aggressive:{...defaults.aggressive,risk:"2.00"}}};
  assert.equal(settingsChanges(saved,padded).labels.length,0);
  assert.throws(()=>settingsPatch(saved,padded),/没有可保存/);
});

test("contract limits apply across styles and legacy limits stay outside the editor",()=>{
  const legacy={...example,maxLeverage:undefined,risk:{...defaults,
    aggressive:{...defaults.aggressive,leverage:"12"}}};
  const parsed=parseSettings(legacy);
  assert.deepEqual(parsed.risk,defaults);
  assert.deepEqual(parsed.exposureLimits,{aggressive:"12",conservative:"5"});
  for(const maxLeverage of ["0","5.0","5e0","05","10.5",null,5,""]){
    assert.equal(parseSettings({...example,maxLeverage}),null);
  }
  for(const maxLeverage of ["8","17","40"]){
    const current=parseSettings({...legacy,maxLeverage});
    assert.deepEqual(current.exposureLimits,{aggressive:maxLeverage,conservative:maxLeverage});
    assert.deepEqual(current.risk,defaults);
  }
  assert.ok(invalidRisk({...defaults.aggressive,exposure:"8.000000000000000000001"},"8"));
});

test("8× exposure and 200% first order need no leverage setting or leverage in the POST",()=>{
  const profile={...defaults.aggressive,first:"200",exposure:"8",leverage:"5"};
  const draft={...saved,risk:{...saved.risk,aggressive:profile}};
  assert.equal(invalidRisk(profile,"8"),undefined);
  assert.deepEqual(settingsChanges(saved,draft).groups,{
    "激进派风险上限":[
      {name:"首仓上限",from:"100%",to:"200%"},
      {name:"最大名义敞口",from:"5×",to:"8×"},
    ],
  });
  assert.deepEqual(settingsPatch(saved,draft),{
    revision:0,risk:{aggressive:{first:"200",exposure:"8",risk:"2"}}
  });
  const stale={...saved,risk:{...saved.risk,conservative:{...defaults.conservative,leverage:"40"}}};
  assert.equal(settingsChanges(saved,stale).labels.length,0);
});

test("a newly reduced contract limit only blocks saving the affected style",()=>{
  const current=parseSettings({...example,maxLeverage:"4"});
  assert.equal(current.risk.aggressive.exposure,"5");
  assert.deepEqual(settingsPatch(current,{...current,general:{...common,review:false}}),{
    revision:0,general:{...example.general,review:false}
  });
  const conservative={...defaults.conservative,exposure:"0.8"};
  assert.deepEqual(settingsPatch(current,{...current,risk:{...current.risk,conservative}}),{
    revision:0,risk:{conservative:{first:"20",exposure:"0.8",risk:"0.5"}}
  });
  assert.throws(()=>settingsPatch(current,riskEdit),/激进派.*最大名义敞口.*4×/);
  const aggressive={...defaults.aggressive,exposure:"4"};
  assert.deepEqual(settingsPatch(current,{...current,risk:{...current.risk,aggressive}}),{
    revision:0,risk:{aggressive:{first:"100",exposure:"4",risk:"2"}}
  });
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
  const both={...saved,general:{...common,ask:true},risk:{...riskEdit.risk,conservative:{...defaults.conservative,first:"10"}}};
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

test("the draft cannot override the last known contract limit",async t=>{
  const fetch=t.mock.method(globalThis,"fetch");
  const draft={...saved,maxLeverage:"40",risk:{...saved.risk,aggressive:{...defaults.aggressive,exposure:"8",leverage:"40"}}};
  await assert.rejects(sendSettings(status,parseSettings({...example,maxLeverage:"6"}),draft),/最大名义敞口.*6×/);
  assert.equal(fetch.mock.callCount(),0);
});

test("old engine conflicts do not claim the settings changed on another page",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  request.mock.mockImplementationOnce(async()=>Response.json({error:"请先升级模拟引擎，再提高最大名义敞口"},{status:409}));
  await assert.rejects(sendSettings(status,saved,riskEdit),/升级模拟引擎/);
  request.mock.mockImplementationOnce(async()=>new Response("not JSON",{status:409}));
  await assert.rejects(sendSettings(status,saved,riskEdit),/已在其他页面更新/);
  request.mock.mockImplementationOnce(async()=>Response.json({error:"最大名义敞口超过合约上限，请核对最新设置"},{status:400}));
  await assert.rejects(sendSettings(status,saved,riskEdit),/合约上限/);
});

test("only plan accounts can edit wave evidence, separately from risk and review",()=>{
  const {waveMode,...oldWire}=example;
  const old=parseSettings(oldWire);
  assert.ok(!("waveMode" in old));
  assert.throws(()=>settingsPatch(old,{...old,waveMode:"ASSIST"}),/波浪辅助/);
  assert.deepEqual(settingsPatch(old,{...old,risk:riskEdit.risk}),settingsPatch(saved,riskEdit));
  const off=settingsSnapshot({...saved,waveMode:"OFF"});
  assert.deepEqual(settingsChanges(saved,off).groups,{"通用设置":[{name:"波浪辅助",from:"开启",to:"关闭"}]});
  assert.deepEqual(settingsPatch(saved,off),{revision:0,waveMode:"OFF"});
  const record=parseSettings({...example,waveMode:"RECORD"});
  assert.equal(settingsPatch(record,saved).waveMode,"ASSIST");
  const draft={...record,risk:riskEdit.risk,general:{...record.general,review:false}};
  assert.ok(!("waveMode" in settingsPatch(record,draft)));
  assert.deepEqual(settingsPatch(saved,{...draft,waveMode:"OFF"}),{...settingsPatch(record,draft),waveMode:"OFF"});
  assert.throws(()=>settingsPatch(saved,{...off,waveMode:"bad"}),/波浪辅助/);
});

test("wave toggle requires the acknowledged mode on the same settings revision",async t=>{
  const off={...saved,waveMode:"OFF"};
  const reply=t.mock.method(globalThis,"fetch",async()=>Response.json({...example,revision:1}));
  await assert.rejects(sendSettings(status,saved,off),/核对/);
  reply.mock.mockImplementation(async()=>Response.json({error:"请先升级模拟引擎，再调整波浪辅助"},{status:409}));
  await assert.rejects(sendSettings(status,saved,off),/升级模拟引擎/);
  reply.mock.mockImplementation(async()=>Response.json({...example,revision:1,waveMode:"OFF"}));
  assert.equal((await sendSettings(status,saved,off)).waveMode,"OFF");
});

test("plan loss ceiling remains an editable style limit, not an order budget",()=>{
  const aggressive={...saved.risk.aggressive,risk:"5"};
  const draft={...saved,risk:{...saved.risk,aggressive}};
  assert.deepEqual(settingsChanges(saved,draft).groups["激进派风险上限"],[
    {name:"计划亏损上限",from:"2%",to:"5%"}
  ]);
  assert.deepEqual(settingsPatch(saved,draft),{revision:0,risk:{aggressive}});
});

import assert from "node:assert/strict";
import test from "node:test";
import {accountAction,canCancelEnable,canEditAccount,parseAccount,sendAccount} from "../src/accountData.js";
import {validSnapshot} from "../src/control.js";

const revision="rev-1";
const at=1_700_000_000_000;
const main="0x"+"aa".repeat(20), agent="0x"+"ef".repeat(20);
const wallet={main,agent:"0xefef…efef",verified:true,expires:at};
const raw={
  revision,active:"deepseek",pending:null,wallet:null,
  models:{
    deepseek:{model:"deepseek",tail:"test",verified:true,at},
    gpt:{model:"gpt",tail:"1234",verified:true,at},
    qwen:{model:"qwen"},
    gemini:{model:"gemini",tail:"test",verified:false,at}
  }
};
const data=parseAccount(raw);
const status={
  strategy:"conservative",accountVersion:0,versions:{account:revision},
  control:{revision:0,token:"session",online:true,pending:null,mode:"STOPPED"}
};
const enable={action:"enable",provider:"gpt",confirmed:true};
const envelope={wrapped:"abc",iv:"xyz",ciphertext:"safe"};

test("only valid account revisions and control sessions can edit, including while the engine is offline",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  assert.equal(canEditAccount(status,data),true);
  assert.equal(canEditAccount({...status,control:{...status.control,online:false}},data),true);
  assert.equal(validSnapshot(status,"settings"),false);
  assert.equal(validSnapshot(status,"account"),true);
  for(const account of ["",null,0,false,{},[]]){
    assert.equal(validSnapshot({...status,versions:{account}},"account"),false);
  }
  for(const s of [{...status,control:null},{...status,versions:{account:"other"}},{...status,versions:{settings:1}}]){
    await assert.rejects(sendAccount(s,data,enable),/配置已变化/);
  }
  assert.equal(request.mock.callCount(),0);
});

test("account responses project the model, verification and masked wallet fields only",()=>{
  const sample=parseAccount({
    ...raw,wallet:{...wallet,privateKey:"never-keep"},secret:"never-keep",
    models:{...raw.models,gpt:{...raw.models.gpt,key:"never-keep"}}
  });
  assert.equal(sample.models.gpt.name,"OpenAI");
  assert.deepEqual(sample.wallet,wallet);
  assert.ok(!JSON.stringify(sample).includes("never-keep"));
  assert.equal(parseAccount({...raw,active:null}).active,null);
  for(const bad of [{revision:null},{active:"unknown"},{pending:"unknown"},{models:{}},
    {wallet:{...wallet,agent}},{wallet:{...wallet,expires:"today"}},{wallet:{...wallet,verified:1}},
    ...[{tail:"too-long"},{verified:true},{tail:"test",verified:"true"},{tail:"test",at:"invalid"}]
      .map(change=>({models:{...raw.models,qwen:{model:"qwen",...change}}}))]){
    assert.equal(parseAccount({...raw,...bad}),null);
  }
});

test("missing, rejected, unverified and already active keys cannot be enabled",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  for(const provider of ["qwen","gemini","deepseek","unknown","constructor"]){
    await assert.rejects(sendAccount(status,data,{...enable,provider}));
  }
  const model={tail:"1234",model:"qwen"};
  const unverified=parseAccount({...raw,models:{...raw.models,qwen:model}});
  await assert.rejects(sendAccount(status,unverified,{...enable,provider:"qwen"}),/验证/);
  await assert.rejects(sendAccount(status,{...data,pending:"gpt"},enable),/变化/);
  await assert.rejects(sendAccount(status,data,{...enable,confirmed:false}),/变化/);
  await assert.rejects(sendAccount(status,data,{action:"verifyKey",provider:"qwen"}),/先设置/);
  await assert.rejects(sendAccount(status,data,{action:"verifyAgent"}));
  assert.equal(request.mock.callCount(),0);
});

test("credential writes wrap only a trimmed secret with the exact request context",async t=>{
  const signal=new AbortController().signal;
  let expected,secret,next;
  const request=t.mock.method(globalThis,"fetch",async(url,init)=>{
    assert.equal(url,"/api/account");
    assert.equal(init.signal,signal);
    assert.equal(init.method,"POST");
    assert.equal(init.redirect,"error");
    assert.equal(init.cache,"no-store");
    assert.equal(init.mode,"same-origin");
    assert.equal(init.headers["X-HyperFly-Token"],"session");
    assert.equal(init.headers["Content-Type"],"application/json");
    assert.deepEqual(JSON.parse(init.body),{...expected,envelope});
    assert.ok(!init.body.includes(secret));
    return Response.json(next);
  });
  const seal=async(value,context,abort)=>{
    assert.equal(value,secret);
    assert.deepEqual(context,expected);
    assert.equal(abort,signal);
    return envelope;
  };
  expected={revision,action:"saveKey",provider:"gpt"};
  secret="opaque-test-value";
  next={...raw,revision:"rev-2",models:{...raw.models,gpt:{...raw.models.gpt,tail:"alue",at:at+1}}};
  const result=await sendAccount(status,data,{...expected,confirmed:true,main,agent,secret:" "+secret+"\n"},signal,seal);
  assert.equal(result.models.gpt.tail,"alue");
  assert.equal(result.active,"deepseek");
  expected={revision,action:"saveAgent",main,agent};
  secret="b".repeat(64);
  next={...raw,wallet,revision:"rev-3"};
  const updated=await sendAccount(status,data,{...expected,main:" "+main.toUpperCase(),agent:agent+" ",secret,provider:"other"},signal,seal);
  assert.deepEqual(updated.wallet,wallet);
  assert.equal(request.mock.callCount(),2);
});

test("malformed addresses, replacing the master and envelope failures never send secrets",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  const event={action:"saveAgent",main,agent,secret:"b".repeat(64)};
  for(const bad of [{agent:main},{agent:main.slice(0,-1)},{main:""},{secret:"not-a-key"}]){
    await assert.rejects(sendAccount(status,data,{...event,...bad}),/地址|私钥/);
  }
  const bound=parseAccount({...raw,wallet});
  assert.throws(()=>accountAction(bound,{...event,main:"0x"+"bb".repeat(20)}),/配置已变化/);
  const broken=async()=>{throw new Error("never-reveal")};
  await assert.rejects(sendAccount(status,data,event,undefined,broken),e=>!e.message.includes("never-reveal"));
  assert.equal(request.mock.callCount(),0);
});

test("revalidation and explicit activation use no credential fields and cannot claim an unrelated receipt",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  const bound=parseAccount({...raw,wallet});
  for(const event of [enable,{action:"verifyKey",provider:"gpt"},{action:"verifyAgent"}]){
    request.mock.mockImplementationOnce(async(url,init)=>{
      assert.equal(url,"/api/account");
      assert.deepEqual(JSON.parse(init.body),{revision,...event});
      return Response.json({...raw,revision:"rev-2",wallet,pending:"gpt"});
    });
    const result=await sendAccount(status,bound,{...event,secret:"never-send",main,agent});
    assert.equal(result.active,"deepseek");
    assert.equal(result.pending,"gpt");
  }
  request.mock.mockImplementationOnce(async()=>Response.json(raw));
  await assert.rejects(sendAccount(status,data,enable),/未能确认/);
  request.mock.mockImplementationOnce(async()=>Response.json({error:"secret"}, {status:400}));
  await assert.rejects(sendAccount(status,data,enable),/未能确认/);
  request.mock.mockImplementationOnce(async()=>Response.json({error:"验证失败"}, {status:400}));
  await assert.rejects(sendAccount(status,data,enable),/验证失败/);
  request.mock.mockImplementationOnce(async()=>Response.json({}, {status:409}));
  await assert.rejects(sendAccount(status,data,enable),/配置已变化/);
  assert.equal(request.mock.callCount(),7);
});

test("cancel only a pending model switch to restore WAIT or a verified current provider",async t=>{
  const cancel={action:"cancelEnable",confirmed:true};
  const pending={...data,pending:"gpt"};
  const request=t.mock.method(globalThis,"fetch");
  for(const value of [data,{...pending,active:"gpt"},{...pending,active:"qwen"},{...pending,active:"gemini"}]){
    assert.equal(canCancelEnable(value),false);
    await assert.rejects(sendAccount(status,value,cancel),/配置已变化/);
  }
  await assert.rejects(sendAccount(status,pending,{action:"cancelEnable"}),/配置已变化/);
  assert.equal(request.mock.callCount(),0);
  for(const active of ["deepseek",null]){
    const entry={...pending,active};
    assert.equal(canCancelEnable(entry),true);
    request.mock.mockImplementationOnce(async(url,init)=>{
      assert.equal(url,"/api/account");
      assert.deepEqual(JSON.parse(init.body),{revision,...cancel});
      return Response.json({...raw,active,revision:"rev-2"});
    });
    const result=await sendAccount(status,entry,{...cancel,provider:"gpt",secret:"ignored"});
    assert.equal(result.active,active);
    assert.equal(result.pending,null);
  }
});

test("withdrawal rejects a receipt with a different, unverified or still-pending target",async t=>{
  const request=t.mock.method(globalThis,"fetch");
  for(const patch of [{active:"gpt"},{pending:"gpt"},{models:{...raw.models,deepseek:{model:"deepseek"}}}]){
    request.mock.mockImplementationOnce(async()=>Response.json({...raw,...patch,revision:"rev-2"}));
    await assert.rejects(sendAccount(status,{...data,pending:"gpt"},{action:"cancelEnable",confirmed:true}),/未能确认/);
  }
  assert.equal(request.mock.callCount(),3);
});

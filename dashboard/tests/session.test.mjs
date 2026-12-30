import assert from "node:assert/strict";
import test from "node:test";
import {apiFetch, changeSession, readSession, sessionChanged, sessionEvents} from "../src/session.js";

test("only an explicit session response can open the board or request credentials",async t=>{
  let data={required:true,authenticated:false,ignored:"omit"};
  const signal=new AbortController().signal;
  t.mock.method(globalThis,"fetch",async(path,options)=>{
    assert.equal(path,"/api/session");
    assert.equal(options.signal,signal);
    assert.equal(options.redirect,"error");
    assert.equal(options.mode,"same-origin");
    assert.equal(options.cache,"no-store");
    return Response.json(data);
  });
  assert.deepEqual(await readSession(signal),{required:true,authenticated:false});
  data={required:false,authenticated:true};
  assert.deepEqual(await readSession(signal),data);
  for(data of [null,{}, {required:"false",authenticated:true},{required:true,authenticated:1}])
    await assert.rejects(readSession(signal));
});

test("login and logout only submit same-origin POSTs and never echo credentials",async t=>{
  const form={username:"test",password:"test fixture",remember:true};
  let status=401;
  const spy=t.mock.method(globalThis,"fetch",async()=>Response.json(
    status===200?{ok:true}:{error:form.password},{status}
  ));
  assert.equal(await changeSession(form),"账号或密码错误，请重试。");
  status=429;
  assert.match(await changeSession(form),/过多/);
  status=200;
  assert.equal(await changeSession(form),"");
  assert.equal(await changeSession(),"");
  assert.equal(spy.mock.callCount(),4);
  for(const [index,call] of spy.mock.calls.entries()){
    const [path,options]=call.arguments;
    assert.equal(path,index===3?"/api/session/logout":"/api/session/login");
    assert.equal(options.method,"POST");
    assert.equal(options.redirect,"error");
    assert.equal(options.mode,"same-origin");
    assert.equal(options.cache,"no-store");
    assert.deepEqual(options.headers,{"Content-Type":"application/json"});
    assert.deepEqual(JSON.parse(options.body),index===3?{}:form);
  }
});

test("a 401 invalidates a current session without replaying writes or invalidating a new login",async t=>{
  let expire=0;
  const listener=()=>expire++;
  sessionEvents.addEventListener("expired",listener);
  t.after(()=>sessionEvents.removeEventListener("expired",listener));
  const spy=t.mock.method(globalThis,"fetch",async()=>new Response("",{status:401}));
  const post={method:"POST"};
  assert.equal((await apiFetch("/api/control",post)).status,401);
  assert.equal(spy.mock.callCount(),1);
  assert.equal(expire,1);
  const stale=apiFetch("/api/status");
  sessionChanged();
  await stale;
  assert.equal(expire,1);
  await apiFetch("/api/settings");
  assert.equal(expire,2);
});

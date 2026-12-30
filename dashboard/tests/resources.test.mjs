import assert from "node:assert/strict";
import {test} from "node:test";
import {setImmediate as nextTurn} from "node:timers/promises";
import {confirmationKey,sendCommand,validSnapshot} from "../src/control.js";
import {applyFrame,pageURL,reader,withQuote} from "../src/resources.js";

function pendingReader(t){
  const calls=[], values=[], errors=[];
  const request=reader(
    signal=>new Promise((resolve,reject)=>calls.push({signal,resolve,reject})),
    value=>values.push(value), err=>errors.push(err)
  );
  t.after(request.dispose);
  return {request,calls,values,errors};
}

test("burst invalidations coalesce behind one in-flight request",async t=>{
  const {request,calls,values,errors}=pendingReader(t);
  const first=request.refresh();
  for(let i=0;i<50;i++)request.refresh();
  assert.equal(calls.length,1);
  calls[0].resolve("first");
  await first;
  assert.equal(calls.length,2);
  calls[1].resolve("latest");
  await nextTurn();
  assert.equal(calls.length,2);
  assert.equal(values.at(-1),"latest");
  assert.deepEqual(errors,[]);
});

test("changing routes aborts active work, discards late responses and cancels queued refreshes",async t=>{
  for(const finish of ["resolve","reject"]){
    const {request,calls,values,errors}=pendingReader(t);
    const initial=request.refresh();
    request.refresh();
    request.dispose();
    assert.equal(calls[0].signal.aborted,true);
    calls[0][finish]("late");
    await initial;
    await request.refresh();
    assert.equal(calls.length,1);
    assert.deepEqual(values,[]);
    assert.deepEqual(errors,[]);
  }
});

test("page queries send just the current view filters and omit default values",()=>{
  const defaults={kind:"all",page:1,days:0,side:""};
  const filters={page:3,days:7,side:"SHORT",until:1798550937466,privateField:"ignored"};
  assert.equal(pageURL("positions",defaults),"positions");
  assert.equal(pageURL("decisions",defaults),"decisions");
  assert.equal(pageURL("positions",{...filters,kind:"closed"}),"positions?kind=closed&page=3&days=7&side=SHORT");
  assert.equal(pageURL("decisions",{...filters,kind:"WAIT"}),"decisions?kind=WAIT&page=3&days=7&until=1798550937466");
  assert.equal(pageURL("positions",{...filters,focus:"plan:1&x"}),"positions?focus=plan%3A1%26x");
});

test("SSE rejects gaps, replays and deltas without a base, then reconnects on a fresh snapshot",()=>{
  const initial={sequence:1,versions:{positions:"p",inventory:"i"},quote:{seq:3}};
  const update={sequence:2,quote:null};
  const latest=applyFrame(initial,update,false);
  assert.deepEqual(latest,{...initial,...update});
  assert.equal(initial.quote.seq,3);
  assert.throws(()=>applyFrame(null,update,false),/STREAM_GAP/);
  assert.throws(()=>applyFrame(initial,update,true),/STREAM_GAP/);
  assert.throws(()=>applyFrame(latest,update,false),/STREAM_GAP/);
  assert.throws(()=>applyFrame(latest,{sequence:4},false),/STREAM_GAP/);
  const other={sequence:1,versions:{decisions:"d"}};
  assert.deepEqual(applyFrame(latest,other,true),other);
});

test("only newer quotes from the same inventory update the active row and account summary",()=>{
  const page={inventory:"v1",seq:2,summary:{holding:1,equity:"5100"},
    rows:[{id:"active",price:"40000",qty:"1"},{id:"closed",price:"37500"}]};
  const quote={id:"active",seq:3,row:{price:"40001"},summary:{equity:"5101"}};
  const status={versions:{inventory:"v1"},quote};
  for(const stale of [
    null,{quote:null},{...status,versions:{inventory:"v2"}},
    {...status,quote:{...quote,seq:1}},{...status,quote:{...quote,seq:2}},
  ])assert.equal(withQuote(page,stale),page);
  const updated=withQuote(page,status);
  assert.deepEqual(updated.summary,{holding:1,equity:"5101"});
  assert.deepEqual(updated.rows[0],{id:"active",price:"40001",qty:"1"});
  assert.equal(updated.rows[1],page.rows[1]);
  assert.equal(page.rows[0].price,"40000");
  assert.equal(page.summary.equity,"5100");
});

const status={
  strategy:"aggressive",model:"mock",versions:{positions:"p1",inventory:"i1"},accountVersion:42,
  control:{mode:"PAUSED",revision:7,online:true,canManage:true,pending:null,token:"local-test"},
};

test("scoped status accepts one complete view and binds confirmations to the account revision",()=>{
  const key=confirmationKey(status);
  for(const versions of [status.versions,{decisions:"d1"}]){
    const next={...status,versions,quote:{seq:8}};
    assert.ok(validSnapshot(next));
    assert.equal(confirmationKey(next),key);
    assert.ok(!validSnapshot({...next,accountVersion:undefined}));
    assert.ok(validSnapshot({...next,control:undefined,accountVersion:undefined}));
    assert.notEqual(confirmationKey({...next,accountVersion:43}),key);
  }
  for(const versions of [{},{positions:"p1"},{inventory:"i1"},{decisions:1}])
    assert.ok(!validSnapshot({...status,versions}));
});

test("manual controls reject stale or mismatched orders and only send confirmed identifiers",async t=>{
  const send=t.mock.method(globalThis,"fetch",async (_,options)=>{
    const {action}=JSON.parse(options.body);
    return Response.json({ok:true,control:{...status.control,revision:8,pending:action}},{status:202});
  });
  const key=confirmationKey(status);
  const plan={planId:"p-1",accountVersion:42}, order={...plan,orderId:"o-2"};
  for(const [action,manual] of [["close",order],["cancel",plan],["cancel",{...order,accountVersion:41}]]){
    await assert.rejects(sendCommand(status,action,key,{manual}),/状态已变化/);
  }
  assert.equal(send.mock.callCount(),0);
  for(const [action,ids] of [["close",plan],["cancel",order]]){
    await sendCommand(status,action,key,{manual:{...ids,price:48001,qty:1,secret:"ignored"}});
    const [path,options]=send.mock.calls.at(-1).arguments;
    assert.equal(path,"/api/control");
    assert.deepEqual(JSON.parse(options.body),{action,revision:7,confirmed:true,...ids});
  }
});

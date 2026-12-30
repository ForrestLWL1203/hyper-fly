import test from "node:test";
import assert from "node:assert/strict";
import {initialModels,canEnable,updateModels} from "../src/account-preview/model.js";

const selected=id=>updateModels(initialModels,{type:"select",id});
const verify=(s,id,ok,newTail)=>updateModels(s,{type:"verify",id,previous:s.keys[id],ok,newTail,at:"12/30 00:00"});
const enable=(s,id)=>updateModels(s,{type:"enable",id});

test("choosing a provider does not activate it, even when verified",()=>{
  const s=selected("gpt");
  assert.equal(s.active,"deepseek");
  assert.equal(s.pending,null);
  assert.equal(canEnable(s,"gpt"),true);
  assert.equal(enable(selected("qwen"),"gpt").pending,null);
});
test("missing, unverified and rejected keys all block activation",()=>{
  for(const s of [selected("qwen"),selected("gemini"),verify(selected("gemini"),"gemini",false)]){
    assert.equal(canEnable(s,s.selected),false);
    assert.equal(enable(s,s.selected),s);
  }
});
test("only a verified key can be selected for the simulated restart",()=>{
  const s=verify(selected("qwen"),"qwen",true,"DEMO2");
  const next=enable(s,"qwen");
  assert.equal(next.active,"deepseek");
  assert.equal(next.pending,"qwen");
  const switched=updateModels(next,{type:"restart"});
  assert.equal(switched.active,"qwen");
  assert.equal(switched.pending,null);
  const rejected=verify(next,"qwen",false);
  assert.equal(updateModels(rejected,{type:"restart"}).active,"deepseek");
});
test("invalid replacement keeps old key and stale verification cannot bless another revision",()=>{
  const s=selected("gpt");
  assert.equal(verify(s,"gpt",false,"FAIL"),s);
  const changed=verify(s,"gpt",true,"DEMO3");
  const rejected=verify(changed,"gpt",false);
  const stale=updateModels(rejected,{type:"verify",id:"gpt",ok:true,previous:s.keys.gpt});
  assert.equal(canEnable(stale,"gpt"),false);
  assert.equal(stale.keys.gpt.tail,"DEMO3");
});

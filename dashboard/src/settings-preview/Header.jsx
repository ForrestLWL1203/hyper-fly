import React,{useState} from "react";
import {FiActivity,FiCpu,FiRadio} from "react-icons/fi";
import {FaStop,FaPlay} from "react-icons/fa";
import {Dialog,Menu,Select} from "../shared";
import {names} from "../settingsData";

export function Header({active,change,model="DeepSeek",account=false}){
  const [mode,setMode]=useState("运行中");
  const [intent,ask]=useState("");
  const stopping=intent==="stop";
  const running=mode==="运行中";
  const paused=mode==="已暂停";
  const label=stopping?"停止并清仓":"切换交易风格";
  function confirm(){
    if(stopping)setMode("已停止");
    else change(intent);
    ask("");
  }
  return <header className="topbar">
    <a className="brand" href="/?demo=1#positions"><img src="/hyper-mark.svg" alt=""/>HyperFly</a>
    <nav>
      <a href="/?demo=1#positions">持仓记录</a>
      <a href="/?demo=1#decisions">决策记录</a>
      <a href="/settings-preview.html" aria-current={account?undefined:"page"}>参数设置</a>
      <a href="/account-preview.html" aria-current={account?"page":undefined}>账户设置</a>
    </nav>
    <div className="header-actions">
      <div className="account-identity"><FiCpu/><span>{model}</span><i>·</i>
        <Select title="切换交易风格" value={active} options={Object.entries(names)} kind="strategy" onChange={v=>v!==active&&ask(v)}/>
      </div>
      <Menu title="系统健康状态" align="right" kind="health" chevron={false} label={<>
        <span className={running?"positive":paused?"caution":"muted"}><span className="dot"/>演示 · {mode}<FiRadio/></span>
        <span className={"wide-status "+(running||paused?"positive":"muted")}>WSS · {running||paused?"正常":"已停止"}</span>
        <span className={"wide-status "+(running?"positive":"muted")}>AI · {running?"正常":"待命"}</span>
      </>}>
        <strong><FiActivity/>系统健康状态</strong>
        <div className="health-item">当前模型<b>{model}</b></div>
        <div className="health-item">运行风格<b>{names[active]}</b></div>
        <div className="health-item">模拟引擎<b>{mode}</b></div>
        <small>设计预览，未连接交易引擎</small>
      </Menu>
      <button className={"run-button "+(running?"pause":"start")} onClick={()=>setMode(running?"已暂停":"运行中")}>
        {running?<FaStop size={9}/>:<FaPlay size={10}/>}{running?"暂停":paused?"恢复":"启动"}
      </button>
      {paused&&<button className="run-button stop" onClick={()=>ask("stop")}><FaStop size={9}/>停止并清仓</button>}
    </div>
    {intent&&<Dialog small title={label} close={()=>ask("")} footer={<>
      <button className="subtle push" onClick={()=>ask("")}>取消</button><button className="primary" onClick={confirm}>确认{stopping?"停止":"切换"}</button>
    </>}>
      <p>{stopping?"停止 AI 决策，撤销挂单并按市价退出模拟持仓。":"从"+names[active]+"切换至"+names[intent]+"前，将撤销挂单并按市价平掉所有持仓。切换后保持"+mode+"状态。"}</p>
      <p className="muted">此处仅演示操作流程，不会改变实际账户。</p>
    </Dialog>}
  </header>
}

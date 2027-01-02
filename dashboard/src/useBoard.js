import {useEffect,useMemo,useRef,useState} from "react";
import {canRequest,sendCommand,validSnapshot} from "./control";
import {applyFrame,reader,getJSON} from "./resources";
import {sessionEvents} from "./session";

export const preview=import.meta.env.DEV && new URLSearchParams(location.search).get("demo")==="1";
const base=preview?"/demo-api/":"/api/";

export function useResource(path,version){
  const [result,set]=useState({});
  // A → B → A must not paint the first visit's orders while the new
  // request is pending. Keep data during same-view quote refreshes.
  const visit=useMemo(()=>({path}),[path]);
  const handle=useRef(null);
  useEffect(()=>{
    if(!path)return;
    const request=reader(
      signal=>getJSON(base+path,signal),
      data=>set({visit,data}),
      e=>set(old=>({visit,data:old.visit===visit?old.data:null,
        retry:e.retry!==false,error:e.constructor===Error?e.message:"请求超时或连接中断。"}))
    );
    handle.current=request;
    return ()=>{request.dispose();handle.current=null};
  },[visit]);
  useEffect(()=>{handle.current?.refresh()},[visit,version]);
  useEffect(()=>{
    if(!result.retry || visit!==result.visit)return;
    let timer;
    const schedule=()=>{
      clearTimeout(timer);
      if(!document.hidden)timer=setTimeout(()=>handle.current?.refresh(),5000);
    };
    schedule();
    document.addEventListener("visibilitychange",schedule);
    return ()=>{clearTimeout(timer);document.removeEventListener("visibilitychange",schedule)};
  },[visit,result]);
  return {data:path && visit===result.visit?result.data:null,error:visit===result.visit?result.error:null,
    refresh:()=>handle.current?.refresh()};
}

export function useAccount(view){
  const [data,setData]=useState(null);
  const [error,setError]=useState("");
  const [notice,setNotice]=useState("");
  const [posting,setPosting]=useState(null);
  const [cycle,setCycle]=useState(0);
  const lastSync=useRef(0);
  const writing=useRef(false);
  const current=useRef(null);
  const refresh=()=>setCycle(i=>i+1);

  useEffect(()=>{
    let stream,watch,poll,reconnect,disposed=false;
    const stop=()=>{
      stream?.close();stream=null;
      current.current?.dispose();current.current=null;
      clearInterval(watch);clearInterval(poll);clearTimeout(reconnect);poll=null;
    };
    const offline=()=>{
      lastSync.current=0;
      setPosting(null);
      setError("暂时无法读取模拟账本，请检查服务连接。");
    };
    const accept=value=>{
      if(!validSnapshot(value,view))throw new Error("INVALID_STATUS");
      if(writing.current||disposed)return;
      if(import.meta.env.DEV && value.control)value={...value,control:undefined};
      setData(value);
      lastSync.current=Date.now();
      setPosting(null);setError("");
    };
    const makeReader=()=>reader(signal=>getJSON(base+"status?view="+view,signal),accept,offline);
    const disconnected=()=>{
      stream?.close();stream=null;
      clearInterval(watch);clearTimeout(reconnect);
      if(disposed||writing.current||document.hidden)return;
      if(!poll){
        setError("实时连接暂时中断，正在重新连接。");
        current.current.refresh();
        poll=setInterval(()=>current.current?.refresh(),15000);
      }
      if(window.EventSource)reconnect=setTimeout(connect,4000);
    };
    function connect(){
      if(disposed||writing.current||document.hidden)return;
      if(!window.EventSource){disconnected();return}
      try{
        let snapshot=null,frame=Date.now();
        const es=stream=new EventSource(base+"events?view="+view);
        const receive=event=>{
          if(stream!==es)return;
          try{
            snapshot=applyFrame(snapshot,JSON.parse(event.data),event.type==="status");
            if(poll){
              clearInterval(poll);poll=null;
              current.current.dispose();
              current.current=makeReader();
            }
            accept(snapshot);
            frame=Date.now();
          }catch{disconnected()}
        };
        es.addEventListener("status",receive);
        es.addEventListener("delta",receive);
        es.addEventListener("expired",()=>{
          if(stream!==es)return;
          stop();
          sessionEvents.dispatchEvent(new Event("expired"));
        });
        es.addEventListener("heartbeat",event=>{
          if(stream!==es || !snapshot)return;
          frame=lastSync.current=Date.now();
          const now=Number(event.data)||null;
          if(snapshot.now!==now){snapshot={...snapshot,now};accept(snapshot)}
        });
        es.onerror=()=>{if(es===stream)disconnected()};
        watch=setInterval(()=>{if(Date.now()-frame>22000)disconnected()},4000);
      }catch{disconnected()}
    }
    function start(){
      stop();
      lastSync.current=0;
      if(document.hidden||writing.current)return;
      current.current=makeReader();
      if(preview)current.current.refresh();
      else connect();
    }
    start();
    document.addEventListener("visibilitychange",start);
    const restore=e=>{if(e.persisted)start()};
    window.addEventListener("pageshow",restore);
    window.addEventListener("pagehide",stop);
    return ()=>{
      disposed=true;stop();
      document.removeEventListener("visibilitychange",start);
      window.removeEventListener("pageshow",restore);
      window.removeEventListener("pagehide",stop);
    };
  },[cycle,view]);
  async function request(action,key,target,manual) {
    if(preview || error || writing.current || posting) return;
    if(Date.now()-lastSync.current>24000 || !canRequest(data?.control,action)){
      setNotice("账户状态需要刷新，请核对后重新操作。");refresh();return;
    }
    writing.current=true;
    current.current?.dispose();
    setPosting(action);setNotice("");
    const controller=new AbortController();
    const deadline=setTimeout(()=>controller.abort(),10000);
    try{
      await sendCommand(data,action,key,{signal:controller.signal,target,manual});
    }catch(err){
      setNotice(err?.constructor===Error ? err.message : "未能确认指令结果，请核对最新状态，避免重复提交。");
    }finally{
      clearTimeout(deadline);
      writing.current=false;
      refresh();
    }
  }
  return {data,error,notice,dismiss:()=>setNotice(""),posting,refresh,request,cycle};
}

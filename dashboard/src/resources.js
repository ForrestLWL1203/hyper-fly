import {apiFetch} from "./session.js";

// One active request per resource. Multiple invalidations during a slow response
// collapse to one follow-up. Disposing a route invalidates even a late fetch.
export function reader(load, accept, fail) {
  let active, queued=false, disposed=false;
  const refresh=async()=>{
    if(disposed)return;
    if(active){queued=true;return}
    active=new AbortController();
    const timer=setTimeout(()=>active.abort(),10000);
    try {
      const value=await load(active.signal);
      if(!disposed)accept(value);
    } catch(err) {
      if(!disposed)fail(err);
    } finally {
      clearTimeout(timer);
      active=null;
      if(queued && !disposed){queued=false;refresh()}
    }
  };
  return {refresh,dispose(){disposed=true;active?.abort()}};
}

export async function getJSON(path,signal) {
  const response=await apiFetch(path,{signal,mode:"same-origin",cache:"no-store",redirect:"error"});
  if(!response.ok){
    const error=new Error(response.status===404?"记录不存在或已清理。":"暂时无法读取数据。");
    error.retry=response.status>=500;
    throw error;
  }
  return response.json();
}

export function pageURL(view,{kind,page,days,side,until,focus}){
  const params=new URLSearchParams();
  if(view==="positions" && focus) params.set("focus",focus);
  else {
    if(kind!=="all")params.set("kind",kind);
    if(page>1)params.set("page",page);
    if(days)params.set("days",days);
    if(view==="positions" && side)params.set("side",side);
    if(view==="decisions" && until)params.set("until",until);
  }
  return view+(params.size?"?"+params:"");
}

export function applyFrame(previous,frame,initial){
  if(initial?frame.sequence!==1:!previous || previous.sequence+1!==frame.sequence)
    throw new Error("STREAM_GAP");
  return initial?frame:{...previous,...frame};
}

export function withQuote(page,status){
  const quote=status?.quote;
  if(!page || !quote || page.inventory!==status.versions.inventory || page.seq>=quote.seq)return page;
  return {...page,summary:{...page.summary,...quote.summary},
    rows:page.rows.map(row=>row.id===quote.id?{...row,...quote.row}:row)};
}

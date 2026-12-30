// Standalone preview. Only synthetic, masked display values live here.
export const catalog={
  deepseek:{name:"DeepSeek",model:"deepseek-flash"},
  qwen:{name:"Qwen",model:"qwen3.8-flash"},
  gpt:{name:"OpenAI",model:"gpt-5.4-mini"},
  gemini:{name:"Gemini",model:"gemini-3.6-flash"}
};

export const initialModels={
  active:"deepseek",selected:"deepseek",pending:null,
  keys:{
    deepseek:{tail:"8P4D",verified:true,at:"12/29 19:06"},
    gpt:{tail:"7K2A",verified:true,at:"12/29 18:42"},
    gemini:{tail:"DEMO",verified:false}
  }
};

export function canEnable(state,id){
  const key=state.keys[id];
  return !!catalog[id] && !!key?.tail && key.verified===true && state.pending!==id && state.active!==id;
}

export function updateModels(state,event){
  const {id,type}=event;
  switch(type){
    case "select":
      return Object.hasOwn(catalog,id)?{...state,selected:id}:state;
    case "verify": {
      const previous=state.keys[id];
      if(!catalog[id]||previous!==event.previous)return state;
      // A rejected candidate never replaces an existing verified credential.
      if(event.newTail&&!event.ok)return state;
      const tail=event.newTail||previous?.tail;
      if(!tail)return state;
      const key={tail,at:event.at,verified:event.ok===true};
      const pending=event.newTail&&id===state.active&&!state.pending?id:state.pending;
      return {...state,keys:{...state.keys,[id]:key},pending};
    }
    case "enable":
      return id===state.selected&&canEnable(state,id)?{...state,pending:id}:state;
    case "restart": {
      const target=state.pending;
      return target&&state.keys[target]?.verified&&state.keys[target]?.tail?
        {...state,active:target,pending:null}:state;
    }
    default:return state;
  }
}

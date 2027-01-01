import React, {useEffect, useRef, useState} from "react";
import {FiArrowUp,FiArrowDown,FiChevronDown,FiChevronLeft,FiChevronRight,FiCheck,FiInfo,FiX,FiInbox} from "react-icons/fi";
import {FaBitcoin} from "react-icons/fa";
import {labels,actionColors,direction,money,tone,number} from "./data";

export function Chip({color="gray",children}) {
  return <span className={"chip "+color}>{children}</span>
}
export function Action({row}) {
  const label=row.conditional&&row.action==="OPEN"?"条件开仓":
    row.stage==="HOLD"&&row.action==="PROTECT"?"调整止损":
    row.action==="WAIT" && row.side ? "持有" : labels[row.action]||row.action||"—";
  return <Chip color={actionColors[row.action]}>{label}</Chip>
}
export function Side({side,leverage}) {
  if (!side) return <span className="muted">—</span>
  const up=side==="LONG";
  const Arrow=up?FiArrowUp:FiArrowDown;
  return <span className="side"><span className={up?"positive":"negative"}><Arrow size={15} strokeWidth={2.4}/>{direction(side)}</span>{leverage!=null&&<span>{number(leverage,2,0)}×</span>}</span>
}
export function Contract({symbol}) {
  return <span className="contract"><FaBitcoin size={19} color="#ee941d"/><b>{symbol}</b></span>
}
export function Pnl({v}) {
  return <strong className={"pnl "+tone(v)}>{money(v,true)}</strong>
}
export function Info({text}) {
  return <span className="hint" tabIndex={0} aria-label={text}><FiInfo/><span role="tooltip">{text}</span></span>
}
export function Menu({label,title,kind="",children,align="left",icon,chevron=true}) {
  const [open,setOpen] = useState(false);
  const wrap=useRef(null);
  useEffect(()=>{
    if(!open) return;
    const dismiss=e=>{ if(!wrap.current?.contains(e.target)) setOpen(false) };
    const esc=e=>{ if(e.key==="Escape"){setOpen(false);wrap.current?.querySelector("button")?.focus()} };
    document.addEventListener("pointerdown",dismiss);
    document.addEventListener("focusin",dismiss);
    document.addEventListener("keydown",esc);
    return ()=>{document.removeEventListener("pointerdown",dismiss);document.removeEventListener("focusin",dismiss);document.removeEventListener("keydown",esc)};
  },[open]);
  return <div className={"menu "+kind} ref={wrap}>
    <button type="button" className="menu-button" aria-expanded={open} aria-label={title} onClick={()=>setOpen(!open)}>
      {icon}{label}{chevron && <FiChevronDown className="chev" size={14}/>}
    </button>
    {open && <div className={"popover "+align} onClick={e=>{if(e.target.closest("button"))setOpen(false)}}>{children}</div>}
  </div>
}
export function Select({value,onChange,options,icon,title,kind="",align="right",chevron=true}) {
  return <Menu {...{icon,title,align,kind,chevron}} label={options.find(o=>o[0]===value)?.[1]}>
    {options.map(([key,name,description])=>
      <button key={key} className={"option "+(value===key?"selected":"")} onClick={()=>onChange(key)}>
        <span>{name}{description&&<small>{description}</small>}</span>{value===key&&<FiCheck size={15}/>}
      </button>)}
  </Menu>
}
export function Dialog({title,close,children,footer,small=false}) {
  const ref=useRef(null);
  useEffect(()=>{
    const modal=ref.current;
    modal.showModal();
    return ()=>modal.close()
  },[]);
  return <dialog className={small?"small":""} ref={ref} onCancel={e=>{e.preventDefault();close()}} aria-label={title} onClick={e=>{if(e.target===ref.current) close()}}>
    <div className="dialog-frame">
      <div className="dialog-head"><h2>{title}</h2><button className="iconbtn" aria-label="关闭弹窗" onClick={close}><FiX size={20}/></button></div>
      <div className="dialog-body">{children}</div>
      {footer && <div className="dialog-foot">{footer}</div>}
    </div>
  </dialog>
}
export function Empty({children,clear}) {
  return <div className="empty"><FiInbox size={25}/>{children}{clear&&<button className="link" onClick={clear}>清除筛选</button>}</div>
}
export function Pager({count,page,size,go}) {
  const pages=Math.max(1,Math.ceil(count/size));
  const [input,setInput]=useState("");
  useEffect(()=>setInput(""),[count,page]);
  return <footer className="pager">
    <div>{count? (page-1)*size+1:0}–{Math.min(count,page*size)} / 共 {count} 条<span className="desktop"> · 每页 {size} 条</span></div>
    <div className="pcontrols">
      <button className="iconbtn" disabled={page===1} aria-label="上一页" onClick={()=>go(page-1)}><FiChevronLeft/></button>
      <span>{page} / {pages}</span>
      <button className="iconbtn" disabled={page>=pages} aria-label="下一页" onClick={()=>go(page+1)}><FiChevronRight/></button>
      <form onSubmit={e=>{e.preventDefault();if(Number(input)>=1&&Number(input)<=pages){go(Number(input));setInput("")}}}>
        跳至<input inputMode="numeric" aria-label="页码" placeholder="页码" value={input} onChange={e=>setInput(e.target.value.replace(/\D/g,"").slice(0,6))}/>
        <button disabled={!Number(input)||Number(input)>pages} className="subtle">跳转</button>
      </form>
    </div>
  </footer>
}

import React from "react";
import {FiEdit} from "react-icons/fi";
import {Chip,Select} from "./shared";

function Field({title,children}){
  return <div className="account-field"><dt>{title}</dt><dd>{children}</dd></div>
}

function status(key){
  return !key.tail?"未配置":key.verified?"已验证":key.at?"验证失败":"未验证";
}

// Presentational component shared by the isolated prototype and the real
// dashboard. Accepts display metadata only, never credentials or envelopes.
export function AccountRows({
  models,id,select,active,pending,wallet,checking,locked,open,recheck,pendingAction,withdraw,offline=false,protecting=false
}){
  const item=models[id];
  const applied=active===id;
  const busy=locked||!!checking;
  const verifying=checking===id;
  const verified=!!item.tail&&item.verified===true;
  const options=Object.entries(models).map(([key,model])=>[
    key,model.name,model.model+" · "+(key===pending?"待生效":key===active?"使用中":status(model))
  ]);
  return <>
    <section aria-label="AI 模型">
      <div className="section-head"><h2>AI 模型</h2>
        <span className="section-note">{offline?"引擎离线":protecting?"AI 不可用":"当前使用"} <b>{protecting?"":models[active]?.name||(offline?"":"本地 WAIT")}</b></span>
      </div>
      <dl className="account-row">
        <Field title="服务商">
          <Select kind="model-choice" title="选择 AI 模型" options={options} value={id} onChange={select} align="left"/>
        </Field>
        <Field title="模型名称">{item.model}</Field>
        <Field title="API Key">
          {item.tail&&<span className="masked">•••••••• {item.tail}</span>}
          <button className="link" onClick={()=>open("key")} disabled={busy} aria-label={item.tail?"更换 API Key":"设置 API Key"}>
            <FiEdit/>{item.tail?"更换":"设置 API Key"}
          </button>
        </Field>
        <Field title="验证状态">
          <Chip color={verifying||!item.tail||!verified&&!item.at?"gray":verified?"green":"red"}>{verifying?"验证中":status(item)}</Chip>
          {item.at&&<small>{item.at}</small>}
        </Field>
        <div className="account-actions">
          {item.tail&&<button className="subtle" disabled={busy} title="发送简短的模型请求，可能产生少量费用" onClick={()=>recheck(id)}>{verified?"重新验证":"验证"}</button>}
          {pending===id?<Chip color="amber">待生效</Chip>:applied?<Chip color="green">使用中</Chip>:
            <button className="primary" aria-describedby={verified?undefined:"key-help"} disabled={busy||!verified} onClick={()=>open("enable")}>启用</button>}
        </div>
      </dl>
      {!verified&&<p className="account-guide" id="key-help">{!item.tail?"设置 API Key 并验证通过后，才可启用该模型。":item.at?"密钥验证失败，请更换 API Key 后重新验证。":"API Key 通过验证后才可启用。"}</p>}
      {pending&&<div className="pending-note" role="status">
        <span>{models[pending].name}{pending===active?" 的新密钥":" 模型"}{!models[pending].verified?"需要重新验证。":protecting?"已验证。原服务商可在运行中自动恢复，跨服务商切换需重启引擎。":pendingAction?"将在模拟引擎重启后生效。":"待生效，请在 Launcher 重启模拟引擎。"}</span>
        {pendingAction}
        {withdraw&&<button className="link" disabled={busy} onClick={withdraw}>撤回切换</button>}
      </div>}
    </section>
    <section aria-label="Hyperliquid 主账户">
      <div className="section-head"><h2>Hyperliquid 主账户</h2><span className="section-note">实盘预留</span></div>
      <dl className="account-row wallet">
        <Field title="主账户地址">{wallet?.main||<span className="muted">未绑定</span>}</Field>
        <Field title="账户模式">{wallet?"Unified":"仅支持 Unified"}</Field>
        <Field title="Agent 地址">{wallet?<>{wallet.agent}<Chip color={checking==="wallet"?"gray":wallet.verified?"green":"red"}>
          {checking==="wallet"?"验证中":wallet.expired?"已过期":wallet.verified?"已验证":"验证失败"}
        </Chip></>:<span className="muted">未配置</span>}</Field>
        <Field title="授权有效期">{wallet?.expires||"—"}</Field>
        <div className="account-actions">
          {wallet&&<button className="link" disabled={busy} onClick={()=>recheck("wallet")}>重新验证</button>}
          <button className="subtle" disabled={busy} onClick={()=>open("wallet")}>{wallet?"更换 Agent":"设置 Agent"}</button>
        </div>
      </dl>
      <p className="account-guide">模拟交易无需绑定钱包，验证 Agent 不会开启实盘。</p>
    </section>
  </>
}

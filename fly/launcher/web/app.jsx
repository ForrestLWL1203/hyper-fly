const {useEffect, useRef, useState} = React;

const UNIT = {dashboard: "监控台", runtime: "模拟引擎", all: "全部服务"};
const ACTION = {start: "启动", restart: "重启", stop: "停止"};
const STATES = {active: "运行中", inactive: "已停止", missing: "未部署", failed: "异常"};
const ENGINE_WARNING = "引擎离线期间，模拟账户无法处理行情、撮合或执行止损。停进程不会自动平仓。";
const symbols = {
  back: "M19 12H5 M11 6l-6 6 6 6",
  right: "M5 12h14 M13 6l6 6-6 6",
  external: "M6 18 18 6 M7 6h11v11",
  plus: "M5 12h14 M12 5v14",
  refresh: "M20 10a8 8 0 1 0-1 6 M20 4v6h-6",
  local: "M4 4h16a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1Z M12 17v4 M8 21h8",
  vps: "M6 18a5 5 0 0 1-.4-10 7 7 0 0 1 13 2 4 4 0 0 1-.6 8Z",
  remove: "M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7 M14 10v7",
  archive: "M3 4h18v5H3z M5 9v11h14V9 M10 13h4",
  dashboard: "M3 4h18v16H3z M3 9h18 M10 9v11",
  runtime: "M2 12h5l3-8 4 16 3-8h5",
};

function Icon({name, size = 16}) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <path d={symbols[name]} />
  </svg>;
}

async function request(path, payload, token) {
  const response = await fetch("/api/" + path, payload === undefined
    ? {cache: "no-store"}
    : {method: "POST", headers: {"Content-Type": "application/json", "X-Launcher-Token": token},
       body: JSON.stringify(payload)});
  const result = await response.json();
  if (!response.ok || result.ok === false) throw new Error(result.error || "操作未完成，请检查 Launcher 状态。");
  return result;
}

function App() {
  const [meta, setMeta] = useState(null);
  const [view, setView] = useState("home");
  const [target, setTarget] = useState(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [job, setJob] = useState(null);
  const locked = useRef(false);
  const reload = async () => {
    const current = await request("meta");
    setMeta(current);
    return current;
  };
  const post = (path, data) => request(path, data, meta.token);
  async function run(label, fn) {
    if (locked.current) return;
    locked.current = true;
    setError("");
    setBusy(label);
    try {
      await fn();
    } catch (err) {
      setError(err instanceof TypeError || err instanceof SyntaxError
        ? "无法连接 Launcher。请检查服务状态后刷新页面，核实上一次操作的结果。" : err.message);
    } finally {
      locked.current = false;
      setBusy("");
    }
  }
  useEffect(() => { run("读取目标", reload); }, []);
  useEffect(() => {
    if (!busy && !job) return;
    const protect = (e) => { e.preventDefault(); e.returnValue = true; };
    window.addEventListener("beforeunload", protect);
    return () => window.removeEventListener("beforeunload", protect);
  }, [busy, job]);
  const show = (next, t = null) => {
    setError("");
    setView(next);
    setTarget(t);
    window.scrollTo(0, 0);
  };
  const back = () => {
    if (view === "setup" && target) return show("ops", target);
    show("home");
    run("读取目标", reload);
  };
  const deploy = async (path, payload, title, done) => {
    const {jobId} = await post(path, payload);
    if (!jobId) throw new Error("未能取得任务编号，请先核实目标状态。");
    setJob({jobId, title, done});
    window.scrollTo(0, 0);
  };
  const finish = (result) => {
    setJob(null);
    run("刷新状态", async () => {
      const current = await reload();
      const saved = current.targets.find(t => t.id === result.artifacts?.targetId);
      await job.done(result, saved);
    });
  };
  const shared = {meta, show, run, post, reload, busy, error, deploy, clearError: () => setError("")};
  const title = job ? job.title : {home:"部署目标",setup:target ? "同步服务配置" : "新建部署",ops:"服务运维"}[view];
  return <>
    <header>
      <div className="brand"><img src="/hyper-mark.svg" alt=""/>HyperFly</div>
      <nav aria-label="运维台">
        <button className="crumb" onClick={back} disabled={!!busy || !!job || view==="home"}>
          部署运维台
        </button>
        <span className="slash">/</span>
        <span className="current">{title}</span>
      </nav>
      <div className="endpoint"><Icon name="local" size={15}/><span>本机</span><span className="mono">{location.host}</span></div>
    </header>
    <main>
    {view!=="home" && !job && <div className="row pagetitle">
      <h1>{title}</h1>
      <button className="quiet" onClick={back} disabled={!!busy}><Icon name="back"/>返回</button>
    </div>}
    {!meta && <section>{error
      ? <><Alert message={error}/><button onClick={() => run("读取目标", reload)} disabled={!!busy}>重试</button></>
      : "正在读取部署目标…"}</section>}
    {job && <Progress job={job} token={meta.token} finish={finish}/>}
    {meta && <div hidden={!!job}>
      {view === "home" && <Home {...shared}/>}
      {view === "setup" && <Setup {...shared} target={target}/>}
      {view === "ops" && <Ops {...shared} target={target}/>}
    </div>}
    {busy && <div className="toast" role="status">{busy}…</div>}
  </main></>;
}

function Alert({message}) {
  return message ? <p role="alert" className="notice bad">{message}</p> : null;
}

function describe(t) {
  return t.mode === "vps" ? `${t.user}@${t.host}:${t.ssh_port}` : "本地 · " + t.app_dir;
}
function Home({meta, run, post, show, busy, reload, error}) {
  function remove(t) {
    if (!confirm(`移除「${t.name}」的本机档案？部署的服务、数据和 SSH 密钥将保留。`)) return;
    run("移除档案", async () => { await post("targets/remove", {id:t.id}); await reload(); });
  }
  return <>
    <div className="row pagetitle">
      <h1>部署目标<span className="count">{meta.targets.length}</span></h1>
      <button className="primary" onClick={() => show("setup")} disabled={!!busy}><Icon name="plus"/>新建部署</button>
    </div>
    <section className="targets">
      <Alert message={error}/>
      <div className="targetgrid tablehead"><span>目标名称</span><span>部署方式</span><span>主机 / 目录</span><span>监控台地址</span><span>操作</span></div>
      {!meta.targets.length && <div className="empty">
        <Icon name="archive" size={30}/>
        <strong>暂无部署目标</strong>
        <p>新建本地或 VPS 部署后，即可在这里管理监控台和模拟引擎。</p>
      </div>}
      {meta.targets.map(t => <div className="targetgrid target" key={t.id}>
        <h3>{t.name || t.host || "本地"}</h3>
        <span className="targettype"><Icon name={t.mode} size={16}/>{t.mode==="vps" ? "远程 VPS" : "本地"}</span>
        <div className="mono">{t.mode==="vps" ? describe(t) : t.app_dir}</div>
        <div className="mono">{t.domain || (t.mode==="vps" ? "SSH 隧道 · " + t.port : "127.0.0.1:" + t.port)}</div>
        <div className="actions">
          <button className="quiet link" disabled={!!busy} onClick={() => show("ops",t)}>运维<Icon name="right" size={14}/></button>
          <button className="quiet remove" disabled={!!busy} onClick={() => remove(t)} title="移除本机档案" aria-label={"移除档案 " + t.name}><Icon name="remove"/></button>
        </div>
      </div>)}
      <p className="footnote">登录密码不会保存在目标列表中。</p>
    </section>
  </>;
}

function initialConfig(meta, mode, target) {
  const common = {
    mode, name: mode === "local" ? "本地" : "", app_dir: mode === "local" ? meta.localDir : meta.vpsDir,
    port: meta.localPort,
  };
  if (mode === "vps") Object.assign(common, {host: "", user: "root", ssh_port: 22, host_fingerprint: "",
    key_path: "", password: "", domain: "", dash_user: "admin", dash_password: ""});
  return {...common, ...target};
}

function DeployKey({publicKey, url}) {
  const [notice, setNotice] = useState("");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(publicKey);
      setNotice("公钥已复制");
    } catch {
      setNotice("请选中下方完整公钥并手动复制");
    }
  };
  return <div className="deploy-key">
    <div className="row">
      <h3>VPS 仓库公钥</h3>
      <div className="actions">
        <span role="status">{notice}</span>
        <button className="small" type="button" onClick={copy}>复制公钥</button>
        <a className="button small" href={url} target="_blank" rel="noopener noreferrer">GitHub Deploy keys<Icon name="external" size={14}/></a>
      </div>
    </div>
    <pre tabIndex={0} aria-label="VPS 仓库公钥">{publicKey}</pre>
    <p>在 hyper-fly 仓库点击「Add deploy key」，粘贴公钥，保持「Allow write access」未勾选。添加后回到这里点击「重新检查」。</p>
  </div>;
}

function Setup({meta, target, run, show, post, busy, error, deploy, clearError}) {
  const [form, setForm] = useState(target ? initialConfig(meta, target.mode, target) : {});
  const [audit, setAudit] = useState(null);
  const [initial, setInitial] = useState(!target || !!target.pendingInstall);
  const mode = form.mode;
  const remote = mode === "vps";
  const locked = !!form.id;
  const scope = initial ? "all" : form.scope || "dashboard";
  const needsPassword = !!form.domain?.trim() && (initial || !target?.domain || target.dash_user !== form.dash_user);
  const password = form.dash_password || "";
  const invalidPassword = (needsPassword && !password) || (!!password &&
    ([...password].length < 5 || new TextEncoder().encode(password).length > 72 || /[\p{C}\p{Zl}\p{Zp}]/u.test(password)));
  const choose = (type) => {
    if (mode === type) return;
    setForm(initialConfig(meta, type));
    setAudit(null);
    clearError();
  };
  const field = (name, label, options = {}) => <label>
    <span>{label}{options.note && <small> · {options.note}</small>}</span>
    <input type={options.type || "text"} autoComplete={options.type === "password" ? "new-password" : "off"}
      value={form[name] ?? ""} readOnly={options.readOnly} spellCheck={false}
      required={options.required} placeholder={options.placeholder}
      min={options.type === "number" ? 1 : undefined} max={options.type === "number" ? 65535 : undefined}
      onChange={e => {
        const value = e.target.value;
        clearError();
        setForm(prev => ({...prev, [name]:value, ...(name === "domain" && !value.trim() ? {dash_password:""} : {})}));
        if (name !== "dash_password") setAudit(null);
      }}/>
  </label>;
  const payload = (f, publishing = false) => {
    const data = {...f, scope, port:Number(f.port)};
    delete data.pendingInstall;
    if (remote) {
      data.ssh_port = Number(f.ssh_port);
      data.domain = f.domain?.trim() || "";
      if (!data.key_path) delete data.key_path;
      if (!publishing || !data.domain) delete data.dash_password;
    }
    return data;
  };
  const inspect = async (f) => {
    setAudit(null);
    const data = payload(f);
    let result = await post("environment/audit", data);
    // A saved SSH target can have completed preparation without ever receiving a release.
    if (result.installed === false && !initial) {
      setInitial(true);
      if (data.scope !== "all") result = await post("environment/audit", {...data,scope:"all"});
    }
    setAudit(result);
  };
  const prepare = () => {
    if (!confirm(remote
      ? "在这台 VPS 上准备 HyperFly 环境？将按需安装依赖、配置 SSH 运维密钥，并在 VPS 上生成或复用独立的 GitHub 部署密钥。"
      : "准备本机 HyperFly 部署环境？将按检查结果补齐缺失项。")) return;
    run("提交环境准备", () => deploy("environment/prepare", payload(form), "准备环境", async (result, saved) => {
      if (!result.ok) return setAudit(null);
      // Preparation can install a new operator key but hasn't applied edited access settings yet.
      const next = {...form, password:"", id:result.artifacts?.targetId || form.id};
      if (remote) next.key_path = saved?.key_path || form.key_path;
      setForm(next);
      await inspect(next);
    }));
  };
  const publish = () => {
    if (!audit?.ready || invalidPassword) return;
    const warn = scope !== "dashboard" && audit.runtimeActive === true;
    const changes = [];
    if (!initial && target?.domain && !form.domain?.trim()) changes.push("本次将移除已配置的 HTTPS 域名。");
    if (warn) changes.push("运行中的引擎可能需要重启。" + ENGINE_WARNING);
    if (changes.length && !confirm(`确认部署到「${form.name || form.host}」？\n` + changes.join("\n"))) return;
    run("提交部署", () => deploy("deploy", {...payload(form, true), confirm_runtime:warn},
      "部署" + UNIT[scope], (result, saved) => {
        if (result.ok) show(saved ? "ops" : "home", saved);
        else setAudit(null);
      }));
  };
  return <>
    {!locked && <section className="method">
      <h2>部署方式</h2>
      <div className="grid modes">
        {[["local","本地部署","在这台电脑运行，通过本机端口访问。"],
          ["vps","远程 VPS","通过 SSH 部署到 Debian 或 Ubuntu，支持域名和 HTTPS。"]].map(([type,title,note]) =>
          <button key={type} className="mode" disabled={!!busy} aria-pressed={mode === type} onClick={() => choose(type)}>
            <Icon name={type} size={20}/><div><strong>{title}</strong><p>{note}</p></div>
            <span className="radio" aria-hidden="true"/>
          </button>)}
      </div>
    </section>}
    {mode && <form onSubmit={e => {e.preventDefault(); run("检查环境", () => inspect(form));}}>
      <fieldset disabled={!!busy}>
        <section>
          <h2><span className="number">1</span>{remote ? "接入 VPS" : "本地配置"}</h2>
          {remote && <p>使用 root 密码或本机 SSH 私钥登录。首次使用密码时，准备环境会配置专属运维密钥。</p>}
          <div className="grid fields">
            {field("name","目标名称",{placeholder:remote ? "默认使用服务器地址" : "本地"})}
            {remote ? field("host","服务器地址",{required:true,readOnly:locked,placeholder:"IP 或主机名"})
              : field("port","监控台端口",{type:"number",required:true})}
          </div>
          {remote && <>
            <div className="grid">
              {field("ssh_port","SSH 端口",{type:"number",required:true,readOnly:locked})}
              {field("user","SSH 用户",{readOnly:true})}
            </div>
            {field("host_fingerprint","SSH 主机指纹",{placeholder:"SHA256:…", note:"请与 VPS 控制台独立核对"})}
            <div className="grid">
              {field("key_path","本机 SSH 私钥路径",{placeholder:"绝对路径",note:"可用密码替代"})}
              {field("password","SSH 密码",{type:"password",note:"仅本次连接"})}
            </div>
            {field("domain","监控台域名",{note:"可选，留空通过 SSH 隧道访问",placeholder:"fly.example.com"})}
            {!!form.domain?.trim() && <>
              <p className="notice">请提前将域名解析到这台 VPS，并开放 80 和 443 端口。Caddy 提供 HTTPS，登录由监控台验证。</p>
              <div className="grid">
                {field("dash_user","登录账号",{required:true})}
                {field("dash_password","登录密码",{type:"password",
                  note:needsPassword ? "部署前必填，建议至少 12 个字符" : "留空保持不变，建议至少 12 个字符"})}
              </div>
              {password && !invalidPassword && ([...password].length < 12 || password === form.dash_user) &&
                <p className="warn">该密码容易被猜到。登录者可以修改参数、平仓或发起付费模型调用。</p>}
            </>}
            <details>
              <summary>部署目录与监控台端口</summary>
              <div className="grid fields">
                {field("app_dir","部署目录",{required:true,readOnly:locked})}
                {field("port","监控台端口",{type:"number",required:true})}
              </div>
            </details>
          </>}
          {!remote && field("app_dir","部署目录",{required:true,readOnly:locked,note:"独立于源码目录"})}
          {!initial && <label><span>同步范围</span>
            <select value={scope} onChange={e=>{ setForm({...form,scope:e.target.value}); setAudit(null); }}>
              <option value="dashboard">仅监控台与访问配置</option><option value="all">监控台与模拟引擎</option>
            </select>
          </label>}
        </section>
        <section>
          <div className="row">
            <div>
              <h2><span className="number">2</span>环境检查</h2>
              <p>{remote ? "通过 SSH 只读检查服务器及 GitHub 仓库访问权限。首次准备环境后可获取 VPS 仓库公钥。" : "只读检查运行环境、部署目录和端口。"}</p>
            </div>
            <button type="submit">{audit ? "重新检查" : remote ? "连接并检查" : "开始检查"}</button>
          </div>
          {audit && <>
            <div className="checks">{audit.checks.map((item, i) => <div key={i}>
              <span className={"dot " + item.status}>{({ok:"✓",warn:"!",error:"×"})[item.status]}</span>
              <strong>{item.title}</strong><p>{item.detail}</p>
            </div>)}</div>
            {remote && !audit.ready && audit.deployKey?.publicKey &&
              <DeployKey {...audit.deployKey}/>}
            <div className="row">
              <p className={audit.ready ? "good" : "warn"}>{audit.ready ? "环境检查通过" : "请先处理未通过的检查项"}</p>
              {audit.checks.some(item => item.status === "warn") &&
                <button type="button" onClick={prepare}>准备环境</button>}
            </div>
          </>}
        </section>
        <section className="row">
          <div>
            <h2><span className="number">3</span>{initial ? "部署 HyperFly" : "同步服务配置"}</h2>
            <p>{remote ? "VPS 使用只读部署密钥拉取 ForrestLWL1203/hyper-fly 的 main 分支，所选服务使用同一提交。" : "从本机工作区发布，包含尚未提交的源码改动。"}</p>
            <p>{initial ? "首次部署后引擎待命，在监控台点击启动才开始交易。" : "只更新所选服务，保留模拟账本。"}</p>
            {audit?.ready && invalidPassword &&
              <p className="warn">请填写监控台登录密码，至少 5 个字符，最多 72 字节，不含控制字符。</p>}
          </div>
          <button className="primary" type="button" disabled={!audit?.ready || invalidPassword} onClick={publish}>{initial ? "开始部署" : "同步配置"}<Icon name="right"/></button>
        </section>
      </fieldset>
    </form>}
    <Alert message={error}/>
  </>;
}

function Progress({job, token, finish}) {
  const [steps, setSteps] = useState([]);
  const [log, setLog] = useState([]);
  const [end, setEnd] = useState(null);
  const [attempt, retry] = useState(0);
  const terminal = useRef(null);
  useEffect(() => {
    const stream = new EventSource("/api/events/" + encodeURIComponent(job.jobId) + "?token=" + encodeURIComponent(token));
    let timer;
    const lost = () => {
      stream.close();
      // The server replays a job's event list. Never resubmit the deployment.
      if (attempt < 2) {
        timer = setTimeout(() => retry(n => n + 1), (attempt + 1) * 1200);
        return;
      }
      setEnd({ok:false, lost:true, error:"进度连接中断，任务可能仍在执行。请先检查目标状态，再决定是否重试。"});
    };
    stream.onmessage = ({data}) => {
      let ev;
      try { ev = JSON.parse(data); } catch { return lost(); }
      if (ev.type === "begin") { setSteps(ev.steps); setLog([]); }
      if (ev.type === "step") setSteps(prev => prev.some(s => s.id === ev.id)
        ? prev.map(s => s.id === ev.id ? {...s, ...ev} : s)
        : [...prev, ev]);
      if (ev.type === "log") setLog(prev => [...prev.slice(-499), ev.line]);
      if (ev.type === "end") { stream.close(); setEnd(ev); }
    };
    stream.onerror = lost;
    return () => { clearTimeout(timer); stream.close(); };
  }, [job.jobId, token, attempt]);
  useEffect(() => {
    const el = terminal.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [log]);
  return <>
    <section>
      <h2>{job.title}</h2>
      <div className="checks">{steps.map(s =>
        <div key={s.id}>
          <span className={"dot " + s.status}>{({running:"•",done:"✓",error:"×"})[s.status]}</span>
          <strong>{s.title || s.id}</strong>
          <p className={s.error ? "bad" : ""}>{s.error || ({running:"进行中",done:"完成",error:"失败"})[s.status] || "待处理"}</p>
        </div>)}
      </div>
      <pre ref={terminal} aria-label="部署日志">{log.length ? log.join("\n") : "等待任务日志…"}</pre>
    </section>
    {end && <section className="row" role="status">
      <div>
        <h2 className={end.ok ? "good" : "bad"}>{end.lost ? "状态待确认" : job.title + (end.ok ? "完成" : "失败")}</h2>
        <p>{end.ok ? (end.phase === "prepare" ? "继续检查准备后的环境。" : "进入运维页查看服务状态。")
          : end.error || "请检查失败步骤和日志。"}</p>
      </div>
      <button className={end.ok ? "primary" : ""} onClick={() => finish(end)}>
        {end.ok ? (end.phase === "prepare" ? "继续检查" : "查看服务") : "返回"}<Icon name="right"/>
      </button>
    </section>}
  </>;
}

function Ops({target, post, run, busy, error, show, deploy}) {
  const [status, setStatus] = useState(null);
  const [logs, setLogs] = useState(null);
  const [notice, setNotice] = useState("");
  const id = target.id;
  const refresh = async () => {
    setStatus(null);
    setStatus(await post("ops/status", {id}));
  };
  useEffect(() => { run("读取服务状态", refresh); }, [id]);
  const action = (unit, op) => {
    const title = ACTION[op] + UNIT[unit];
    if (unit === "runtime" && !confirm(`确认${title}？\n` + (op === "start"
      ? `将按账本上次状态恢复模拟交易，已停止的账户保持待命。\n当前模式为${status.runtimeMode || "未知"}。` : ENGINE_WARNING))) return;
    run(title, async () => {
      setNotice("");
      setStatus(null);
      const result = await post("ops/action", {id, unit, op, confirm_runtime:unit === "runtime"});
      setNotice(result.detail || title + "指令已提交");
      await refresh();
    });
  };
  const readLog = (unit) => run("读取日志", async () => {
    const result = await post("ops/logs", {id,unit,lines:120});
    setLogs({unit, text:result.detail});
  });
  const update = scope => {
    const warn = scope !== "dashboard" && status.services.runtime === "active";
    const title = "更新" + UNIT[scope];
    const source = target.mode === "vps" ? "GitHub 仓库 hyper-fly 的 main 分支" : "本机工作区";
    if (!confirm(`从${source}${title}到「${target.name}」？\n` +
      (warn ? "运行中的引擎可能需要重启。" + ENGINE_WARNING : "只发布所选服务。"))) return;
    run("提交更新", () => deploy("deploy", {id, scope, confirm_runtime:warn}, title, async result => {
      setNotice(result.ok ? title + "完成" : "");
      setLogs(null);
      await refresh();
    }));
  };
  const missing = !status || Object.values(status.services).includes("missing");
  return <>
    <section>
      <div className="row">
        <div>
          <h2>{target.name}</h2>
          <p className="mono">{describe(target)}</p>
        </div>
        <div className="actions">
          {status?.url && status.services.dashboard === "active" &&
            <a className="button small primary" target="_blank" rel="noopener noreferrer" href={status.url}>打开监控台<Icon name="external"/></a>}
          <button className="small" onClick={() => run("刷新状态", refresh)} disabled={!!busy}><Icon name="refresh"/>刷新</button>
        </div>
      </div>
      {target.domain && <p className="mono">https://{target.domain}</p>}
      {status?.tunnel && <div className="tunnel">
        <p>请先在本机终端建立 SSH 隧道，再打开监控台。</p>
        <pre>{status.tunnel}</pre>
      </div>}
      <Alert message={error}/>
      {notice && !error && <p role="status" className="good">{notice}</p>}
    </section>
    <section>
      <h2>服务状态</h2>
      {status ? <>
        <div className="servicehead tablehead"><span>服务</span><span>运行信息</span><span>版本</span><span>状态</span><span>操作</span></div>
        {["dashboard","runtime"].map(unit => {
          const state = status.services[unit];
          const active = state === "active";
          const disabled = !!busy || !STATES[state] || state === "missing";
          return <div className="service" key={unit} role="group" aria-label={UNIT[unit]}>
            <h3><Icon name={unit} size={17}/>{UNIT[unit]}</h3>
            <p>{unit === "dashboard" ? "HTTP " + (status.dashboardHttp || "—") :
                "单账户 · " + (status.runtimeMode || "模式未知")}</p>
            <p className="mono">{status.versions?.[unit] || "—"}</p>
            <span className={"state " + state}>{STATES[state] || "待确认"}</span>
            <div className="actions">
              <button className={"small " + (active ? "danger" : "")} disabled={disabled} onClick={() => action(unit,active ? "stop" : "start")}>
                {active ? "停止" : "启动"}</button>
              <button className="small" disabled={disabled || !active} onClick={() => action(unit,"restart")}>重启</button>
              <button className="small" disabled={!!busy} onClick={() => readLog(unit)}>日志</button>
              <button className="small" disabled={disabled} onClick={() => update(unit)}>更新</button>
            </div>
          </div>;
        })}
        <p className="notice">{ENGINE_WARNING}</p>
      </> : <p>{busy ? "读取中…" : "服务状态未知，请刷新或检查连接配置。"}</p>}
    </section>
    {logs && <section>
      <div className="row">
        <h2>{UNIT[logs.unit]}日志</h2>
        <div className="actions">
          <button className="small" disabled={!!busy} onClick={() => readLog(logs.unit)}>刷新日志</button>
          <button className="small" onClick={() => setLogs(null)}>关闭</button>
        </div>
      </div>
      <pre>{logs.text || "暂无日志"}</pre>
    </section>}
    <section className="row">
      <div>
        <h2>部署与维护</h2>
        <p>可单独更新上方服务，也可重新检查环境和调整访问配置。</p>
      </div>
      <div className="actions">
        <button disabled={!!busy} onClick={() => show("setup", status && missing ?
          {...target, scope:"all", pendingInstall:true} : target)}>{status && missing ? "继续部署" : "同步服务配置"}</button>
        <button disabled={!!busy || missing} onClick={() => update("all")}>更新全部</button>
      </div>
    </section>
  </>;
}

ReactDOM.createRoot(document.getElementById("root")).render(<App/>);

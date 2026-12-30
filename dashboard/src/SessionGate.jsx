import React, {useCallback, useEffect, useRef, useState} from "react";
import {FiEye, FiEyeOff} from "react-icons/fi";
import {App} from "./App.jsx";
import {changeSession, readSession, sessionChanged, sessionEvents} from "./session.js";

function Login({signedIn, message}) {
  const [visible, show] = useState(false);
  const [error, fail] = useState(message);
  const [pending, send] = useState(false);
  const submitting = useRef(false);
  useEffect(() => { document.title = "登录 · HyperFly" }, []);
  async function submit(event) {
    event.preventDefault();
    if (submitting.current) return;
    const {username, password, remember} = event.currentTarget.elements;
    submitting.current = true;
    send(true);
    fail("");
    const error = await changeSession({
      username:username.value.trim(), password:password.value, remember:remember.checked,
    });
    password.value = "";
    submitting.current = false;
    if (!error) return signedIn();
    show(false);
    send(false);
    fail(error);
    password.focus();
  }
  return <main className="login">
    <form method="post" aria-label="登录 HyperFly" onSubmit={submit}>
      <h1 className="brand"><img src="/hyper-mark.svg" alt=""/>HyperFly</h1>
      <label htmlFor="username">账号</label>
      <input id="username" name="username" autoComplete="username" required
        defaultValue="admin" autoCapitalize="none" spellCheck={false} readOnly={pending}/>
      <label htmlFor="password">密码</label>
      <div className="login-password">
        <input id="password" name="password" type={visible ? "text" : "password"} required
          placeholder="请输入密码" autoComplete="current-password" autoCapitalize="none"
          spellCheck={false} readOnly={pending}/>
        <button type="button" className="iconbtn" aria-label={visible ? "隐藏密码" : "显示密码"}
          onClick={() => show(!visible)}>{visible ? <FiEyeOff/> : <FiEye/>}</button>
      </div>
      <label className="login-remember">
        <input name="remember" type="checkbox" disabled={pending}/>保持登录 7 天
      </label>
      <button type="submit" className="primary" disabled={pending}>{pending ? "登录中…" : "登录"}</button>
      <div className="login-message" role="alert">{error}</div>
    </form>
  </main>;
}

export function SessionGate() {
  const [session, set] = useState(null);
  const [failure, fail] = useState(false);
  const [logoutError, report] = useState("");
  const [busy, exiting] = useState(false);
  const channel = useRef(null);
  const request = useRef(null);
  const pending = useRef(false);
  const commit = useCallback(next => {
    request.current?.abort();
    sessionChanged();
    set(next);
    fail(false);
    report("");
  }, []);
  const check = useCallback(async () => {
    request.current?.abort();
    const controller = request.current = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const next = await readSession(controller.signal);
      if (!controller.signal.aborted) commit(next);
    } catch {
      // A transient failure cannot authorize a new tab. Already mounted
      // dashboards keep their own connection warning and unsaved drafts.
      if (request.current === controller) fail(true);
    } finally {
      clearTimeout(timeout);
    }
  }, [commit]);
  useEffect(() => {
    check();
    const expire = () => commit({required:true, authenticated:false, message:"登录已过期，请重新登录。"});
    const restore = event => { if (event.persisted) check() };
    const resume = () => { if (!document.hidden) check() };
    if (window.BroadcastChannel) {
      channel.current = new BroadcastChannel("hyperfly-session");
      channel.current.onmessage = check;
    }
    sessionEvents.addEventListener("expired", expire);
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("pageshow", restore);
    return () => {
      request.current?.abort();
      request.current = null;
      channel.current?.close();
      sessionEvents.removeEventListener("expired", expire);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("pageshow", restore);
    };
  }, [check, commit]);
  function changed(authenticated) {
    commit({required:true, authenticated});
    // No credentials, tokens or authority cross tabs. Each tab revalidates.
    channel.current?.postMessage("changed");
  }
  async function logout() {
    if (pending.current) return;
    pending.current = true;
    exiting(true);
    const error = await changeSession();
    pending.current = false;
    exiting(false);
    if (error) report(error);
    else changed(false);
  }
  if (!session) return <main className="login" role="status">
    {failure ? <>暂时无法连接登录服务。<button className="link" onClick={check}>重试</button></> : "正在连接…"}
  </main>;
  if (!session.required) return <App/>;
  if (!session.authenticated) return <Login signedIn={() => changed(true)} message={session.message}/>;
  return <App auth={{logout,busy,error:logoutError}}/>;
}

// Only the server owns the session cookie. An expired response must never
// trigger an automatic replay of a command, credential update or settings save.
export const sessionEvents = new EventTarget();
let generation = 0;

export function sessionChanged() {
  generation++;
}

export async function apiFetch(path, options) {
  const issued = generation;
  const response = await fetch(path, options);
  if (response.status === 401 && issued === generation && !options?.signal?.aborted) {
    sessionEvents.dispatchEvent(new Event("expired"));
  }
  return response;
}

const options = {mode:"same-origin", cache:"no-store", redirect:"error"};

export async function readSession(signal) {
  const response = await fetch("/api/session", {...options, signal});
  if (!response.ok) throw new Error();
  const {required, authenticated} = await response.json();
  if (typeof required !== "boolean" || typeof authenticated !== "boolean") throw new Error();
  return {required, authenticated};
}

export async function changeSession(credentials) {
  const action = credentials ? "login" : "logout";
  const failure = credentials ? "登录失败，请稍后重试。" : "无法确认退出结果，请重试。";
  try {
    const response = await fetch("/api/session/" + action, {
      ...options, method:"POST", signal:AbortSignal.timeout(10000),
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(credentials || {}),
    });
    if (response.status === 429) return "尝试次数过多，请稍后再试。";
    const result = await response.json();
    if (response.status === 200 && result?.ok === true) return "";
    if (credentials && response.status === 401) return "账号或密码错误，请重试。";
    return failure;
  } catch {
    return failure;
  }
}

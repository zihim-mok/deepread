// api.js：统一请求封装。401 → 弹登录层；失败统一抛错由调用方决定展示方式。
let _onUnauthorized = null;
export function onUnauthorized(fn) { _onUnauthorized = fn; }

async function request(path, opts = {}, retry = true) {
  const token = localStorage.getItem("dr_token");
  const headers = { ...(opts.headers || {}) };
  if (token) headers["Authorization"] = "Bearer " + token;
  if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  let resp;
  try {
    resp = await fetch(path, { ...opts, headers });
  } catch (e) {
    throw new Error("network error: " + e.message);
  }
  if (resp.status === 401 && retry) {
    localStorage.removeItem("dr_token");
    if (_onUnauthorized) _onUnauthorized();
    throw new Error("authentication required");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    // detail 可能是字符串，也可能是结构化对象 {error_type, detail}（如 PDF 下载分类错误）
    let msg = resp.statusText || "request failed";
    let errType = "";
    if (typeof data.detail === "string") msg = data.detail;
    else if (data.detail && typeof data.detail === "object") {
      msg = data.detail.detail || msg;
      errType = data.detail.error_type || "";
    }
    const err = new Error(msg);
    err.status = resp.status;
    err.errorType = errType;
    throw err;
  }
  return data;
}

export const api = {
  get: (path) => request(path),
  post: (path, body) => request(path, { method: "POST", body: body ? JSON.stringify(body) : undefined }),
  patch: (path, body) => request(path, { method: "PATCH", body: body ? JSON.stringify(body) : undefined }),
  del: (path) => request(path, { method: "DELETE" }),
  raw: (path, opts) => request(path, opts),
};

export function login(user, pass) {
  return fetch("/api/auth/login", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user, password: pass }),
  }).then(async (r) => {
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || "login failed");
    localStorage.setItem("dr_token", d.token);
    return d;
  });
}

export function logout() {
  const token = localStorage.getItem("dr_token");
  localStorage.removeItem("dr_token");
  // 清私人会话缓存（阅读器返回地址、对话草稿等按会话保存的状态）
  sessionStorage.removeItem("dr_reader_return");
  if (token) {
    fetch("/api/auth/logout", { method: "POST",
      headers: { Authorization: "Bearer " + token } }).catch(() => {});
  }
}

// 任务轮询：返回 stop 函数；onTick(job) 每次轮询回调，job.done 时停止
export function pollJob(jobId, onTick, interval = 2000) {
  let stopped = false;
  const timer = setInterval(async () => {
    if (stopped) return clearInterval(timer);
    try {
      const job = await api.get(`/api/job/${jobId}`);
      onTick(job);
      if (job.done) { clearInterval(timer); }
    } catch { /* 任务查询失败不中断轮询 */ }
  }, interval);
  return () => { stopped = true; clearInterval(timer); };
}

// pages/misc.js：文档库 / 全局承诺追踪 / AI 助手 / 任务中心 / 设置。
import { api, pollJob } from "../api.js";
import { t } from "../i18n.js";
import { esc, icons, fmtDate, emptyState, toast, openReader } from "../ui.js";
import { store } from "../store.js";
import { drawChart, baseOption, chartColors } from "../charts.js";
import { navigate } from "../router.js";
import { mountChat } from "../chat.js";
import { newResearchDialog } from "./companies.js";

// ---- 文档库 ----
export async function renderDocs(view, ctx) {
  ctx.setCrumb([{ label: t("nav_docs"), hash: "#/docs" }]);
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("docsTitle"))}</h1><span class="sub">${esc(t("docsSub"))}</span></div>
    <div class="card" style="margin-bottom:14px"><div class="card-b" style="padding:12px 16px">
      <input id="docsFilter" placeholder="${esc(t("docSearchPh"))}" style="width:100%;padding:8px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
    </div></div>
    <div id="docsTable">${'<div class="skeleton" style="height:44px;margin-bottom:8px"></div>'.repeat(5)}</div>`;

  let companies = store.companiesCache;
  let docs = [];
  const load = async () => {
    companies = companies || await api.get("/api/companies");
    const lists = await Promise.all(companies.map((c) =>
      api.get(`/api/company/${c.code}/materials`).catch(() => [])));
    docs = lists.flat().map((d) => ({ ...d, company: companies.find((c) => c.code === d.code || c.code === (d.company || d.code)) }));
    // materials 接口不带 code 字段？带——d.code 来自 documents 行？实际返回无 code，用 company 循环补
    lists.forEach((list, i) => list.forEach((d) => { d.company = companies[i]; d.code = companies[i].code; }));
    docs = lists.flat();
    paint();
  };
  load().catch((err) => {
    document.getElementById("docsTable").innerHTML = `<div class="card">${emptyState("cloud-off", "empty")}</div>`;
    icons();
  });

  document.getElementById("docsFilter").addEventListener("input", () => paint());

  function paint() {
    const q = (document.getElementById("docsFilter").value || "").toLowerCase();
    let rows = docs;
    if (q) rows = rows.filter((d) =>
      (d.title || "").toLowerCase().includes(q) || (d.broker || "").toLowerCase().includes(q));
    rows.sort((a, b) => (b.pub_date || "").localeCompare(a.pub_date || ""));
    const box = document.getElementById("docsTable");
    if (!rows.length) { box.innerHTML = `<div class="card">${emptyState("folder-open", q ? "empty" : "noFeed")}</div>`; icons(); return; }
    box.innerHTML = `<div class="card"><div class="table-wrap"><table class="data"><thead><tr>
        <th>${esc("Title")}</th><th>${esc(t("colName"))}</th><th>${esc("Type")}</th><th>${esc(t("brokerFilter"))}</th>
        <th>${esc(t("colPlatform"))}</th><th>${esc(t("published"))}</th><th style="width:220px"></th></tr></thead><tbody>
      ${rows.map((d) => `<tr class="clickable" data-doc="${esc(d.doc_id)}">
        <td style="max-width:300px"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(d.title)}">${esc(d.title)}</div></td>
        <td>${esc(d.company?.name_zh || d.code)}</td>
        <td><span class="tag">${esc(t("src_" + (d.source || "")) || d.source)}</span></td>
        <td>${d.source === "periodic_report" ? `<span class="tag">${esc(d.broker || "公司披露")}</span>` : (d.broker ? esc(d.broker) : `<span style="color:var(--text-3)">${esc(t("orgUnknown"))}</span>`)}</td>
        <td style="color:var(--text-3)">${esc(d.platform || "—")}</td>
        <td class="mono">${fmtDate(d.pub_date)}</td>
        <td><div style="display:flex;gap:6px">
          ${d.pages > 0 ? `<button class="btn ghost sm" data-doc="${esc(d.doc_id)}"><i data-lucide="book-open"></i>${esc(t("readBtn"))}</button>`
            : `<button class="btn ghost sm" data-fetch="${esc(d.doc_id)}"><i data-lucide="download"></i>${esc(t("fetchBtn"))}</button>`}
          ${d.pdf_url ? `<button class="icon-btn" data-src="${esc(d.pdf_url)}" title="${esc(t("srcLink"))}"><i data-lucide="external-link"></i></button>` : ""}
          ${d.pages > 0 ? `<button class="icon-btn" data-idx="${esc(d.doc_id)}" title="${esc(t("ensureIdx"))}"><i data-lucide="database-zap"></i></button>` : ""}
        </div></td></tr>`).join("")}
      </tbody></table></div></div>`;
    icons();
    box.querySelectorAll("[data-doc]").forEach((b) => {
      if (b.tagName === "BUTTON") b.addEventListener("click", () => openReader(b.dataset.doc));
    });
    box.querySelectorAll("tr[data-doc]").forEach((tr) =>
      tr.addEventListener("click", (e) => { if (!e.target.closest("button")) openReader(tr.dataset.doc); }));
    box.querySelectorAll("[data-src]").forEach((b) =>
      b.addEventListener("click", () => window.open(b.dataset.src, "_blank", "noopener")));
    box.querySelectorAll("[data-fetch]").forEach((b) => b.addEventListener("click", async () => {
      b.disabled = true;
      try { await api.post(`/api/doc/${b.dataset.fetch}/fetch`); toast("✓ " + t("fetchedOk")); st_refresh(); }
      catch (err) { toast(err.message, "err"); b.disabled = false; }
    }));
    box.querySelectorAll("[data-idx]").forEach((b) => b.addEventListener("click", async () => {
      b.disabled = true;
      try { const r = await api.post(`/api/doc/${b.dataset.idx}/ensure_pages`); toast(`✓ ${t("idxDone")} (${r.pages}p)`); b.disabled = false; }
      catch (err) { toast(err.message, "err"); b.disabled = false; }
    }));
  }
  function st_refresh() { load().catch(() => {}); }
}

// ---- 全局承诺追踪 ----
export async function renderPromises(view, ctx) {
  ctx.setCrumb([{ label: t("nav_promises"), hash: "#/promises" }]);
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("nav_promises"))}</h1><span class="sub">${esc(t("fulFormula"))}</span></div>
    <div id="promBody">${'<div class="skeleton" style="height:90px;margin-bottom:10px"></div>'.repeat(4)}</div>`;
  try {
    const companies = store.companiesCache || await api.get("/api/companies");
    store.companiesCache = companies;
    const lists = await Promise.all(companies.map((c) =>
      Promise.all([api.get(`/api/company/${c.code}/promises`).catch(() => []),
                   api.get(`/api/company/${c.code}/promise_events`).catch(() => []),
                   c])));
    const evAll = {};
    const rows = [];
    for (const [promises, events, c] of lists) {
      for (const p of promises) rows.push({ ...p, company: c.name_zh });
      for (const e of events) (evAll[e.promise_id] ||= []).push(e);
    }
    rows.sort((a, b) => ({ fulfilled: 0, partial: 1, pending: 2, unfulfilled: 3 }[a.status] - { fulfilled: 0, partial: 1, pending: 2, unfulfilled: 3 }[b.status]));
    const ful = rows.filter((p) => p.status === "fulfilled").length;
    const part = rows.filter((p) => p.status === "partial").length;
    const unf = rows.filter((p) => p.status === "unfulfilled").length;
    const judged = ful + part + unf;
    document.getElementById("promBody").innerHTML = `
      <div class="kpi-grid" style="margin-bottom:14px">
        <div class="kpi"><div class="v num">${judged ? Math.round(((ful + 0.5 * part) / judged) * 100) : "—"}<span class="unit">%</span></div>
          <div class="k">${esc(t("colFul"))} · ${esc(t("coverageNote"))} ${judged}</div></div>
        <div class="kpi"><div class="v num" style="color:var(--teal)">${ful}</div><div class="k">${esc(t("st_fulfilled"))}</div></div>
        <div class="kpi"><div class="v num" style="color:var(--gold)">${part}</div><div class="k">${esc(t("st_partial"))}</div></div>
        <div class="kpi"><div class="v num" style="color:var(--bad)">${unf}</div><div class="k">${esc(t("st_unfulfilled"))}</div></div>
        <div class="kpi"><div class="v num">${rows.length - judged}</div><div class="k">${esc(t("pendingCount"))}</div></div>
      </div>
      ${rows.map((p) => `
        <div class="promise-card">
          <div class="head">
            <span class="tag ${p.status === "fulfilled" ? "ok" : p.status === "partial" ? "warn" : p.status === "unfulfilled" ? "bad" : ""}">${esc(t("st_" + p.status) || p.status)}</span>
            <b style="cursor:pointer" data-go="${esc(p.code)}">${esc(p.company)}</b>
            <div class="promise-meta" style="margin-left:auto">
              <span>${esc(t("firstSeen"))} ${fmtDate(p.pub_date)}</span>
              ${p.due_date ? `<span>${esc(t("due"))} ${fmtDate(p.due_date)}</span>` : ""}
            </div>
          </div>
          <div class="content">${esc(p.content_zh)}</div>
          ${(evAll[p.id] || []).length ? `<div class="timeline">${evAll[p.id].slice(0, 4).map((e) =>
            `<div class="ev ${e.event_type === "broken" ? "broken" : e.event_type === "expired_unjudged" ? "expired" : ""}">
              <b>${esc(t("ev_" + e.event_type) || e.event_type)}</b> <span class="mono" style="color:var(--text-3)">${fmtDate(e.event_date)}</span>
              ${e.note ? " — " + esc(e.note.slice(0, 80)) : ""}</div>`).join("")}</div>` : ""}
        </div>`).join("") || emptyState("shield-check", "empty")}`;
    document.querySelectorAll("[data-go]").forEach((el) =>
      el.addEventListener("click", () => navigate(`#/company/${el.dataset.go}/promises`)));
    icons();
  } catch (err) {
    document.getElementById("promBody").innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

// ---- AI 助手（全局） ----
export async function renderAssistant(view, ctx) {
  ctx.setCrumb([{ label: t("nav_assistant"), hash: "#/assistant" }]);
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("nav_assistant"))}</h1><span class="sub">${esc(t("chatIntro"))}</span></div>
    <div class="grid cols-2" style="grid-template-columns:260px 1fr;height:calc(100vh - 170px);min-height:430px">
      <div class="card" id="glSessions" style="display:flex;flex-direction:column;min-height:0;overflow:hidden">
        <div class="card-h" style="border-bottom:1px solid var(--border)">
          <button class="btn teal sm" id="glNew" style="width:100%"><i data-lucide="plus"></i> 新建对话</button>
        </div>
        <div style="padding:8px 10px;border-bottom:1px solid var(--border)">
          <input id="glSessSearch" placeholder="搜索会话…" style="width:100%;padding:7px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text);font-size:.8rem">
        </div>
        <div id="glSessList" style="flex:1;overflow-y:auto;min-height:0;padding:4px 0"></div>
      </div>
      <div class="card" style="overflow:hidden"><div class="card-b" style="height:100%;display:flex;flex-direction:column;min-height:0">
        <div id="glChatMount" style="flex:1;display:flex;flex-direction:column;min-height:0"></div>
      </div></div>
    </div>`;

  // ---- 会话侧栏（V2.2：真会话列表，按时间分组） ----
  const sessList = document.getElementById("glSessList");
  let allSessions = [];
  let activeSessionId = null;
  let chatApi = null;

  const timeGroup = (iso) => {
    if (!iso) return "更早";
    const d = new Date(iso);
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const day = new Date(d); day.setHours(0, 0, 0, 0);
    const diff = (today - day) / 86400000;
    if (diff <= 0) return "今天";
    if (diff === 1) return "昨天";
    if (diff <= 7) return "最近七天";
    return "更早";
  };

  const paintSessions = (filter = "") => {
    const q = filter.trim().toLowerCase();
    let rows = allSessions;
    if (q) rows = rows.filter((s) =>
      (s.title || "").toLowerCase().includes(q) || (s.code || "").includes(q));
    const groups = {};
    for (const s of rows) {
      const g = s.pinned ? "置顶" : timeGroup(s.last_active);
      (groups[g] ||= []).push(s);
    }
    const order = ["置顶", "今天", "昨天", "最近七天", "更早"];
    const html = order.filter((g) => groups[g]?.length).map((g) => `
      <div class="rsec" style="padding:0 6px">
        <h4 style="margin:8px 0 4px;color:var(--text-3);font-size:.72rem">${g}</h4>
        ${groups[g].map((s) => `
          <div class="sess ${s.id === activeSessionId ? "on" : ""}" data-sid="${s.id}"
               style="display:flex;align-items:center;gap:6px;padding:7px 8px;border-radius:8px;cursor:pointer;position:relative"
               title="${esc(s.title || "未命名会话")}">
            <i data-lucide="${s.pinned ? "pin" : "message-square"}" style="width:13px;height:13px;color:var(--text-3);flex:none"></i>
            <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:.8rem">${esc(s.title || "未命名会话")}</span>
            <span class="mono" style="font-size:.64rem;color:var(--text-3);flex:none">${s.code || ""}</span>
            <span data-menu="${s.id}" style="flex:none;padding:2px"><i data-lucide="more-horizontal" style="width:13px;height:13px"></i></span>
          </div>`).join("")}
      </div>`).join("");
    sessList.innerHTML = html || `<div style="padding:16px">${emptyState("message-square", "empty")}</div>`;
    icons(sessList);
    sessList.querySelectorAll("[data-sid]").forEach((el) =>
      el.addEventListener("click", async (e) => {
        if (e.target.closest("[data-menu]")) return;
        activeSessionId = +el.dataset.sid;
        if (chatApi) await chatApi.loadSession(activeSessionId);
        paintSessions(document.getElementById("glSessSearch").value);
      }));
    sessList.querySelectorAll("[data-menu]").forEach((btn) =>
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        sessionMenu(+btn.dataset.menu);
      }));
  };

  const sessionMenu = (sid) => {
    const s = allSessions.find((x) => x.id === sid);
    if (!s) return;
    modal(s.title || "会话", `
      <div style="display:flex;flex-direction:column;gap:8px">
        <button class="btn ghost sm" id="smPin"><i data-lucide="pin"></i> ${s.pinned ? "取消置顶" : "置顶"}</button>
        <button class="btn ghost sm" id="smRename"><i data-lucide="pencil"></i> 重命名</button>
        <button class="btn ghost sm" id="smArchive"><i data-lucide="archive"></i> ${s.archived ? "取消归档" : "归档"}</button>
        <button class="btn ghost sm" id="smDel" style="color:var(--bad)"><i data-lucide="trash-2"></i> 删除</button>
      </div>`, (mask, close) => {
      mask.querySelector("#smPin").onclick = async () => {
        await api.patch(`/api/sessions/${sid}`, { pinned: s.pinned ? 0 : 1 });
        close(); loadSessions();
      };
      mask.querySelector("#smRename").onclick = async () => {
        const title = prompt("新标题", s.title || "");
        if (title === null) return;
        await api.patch(`/api/sessions/${sid}`, { title: title.slice(0, 60) });
        close(); loadSessions();
      };
      mask.querySelector("#smArchive").onclick = async () => {
        await api.patch(`/api/sessions/${sid}`, { archived: s.archived ? 0 : 1 });
        close(); loadSessions();
      };
      mask.querySelector("#smDel").onclick = async () => {
        if (!confirm("删除该会话及全部消息？")) return;
        await api.del(`/api/sessions/${sid}`);
        if (activeSessionId === sid && chatApi) { chatApi.newSession(); activeSessionId = null; }
        close(); loadSessions();
      };
    });
  };

  const loadSessions = async () => {
    try {
      allSessions = await api.get("/api/sessions");
      paintSessions(document.getElementById("glSessSearch").value);
    } catch { allSessions = []; paintSessions(); }
  };
  document.getElementById("glSessSearch").addEventListener("input", (e) => paintSessions(e.target.value));
  document.getElementById("glNew").addEventListener("click", () => {
    activeSessionId = null;
    if (chatApi) chatApi.newSession();
    loadSessions();
  });
  await loadSessions();

  chatApi = mountChat(document.getElementById("glChatMount"), {
    code: null,
    getStore: () => renderAssistant._st ||= { sessionId: null, messages: [], loadSessionId: null },
    setStore: (s) => { renderAssistant._st = s; },
    onSessionLoaded: (session) => { activeSessionId = session?.id || null; loadSessions(); },
  });
  // 对话后刷新侧栏（新会话落库）
  const origSend = chatApi.ask.bind(chatApi);
  chatApi.ask = (q) => { origSend(q); setTimeout(loadSessions, 2500); };
  icons();
}

// ---- 任务中心 ----
export async function renderTasks(view, ctx) {
  ctx.setCrumb([{ label: t("nav_tasks"), hash: "#/tasks" }]);
  const STATUS_LABEL = {
    queued: ["排队中", ""], running: [t("running"), ""],
    done: [t("doneTag"), "ok"], failed: [t("failedTag"), "bad"],
    interrupted: ["服务重启中断", "bad"], canceled: ["已取消", ""],
  };
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("tasksTitle"))}</h1><span class="sub">${esc(t("tasksSub"))}</span></div>
    <div class="card" style="margin-bottom:14px"><div class="card-h"><h3>${esc(t("taskCenter"))}</h3>
      <div class="spacer"><button class="btn teal sm" id="tkNew">${esc(t("newResearch"))}</button></div></div>
      <div id="tkList"></div></div>
    <div class="card"><div class="card-h"><h3>${esc(t("qualityPanel"))} · ${esc(t("devMetrics"))}</h3></div>
      <div id="tkMetrics" class="card-b"></div></div>`;
  document.getElementById("tkNew").addEventListener("click", () => newResearchDialog());
  const load = async () => {
    try {
      const jobs = await api.get("/api/jobs?limit=15");
      document.getElementById("tkList").innerHTML = jobs.length ? jobs.map((j) => {
        const [label, cls] = STATUS_LABEL[j.status] || [j.status, ""];
        const active = j.status === "queued" || j.status === "running";
        return `
        <div class="feed-item" style="padding:12px 18px">
          <i data-lucide="${active ? "loader" : j.error ? "x-circle" : "check-circle-2"}"
             style="color:${active ? "var(--teal)" : j.error ? "var(--bad)" : "var(--ok)"}"></i>
          <div style="min-width:0;flex:1">
            <div><b>${esc(j.kind)}</b> <span class="tag ${cls}">${esc(label)}</span>
              ${j.error ? `<span style="color:var(--bad);font-size:.76rem;margin-left:6px">${esc(String(j.error).slice(0, 60))}</span>` : ""}</div>
            <div style="color:var(--text-3);font-size:.78rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(j.last_line || "")}</div>
          </div>
          ${active ? `<button class="btn ghost sm" data-cancel="${esc(j.id)}">取消</button>` : ""}
          <span class="t mono">${j.started ? new Date(j.started * 1000).toLocaleTimeString() : ""}</span>
        </div>`;
      }).join("") : emptyState("list-checks", "noTasks");
      icons();
      document.querySelectorAll("[data-cancel]").forEach((b) =>
        b.addEventListener("click", async () => {
          try { await api.post(`/api/job/${b.dataset.cancel}/cancel`); toast("已请求取消"); load(); }
          catch (err) { toast(err.message, "err"); }
        }));
    } catch (err) {
      document.getElementById("tkList").innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    }
    // 开发者指标
    try {
      const companies = await api.get("/api/companies");
      const tok = companies.reduce((s, c) => s + (c.tokens || 0), 0);
      const aud = companies.reduce((s, c) => s + (c.audit_rate !== null ? 1 : 0), 0);
      const mis = companies.reduce((s, c) => s + (c.audit_mismatch || 0), 0);
      document.getElementById("tkMetrics").innerHTML = `
        <div class="kpi-grid">
          <div class="kpi"><div class="v num">${tok.toLocaleString()}</div><div class="k">${esc(t("kTokensAll"))}</div></div>
          <div class="kpi"><div class="v num">${aud}<span class="unit">/${companies.length}</span></div><div class="k">${esc(t("kAuditStats"))} · 核实率可用</div></div>
          <div class="kpi"><div class="v num" style="color:${mis ? "var(--warn)" : "inherit"}">${mis}</div><div class="k">mismatch 抽取记录</div></div>
        </div>`;
    } catch { /* 指标加载失败不阻塞 */ }
  };
  await load();
  const timer = setInterval(load, 4000);
  ctx.setCleanup(() => clearInterval(timer));
}

// ---- 设置 ----
export async function renderSettings(view, ctx) {
  const { getLang, setLang } = await import("../i18n.js");
  const { applyTheme, applyFontSize } = await import("../store.js");
  const langs = [["zh", "简体中文"], ["zh-TW", "繁體中文"], ["en", "English"]];
  const fs = [["s", "小"], ["m", "中"], ["l", "大"]];
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("setTitle"))}</h1></div>
    <div class="card" style="margin-bottom:14px"><div class="card-h">
      <h3><i data-lucide="key-round"></i> 模型与 API（BYOK）</h3>
      <div class="spacer"><button class="btn teal sm" id="setLlmAdd"><i data-lucide="plus"></i> 添加配置</button></div></div>
      <div style="padding:8px 18px;font-size:.76rem;color:var(--text-3)">
        提示：开放对话模式下，智谱 GLM 与通义千问配置支持联网检索（可问最近新闻/公开动态）；
        DeepSeek 等其他服务商仅基于模型自身知识回答。
      </div>
      <div id="setLlmList" class="card-b"><div class="skeleton" style="height:60px"></div></div>
      <div id="setLlmAssign" class="card-b" style="border-top:1px solid var(--border);padding-top:12px"></div></div>
    <div class="card" style="margin-bottom:14px"><div class="card-h"><h3><i data-lucide="database"></i> 数据管理</h3></div>
      <div id="setData" class="card-b"><div class="skeleton" style="height:60px"></div></div></div>
    <div class="grid cols-3">
      <section class="card"><div class="card-h"><h3>${esc(t("setLang"))}</h3></div><div class="card-b">
        ${langs.map(([k, label]) => `<button class="btn ghost sm" data-lang="${k}" style="margin:0 6px 6px 0">${label}</button>`).join("")}
      </div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("setTheme"))} / ${esc(t("setFs"))}</h3></div><div class="card-b">
        <button class="btn ghost sm" id="setThemeBtn" style="margin-right:8px"><i data-lucide="sun-moon"></i>${esc(t("theme"))}</button>
        ${fs.map(([k, label]) => `<button class="btn ghost sm" data-fs="${k}" style="margin-right:6px">${label}</button>`).join("")}
      </div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("setAbout"))}</h3></div>
        <div class="card-b" style="font-size:.84rem;color:var(--text-2);line-height:1.7">${esc(t("aboutText"))}</div></section>
    </div>`;
  // 数据管理：知识库规模 + 缓存占用 + 待处理量
  api.get("/api/data_stats").then((s) => {
    const st = s.storage || {};
    const dist = (st.by_status || []).map((d) =>
      `<span class="tag" style="margin:0 4px 4px 0">${esc(d.status || "—")} ${d.n}</span>`).join("");
    document.getElementById("setData").innerHTML = `
      <div class="kpi-grid">
        <div class="kpi"><div class="v num">${s.companies}</div><div class="k">覆盖公司</div></div>
        <div class="kpi"><div class="v num">${s.documents}</div><div class="k">文档总数</div></div>
        <div class="kpi"><div class="v num">${s.indexed_docs}<span class="unit">/${s.documents}</span></div><div class="k">全文索引覆盖</div></div>
        <div class="kpi"><div class="v num">${(s.pages || 0).toLocaleString()}</div><div class="k">索引页数</div></div>
        <div class="kpi"><div class="v num">${((st.disk_size || 0) / 1048576).toFixed(1)}<span class="unit">MB</span></div><div class="k">PDF 缓存</div></div>
        <div class="kpi"><div class="v num">${(s.tokens || 0).toLocaleString()}</div><div class="k">累计 Token</div></div>
      </div>
      <div style="margin-top:10px;font-size:.8rem;color:var(--text-3)">
        按来源: ${s.by_source.map((x) => `${esc(x.source)} ${x.n}`).join(" · ") || "—"}<br>
        状态分布: ${dist || "—"}<br>
        待下载 ${s.pending_download} 份 · 待深读 ${s.pending_deepread} 份
      </div>`;
    icons();
  }).catch((err) => {
    document.getElementById("setData").innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  });

  // ---- BYOK 模型配置管理 ----
  const PROVIDER_LABEL = {
    deepseek: "DeepSeek", openai: "OpenAI 兼容", glm: "智谱 GLM",
    qwen: "通义千问", siliconflow: "硅基流动", custom: "自定义",
  };
  const TASK_LABEL = { chat: "AI 对话", extract: "财务抽取", verify: "承诺核验", ocr: "OCR/视觉" };
  const paintLlm = (data) => {
    const list = document.getElementById("setLlmList");
    const ps = data.profiles || [];
    list.innerHTML = ps.length ? ps.map((p) => `
      <div class="feed-item" style="padding:10px 4px;border-bottom:1px solid var(--border)">
        <i data-lucide="key-round" style="color:var(--teal)"></i>
        <div style="min-width:0;flex:1">
          <div><b>${esc(p.name)}</b> <span class="tag">${esc(PROVIDER_LABEL[p.provider] || p.provider)}</span>
            <span class="mono" style="font-size:.74rem;color:var(--text-3)">${esc(p.model)}</span></div>
          <div style="font-size:.72rem;color:var(--text-3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
            ${esc(p.base_url)} · Key ${esc(p.api_key_masked || "—")}</div>
        </div>
        <button class="btn ghost sm" data-test="${p.id}">测试</button>
        <button class="btn ghost sm" data-edit="${p.id}">编辑</button>
        <button class="btn ghost sm" data-del="${p.id}" style="color:var(--bad)">删</button>
      </div>`).join("") : `<div style="padding:14px;color:var(--text-3);font-size:.82rem">
        暂无个人模型配置——当前使用${data.system?.configured ? "系统默认模型" : "未配置模型"}。
        原文阅读、全文搜索、财务图表等非 AI 功能不受影响。</div>`;
    // 任务分配
    const asg = data.assignments || {};
    const profiles = [{ id: 0, name: "系统默认" }, ...ps];
    document.getElementById("setLlmAssign").innerHTML = `
      <div style="font-size:.8rem;color:var(--text-3);margin-bottom:8px">各任务使用的模型：</div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px">
        ${Object.entries(TASK_LABEL).map(([task, label]) => `
          <label style="display:flex;flex-direction:column;gap:4px;font-size:.78rem;color:var(--text-2)">
            ${label}
            <select data-task="${task}" style="padding:6px 8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
              ${profiles.map((p) =>
                `<option value="${p.id || ""}" ${String(asg[task] || "") === String(p.id || "") || (!asg[task] && !p.id) ? "selected" : ""}>${esc(p.name)}${p.model ? " · " + esc(p.model) : ""}</option>`).join("")}
            </select>
          </label>`).join("")}
      </div>`;
    icons();
    list.querySelectorAll("[data-test]").forEach((b) =>
      b.addEventListener("click", async () => {
        b.disabled = true; b.textContent = "测试中…";
        try {
          const r = await api.post(`/api/llm/profiles/${b.dataset.test}/test`);
          toast(r.ok ? `✓ 连接正常（${r.model}）` : `✗ ${r.error}`, r.ok ? "ok" : "err");
        } catch (err) { toast(err.message, "err"); }
        b.disabled = false; b.textContent = "测试";
      }));
    list.querySelectorAll("[data-edit]").forEach((b) =>
      b.addEventListener("click", () => profileForm(ps.find((p) => p.id === +b.dataset.edit))));
    list.querySelectorAll("[data-del]").forEach((b) =>
      b.addEventListener("click", async () => {
        if (!confirm("删除该模型配置？")) return;
        try { await api.del(`/api/llm/profiles/${b.dataset.del}`); loadLlm(); toast("✓ 已删除"); }
        catch (err) { toast(err.message, "err"); }
      }));
    document.querySelectorAll("#setLlmAssign [data-task]").forEach((sel) =>
      sel.addEventListener("change", async () => {
        try {
          await api.post("/api/llm/assign", { task: sel.dataset.task, profile_id: sel.value || null });
          toast("✓ 已更新任务模型");
        } catch (err) { toast(err.message, "err"); }
      }));
  };
  const loadLlm = () => api.get("/api/llm/profiles").then(paintLlm)
    .catch((err) => {
      document.getElementById("setLlmList").innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    });
  const profileForm = (p = null) => {
    modal(p ? "编辑模型配置" : "添加模型配置", `
      <div style="display:flex;flex-direction:column;gap:10px;font-size:.84rem">
        <label>配置名称<input id="pfName" value="${esc(p?.name || "")}" placeholder="我的 DeepSeek" style="width:100%;margin-top:4px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)"></label>
        <label>服务商<select id="pfProvider" style="width:100%;margin-top:4px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
          ${Object.entries(PROVIDER_LABEL).map(([k, v]) => `<option value="${k}" ${p?.provider === k ? "selected" : ""}>${v}</option>`).join("")}
        </select></label>
        <label>Base URL<input id="pfBase" value="${esc(p?.base_url || "")}" placeholder="https://api.deepseek.com/v1" style="width:100%;margin-top:4px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)"></label>
        <label>API Key<input id="pfKey" type="password" placeholder="${p ? "留空保持不变" : "sk-…"}" style="width:100%;margin-top:4px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)"></label>
        <label>模型名称<input id="pfModel" value="${esc(p?.model || "")}" placeholder="deepseek-chat" style="width:100%;margin-top:4px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)"></label>
        <div style="font-size:.74rem;color:var(--text-3)">Key 仅在服务端加密存储，不会出现在日志、URL 或导出文件中。</div>
        <div id="pfErr" style="color:var(--bad);font-size:.8rem"></div>
        <button class="btn teal" id="pfSave" style="align-self:flex-start">保存配置</button>
      </div>`, (mask, close) => {
      mask.querySelector("#pfProvider").addEventListener("change", (e) => {
        const defaults = {
          deepseek: "https://api.deepseek.com/v1", openai: "", glm: "https://open.bigmodel.cn/api/paas/v4",
          qwen: "https://dashscope.aliyuncs.com/compatible-mode/v1", siliconflow: "https://api.siliconflow.cn/v1", custom: "",
        };
        mask.querySelector("#pfBase").value = defaults[e.target.value] || "";
        mask.querySelector("#pfBase").placeholder = defaults[e.target.value] || "https://…";
      });
      mask.querySelector("#pfSave").addEventListener("click", async (e) => {
        e.stopPropagation();
        const btn = e.target;
        btn.disabled = true;
        const body = {
          id: p?.id, name: mask.querySelector("#pfName").value,
          provider: mask.querySelector("#pfProvider").value,
          base_url: mask.querySelector("#pfBase").value.trim(),
          api_key: mask.querySelector("#pfKey").value.trim(),
          model: mask.querySelector("#pfModel").value.trim(),
        };
        try {
          await api.post("/api/llm/profiles", body);
          toast("✓ 已保存"); close(); loadLlm();
        } catch (err) {
          mask.querySelector("#pfErr").textContent = err.message;
          btn.disabled = false;
        }
      });
    });
  };
  document.getElementById("setLlmAdd").addEventListener("click", () => profileForm(null));
  loadLlm();

  view.querySelectorAll("[data-lang]").forEach((b) => b.addEventListener("click", () => {
    setLang(b.dataset.lang);
    toast("✓ " + b.textContent);
    setTimeout(() => location.reload(), 400);
  }));
  view.querySelectorAll("[data-fs]").forEach((b) => b.addEventListener("click", () => applyFontSize(b.dataset.fs)));
  view.querySelector("#setThemeBtn").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    location.reload();
  });
  icons();
}

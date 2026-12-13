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
    <div class="grid cols-2" style="grid-template-columns:220px 1fr">
      <div class="card" id="glRecent"><div class="card-h"><h3>${esc(t("history"))}</h3></div>
        <div class="card-b" style="padding-top:8px" id="glRecentList">${'<div class="skeleton" style="height:28px;margin-bottom:6px"></div>'.repeat(4)}</div></div>
      <div class="card"><div class="card-b" style="height:calc(100vh - 220px);display:flex;flex-direction:column">
        <div id="glChatMount" style="flex:1;display:flex;flex-direction:column;min-height:0"></div>
      </div></div>
    </div>`;
  api.get("/api/chat/recent?limit=10").then((recent) => {
    const box = document.getElementById("glRecentList");
    box.innerHTML = recent.length ? recent.map((r) => `
      <div class="sess" data-code="${esc(r.code)}" title="${esc(r.question)}">${esc(r.company)} · ${esc(r.question.slice(0, 24))}</div>`).join("")
      : emptyState("clock", "noFeed");
    box.querySelectorAll("[data-code]").forEach((el) =>
      el.addEventListener("click", () => navigate(`#/company/${el.dataset.code}/chat`)));
    icons();
  }).catch(() => {});
  mountChat(document.getElementById("glChatMount"), {
    code: null,
    getStore: () => renderAssistant._st ||= { sessionId: null, messages: [] },
    setStore: (s) => { renderAssistant._st = s; },
  });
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

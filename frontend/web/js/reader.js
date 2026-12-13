// reader.js：PDF.js 阅读器 —— 连续滚动、缩放、跳页、全文检索、右侧证据联动。
// 认证走 cookie（同源），token 不进 URL。
import { api, login } from "./api.js";
import { esc, icons, toast, fmtDate, emptyState, downloadBlob } from "./ui.js";
import { renderMarkdown, prepareCites } from "./md.js";

const params = new URLSearchParams(location.search);
let docId = params.get("doc") || "";
let targetPage = +(params.get("page") || 0);

let pdfDoc = null;
let scale = null;            // null = fit width
let rendered = new Set();
let pageOffsets = [];        // 每页 wrap 的 offsetTop
let totalPages = 0;
let docMeta = null;
let chatState = { messages: [], busy: false, sessionId: null };

pdfjsLib.GlobalWorkerOptions.workerSrc = "vendor/pdf.worker.min.js";

// ---------- 引导 ----------
async function boot() {
  icons();
  if (!docId) { renderEmpty("缺少 doc 参数（?doc=d_xxx）"); return; }
  try {
    await api.get("/api/auth/check"); // 认证检查（真实校验，不再无条件 ok）
  } catch {
    // 登录后回来（登录成功由 index.html 恢复该地址）
    sessionStorage.setItem("dr_reader_return", location.href);
    location.href = "/index.html#docs";
    return;
  }
  const pagesData = await api.get(`/api/doc/${docId}/pages`).catch(() => null);
  if (!pagesData) { renderEmpty("文档不存在"); return; }
  docMeta = pagesData.doc;
  const mats = await findCompanyMaterials();
  renderDocList(mats);
  renderMeta(pagesData);
  renderSidePanels(pagesData);
  await loadPdf();
  bindToolbar(pagesData);
}

async function findCompanyMaterials() {
  if (!docMeta?.code) return [];
  try {
    return await api.get(`/api/company/${docMeta.code}/materials`);
  } catch { return []; }
}

function renderEmpty(msg, { showFetch = false } = {}) {
  // V2.2 修复：不再覆盖整个 .empty 节点（那会删掉 #rdFetch 按钮），
  // 消息写入独立 span，按钮常驻 DOM，按需显示。
  document.getElementById("pdfContainer").style.display = "none";
  const el = document.getElementById("rdEmpty");
  const msgEl = el.querySelector(".empty-msg");
  if (msgEl) msgEl.textContent = msg;
  const btn = el.querySelector("#rdFetch");
  if (btn) {
    btn.hidden = !showFetch;
    btn.disabled = false;
    btn.textContent = "获取 PDF（不消耗 AI 额度）";
    btn.onclick = fetchPdf;
  }
  el.style.display = "grid";
  icons();
}

// ---------- 左栏 ----------
function renderDocList(mats) {
  const box = document.getElementById("docList");
  box.innerHTML = (mats || []).map((m) => `
    <div class="sess ${m.doc_id === docId ? "on" : ""}" data-doc="${esc(m.doc_id)}" title="${esc(m.title)}">
      ${esc(m.title.slice(0, 26))}<div style="color:var(--text-3);font-size:.7rem">${esc(m.broker || m.platform || "")} ${fmtDate(m.pub_date)}</div>
    </div>`).join("") || emptyState("library", "empty");
  box.querySelectorAll("[data-doc]").forEach((el) =>
    el.addEventListener("click", () => { location.href = `/reader.html?doc=${encodeURIComponent(el.dataset.doc)}`; }));
}

function renderMeta(pagesData) {
  const d = docMeta;
  document.getElementById("rdTitle").textContent = d.title || d.id;
  const broker = d.source === "periodic_report"
    ? (d.broker || "公司披露")
    : (d.broker || "机构未识别");
  document.getElementById("rdMeta").innerHTML =
    `${esc(broker)} · ${esc(d.platform || "")} · ${fmtDate(d.pub_date)}${d.report_period ? " · 报告期 " + fmtDate(d.report_period) : ""}`;
  if (d.source_url) {
    const btn = document.getElementById("rdSrc");
    btn.hidden = false;
    btn.onclick = () => window.open(d.source_url, "_blank", "noopener");
  }
  document.getElementById("rdInfo").innerHTML = `
    <div><b>发布机构</b> ${esc(broker)}</div>
    <div><b>采集平台</b> ${esc(d.platform || "—")}</div>
    <div><b>发布日期</b> ${fmtDate(d.pub_date)}</div>
    ${d.report_period ? `<div><b>报告期</b> ${fmtDate(d.report_period)}</div>` : ""}
    <div><b>类型</b> ${esc(d.source || "")}</div>
    <div><b>总页数</b> <span class="mono">${totalPages || d.pages || "?"}</span></div>`;
}

async function renderSidePanels(pagesData) {
  // 摘要（取深读产物的 tone note 首条）
  try {
    const ov = await api.get(`/api/company/${docMeta.code}/overview`);
    // overview 不带 per-material summary，用 extraction 的 rating/target 展示
  } catch {}
  // 结构化抽取
  try {
    const det = await api.get(`/api/material/${docMeta.material_id || ""}`).catch(() => null);
    if (det && det.extraction?.length) {
      document.getElementById("rdSummarySec").hidden = false;
      document.getElementById("rdSummary").innerHTML = det.extraction
        .filter((e) => e.field === "summary").map((e) => renderMarkdown(e.value)).join("");
    }
  } catch {}
  const det = await api.get(`/api/material/${await materialIdOf(docId)}`).catch(() => null);
  const box = document.getElementById("rdExtract");
  if (det?.extraction?.length) {
    box.innerHTML = `<table class="data" style="font-size:.78rem"><tbody>
      ${det.extraction.filter((e) => e.value).slice(0, 14).map((e) => `
        <tr><td style="white-space:nowrap;color:var(--text-3)">${esc(e.field)}</td>
        <td>${esc(e.value)}${e.page ? ` <span class="cite-link" data-page="${e.page}">p.${e.page}</span>` : ""}</td></tr>`).join("")}
      </tbody></table>`;
  } else {
    box.innerHTML = emptyState("table-2", "empty");
  }
  // 承诺引用（本文档做出的承诺）
  try {
    const promises = await api.get(`/api/company/${docMeta.code}/promises`);
    const mine = promises.filter((p) => p.material_id === (det?.material?.id || ""));
    document.getElementById("rdPromises").innerHTML = mine.length ? mine.map((p) => `
      <div class="cite-quote" style="cursor:pointer" ${p.page ? `data-page="${p.page}"` : ""}>
        ${esc(p.content_zh.slice(0, 60))}${p.page ? ` <span class="cite-link">p.${p.page}</span>` : ""}
      </div>`).join("") : emptyState("shield-check", "empty");
  } catch {
    document.getElementById("rdPromises").innerHTML = emptyState("shield-check", "empty");
  }
  bindPageLinks(document.getElementById("readerRight"));
  // 文档问答（公司级 chat，前缀注明文档）
  bindReaderChat();
}

async function materialIdOf(docId) {
  const mats = await api.get(`/api/company/${docMeta.code}/materials`).catch(() => []);
  return (mats.find((m) => m.doc_id === docId) || {}).material_id || "";
}

function bindPageLinks(root) {
  root.querySelectorAll("[data-page]").forEach((el) =>
    el.addEventListener("click", () => jumpToPage(+el.dataset.page)));
}

// ---------- PDF ----------
async function loadPdf() {
  const container = document.getElementById("pdfContainer");
  container.innerHTML = '<div class="skeleton" style="height:70vh;margin:20px"></div>';
  try {
    const task = pdfjsLib.getDocument({
      url: `/api/doc/${docId}/pdf`,
      // 同源请求自动带认证 Cookie；禁用 Range 分段以防网关/代理下 206 行为异常
      disableRange: true, disableAutoFetch: false,
    });
    pdfDoc = await task.promise;
    totalPages = pdfDoc.numPages;
    document.getElementById("pgTotal").textContent = totalPages;
    container.innerHTML = "";
    buildPages();
    renderThumbs();
    if (targetPage) setTimeout(() => jumpToPage(targetPage), 400);
  } catch (err) {
    container.innerHTML = "";
    const em = String(err?.message || err || "");
    const en = String(err?.name || "");
    console.warn("[reader] PDF load failed:", en, em.slice(0, 120));
    // 404 家族：MissingPDFException / "Unexpected response" / 文本里的 404
    const is404 = en.includes("MissingPDF") || em.includes("404")
      || em.includes("missing on disk") || em.includes("not downloaded")
      || (err?.status === 404);
    if (is404) {
      const msg = em.includes("missing on disk")
        ? "PDF 缓存丢失（点下方按钮自动恢复）" : "PDF 未缓存（点下方按钮获取）";
      renderEmpty(msg, { showFetch: true });
    } else {
      renderEmpty("PDF 加载失败: " + (err.message || err));
    }
  }
}

async function fetchPdf() {
  const btn = document.getElementById("rdFetch");
  btn.disabled = true; btn.textContent = "获取中…";
  try {
    const r = await api.post(`/api/doc/${docId}/fetch`);
    toast(r.indexed ? "✓ PDF 已缓存并建全文索引" : "✓ PDF 已缓存");
    document.getElementById("rdEmpty").style.display = "none";
    document.getElementById("pdfContainer").style.display = "block";
    await loadPdf();
  } catch (err) {
    // 后端错误分类（auth_failed/upstream_error/network_error/corrupted）→ 对应提示
    const etype = err.errorType || "";
    const hint = {
      auth_failed: "上游需要授权（可能被限流），稍后重试",
      network_error: "网络异常，请重试",
      corrupted: "上游文件异常，重试或换一份材料",
      not_found: "文档不存在",
    }[etype] || "";
    toast("获取失败: " + (hint || err.message), "err");
    btn.disabled = false; btn.textContent = "重试获取 PDF";
  }
}

let buildScheduled = false;
function buildPages() {
  const container = document.getElementById("pdfContainer");
  pageOffsets = [];
  for (let i = 1; i <= totalPages; i++) {
    const wrap = document.createElement("div");
    wrap.className = "pdf-page-wrap";
    wrap.dataset.page = i;
    wrap.innerHTML = `<span class="page-badge mono">${i}</span>
      <canvas width="0" height="0" style="min-height:200px;background:#e8e8e8"></canvas>`;
    container.appendChild(wrap);
  }
  // 懒渲染：进入视口才渲染
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (e.isIntersecting) {
        renderPage(+e.target.dataset.page, e.target);
        updateCurPage(e.target);
      }
    }
  }, { root: document.getElementById("readerCenter"), rootMargin: "600px 0px" });
  container.querySelectorAll(".pdf-page-wrap").forEach((w) => io.observe(w));
  // 记录 offset 供跳页
  setTimeout(() => {
    container.querySelectorAll(".pdf-page-wrap").forEach((w) => pageOffsets[+w.dataset.page] = w.offsetTop);
  }, 300);
}

async function renderPage(pageNo, wrap) {
  if (rendered.has(pageNo) || !pdfDoc) return;
  rendered.add(pageNo);
  const canvas = wrap.querySelector("canvas");
  try {
    const page = await pdfDoc.getPage(pageNo);
    const center = document.getElementById("readerCenter");
    const s = scale || Math.min(1.5, Math.max(0.4, (center.clientWidth - 48) / page.getViewport({ scale: 1 }).width));
    const dpr = window.devicePixelRatio || 1;
    const viewport = page.getViewport({ scale: s * dpr });
    canvas.width = viewport.width;
    canvas.height = viewport.height;
    canvas.style.width = viewport.width / dpr + "px";
    canvas.style.height = viewport.height / dpr + "px";
    await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
  } catch (err) {
    wrap.querySelector("canvas").style.minHeight = "40px";
    wrap.insertAdjacentHTML("beforeend", `<div style="padding:8px;color:var(--text-3);font-size:.76rem">页面渲染失败</div>`);
  }
}

function rerenderAll() {
  rendered.clear();
  document.querySelectorAll(".pdf-page-wrap").forEach((w) => renderPage(+w.dataset.page, w));
}

function updateCurPage(wrap) {
  document.getElementById("pgCur").textContent = wrap.dataset.page;
  // 缩略图同步
  document.querySelectorAll(".thumb").forEach((t) => t.classList.toggle("on", +t.dataset.page === +wrap.dataset.page));
}

function jumpToPage(n) {
  if (!n || n < 1 || n > totalPages) return;
  const wrap = document.querySelector(`.pdf-page-wrap[data-page="${n}"]`);
  if (wrap) {
    wrap.scrollIntoView({ behavior: "smooth", block: "start" });
    wrap.classList.add("hit");
    setTimeout(() => wrap.classList.remove("hit"), 1600);
  }
}

function renderThumbs() {
  const box = document.getElementById("rdThumbs");
  box.innerHTML = "";
  for (let i = 1; i <= Math.min(totalPages, 60); i++) {
    const canvas = document.createElement("canvas");
    canvas.className = "thumb";
    canvas.dataset.page = i;
    box.appendChild(canvas);
    pdfDoc.getPage(i).then((page) => {
      const vp = page.getViewport({ scale: 0.22 });
      canvas.width = vp.width; canvas.height = vp.height;
      page.render({ canvasContext: canvas.getContext("2d"), viewport: vp });
    }).catch(() => {});
    canvas.addEventListener("click", () => jumpToPage(i));
  }
}

// ---------- 工具栏 ----------
function bindToolbar(pagesData) {
  const center = document.getElementById("readerCenter");
  document.getElementById("pgPrev").onclick = () => jumpToPage(+(document.getElementById("pgCur").textContent) - 1);
  document.getElementById("pgNext").onclick = () => jumpToPage(+(document.getElementById("pgCur").textContent) + 1);
  document.getElementById("pgJump").addEventListener("keydown", (e) => {
    if (e.key === "Enter") jumpToPage(+e.target.value);
  });
  document.getElementById("zoomIn").onclick = () => { scale = Math.min(3, (scale || 1) * 1.2); rerenderAll(); };
  document.getElementById("zoomOut").onclick = () => { scale = Math.max(0.3, (scale || 1) / 1.2); rerenderAll(); };
  document.getElementById("zoomFit").onclick = () => { scale = null; rerenderAll(); };
  document.getElementById("rdFull").onclick = () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else document.getElementById("readerShell").requestFullscreen?.();
  };
  document.getElementById("rdDownload").onclick = () =>
    downloadBlob(`/api/doc/${docId}/pdf`, `${(docMeta?.title || "report").slice(0, 50)}.pdf`);
  // 全文检索
  const doSearch = async () => {
    const q = document.getElementById("rdSearch").value.trim();
    const box = document.getElementById("rdResults");
    if (!q) { box.innerHTML = ""; return; }
    box.innerHTML = '<div class="skeleton" style="height:20px"></div>';
    const hits = await api.get(`/api/doc/${docId}/search?q=${encodeURIComponent(q)}`).catch(() => []);
    box.innerHTML = hits.length ? hits.map((h) => `
      <div class="sr-item" data-page="${h.page}">
        <span class="pg mono">p.${h.page}</span>${esc((h.snippet || "").replace(/【|】/g, ""))}
      </div>`).join("") : `<div style="color:var(--text-3);font-size:.78rem;padding:6px 2px">无命中</div>`;
    box.querySelectorAll("[data-page]").forEach((el) =>
      el.addEventListener("click", () => jumpToPage(+el.dataset.page)));
  };
  document.getElementById("rdSearchBtn").onclick = doSearch;
  document.getElementById("rdSearch").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });
  // 全文索引补建（存量文档一次性）
  if (pagesData.pages.length === 0 && docMeta.pages > 0) {
    document.getElementById("searchSec").insertAdjacentHTML("beforeend",
      `<button class="btn ghost sm" id="rdEnsure" style="margin-top:8px;width:100%">补建全文索引</button>`);
    document.getElementById("rdEnsure").onclick = async (e) => {
      e.target.disabled = true;
      try { const r = await api.post(`/api/doc/${docId}/ensure_pages`); toast(`✓ ${r.pages} 页已索引`); location.reload(); }
      catch (err) { toast(err.message, "err"); e.target.disabled = false; }
    };
  }
}

// ---------- 文档问答 ----------
function bindReaderChat() {
  // V2.2 修复：传 doc_id 限定当前文档范围 + session_id 连续会话。
  // 问"这份报告的核心结论"时 AI 只基于本文档回答，不再混入其他报告。
  const log = document.getElementById("rdChatLog");
  const input = document.getElementById("rdChatInput");
  const send = async () => {
    const q = input.value.trim();
    if (!q || chatState.busy) return;
    chatState.busy = true;
    chatState.messages.push({ role: "user", content: q });
    chatState.messages.push({ role: "assistant", content: "…", pending: true });
    paintChat();
    input.value = "";
    try {
      const data = await api.post(`/api/company/${docMeta.code}/chat`, {
        question: q,
        session_id: chatState.sessionId || null,
        doc_id: docId,
      });
      if (data.session_id) chatState.sessionId = data.session_id;
      chatState.messages.pop();
      chatState.messages.push({ role: "assistant", content: data.answer || "", citations: data.citations || [] });
    } catch (err) {
      chatState.messages.pop();
      chatState.messages.push({ role: "assistant", content: "失败: " + err.message });
    }
    chatState.busy = false;
    paintChat();
  };
  function paintChat() {
    log.innerHTML = chatState.messages.map((m) => {
      if (m.role === "user") return `<div class="msg-user" style="font-size:.82rem;padding:7px 10px">${esc(m.content)}</div>`;
      const prep = prepareCites(m.content, m.citations || [], (c, page) => {
        if (c.doc_id && c.doc_id !== docId) {
          location.href = `/reader.html?doc=${encodeURIComponent(c.doc_id)}${page ? "&page=" + page : ""}`;
        } else if (page) jumpToPage(page);
      });
      const citeNum = (m.citations || []).map((c, i) =>
        `<button class="cite-chip" data-mid="${esc(c.material_id)}" data-doc="${esc(c.doc_id || "")}" data-pages='${esc(JSON.stringify(c.pages || []))}'>${i + 1}</button>`).join("");
      return `<div class="msg-ai"><div class="body" style="font-size:.8rem;padding:9px 11px">${renderMarkdown(prep.md, prep.links)}${citeNum ? `<div class="chat-cites">${citeNum}</div>` : ""}</div></div>`;
    }).join("");
    log.querySelectorAll(".chat-cites .cite-chip").forEach((b) => {
      b.addEventListener("click", () => {
        const pages = JSON.parse(b.dataset.pages || "[]");
        if (b.dataset.doc && b.dataset.doc !== docId) {
          location.href = `/reader.html?doc=${encodeURIComponent(b.dataset.doc)}` + (pages[0] ? `&page=${pages[0]}` : "");
        } else if (pages[0]) jumpToPage(pages[0]);
      });
    });
    log.scrollTop = log.scrollHeight;
    icons(log);
  }
  document.getElementById("rdChatSend").onclick = send;
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") send(); });
}

boot();

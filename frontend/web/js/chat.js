// chat.js：可复用 AI 对话组件（公司研究 / 全局助手共用）。
// - marked + DOMPurify 渲染
// - 引用编号 [1] 嵌入正文，点击打开阅读器对应页或弹引用卡
// - citations/meta 不丢弃；刷新后从历史恢复
import { api } from "./api.js";
import { t } from "./i18n.js";
import { esc, icons, toast, fmtDate, modal } from "./ui.js";
import { renderMarkdown, bindCitations, prepareCites } from "./md.js";

/**
 * mountChat(el, opts)
 *  opts.code         公司代码（公司模式）
 *  opts.sessionId    初始会话 id（可空）
 *  opts.chips        预设问题数组
 *  opts.getStore     () => ({sessionId, messages}) 持久到页面级状态（切 Tab 不丢）
 *  opts.setStore     (s) => void
 *  opts.onNavigate   ({docId, page, materialId}) 引用跳转回调（缺省开阅读器）
 */
export function mountChat(el, opts = {}) {
  const st = opts.getStore() || { sessionId: null, messages: [] };
  let busy = false;
  let abort = null;

  el.innerHTML = `
    <div class="chips" id="chChips"></div>
    <div class="chat-log" id="chLog"></div>
    <div class="chat-input-row">
      <textarea id="chInput" rows="1" placeholder="${esc(t("chatPlaceholder"))}"></textarea>
      <button class="btn teal" id="chSend"><i data-lucide="send-horizontal"></i></button>
    </div>`;

  const log = el.querySelector("#chLog");
  const input = el.querySelector("#chInput");
  const sendBtn = el.querySelector("#chSend");
  const chips = el.querySelector("#chChips");

  function renderChips() {
    const list = opts.chips || [t("chip1"), t("chip2"), t("chip3")];
    chips.innerHTML = list.map((c) => `<button class="chip">${esc(c)}</button>`).join("");
    chips.querySelectorAll(".chip").forEach((b, i) => b.addEventListener("click", () => { input.value = list[i]; send(); }));
  }

  function citeLinksOf(citations) {
    // 引用编号（正文 [1]）→ citation 对象 + 点击行为
    const links = {};
    (citations || []).forEach((c, i) => {
      const n = String(i + 1);
      links[n] = {
        title: `${c.title}${c.broker ? " · " + c.broker : ""}`,
        onClick: () => {
          const page = c.pages && c.pages.length ? c.pages[0] : null;
          if (opts.onNavigate) opts.onNavigate({ materialId: c.material_id, docId: c.doc_id, page, citation: c });
          else {
            const url = `/reader.html?doc=${encodeURIComponent(c.doc_id || "")}` + (page ? `&page=${page}` : "");
            window.open(url, "_blank");
          }
        },
      };
    });
    return links;
  }

  function renderMsg(m) {
    if (m.role === "user") {
      return `<div class="msg-user">${esc(m.content)}</div>`;
    }
    const onPage = (c, page) => {
      if (opts.onNavigate) opts.onNavigate({ materialId: c.material_id, docId: c.doc_id, page, citation: c });
      else window.open(`/reader.html?doc=${encodeURIComponent(c.doc_id || "")}${page ? "&page=" + page : ""}`, "_blank");
    };
    const prep = prepareCites(m.content, m.citations, onPage);
    const citeNum = (citations) => (citations || []).map((c, i) =>
      `<button class="cite-chip" data-mid="${esc(c.material_id)}" data-doc="${esc(c.doc_id || "")}" data-pages='${esc(JSON.stringify(c.pages || []))}'>
        <i data-lucide="file-text"></i>${i + 1}</button>`).join("");
    const meta = m.meta
      ? `<span class="tag ${m.meta.mode === "llm" ? "ok" : ""}">${m.meta.mode === "llm" ? "LLM" : "Rule"}</span>
         ${m.meta.tokens ? `<span class="mono" style="font-size:.72rem;color:var(--text-3)">${m.meta.tokens} tok</span>` : ""}
         ${m.meta.note ? `<span style="font-size:.72rem;color:var(--warn)">${esc(m.meta.note)}</span>` : ""}`
      : "";
    const unsourced = m.unsourced
      ? `<div class="tag bad" style="margin-top:8px;display:inline-flex">${esc(t("unsourced"))}</div>` : "";
    return `<div class="msg-ai">
      <div class="who"><i data-lucide="sparkles"></i>${meta}
        <span style="margin-left:auto;display:flex;gap:4px">
          <button class="icon-btn" data-act="copy" style="padding:3px 7px" title="${esc(t("copy"))}"><i data-lucide="copy"></i></button>
          <button class="icon-btn" data-act="regen" style="padding:3px 7px" title="${esc(t("regen"))}"><i data-lucide="refresh-cw"></i></button>
        </span></div>
      <div class="body">${renderMarkdown(prep.md, prep.links)}${unsourced}
        ${(m.citations || []).length ? `<div class="chat-cites">${citeNum(m.citations)}</div>` : ""}</div>
    </div>`;
  }

  function paint() {
    if (!st.messages.length) {
      log.innerHTML = `<div class="empty" style="padding:22px"><i data-lucide="sparkles"></i><div>${esc(t("chatIntro"))}</div></div>`;
    } else {
      log.innerHTML = st.messages.map(renderMsg).join("");
      // 结构化引用 chip 点击（底部列表）
      log.querySelectorAll(".chat-cites .cite-chip").forEach((b) => {
        b.addEventListener("click", () => {
          const pages = JSON.parse(b.dataset.pages || "[]");
          const doc = b.dataset.doc;
          if (opts.onNavigate) opts.onNavigate({ materialId: b.dataset.mid, docId: doc, page: pages[0] || null });
          else window.open(`/reader.html?doc=${encodeURIComponent(doc)}${pages[0] ? "&page=" + pages[0] : ""}`, "_blank");
        });
      });
      // 工具按钮
      log.querySelectorAll('[data-act="copy"]').forEach((b) => {
        b.addEventListener("click", () => {
          const idx = [...log.querySelectorAll('[data-act="copy"]')].indexOf(b);
          const m = st.messages.filter((x) => x.role === "assistant")[idx];
          if (m) { navigator.clipboard.writeText(m.content).then(() => toast(t("copied"))); }
        });
      });
      log.querySelectorAll('[data-act="regen"]').forEach((b) => {
        b.addEventListener("click", () => {
          const aiMsgs = [...log.querySelectorAll('[data-act="regen"]')];
          const idx = aiMsgs.indexOf(b);
          // 找到该 AI 回复前面的用户问题
          const q = st.messages.filter((x) => x.role === "user")[idx];
          if (q && !busy) { st.messages = st.messages.slice(0, st.messages.indexOf(q)); save(); send(q.content, true); }
        });
      });
      bindCitations(log, st.messages.reduce((acc, m) => Object.assign(acc, citeLinksOf(m.citations)), {}));
    }
    icons(log);
    log.scrollTop = log.scrollHeight;
  }

  function save() { if (opts.setStore) opts.setStore(st); }

  function autoGrow() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
  }
  input.addEventListener("input", autoGrow);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  sendBtn.addEventListener("click", () => send());

  async function send(presetQuestion = null, isRegen = false) {
    const q = (presetQuestion ?? input.value).trim();
    if (!q || busy) return;
    busy = true;
    input.value = ""; autoGrow();
    st.messages.push({ role: "user", content: q });
    const pending = { role: "assistant", content: t("thinking"), meta: null, citations: [], pending: true };
    st.messages.push(pending);
    paint();
    try {
      let data;
      if (opts.code) {
        data = await api.post(`/api/company/${opts.code}/chat`, { question: q, session_id: st.sessionId });
      } else {
        data = await api.post("/api/chat/global", { question: q });
      }
      st.messages.pop();
      if (data.type === "research") {
        st.messages.push({
          role: "assistant",
          content: `**${data.company.name}**（${data.query}）尚未收录。请点右上角「${t("newResearch")}」开始研究，或 [点击这里](#/companies) 进入公司列表。`,
          citations: [],
        });
      } else if (data.type === "none") {
        st.messages.push({
          role: "assistant",
          content: t("chatNoCompany") + (data.companies || []).map((c) => `\n- ${c.name} (${c.code})`).join(""),
          citations: [],
        });
      } else {
        const hasNum = /\d/.test(data.answer || "");
        const citations = data.citations || data.sources || [];
        st.messages.push({
          role: "assistant", content: data.answer || "", meta: data.meta || {},
          citations,
          company: data.company, unsourced: hasNum && !citations.length,
        });
        if (data.session_id) { st.sessionId = data.session_id; }
        if (data.ambiguous && data.ambiguous.length) {
          toast("ambiguous: " + data.ambiguous.join(", "), "warn");
        }
      }
    } catch (err) {
      st.messages.pop();
      st.messages.push({ role: "assistant", content: `**${t("loadFail")}**: ${err.message}`, citations: [], meta: null });
    } finally {
      busy = false;
      save();
      paint();
    }
  }

  async function restoreHistory() {
    // 服务端会话恢复（刷新后引用仍可用）：历史消息无 citations，
    // 客户端从正文里的 m_ 引用 + 公司材料清单重建（页码来自原文标注，
    // 阅读器打开即为真相；重建引用标注 rebuilt 以示区别）。
    if (!opts.code || st.messages.length) return;
    try {
      const h = await api.get(`/api/company/${opts.code}/chat/history`);
      if (h.session_id && (h.messages || []).length) {
        st.sessionId = h.session_id;
        let mats = [];
        try {
          mats = await api.get(`/api/company/${opts.code}/materials`);
        } catch { /* 引用重建失败时历史消息保留原文 */ }
        const byMid = {};
        for (const m of mats) byMid[m.material_id] = m;
        st.messages = h.messages.map((m) => {
          if (m.role !== "assistant") {
            return { role: "user", content: m.content };
          }
          const citations = [];
          const seen = new Set();
          for (const match of (m.content || "").matchAll(/\[?(m_[A-Za-z0-9_]+)(?:[^\]\n]{0,40}?第\s*(\d{1,4})\s*页)?\]?/g)) {
            const midRaw = match[1];
            const mid = (midRaw.match(/^p_(m_[A-Za-z0-9]+)_\d+$/) || [])[1] || midRaw;
            const info = byMid[mid];
            if (!info || seen.has(mid)) continue;
            seen.add(mid);
            const pages = match[2] ? [Math.min(+match[2], info.pages || 9999)] : [];
            citations.push({
              material_id: mid, doc_id: info.doc_id, title: info.title,
              broker: info.broker, pub_date: info.pub_date, pages,
              rebuilt: true,
            });
          }
          return {
            role: "assistant", content: m.content,
            meta: m.meta ? { mode: m.meta.mode, tokens: m.meta.tokens } : null,
            citations,
          };
        });
        paint();
      }
    } catch { /* 无历史 */ }
  }

  renderChips();
  paint();
  restoreHistory();

  return {
    destroy() { busy = false; },
    ask(q) { input.value = q; send(); },
  };
}

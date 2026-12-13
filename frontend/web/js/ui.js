// ui.js：DOM/图标/Toast/骨架/弹窗/通用格式化。
import { t } from "./i18n.js";

export function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

export function icons(root = document) {
  if (window.lucide) window.lucide.createIcons({ attrs: { class: "lucide" } });
}

export function toast(msg, kind = "") {
  let box = document.getElementById("toasts");
  if (!box) {  // 阅读器等独立页面可能没有预置容器
    box = document.createElement("div");
    box.id = "toasts";
    document.body.appendChild(box);
  }
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

export function skeletonCards(n = 3, h = "sk-card") {
  return Array.from({ length: n }, () => `<div class="skeleton ${h}"></div>`).join("");
}

export function emptyState(icon = "inbox", msgKey = "empty") {
  return `<div class="empty"><i data-lucide="${icon}"></i><div>${esc(t(msgKey))}</div></div>`;
}

export function errorState(err, onRetry) {
  const wrap = document.createElement("div");
  wrap.className = "empty";
  wrap.innerHTML = `<i data-lucide="cloud-off"></i><div>${esc(t("loadFail"))}: ${esc(err.message || err)}</div>
    <button class="btn ghost sm" style="margin-top:10px">${esc(t("retry"))}</button>`;
  wrap.querySelector("button").onclick = onRetry;
  icons(wrap);
  return wrap;
}

// 局部加载辅助：容器内先渲染骨架，失败只影响该容器
export async function loadInto(el, fn, fallbackKey = "empty") {
  el.innerHTML = skeletonCards(2);
  try {
    const data = await fn();
    return data;
  } catch (err) {
    el.innerHTML = "";
    el.appendChild(errorState(err, () => loadInto(el, fn, fallbackKey)));
    return null;
  }
}

export function fmtDate(s) {
  if (!s) return "—";
  return String(s).slice(0, 10);
}

export function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || v === "" || Number.isNaN(+v)) return "—";
  const n = +v;
  const abs = Math.abs(n);
  if (abs >= 1e8) return (n / 1e8).toFixed(2) + " 亿";
  if (abs >= 1e4) return (n / 1e4).toFixed(2) + " 万";
  return n.toLocaleString(undefined, { maximumFractionDigits: digits });
}

export function fmtPct(v) {
  if (v === null || v === undefined) return "—";
  return Math.round(v) + "%";
}

export function scoreClass(v) {
  if (v === null || v === undefined) return "";
  return v >= 70 ? "ok" : v >= 40 ? "warn" : "bad";
}

export function statusTag(status) {
  const cls = { fulfilled: "ok", partial: "warn", unfulfilled: "bad", pending: "" }[status] || "";
  return `<span class="tag ${cls}">${esc(t("st_" + status) || status)}</span>`;
}

export function modal(title, bodyHTML, onOpen) {
  const root = document.getElementById("modalRoot");
  const mask = document.createElement("div");
  mask.style.cssText = "position:fixed;inset:0;background:rgba(10,20,30,.45);z-index:150;display:grid;place-items:center;";
  mask.innerHTML = `<div class="card" style="width:min(760px,92vw);max-height:86vh;display:flex;flex-direction:column">
    <div class="card-h"><h3>${esc(title)}</h3><div class="spacer"><button class="icon-btn" data-close><i data-lucide="x"></i></button></div></div>
    <div class="card-b" style="overflow:auto">${bodyHTML}</div></div>`;
  const close = () => mask.remove();
  mask.addEventListener("click", (e) => { if (e.target === mask || e.target.closest("[data-close]")) close(); });
  root.appendChild(mask);
  icons(mask);
  if (onOpen) onOpen(mask, close);
  return close;
}

// 下载文件（带认证的 blob 下载）
export async function downloadBlob(url, filename) {
  const token = localStorage.getItem("dr_token");
  const resp = await fetch(url, { headers: token ? { Authorization: "Bearer " + token } : {} });
  if (!resp.ok) throw new Error("download failed: " + resp.status);
  const blob = await resp.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}

export function openReader(docId, page = null) {
  const url = `/reader.html?doc=${encodeURIComponent(docId)}` + (page ? `&page=${page}` : "");
  window.open(url, "_blank");
}

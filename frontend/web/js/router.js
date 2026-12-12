// router.js：hash 路由。#/route/params；支持浏览器前进后退与刷新恢复。
import { t, applyStaticI18n } from "./i18n.js";
import { esc, icons } from "./ui.js";

const routes = [];
let _current = { token: 0, cleanup: null };

export function register(pattern, handler) {
  // pattern 形如 "/", "/companies", "/company/:code/:tab"
  routes.push({ parts: pattern.split("/").filter(Boolean), handler, pattern });
}

export function navigate(hash) { location.hash = hash; }

function match(path) {
  const parts = path.split("/").filter(Boolean);
  for (const r of routes) {
    if (r.parts.length !== parts.length) continue;
    const params = {};
    let ok = true;
    for (let i = 0; i < parts.length; i++) {
      if (r.parts[i].startsWith(":")) params[r.parts[i].slice(1)] = decodeURIComponent(parts[i]);
      else if (r.parts[i] !== parts[i]) { ok = false; break; }
    }
    if (ok) return { handler: r.handler, params, pattern: r.pattern };
  }
  return null;
}

export async function render() {
  const path = (location.hash || "#/").slice(1) || "/";
  const m = match(path);
  // 卸载上一页（清理轮询/请求）
  if (_current.cleanup) { try { _current.cleanup(); } catch {} }
  _current = { token: ++_current.token, cleanup: null };
  const view = document.getElementById("view");
  disposeCharts();
  view.innerHTML = "";
  window.scrollTo(0, 0);
  setActiveNav(m ? m.pattern : "/");
  if (!m) {
    view.innerHTML = `<div class="empty"><i data-lucide="compass"></i><div>404</div></div>`;
    icons();
    return;
  }
  const ctx = {
    params: m.params,
    setCleanup(fn) { _current.cleanup = fn; },
    alive() { return _current.token; }, // 页面可用性 token（竞态防护）
    setCrumb(items) {
      const crumb = document.getElementById("crumb");
      crumb.innerHTML = items.map((x, i) =>
        i < items.length - 1 ? `<span style="cursor:pointer" data-nav="${esc(x.hash || "")}">${esc(x.label)}</span>` : `<b>${esc(x.label)}</b>`
      ).join('<i data-lucide="chevron-right" style="width:12px;height:12px"></i>');
      crumb.querySelectorAll("[data-nav]").forEach((el) =>
        el.addEventListener("click", () => { if (el.dataset.nav) navigate(el.dataset.nav); }));
      icons(crumb);
    },
  };
  try {
    await m.handler(view, ctx);
  } catch (err) {
    view.innerHTML = `<div class="empty"><i data-lucide="cloud-off"></i><div>${esc(t("loadFail"))}: ${esc(err.message || err)}</div></div>`;
  }
  icons();
  applyStaticI18n(view);
}

function setActiveNav(pattern) {
  document.querySelectorAll("#mainNav .nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.route === pattern);
  });
}

function disposeCharts() { import("./charts.js").then((m) => m.disposeAll()); }

export function init() {
  window.addEventListener("hashchange", render);
  render();
}

// main.js：启动引导 —— 登录检查、导航、路由注册、全局搜索、主题/语言。
import { api, login, logout, onUnauthorized } from "./api.js";
import { t, getLang, setLang, applyStaticI18n } from "./i18n.js";
import { esc, icons, toast, fmtDate } from "./ui.js";
import { initTheme, initFontSize, applyTheme, store } from "./store.js";
import { init, navigate, render } from "./router.js";
import { renderOverview } from "./pages/overview.js";
import { renderCompanies } from "./pages/companies.js";
import { renderCompany } from "./pages/company.js";
import { renderDocs, renderPromises, renderAssistant, renderTasks, renderSettings } from "./pages/misc.js";

initTheme();
initFontSize();

const NAV = [
  ["/", "nav_overview", "layout-dashboard"],
  ["/companies", "nav_companies", "building-2"],
  ["/docs", "nav_docs", "folder-open"],
  ["/promises", "nav_promises", "shield-check"],
  ["/assistant", "nav_assistant", "sparkles"],
  ["/tasks", "nav_tasks", "list-checks"],
  ["/settings", "nav_settings", "settings"],
];

function buildNav() {
  const nav = document.getElementById("mainNav");
  nav.innerHTML = NAV.map(([route, key, icon]) =>
    `<button class="nav-item" data-route="${route}"><i data-lucide="${icon}"></i><span class="nav-label">${esc(t(key))}</span></button>`).join("");
  nav.querySelectorAll(".nav-item").forEach((b) =>
    b.addEventListener("click", () => {
      navigate("#" + b.dataset.route);
      document.getElementById("appShell").classList.remove("sidebar-open");
    }));
  icons(nav);
}

function showLogin() {
  document.getElementById("loginMask").hidden = false;
  document.getElementById("appShell").hidden = true;
}

function showApp() {
  document.getElementById("loginMask").hidden = true;
  document.getElementById("appShell").hidden = false;
  buildNav();
  if (!location.hash) location.hash = "#/";
  init();
}

// 登录检查：真实校验（/api/auth/check 会验服务端会话有效性）
async function boot() {
  applyStaticI18n(document);
  bindChrome();
  try {
    await api.get("/api/auth/check");
    showApp();
  } catch {
    showLogin();
  }
}

onUnauthorized(() => showLogin());

// 登录 / 注册双模式（注册成功后直接进入工作台）
let regMode = false;
const loginErrEl = document.getElementById("loginErr");

function setRegMode(on) {
  regMode = on;
  document.getElementById("loginPass2").hidden = !on;
  document.getElementById("loginSubmitBtn").textContent = on ? "注 册" : "登 录";
  document.getElementById("regToggle").textContent =
    on ? "已有账号？返回登录" : "没有账号？注册新账号";
  loginErrEl.textContent = "";
}
document.getElementById("regToggle").addEventListener("click", (e) => {
  e.preventDefault();
  setRegMode(!regMode);
});
// Landing 页的"注册"入口带 ?mode=register 直接进注册模式
if (new URLSearchParams(location.search).get("mode") === "register") setRegMode(true);

document.getElementById("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  loginErrEl.textContent = "";
  const user = document.getElementById("loginUser").value.trim();
  const pass = document.getElementById("loginPass").value;
  try {
    if (regMode) {
      const pass2 = document.getElementById("loginPass2").value;
      if (pass !== pass2) {
        loginErrEl.textContent = "两次输入的密码不一致";
        return;
      }
      await api.post("/api/auth/register", { user, pass });
      toast("注册成功，已自动登录");
    }
    await login(user, pass);
    showApp();
    // V2.2：登录失效前的页面（如阅读器具体文档+页码）恢复
    const ret = sessionStorage.getItem("dr_reader_return");
    if (ret) { sessionStorage.removeItem("dr_reader_return"); location.href = ret; return; }
  } catch (ex) {
    loginErrEl.textContent = ex.message || t("loginErr");
  }
});

function bindChrome() {
  // 主题/语言/字号/收起
  document.getElementById("themeBtn").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    location.reload(); // 图表配色随主题重建
  });
  document.getElementById("langBtn").addEventListener("click", () => {
    const order = ["zh", "zh-TW", "en"];
    const next = order[(order.indexOf(getLang()) + 1) % 3];
    setLang(next);
    document.getElementById("langLabel").textContent =
      next === "zh" ? "中文" : next === "zh-TW" ? "繁體" : "EN";
    buildNav();
    applyStaticI18n(document);
    render(); // 重绘当前页文案
  });
  document.getElementById("langLabel").textContent =
    getLang() === "zh" ? "中文" : getLang() === "zh-TW" ? "繁體" : "EN";
  const fsOrder = ["s", "m", "l"];
  document.getElementById("fsBtn").addEventListener("click", () => {
    const cur = document.documentElement.dataset.fs || "m";
    const next = fsOrder[(fsOrder.indexOf(cur) + 1) % 3];
    document.documentElement.dataset.fs = next;
    localStorage.setItem("dr_fs", next);
  });
  document.getElementById("collapseBtn").addEventListener("click", () => {
    document.getElementById("appShell").classList.toggle("collapsed");
    window.dispatchEvent(new Event("resize"));
  });
  document.getElementById("logoutBtn").addEventListener("click", () => { logout(); showLogin(); });
  document.getElementById("newResearchBtn").addEventListener("click", () => {
    import("./pages/companies.js").then((m) => m.newResearchDialog(() => render()));
  });
  // 移动端导航
  const mob = document.getElementById("mobileNav");
  if (window.innerWidth <= 860) {
    mob.style.display = "inline-flex";
    mob.addEventListener("click", () => document.getElementById("appShell").classList.toggle("sidebar-open"));
  }
  // 全局搜索
  const input = document.getElementById("globalSearchInput");
  const box = document.getElementById("gsResults");
  let timer;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const q = input.value.trim();
      if (q.length < 1) { box.classList.remove("open"); return; }
      try {
        const r = await api.get(`/api/global_search?q=${encodeURIComponent(q)}`);
        const html = [
          ...(r.companies || []).map((c) => `<div class="gs-item" data-nav="#/company/${esc(c.code)}/overview"><i data-lucide="building-2"></i>${esc(c.name_zh)} <span class="mono">${esc(c.code)}</span><span class="k">${esc(c.sector_zh || "")}</span></div>`),
          ...(r.documents || []).map((d) => `<div class="gs-item" data-doc="${esc(d.doc_id)}"><i data-lucide="file-text"></i>${esc(d.title)}<span class="k">${esc(d.broker || d.platform || "")} ${esc(d.pub_date || "")}</span></div>`),
          ...(r.promises || []).map((p) => `<div class="gs-item" data-nav="#/company/${esc(p.code)}/promises"><i data-lucide="shield-check"></i>${esc(p.content_zh.slice(0, 40))}<span class="k">${esc(p.status)}</span></div>`),
        ].join("");
        box.innerHTML = html || `<div class="gs-item" style="color:var(--text-3)">—</div>`;
        box.classList.add("open");
        icons(box);
        box.querySelectorAll("[data-nav]").forEach((el) =>
          el.addEventListener("click", () => { navigate(el.dataset.nav); box.classList.remove("open"); input.value = ""; }));
        box.querySelectorAll("[data-doc]").forEach((el) =>
          el.addEventListener("click", () => { window.open(`/reader.html?doc=${encodeURIComponent(el.dataset.doc)}`, "_blank"); box.classList.remove("open"); input.value = ""; }));
      } catch { box.classList.remove("open"); }
    }, 300);
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".gsearch")) box.classList.remove("open");
  });
}

// 路由注册
import("./router.js").then(({ register }) => {
  register("/", renderOverview);
  register("/companies", renderCompanies);
  register("/company/:code/:tab", renderCompany);
  register("/company/:code", (view, ctx) => { ctx.params.tab = "overview"; return renderCompany(view, ctx); });
  register("/docs", renderDocs);
  register("/promises", renderPromises);
  register("/assistant", renderAssistant);
  register("/tasks", renderTasks);
  register("/settings", renderSettings);
  boot();
});

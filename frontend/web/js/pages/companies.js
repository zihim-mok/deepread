// pages/companies.js：公司列表 —— 搜索、筛选、排序、收藏、快速进入研究。
import { api } from "../api.js";
import { t } from "../i18n.js";
import { esc, icons, fmtDate, fmtPct, emptyState, toast, scoreClass } from "../ui.js";
import { store, toggleFav } from "../store.js";
import { navigate } from "../router.js";

export async function renderCompanies(view, ctx) {
  ctx.setCrumb([{ label: t("nav_companies"), hash: "#/companies" }]);
  let companies = store.companiesCache;
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("nav_companies"))}</h1>
      <span class="sub">${companies ? companies.length + " " + esc(t("kCompanies")) : ""}</span></div>
    <div class="card" style="margin-bottom:14px">
      <div class="card-b" style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;padding:12px 16px">
        <input id="coFilter" placeholder="${esc(t("searchListPh"))}" style="flex:1;min-width:200px;padding:8px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
        <select id="coSort" style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
          <option value="code">${esc(t("sortByName"))}</option>
          <option value="ful">${esc(t("sortByFul"))}</option>
          <option value="recent">${esc(t("sortByRecent"))}</option>
        </select>
        <label style="display:flex;gap:6px;align-items:center;font-size:.85rem;color:var(--text-2);cursor:pointer">
          <input type="checkbox" id="coFav" style="accent-color:var(--teal)"> ${esc(t("onlyFav"))}
        </label>
        <button class="btn teal sm" id="coResearch"><i data-lucide="search"></i>${esc(t("newResearch"))}</button>
      </div>
    </div>
    <div id="coTable">${skeleton()}</div>`;

  document.getElementById("coResearch").onclick = () => newResearchDialog();
  ["input", "change"].forEach((ev) => {
    document.getElementById("coFilter").addEventListener(ev, () => paint());
    document.getElementById("coSort").addEventListener(ev, () => paint());
    document.getElementById("coFav").addEventListener(ev, () => paint());
  });

  function skeleton() {
    return `<div class="card"><div class="card-b">${Array(4).fill('<div class="skeleton" style="height:38px;margin-bottom:8px"></div>').join("")}</div></div>`;
  }

  function paint() {
    const q = (document.getElementById("coFilter").value || "").toLowerCase();
    const sort = document.getElementById("coSort").value;
    const favOnly = document.getElementById("coFav").checked;
    let rows = companies.slice();
    if (q) rows = rows.filter((c) =>
      (c.name_zh || "").toLowerCase().includes(q) || c.code.includes(q) ||
      (c.sector_zh || "").toLowerCase().includes(q));
    if (favOnly) rows = rows.filter((c) => store.favorites.includes(c.code));
    if (sort === "ful") rows.sort((a, b) => (b.fulfilled_rate ?? -1) - (a.fulfilled_rate ?? -1));
    else if (sort === "recent") rows.sort((a, b) => (b.last_processed || "") < (a.last_processed || "") ? -1 : 1);
    else rows.sort((a, b) => a.code.localeCompare(b.code));

    const box = document.getElementById("coTable");
    if (!rows.length) {
      box.innerHTML = `<div class="card">${emptyState("building-2", q || favOnly ? "empty" : "noFeed")}</div>`;
      icons();
      return;
    }
    box.innerHTML = `<div class="card"><div class="table-wrap"><table class="data">
      <thead><tr>
        <th style="width:34px"></th><th>${esc(t("colCode"))}</th><th>${esc(t("colName"))}</th>
        <th>${esc(t("colSector"))}</th><th class="num">${esc(t("colMaterials"))}</th>
        <th class="num">${esc(t("colPromises"))}</th><th class="num">${esc(t("colFul"))}</th>
        <th class="num">${esc(t("colAudit"))}</th><th class="num">${esc(t("colTone"))}</th>
        <th>${esc(t("colLast"))}</th><th></th>
      </tr></thead>
      <tbody>${rows.map((c) => companyRow(c)).join("")}</tbody></table></div></div>`;
    icons();
    box.querySelectorAll("tr.clickable").forEach((tr) => {
      tr.addEventListener("click", (e) => {
        if (e.target.closest(".fav") || e.target.closest("button")) return;
        navigate(`#/company/${tr.dataset.code}/overview`);
      });
    });
    box.querySelectorAll(".fav").forEach((el) => {
      el.addEventListener("click", () => {
        const on = toggleFav(el.dataset.code);
        el.classList.toggle("on", on);
        el.innerHTML = `<i data-lucide="star"></i>`;
        icons();
      });
    });
  }

  function companyRow(c) {
    const fav = store.favorites.includes(c.code);
    const tone = c.latest_tone;
    return `<tr class="clickable" data-code="${esc(c.code)}">
      <td><span class="fav ${fav ? "on" : ""}" data-code="${esc(c.code)}"><i data-lucide="star" style="${fav ? "fill:var(--gold)" : ""}"></i></span></td>
      <td class="mono">${esc(c.code)}</td>
      <td><b>${esc(c.name_zh)}</b></td>
      <td>${esc(c.sector_zh || "—")}</td>
      <td class="num">${c.materials_count}</td>
      <td class="num">${c.promises_count || 0}${c.promise_broken ? ` <span class="tag bad" title="再度违背">−${c.promise_broken}</span>` : ""}</td>
      <td class="num">${c.fulfilled_rate === null ? "—" : `<span class="tag ${scoreClass(c.fulfilled_rate)}">${c.fulfilled_rate}%</span>`}</td>
      <td class="num">${c.audit_rate === null ? "—" : c.audit_rate + "%"}</td>
      <td class="num" style="color:${tone > 20 ? "var(--up)" : tone < -20 ? "var(--down)" : "inherit"}">${tone === null ? "—" : (tone > 0 ? "+" : "") + tone}</td>
      <td style="color:var(--text-3)">${fmtDate(c.last_processed)}</td>
      <td><button class="btn ghost sm">${esc(t("readBtn"))} →</button></td>
    </tr>`;
  }

  try {
    companies = await api.get("/api/companies");
    store.companiesCache = companies;
    store.companiesCacheAt = Date.now();
  } catch (err) {
    if (!companies) {
      document.getElementById("coTable").innerHTML = `<div class="card">${emptyState("cloud-off", "empty")}</div>`;
      icons();
      return;
    }
  }
  paint();
}

// 新建研究弹窗：输入名称/代码 → 后台任务（V2.2 三种研究模式）
export function newResearchDialog(onDone) {
  import("../ui.js").then(({ modal }) => {
    modal(t("newResearch"), `
      <div style="display:flex;gap:10px;margin-bottom:12px">
        <input id="nrQuery" placeholder="${esc(t("searchPh"))}" style="flex:1;padding:9px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
      </div>
      <div style="display:flex;gap:10px;margin-bottom:12px">
        <select id="nrMode" style="flex:1;padding:9px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
          <option value="quick">快速研究 · 约12份 · 近1年</option>
          <option value="standard" selected>标准研究 · 约35份 · 近3年</option>
          <option value="deep">深度研究 · 约70份 · 近5年</option>
          <option value="custom">自定义…</option>
        </select>
      </div>
      <div id="nrCustom" hidden style="display:flex;gap:10px;margin-bottom:12px">
        <label style="font-size:.8rem;color:var(--text-3);align-self:center">年限</label>
        <input id="nrYears" type="number" min="1" max="5" value="3" style="width:64px;padding:8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
        <label style="font-size:.8rem;color:var(--text-3);align-self:center">深读预算</label>
        <input id="nrDeepread" type="number" min="0" max="8" value="5" style="width:64px;padding:8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
      </div>
      <div id="nrSug" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px"></div>
      <div id="nrLog" class="mono" style="font-size:.78rem;max-height:220px;overflow:auto;background:var(--surface-2);border-radius:8px;padding:10px;display:none"></div>
      <div style="display:flex;gap:10px;margin-top:14px">
        <button class="btn teal" id="nrGo">${esc(t("newResearch"))}</button>
        <span id="nrHint" style="color:var(--text-3);font-size:.8rem;align-self:center"></span>
      </div>`, (mask, close) => {
      const input = mask.querySelector("#nrQuery");
      const sug = mask.querySelector("#nrSug");
      const modeSel = mask.querySelector("#nrMode");
      modeSel.addEventListener("change", () =>
        mask.querySelector("#nrCustom").hidden = modeSel.value !== "custom");
      input.focus();
      // 输入联想（东财 suggest）
      let sugTimer;
      input.addEventListener("input", () => {
        clearTimeout(sugTimer);
        sugTimer = setTimeout(async () => {
          const q = input.value.trim();
          if (q.length < 2) { sug.innerHTML = ""; return; }
          try {
            const list = await api.get(`/api/search?q=${encodeURIComponent(q)}`);
            sug.innerHTML = (list || []).slice(0, 6).map((s) =>
              `<button class="chip" data-code="${esc(s.code || s)}">${esc(s.name || s)} <span class="mono">${esc(s.code || "")}</span></button>`).join("");
            sug.querySelectorAll("[data-code]").forEach((b) =>
              b.addEventListener("click", () => { input.value = b.dataset.code; sug.innerHTML = ""; }));
          } catch { /* 联想失败静默 */ }
        }, 350);
      });
      mask.querySelector("#nrGo").onclick = async () => {
        const q = input.value.trim();
        if (!q) return;
        const go = mask.querySelector("#nrGo");
        go.disabled = true;
        mask.querySelector("#nrHint").textContent = t("loading");
        const mode = modeSel.value;
        const payload = { query: q };
        if (mode === "custom") {
          payload.mode = "standard";
          payload.years = +mask.querySelector("#nrYears").value || 3;
          payload.deepread = +mask.querySelector("#nrDeepread").value;
        } else {
          payload.mode = mode;
        }
        try {
          const { job_id } = await api.post("/api/collect", payload);
          const log = mask.querySelector("#nrLog");
          log.style.display = "block";
          const stop = poll(job_id, log, mask.querySelector("#nrHint"), () => {
            go.disabled = false;
            close();
            store.companiesCache = null;
            if (onDone) onDone();
            navigate("#/companies");
          });
          // 弹窗关闭时停止轮询
          const obs = new MutationObserver(() => {
            if (!document.body.contains(mask)) { stop(); obs.disconnect(); }
          });
          obs.observe(document.body, { childList: true, subtree: true });
        } catch (err) {
          mask.querySelector("#nrHint").textContent = err.message;
          go.disabled = false;
        }
      };
      async function poll(jobId, log, hint, done) {
        const timer = setInterval(async () => {
          if (!document.body.contains(mask)) { clearInterval(timer); return; }
          try {
            const job = await api.get(`/api/job/${jobId}`);
            log.innerHTML = job.logs.map((l) =>
              `<div style="color:${l.cls === "err" ? "var(--bad)" : l.cls === "ok" ? "var(--ok)" : "inherit"}">${esc(l.line)}</div>`).join("");
            log.scrollTop = log.scrollHeight;
            hint.textContent = job.done ? "" : t("loading");
            if (job.done) {
              clearInterval(timer);
              if (job.error) { hint.textContent = job.error; go.disabled = false; }
              else { toast("✓ " + t("doneTag")); done(); }
            }
          } catch { /* keep polling */ }
        }, 1800);
        return () => clearInterval(timer);
      }
    });
  });
}

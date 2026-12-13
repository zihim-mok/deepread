// pages/company.js：公司研究工作台 —— 独立 Tab，切换不丢上下文，公司间状态隔离。
import { api } from "../api.js";
import { t } from "../i18n.js";
import { esc, icons, fmtDate, fmtPct, emptyState, toast, downloadBlob, openReader } from "../ui.js";
import { store } from "../store.js";
import { drawChart, baseOption, donutOption, toneOption, chartColors } from "../charts.js";
import { navigate } from "../router.js";
import { mountChat } from "../chat.js";
import { buildFinModel, pivotTable, yoyOf, chartValue, metricLabel, metricIsPct } from "../fin.js";
import { newResearchDialog } from "./companies.js";

const TABS = [
  ["overview", "tabOverview", "layout-dashboard"],
  ["financial", "tabFinancial", "chart-line"],
  ["promises", "tabPromises", "shield-check"],
  ["brokers", "tabBrokers", "landmark"],
  ["materials", "tabMaterials", "folder-open"],
  ["coverage", "数据覆盖", "grid-3x3"],
  ["chat", "tabChat", "sparkles"],
];

// 每家公司独立状态（切 Tab 不丢；公司切换天然隔离——state 以 code 为键）
const stateByCode = {};

export async function renderCompany(view, ctx) {
  const { code, tab = "overview" } = ctx.params;
  stateByCode[code] ||= { chat: null, materials: null };
  const st = stateByCode[code];

  let comp;
  try {
    const companies = store.companiesCache || (await api.get("/api/companies"));
    comp = companies.find((c) => c.code === code) ||
      { code, name_zh: code, materials_count: 0, promises_count: 0 };
    store.companiesCache = companies;
  } catch {
    comp = { code, name_zh: code };
  }
  store.currentCompany = comp;

  ctx.setCrumb([
    { label: t("nav_companies"), hash: "#/companies" },
    { label: comp.name_zh || code, hash: `#/company/${code}/overview` },
    { label: t(TABS.find((x) => x[0] === tab)?.[1] || "tabOverview") },
  ]);

  view.innerHTML = `
    <div class="company-head">
      <h1>${esc(comp.name_zh || code)}</h1>
      <span class="code mono">${esc(code)}</span>
      <span class="tag">${esc(comp.sector_zh || "")}</span>
      <div class="meta">
        <span><i data-lucide="folder-open"></i> ${esc(t("kMaterials"))} ${comp.materials_count || 0}</span>
        <span><i data-lucide="shield-check"></i> ${esc(t("colPromises"))} ${comp.promises_count || 0}
          ${comp.fulfilled_rate !== null && comp.fulfilled_rate !== undefined ? ` · ${esc(t("colFul"))} ${comp.fulfilled_rate}%` : ""}</span>
        ${comp.last_processed ? `<span><i data-lucide="clock"></i> ${esc(t("colLast"))} ${fmtDate(comp.last_processed)}</span>` : ""}
      </div>
    </div>
    <div class="tabs" id="coTabs">
      ${TABS.map(([key, i18nKey, icon]) =>
        `<button class="tab ${key === tab ? "active" : ""}" data-tab="${key}"><i data-lucide="${icon}"></i>${esc(t(i18nKey))}</button>`).join("")}
    </div>
    <div id="coTabBody">${'<div class="skeleton sk-card"></div>'.repeat(3)}</div>`;

  document.querySelectorAll("#coTabs .tab").forEach((b) => {
    b.addEventListener("click", () => navigate(`#/company/${code}/${b.dataset.tab}`));
  });
  icons();

  const body = document.getElementById("coTabBody");
  const painters = {
    overview: paintOverview, financial: paintFinancial, promises: paintPromises,
    brokers: paintBrokers, materials: paintMaterials, chat: paintChat,
    coverage: paintCoverage,
  };
  await (painters[tab] || paintOverview)(body, code, st, ctx);
}

// ---- Tab: 数据覆盖矩阵（V2.2）----
async function paintCoverage(body, code) {
  body.innerHTML = `
    <div class="card" style="margin-bottom:14px"><div class="card-h">
      <h3>数据覆盖矩阵</h3>
      <div class="spacer" style="display:flex;gap:8px">
        <button class="btn ghost sm" id="covBatchDl"><i data-lucide="download"></i> 批量下载+索引（不耗 AI）</button>
        <button class="btn ghost sm" id="covDeepread"><i data-lucide="sparkles"></i> 补充深读（耗 AI）</button>
      </div></div>
      <div id="covMatrix" class="card-b"><div class="skeleton" style="height:120px"></div></div></div>
    <div class="card"><div class="card-h"><h3>采集进度</h3></div><div id="covJobLog" class="mono"
      style="font-size:.76rem;max-height:220px;overflow:auto;background:var(--surface-2);border-radius:8px;padding:10px"></div></div>`;
  icons();
  const TYPE_LABEL = {
    periodic_report: "定期报告", broker_report: "券商研报", announcement: "公告",
    forecast: "业绩预告/快报", dividend: "分红回购", incentive: "股权激励",
    esg: "ESG", ir_activity: "调研记录", inquiry: "问询函",
  };
  let jobId = null;
  const paintMatrix = (cov) => {
    const types = cov.types || [];
    const head = `<th>年份</th>` + types.map((x) => `<th>${esc(TYPE_LABEL[x] || x)}</th>`).join("");
    const rowsHtml = (cov.years || []).map((y) =>
      `<tr><td><b>${esc(y)}</b></td>` + types.map((x) => {
        const n = (cov.matrix[y] || {})[x] || 0;
        return `<td class="${n ? "" : "dim"}" style="color:${n ? "var(--ok)" : "var(--text-3)"}">${n || "—"}</td>`;
      }).join("") + `</tr>`).join("");
    document.getElementById("covMatrix").innerHTML = cov.years?.length ? `
      <div class="table-wrap"><table class="data"><thead><tr>${head}</tr></thead><tbody>${rowsHtml}</tbody></table></div>
      <div style="font-size:.76rem;color:var(--text-3);margin-top:8px">— 表示该年该类材料缺失，可用上方按钮或采集流程补充</div>`
      : emptyState("grid-3x3", "empty");
    icons();
  };
  api.get(`/api/company/${code}/coverage`).then(paintMatrix)
    .catch(() => { document.getElementById("covMatrix").innerHTML = emptyState("grid-3x3", "empty"); icons(); });
  const log = document.getElementById("covJobLog");
  const runJob = async (url, payload) => {
    try {
      const r = await api.post(url, payload || {});
      jobId = r.job_id;
      toast("任务已启动");
    } catch (err) { toast(err.message, "err"); }
  };
  document.getElementById("covBatchDl").onclick = () => runJob(`/api/company/${code}/batch_download`);
  document.getElementById("covDeepread").onclick = () => runJob(`/api/company/${code}/process_all`);
  // 任务日志轮询
  const timer = setInterval(async () => {
    if (!jobId || !document.body.contains(body)) return clearInterval(timer);
    try {
      const j = await api.get(`/api/job/${jobId}`);
      log.innerHTML = j.logs.slice(-40).map((l) =>
        `<div style="color:${l.cls === "err" ? "var(--bad)" : l.cls === "ok" ? "var(--ok)" : "inherit"}">${esc(l.line)}</div>`).join("");
      log.scrollTop = log.scrollHeight;
      if (j.done) {
        clearInterval(timer);
        log.insertAdjacentHTML("beforeend", `<div style="color:var(--ok)">■ 完成</div>`);
        api.get(`/api/company/${code}/coverage`).then(paintMatrix).catch(() => {});
      }
    } catch { /* keep */ }
  }, 1500);
}

// ---- Tab: 公司概览 ----
async function paintOverview(body, code, st, ctx) {
  let ov, facts, promises;
  try {
    [ov, facts, promises] = await Promise.all([
      api.get(`/api/company/${code}/overview`),
      api.get(`/api/company/${code}/facts`).catch(() => []),
      api.get(`/api/company/${code}/promises`),
    ]);
  } catch (err) {
    body.innerHTML = ""; body.appendChild(Object.assign(document.createElement("div"), { className: "empty", innerHTML: `${esc(t("loadFail"))}: ${esc(err.message)}` }));
    return;
  }
  const model = buildFinModel(facts);
  // 最新可确认值（任一期间类型；口径歧义跳过，KPI 标注实际报告期）
  const latestOf = (k) => {
    const rows = (model.metrics[k] || []).filter((r) => !r.ambiguous && r.yi !== null && r.yi !== undefined);
    return rows.length ? rows[rows.length - 1] : null;
  };
  const rev = latestOf("revenue"); const np = latestOf("net_profit");
  const ocf = latestOf("ocf"); const roe = latestOf("roe");
  const yoyK = (k) => {
    const rows = model.metrics[k];
    if (!rows) return null;
    const ys = yoyOf(rows);
    for (let i = ys.length - 1; i >= 0; i--) if (ys[i] !== null) return ys[i];
    return null;
  };

  const judged = promises.filter((p) => p.status !== "pending").length;
  const ful = promises.filter((p) => p.status === "fulfilled").length;
  const part = promises.filter((p) => p.status === "partial").length;
  const unf = promises.filter((p) => p.status === "unfulfilled").length;

  body.innerHTML = `
    <div class="kpi-grid" style="margin-bottom:14px">
      ${kpi(t("kRevenue"), rev, yoyK("revenue"), "亿元")}
      ${kpi(t("kNetProfit"), np, yoyK("net_profit"), "亿元")}
      ${kpi(t("kOCF"), ocf, null, "亿元")}
      ${kpi(t("kROE"), roe, null, "%")}
    </div>
    <div class="grid cols-2">
      <section class="card"><div class="card-h"><h3>${esc(t("chartRevProfit"))}</h3></div><div id="tabOvRev" class="chart-box"></div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("fulfillment"))}</h3><span class="sub">${esc(t("fulNote"))}</span></div>
        <div class="card-b" style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
          ${judged ? `<div id="tabOvFulDonut" style="width:210px;height:210px"></div>
          <div style="flex:1;min-width:200px">
            <div class="kpi" style="margin-bottom:10px"><div class="v num">${Math.round(((ful + 0.5 * part) / judged) * 100)}<span class="unit">%</span></div>
              <div class="k">${esc(t("colFul"))} · ${esc(t("coverageNote"))} ${judged}</div></div>
            <div style="font-size:.82rem;color:var(--text-2);line-height:1.8">
              ${esc(t("st_fulfilled"))} ${ful} · ${esc(t("st_partial"))} ${part} · ${esc(t("st_unfulfilled"))} ${unf} · ${esc(t("st_pending"))} ${promises.length - judged}
              <br><button class="btn ghost sm" id="goPromisesTab" style="margin-top:8px">${esc(t("tabPromises"))} →</button></div>
          </div>`
          : emptyState("shield-off", "empty")}
        </div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("chartTone"))}</h3></div><div id="tabOvTone" class="chart-box"></div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("recentFeed"))}</h3></div>
        <div class="card-b" style="padding-top:8px">
          ${(ov.archive_facts || []).length ? ov.archive_facts.map((f) =>
            `<div class="feed-item"><i data-lucide="database" class="ic"></i><div><b>${esc(f.fact_key)}</b> ${esc(f.fact_value)}
              <div style="color:var(--text-3);font-size:.74rem">← ${esc(f.source_material || "")}</div></div></div>`).join("")
          : emptyState("database", "empty")}
        </div></section>
    </div>`;

  document.getElementById("goPromisesTab")?.addEventListener("click", () => navigate(`#/company/${code}/promises`));

  // 营收/净利图（只有年报送入，保持可比）
  const years = (model.periods || []).filter((p) => p.endsWith("-12-31"));
  const series = [];
  for (const k of ["revenue", "net_profit"]) {
    const rows = model.metrics[k] || [];
    series.push({
      name: metricLabel(k), type: "bar", barMaxWidth: 22, borderRadius: 4,
      data: years.map((p) => chartValue(rows, p)),
      itemStyle: { color: k === "revenue" ? chartColors().navy : chartColors().teal },
    });
  }
  if (years.length) drawChart(document.getElementById("tabOvRev"), {
    ...baseOption(),
    xAxis: { type: "category", data: years.map((p) => p.slice(0, 4)) },
    yAxis: { type: "value", name: t("unitYi"), axisLabel: { formatter: "{value}" } },
    series,
  });
  if (judged) drawChart(document.getElementById("tabOvFulDonut"), donutOption(
    [{ name: t("st_fulfilled"), value: ful, itemStyle: { color: chartColors().teal } },
     { name: t("st_partial"), value: part, itemStyle: { color: chartColors().gold } },
     { name: t("st_unfulfilled"), value: unf, itemStyle: { color: chartColors().up } }].filter((x) => x.value),
    judged ? Math.round(((ful + 0.5 * part) / judged) * 100) + "%" : ""));
  const tone = await api.get(`/api/company/${code}/tone`).catch(() => []);
  if (tone.length) drawChart(document.getElementById("tabOvTone"), toneOption(tone));
  icons();
}

function kpi(label, row, yoy, unit) {
  if (!row) return `<div class="kpi"><div class="v" style="color:var(--text-3)">—</div><div class="k">${esc(label)} · ${esc(t("missing"))}</div></div>`;
  const delta = yoy !== null && yoy !== undefined
    ? `<span class="delta ${yoy >= 0 ? "up" : "down"}">${yoy >= 0 ? "▲" : "▼"}${Math.abs(yoy)}%</span>` : "";
  const v = row.yi !== null && row.yi !== undefined ? row.yi.toFixed(2) : null;
  return `<div class="kpi"><div class="v num">${v ?? "—"}<span class="unit">${esc(unit)}</span>${delta}</div>
    <div class="k">${esc(label)} · ${esc(row.period)}</div>
    </div>`;
}

function kpiLabel(period) {
  const md = period.slice(5);
  return { "12-31": t("annual"), "06-30": t("interim"), "03-31": t("q1"), "09-30": t("q3") }[md] || period;
}

// ---- Tab: 财务分析 ----
async function paintFinancial(body, code, st, ctx) {
  let facts;
  try {
    facts = await api.get(`/api/company/${code}/facts`);
  } catch (err) {
    body.innerHTML = `<div class="empty">${esc(t("loadFail"))}: ${esc(err.message)}</div>`;
    return;
  }
  const model = buildFinModel(facts);
  const keys = ["revenue", "net_profit", "ocf", "roe", "gross_margin", "total_assets"].filter((k) => model.metrics[k]);
  if (!keys.length) {
    body.innerHTML = `<div class="card">${emptyState("chart-line", "empty")}<div style="text-align:center;color:var(--text-3);padding-bottom:24px;font-size:.8rem">
      ${esc(t("tipYoY"))}</div></div>`;
    icons();
    return;
  }
  const years = model.periods.filter((p) => p.endsWith("-12-31"));
  const needHistory = years.length < 2;
  body.innerHTML = `
    ${needHistory ? `<div class="card" style="margin-bottom:14px;border-left:3px solid var(--gold)">
      <div class="card-b" style="display:flex;gap:12px;align-items:center;padding:12px 16px">
        <i data-lucide="history"></i>
        <div style="flex:1;font-size:.85rem;color:var(--text-2)">
          当前仅 ${years.length} 个完整年度期间，不足以支撑多年趋势。可补充最近三年定期报告（优先深读年报，消耗 AI 额度）。
        </div>
        <button class="btn sm" id="finHistory">${esc(t("newResearch"))}历史年报</button>
      </div></div>` : ""}
    <div class="grid cols-2" style="margin-bottom:14px">
      <section class="card"><div class="card-h"><h3>${esc(t("chartRevProfit"))}</h3></div><div id="finRev" class="chart-box"></div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("chartCF"))}</h3></div><div id="finCF" class="chart-box"></div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("chartProfitability"))}</h3></div><div id="finProfit" class="chart-box"></div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("chartYoY"))}</h3><span class="sub">${esc(t("tipYoY"))}</span></div><div id="finYoY" class="chart-box"></div></section>
    </div>
    <section class="card"><div class="card-h"><h3>${esc(t("fiscalTable"))}</h3>
      <span class="sub">${esc(t("unitYi"))} · ${esc(t("actual"))}</span></div>
      <div class="table-wrap">${finTable(model, keys)}</div></section>`;

  body.querySelector("#finHistory")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true; btn.textContent = t("loading");
    try {
      const { job_id } = await api.post(`/api/company/${code}/backfill_history`, { years: 3 });
      toast("job: " + job_id + " → 任务中心可查进度");
      navigate("#/tasks");
    } catch (err) { toast(err.message, "err"); btn.disabled = false; btn.textContent = t("retry"); }
  });

  const rowsOf = (k, periodList = years) => periodList.map((p) => chartValue(model.metrics[k] || [], p));

  // 营收与净利
  drawChart(document.getElementById("finRev"), {
    ...baseOption(),
    xAxis: { type: "category", data: years.map((p) => p.slice(0, 4)) },
    yAxis: { type: "value", name: t("unitYi") },
    series: ["revenue", "net_profit"].filter((k) => model.metrics[k]).map((k, i) => ({
      name: metricLabel(k), type: "bar", barMaxWidth: 24, borderRadius: 4,
      data: rowsOf(k), itemStyle: { color: i ? chartColors().teal : chartColors().navy },
    })),
  });
  // 现金流 vs 净利
  if (model.metrics.ocf) drawChart(document.getElementById("finCF"), {
    ...baseOption(),
    xAxis: { type: "category", data: years.map((p) => p.slice(0, 4)) },
    yAxis: { type: "value", name: t("unitYi") },
    series: [
      { name: metricLabel("ocf"), type: "bar", data: rowsOf("ocf"), itemStyle: { color: chartColors().teal }, barMaxWidth: 22 },
      { name: metricLabel("net_profit"), type: "line", smooth: true, data: rowsOf("net_profit"), lineStyle: { color: chartColors().navy, width: 2.5 }, itemStyle: { color: chartColors().navy } },
    ],
  });
  // 盈利能力（%类指标）
  const pctKeys = keys.filter((k) => metricIsPct(k));
  if (pctKeys.length) drawChart(document.getElementById("finProfit"), {
    ...baseOption(),
    xAxis: { type: "category", data: years.map((p) => p.slice(0, 4)) },
    yAxis: { type: "value", axisLabel: { formatter: "{value}%" } },
    series: pctKeys.map((k, i) => ({
      name: metricLabel(k), type: "line", smooth: true, symbolSize: 6,
      data: years.map((p) => chartValue(model.metrics[k] || [], p)),
      itemStyle: { color: [chartColors().teal, chartColors().gold, chartColors().navy][i % 3] },
    })),
  });
  // 同比
  const yoyKeys = ["revenue", "net_profit"].filter((k) => model.metrics[k]);
  if (yoyKeys.length) drawChart(document.getElementById("finYoY"), {
    ...baseOption(),
    xAxis: { type: "category", data: years.map((p) => p.slice(0, 4)) },
    yAxis: { type: "value", axisLabel: { formatter: "{value}%" } },
    series: yoyKeys.map((k) => {
      const rows = model.metrics[k];
      return {
        name: metricLabel(k) + " YoY", type: "bar", barMaxWidth: 20,
        data: yoyOf(rows).map((v) => ({
          value: v,
          itemStyle: { color: v === null ? chartColors().muted : v >= 0 ? chartColors().up : chartColors().down },
        })),
      };
    }),
  });
  // 表格数值点击 → 跳原文
  body.querySelectorAll("[data-jump]").forEach((el) => {
    el.addEventListener("click", () => openReaderByMaterial(el.dataset.jump, +el.dataset.page));
  });
  icons();
}

function finTable(model, keys) {
  const pvt = pivotTable(model, keys);
  return `<table class="data fin-table"><thead><tr><th style="position:sticky;left:0;background:var(--surface-2);z-index:1">${esc(t("fiscalTable"))}</th>
    ${model.periods.map((p) => `<th class="num">${esc(p)}</th>`).join("")}</tr></thead><tbody>
    ${pvt.map((row) => `<tr><td class="rowhead" style="position:sticky;left:0;background:var(--surface);z-index:1">${esc(row.label)}
        ${row.pct ? '<span class="unit-note">%</span>' : `<span class="unit-note">${esc(t("unitYi"))}</span>`}</td>
      ${model.periods.map((p) => {
        const group = (model.metrics[row.metric] || []).filter((r) => r.period === p);
        if (!group.length) return `<td class="num" style="color:var(--text-3)">—</td>`;
        // 口径歧义（同期多值）：并列如实展示全部原文值，不替用户挑一个
        if (group.length > 1 && group.some((r) => r.ambiguous)) {
          return `<td class="num">${group.map((r) =>
            `<div title="${esc(r.caliber || "")}">${esc(r.raw || "—")}${r.unit && !row.pct ? `<span class="unit-note">${esc(r.unit)}</span>` : ""}${r.page ? ` <span class="cite-link" data-jump="${esc(r.source_material || "")}" data-page="${r.page}">p.${r.page}</span>` : ""}</div>`).join("")}</td>`;
        }
        const c = group[0];
        const v = c.yi;
        const txt = row.pct ? (v !== null && v !== undefined ? v.toFixed(2) + "%" : "—")
          : v !== null && v !== undefined ? v.toFixed(2) : "—";
        return `<td class="num">${c.page ? `<span class="cite-link" data-jump="${esc(c.source_material || "")}" data-page="${c.page}">${txt}</span>` : txt}</td>`;
      }).join("")}</tr>`).join("")}
  </tbody></table><div style="padding:8px 14px;color:var(--text-3);font-size:.74rem">${esc(t("tipYoY"))}</div>`;
}

function openReaderByMaterial(materialId, page) {
  if (!materialId) return;
  api.get(`/api/material/${materialId}`).then((d) => {
    openReader(d.material.doc_id, page);
  }).catch(() => toast(t("loadFail"), "err"));
}

// ---- Tab: 管理层承诺 ----
async function paintPromises(body, code, st, ctx) {
  let promises, events;
  try {
    [promises, events] = await Promise.all([
      api.get(`/api/company/${code}/promises`),
      api.get(`/api/company/${code}/promise_events`),
    ]);
  } catch (err) {
    body.innerHTML = `<div class="empty">${esc(t("loadFail"))}</div>`;
    return;
  }
  const evByPromise = {};
  for (const e of events) (evByPromise[e.promise_id] ||= []).push(e);
  const judged = promises.filter((p) => p.status !== "pending").length;
  const ful = promises.filter((p) => p.status === "fulfilled").length;
  const part = promises.filter((p) => p.status === "partial").length;
  const unf = promises.filter((p) => p.status === "unfulfilled").length;
  const pending = promises.length - judged;

  body.innerHTML = `
    <div class="card" style="margin-bottom:14px"><div class="card-b" style="display:flex;gap:18px;flex-wrap:wrap;align-items:center;padding:14px 18px">
      <div><div class="v num" style="font-size:1.6rem;font-weight:700">${judged ? Math.round(((ful + 0.5 * part) / judged) * 100) + "%" : "—"}</div>
        <div style="font-size:.76rem;color:var(--text-3)">${esc(t("colFul"))} · ${esc(t("fulNote"))}</div></div>
      <div style="flex:1;min-width:260px;font-size:.8rem;color:var(--text-2);line-height:1.7">
        ${esc(t("fulFormula"))}<br>
        ${esc(t("coverageNote"))} <b class="num">${judged}</b> · ${esc(t("verified"))} ${judged} · ${esc(t("pendingCount"))} <b class="num">${pending}</b>
        ${pending ? `<button class="btn teal sm" id="poVerify" style="margin-left:10px">${esc(t("colFul"))} 核验 →</button>` : ""}
      </div>
    </div></div>
    <div id="poList">${promises.length ? promises.map((p) => promiseCard(p, evByPromise[p.id] || [])).join("") : emptyState("shield-check", "empty")}</div>`;

  body.querySelectorAll("[data-open-page]").forEach((el) => {
    el.addEventListener("click", () => openReader(el.dataset.doc, +el.dataset.openPage || null));
  });
  body.querySelector("#poVerify")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true; btn.textContent = t("loading");
    try {
      const r = await api.post(`/api/company/${code}/verify_promises`);
      toast(`✓ verified ${r.verified || 0}`);
      paintPromises(body, code, st, ctx);
    } catch (err) { toast(err.message, "err"); btn.disabled = false; btn.textContent = t("retry"); }
  });
  icons();
}

function promiseCard(p, events) {
  const cls = { fulfilled: "ok", partial: "warn", unfulfilled: "bad", pending: "" }[p.status] || "";
  const cat = { capacity: "cat_capacity", revenue: "cat_revenue", overseas: "cat_overseas", other: "cat_other" }[p.category] || "";
  return `<div class="promise-card">
    <div class="head">
      ${statusTag(p.status)}
      ${cat ? `<span class="tag">${esc(t(cat))}</span>` : ""}
      <div class="promise-meta" style="margin-left:auto">
        <span><i data-lucide="calendar"></i> ${esc(t("firstSeen"))} ${fmtDate(p.pub_date)}</span>
        ${p.due_date ? `<span><i data-lucide="flag"></i> ${esc(t("due"))} ${fmtDate(p.due_date)}</span>` : ""}
        ${p.page && p.material_id ? `<span class="cite-link" data-open-page="${p.page}" data-doc="">${esc(t("page"))} ${p.page}</span>` : ""}
      </div>
    </div>
    <div class="content">${esc(p.content_zh)}</div>
    ${p.citation ? `<div class="cite-quote" ${p.page && p.material_id ? `style="cursor:pointer" data-open-page="${p.page}"` : ""}>
      <i data-lucide="quote" style="width:12px;height:12px"></i> ${esc(p.citation)}</div>` : ""}
    ${p.verdict_note ? `<div style="font-size:.8rem;color:var(--text-2);margin-top:6px"><b>${esc(t("verdictReason"))}:</b> ${esc(p.verdict_note)}</div>` : ""}
    ${events.length ? `<div style="margin-top:10px"><h4 style="font-size:.78rem;color:var(--text-3)">${esc(t("timeline"))}</h4>
      <div class="timeline">${events.map((e) => {
        const typeCls = e.event_type === "broken" ? "broken" : e.event_type === "expired_unjudged" ? "expired" : "";
        return `<div class="ev ${typeCls}"><b>${esc(t("ev_" + e.event_type) || e.event_type)}</b>
          <span class="mono" style="color:var(--text-3)">${fmtDate(e.event_date)}</span>
          ${e.note ? ` — ${esc(e.note)}` : ""}
          ${e.source_material ? ` <span class="cite-link" data-open-page="0">${esc(t("evidence"))}</span>` : ""}</div>`;
      }).join("")}</div></div>` : ""}
  </div>`;
}

function statusTag(status) {
  const cls = { fulfilled: "ok", partial: "warn", unfulfilled: "bad", pending: "" }[status] || "";
  return `<span class="tag ${cls}">${esc(t("st_" + status) || status)}</span>`;
}

// ---- Tab: 券商观点 ----
async function paintBrokers(body, code, st, ctx) {
  let materials, extractions;
  try {
    [materials, extractions] = await Promise.all([
      api.get(`/api/company/${code}/materials`),
      api.get(`/api/company/${code}/extractions`),
    ]);
  } catch (err) {
    body.innerHTML = `<div class="empty">${esc(t("loadFail"))}</div>`;
    return;
  }
  const brokerDocs = materials.filter((m) => m.source === "broker_report");
  if (!brokerDocs.length) {
    body.innerHTML = `<div class="card">${emptyState("landmark", "noBrokerData")}</div>`;
    icons();
    return;
  }
  const brokers = [...new Set(brokerDocs.map((d) => d.broker || t("orgUnknown")))].sort();
  const ratings = [...new Set(extractions.filter((e) => e.field === "rating").map((e) => e.value).filter(Boolean))];

  // 按材料聚合评级/目标价（每份研报一行：机构+日期+评级+目标价，不混趋势）
  const perDoc = {};
  for (const e of extractions) {
    if (!["rating", "target_price"].includes(e.field)) continue;
    (perDoc[`${e.pub_date}|${e.title}`] ||= { pub_date: e.pub_date, title: e.title, rating: null, target: null, page: e.page });
    const row = perDoc[`${e.pub_date}|${e.title}`];
    if (e.field === "rating") row.rating = e.value;
    if (e.field === "target_price") { row.target = e.value; row.page = e.page || row.page; }
  }
  const docBroker = {};
  for (const d of materials) docBroker[d.title] = d.broker || t("orgUnknown");
  const rows = Object.values(perDoc).sort((a, b) => (b.pub_date || "").localeCompare(a.pub_date || ""));

  body.innerHTML = `
    <div class="card" style="margin-bottom:14px"><div class="card-b" style="display:flex;gap:10px;flex-wrap:wrap;padding:12px 16px">
      <select id="bkOrg" style="padding:7px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
        <option value="">${esc(t("byOrg"))}</option>
        ${brokers.map((b) => `<option>${esc(b)}</option>`).join("")}
      </select>
      <select id="bkRating" style="padding:7px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text)">
        <option value="">${esc(t("ratingFilter"))}</option>
        ${ratings.map((r) => `<option>${esc(r)}</option>`).join("")}
      </select>
      <span style="align-self:center;color:var(--text-3);font-size:.8rem">${esc(t("noBrokerData"))}</span>
    </div></div>
    <div class="grid cols-2" style="margin-bottom:14px">
      <section class="card"><div class="card-h"><h3>${esc(t("chartForecast"))}</h3></div><div id="bkChart" class="chart-box"></div></section>
      <section class="card"><div class="card-h"><h3>${esc(t("rating"))} / ${esc(t("targetPrice"))}</h3></div>
        <div class="table-wrap"><table class="data"><thead><tr>
          <th>${esc(t("published"))}</th><th>${esc(t("brokerFilter"))}</th><th>${esc(t("rating"))}</th><th class="num">${esc(t("targetPrice"))}</th>
        </tr></thead><tbody id="bkRows">
        ${rows.map((r) => `<tr data-org="${esc(docBroker[r.title] || "")}" data-rating="${esc(r.rating || "")}">
          <td class="mono">${fmtDate(r.pub_date)}</td>
          <td>${esc(docBroker[r.title] || t("orgUnknown"))}</td>
          <td>${r.rating ? `<span class="tag">${esc(r.rating)}</span>` : "—"}</td>
          <td class="num mono">${esc(r.target || "—")}${r.page ? ` <span class="cite-link">p.${r.page}</span>` : ""}</td>
        </tr>`).join("") || `<tr><td colspan="4">${emptyState("inbox", "empty")}</td></tr>`}
        </tbody></table></div></section>
    </div>`;

  const filter = () => {
    const org = document.getElementById("bkOrg").value;
    const rating = document.getElementById("bkRating").value;
    body.querySelectorAll("#bkRows tr[data-org]").forEach((tr) => {
      tr.style.display = (!org || tr.dataset.org === org) && (!rating || tr.dataset.rating === rating) ? "" : "none";
    });
  };
  document.getElementById("bkOrg").addEventListener("change", filter);
  document.getElementById("bkRating").addEventListener("change", filter);

  // 目标价散点/折线（按有目标价的记录，各机构分色，不合成单一趋势）
  const tpRows = rows.filter((r) => r.target && parseFloat(String(r.target).replace(/[^\d.]/g, "")) > 0);
  if (tpRows.length) {
    const dates = [...new Set(tpRows.map((r) => r.pub_date))].sort();
    const series = brokers.map((b, i) => ({
      name: b, type: "scatter", symbolSize: 9,
      itemStyle: { color: [chartColors().navy, chartColors().teal, chartColors().gold, chartColors().up, chartColors().down, chartColors().muted][i % 6] },
      data: tpRows.filter((r) => (docBroker[r.title] || t("orgUnknown")) === b)
        .map((r) => [r.pub_date, parseFloat(String(r.target).replace(/[^\d.]/g, ""))]),
    })).filter((s) => s.data.length);
    drawChart(document.getElementById("bkChart"), {
      ...baseOption(),
      xAxis: { type: "category", data: dates },
      yAxis: { type: "value", name: "CNY" },
      legend: { ...baseOption().legend, type: "scroll" },
      series,
    });
  } else {
    document.getElementById("bkChart").innerHTML = emptyState("chart-scatter", "empty");
  }
  icons();
}

// ---- Tab: 研究材料 ----
async function paintMaterials(body, code, st, ctx) {
  if (!st.materials) {
    try { st.materials = await api.get(`/api/company/${code}/materials`); }
    catch (err) { body.innerHTML = `<div class="empty">${esc(t("loadFail"))}</div>`; return; }
  }
  const mats = st.materials;
  body.innerHTML = `
    <div class="card">
      <div class="card-h"><h3>${esc(t("matTitle"))}</h3><span class="sub">${mats.length}</span>
        <div class="spacer">${mats.some((m) => m.status === "pending") ? `<button class="btn sm" id="matAll">${esc(t("deepRead"))} ×${mats.filter((m) => m.status === "pending").length}</button>` : ""}</div></div>
      <div class="table-wrap"><table class="data"><thead><tr>
        <th>${esc("Title")}</th><th>${esc(t("src_broker_report"))}</th><th>${esc(t("brokerFilter"))}</th>
        <th>${esc(t("colPlatform"))}</th><th>${esc(t("published"))}</th><th>${esc(t("colReportPeriod"))}</th>
        <th class="num">${esc(t("colTokens"))}</th><th>${esc(t("colStatus"))}</th><th style="width:250px"></th>
      </tr></thead><tbody>
      ${mats.map((m) => matRow(m)).join("") || `<tr><td colspan="9">${emptyState("folder-open", "empty")}</td></tr>`}
      </tbody></table></div></div>`;

  body.querySelectorAll("[data-reader]").forEach((b) =>
    b.addEventListener("click", () => openReader(b.dataset.reader)));
  body.querySelectorAll("[data-src-link]").forEach((b) =>
    b.addEventListener("click", () => window.open(b.dataset.srcLink, "_blank", "noopener")));
  body.querySelectorAll("[data-fetch]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true; b.textContent = t("fetching");
    try {
      await api.post(`/api/doc/${b.dataset.fetch}/fetch`);
      toast("✓ " + t("fetchedOk"));
      st.materials = null;
      paintMaterials(body, code, st, ctx);
    } catch (err) { toast(t("fetchFail") + ": " + err.message, "err"); b.disabled = false; b.textContent = t("fetchBtn"); }
  }));
  body.querySelectorAll("[data-process]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true; b.textContent = "…";
    try {
      await api.post(`/api/material/${b.dataset.process}/process`);
      toast("✓ done");
      st.materials = null;
      paintMaterials(body, code, st, ctx);
    } catch (err) { toast(err.message, "err"); b.disabled = false; b.textContent = t("deepRead"); }
  }));
  body.querySelector("#matAll")?.addEventListener("click", async (e) => {
    try {
      const { job_id } = await api.post(`/api/company/${code}/process_all`);
      toast("job: " + job_id);
      navigate("#/tasks");
    } catch (err) { toast(err.message, "err"); }
  });
  icons();
}

function matRow(m) {
  const typeLabel = t("src_" + (m.source || "")) || m.source || "—";
  const broker = m.source === "periodic_report"
    ? `<span class="tag">${esc(m.broker || "公司披露")}</span>`
    : (m.broker ? esc(m.broker) : `<span style="color:var(--text-3)">${esc(t("orgUnknown"))}</span>`);
  const period = m.report_period ? fmtDate(m.report_period) : "—";
  const hasPdf = m.pages > 0; // pages>0 ⇒ 页索引在库（可读）；PDF 是否缓存由阅读器判断
  return `<tr>
    <td style="max-width:260px"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(m.title)}">${esc(m.title)}</div></td>
    <td><span class="tag">${esc(typeLabel)}</span></td>
    <td>${broker}</td>
    <td style="color:var(--text-3)">${esc(m.platform || "—")}</td>
    <td class="mono">${fmtDate(m.pub_date)}</td>
    <td class="mono">${period}</td>
    <td class="num mono">${(m.tokens || 0).toLocaleString()}</td>
    <td>${m.status === "done" ? `<span class="tag ok">✓</span>` : m.status === "failed" ? `<span class="tag bad">✗</span>` : `<span class="tag">…</span>`}</td>
    <td>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        ${m.pdf_url ? `<button class="icon-btn" data-src-link="${esc(m.pdf_url)}" title="${esc(t("srcLink"))}"><i data-lucide="external-link"></i></button>` : ""}
        ${hasPdf ? `<button class="btn ghost sm" data-reader="${esc(m.doc_id)}"><i data-lucide="book-open"></i>${esc(t("readBtn"))}</button>`
          : `<button class="btn ghost sm" data-fetch="${esc(m.doc_id)}"><i data-lucide="download"></i>${esc(t("fetchBtn"))}</button>`}
        ${m.status === "pending" ? `<button class="btn sm" data-process="${esc(m.material_id)}">${esc(t("deepRead"))}</button>` : ""}
        ${m.status === "done" ? `<button class="icon-btn" data-process="${esc(m.material_id)}" title="${esc(t("reRead"))}"><i data-lucide="refresh-cw"></i></button>` : ""}
      </div></td></tr>`;
}

// ---- Tab: AI 深度研究 ----
async function paintChat(body, code, st, ctx) {
  // 对话容器固定高度：消息区内部滚动，输入框始终钉在底部（不被新消息推下去）
  body.innerHTML = `<div class="card"><div class="card-h">
      <h3>${esc(t("tabChat"))}</h3><span class="sub">${esc(t("chatAskWho"))} ${esc(store.currentCompany?.name_zh || code)}</span></div>
    <div class="card-b" style="height:calc(100vh - var(--topbar-h) - 170px);min-height:380px;padding-bottom:12px">
      <div id="coChatMount" style="height:100%;display:flex;flex-direction:column;min-height:0"></div></div></div>`;
  st.chatState ||= { sessionId: null, messages: [] };
  const mount = body.querySelector("#coChatMount");
  st.chat = mountChat(mount, {
    code,
    getStore: () => st.chatState,
    setStore: (s) => { st.chatState = s; },
  });
}

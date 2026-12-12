// pages/overview.js：研究总览 —— 响应式 Dashboard 网格。
import { api } from "../api.js";
import { t } from "../i18n.js";
import { esc, icons, fmtDate, fmtPct, emptyState, skeletonCards } from "../ui.js";
import { store } from "../store.js";
import { drawChart, donutOption, baseOption, chartColors } from "../charts.js";
import { navigate } from "../router.js";

export async function renderOverview(view, ctx) {
  ctx.setCrumb([{ label: t("nav_overview"), hash: "#/" }]);
  view.innerHTML = `
    <div class="dash-hero"><h1>${esc(t("heroTitle"))}</h1><span class="sub">${esc(t("heroSub"))}</span></div>
    <div id="ovBody">${skeletonCards(4)}</div>`;

  let companies, feed, jobs;
  try {
    [companies, feed, jobs] = await Promise.all([
      api.get("/api/companies"),
      api.get("/api/recent_activity?limit=10"),
      api.get("/api/jobs?limit=6"),
    ]);
  } catch (err) {
    document.getElementById("ovBody").innerHTML =
      `<div class="empty"><i data-lucide="cloud-off"></i><div>${esc(t("loadFail"))}: ${esc(err.message)}</div></div>`;
    icons();
    return;
  }
  store.companiesCache = companies;

  const pendingTotal = companies.reduce((s, c) => s + (c.promises_pending || 0), 0);
  const docsTotal = companies.reduce((s, c) => s + (c.materials_count || 0), 0);
  const running = jobs.filter((j) => !j.done).length;

  const top = companies
    .slice()
    .sort((a, b) => (b.fulfilled_rate ?? -1) - (a.fulfilled_rate ?? -1))
    .slice(0, 8);

  document.getElementById("ovBody").innerHTML = `
    <div class="kpi-grid" style="margin-bottom:14px">
      <div class="kpi"><div class="v num">${companies.length}</div><div class="k">${esc(t("kCompanies"))}</div></div>
      <div class="kpi"><div class="v num">${totalsMaterials(companies)}</div><div class="k">${esc(t("kMaterials"))}</div></div>
      <div class="kpi"><div class="v num">${totalsMaterials(companies)}</div><div class="k">${esc(t("kDocs"))}</div></div>
      <div class="kpi"><div class="v num">${pendingTotal}</div><div class="k">${esc(t("kPendingPromises"))}</div></div>
      ${running ? `<div class="kpi"><div class="v num" style="color:var(--teal)">${running}</div><div class="k">${esc(t("running"))}</div></div>` : ""}
    </div>
    <div class="grid cols-2">
      <section class="card" style="grid-column:1/-1">
        <div class="card-h"><h3>${esc(t("topCompanies"))}</h3><span class="sub">${esc(t("fulNote"))}</span>
          <div class="spacer"><button class="btn ghost sm" id="goCompanies">${esc(t("nav_companies"))} →</button></div></div>
        <div id="ovFulChart" class="chart-box"></div>
      </section>
      <section class="card">
        <div class="card-h"><h3>${esc(t("recentFeed"))}</h3></div>
        <div class="card-b" id="ovFeed" style="padding-top:6px">${feedHtml(feed)}</div>
      </section>
      <section class="card">
        <div class="card-h"><h3>${esc(t("taskCenter"))}</h3></div>
        <div class="card-b" id="ovJobs" style="padding-top:6px">${jobsHtml(jobs)}</div>
      </section>
    </div>`;

  document.getElementById("goCompanies").onclick = () => navigate("#/companies");

  // 履约表现横向条形图（无可判定承诺的公司不进图，不编造）
  const rows = top.filter((c) => c.fulfilled_rate !== null && c.fulfilled_rate !== undefined);
  if (rows.length) {
    drawChart(document.getElementById("ovFulChart"), {
      ...baseOption(),
      yAxis: {
        type: "category",
        data: rows.map((c) => `${c.name_zh} ${c.code}`),
        axisLine: { lineStyle: { color: chartColors().axis } },
        inverse: true,
      },
      xAxis: { type: "value", max: 100, axisLabel: { formatter: "{value}%" } },
      series: [{
        type: "bar", barWidth: 16, borderRadius: 6,
        data: rows.map((c) => ({
          value: c.fulfilled_rate,
          itemStyle: { color: c.fulfilled_rate >= 70 ? chartColors().teal : c.fulfilled_rate >= 40 ? chartColors().gold : chartColors().up },
        })),
        label: { show: true, position: "right", formatter: "{c}%", color: chartColors().text2 },
      }],
      grid: { left: 130, right: 50, top: 10, bottom: 24, containLabel: false },
      tooltip: {
        trigger: "axis", axisPointer: { type: "shadow" },
        formatter: (ps) => {
          const c = rows[ps[0].dataIndex];
          return `${esc(c.name_zh)}<br/>${esc(t("colPromises"))}: ${c.promises_count} · ${esc(t("colFul"))}: ${c.fulfilled_rate}%`;
        },
      },
    });
  } else {
    document.getElementById("ovFulChart").innerHTML = emptyState("shield-off", "noBrokerData");
  }
  icons();
  ctx.setCleanup(() => {}); // charts 由 router 统一 dispose
}

function totalsMaterials(companies) {
  return companies.reduce((s, c) => s + (c.materials_count || 0), 0);
}

function feedHtml(feed) {
  if (!feed || !feed.length) return emptyState("activity", "noFeed");
  return feed.map((f) => {
    const icon = f.type === "question" ? "message-circle-question" : "file-text";
    const who = esc(f.company || "");
    const when = esc(String(f.ts || "").replace("T", " ").slice(0, 16));
    return `<div class="feed-item" data-code="${esc(f.code || "")}">
      <i data-lucide="${icon}" class="ic"></i>
      <div style="min-width:0"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(f.title || "")}</div>
      <div style="color:var(--text-3);font-size:.74rem">${who}${f.broker ? " · " + esc(f.broker) : ""}</div></div>
      <span class="t">${when}</span></div>`;
  }).join("");
}

function jobsHtml(jobs) {
  if (!jobs || !jobs.length) return emptyState("list-checks", "noTasks");
  return jobs.map((j) => `<div class="feed-item">
    <i data-lucide="${j.done ? (j.error ? "x-circle" : "check-circle-2") : "loader"}" class="ic" style="color:${j.done ? (j.error ? "var(--bad)" : "var(--ok)") : "var(--teal)"}"></i>
    <div style="min-width:0"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(j.kind)}</div>
    <div style="color:var(--text-3);font-size:.74rem">${esc(j.last_line || "")}</div></div>
    <span class="t">${j.done ? (j.error ? esc(t("failedTag")) : esc(t("doneTag"))) : esc(t("running"))}</span>
  </div>`).join("");
}

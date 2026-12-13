// charts.js：ECharts 封装。主题感知（浅/深）、自动销毁、涨红跌绿（A股惯例）。
import { t } from "./i18n.js";

const _instances = new Set();

export function chartColors() {
  const dark = document.documentElement.dataset.theme === "dark";
  return {
    navy: dark ? "#8fb3d9" : "#16324f",
    teal: dark ? "#3aa99c" : "#0e7f74",
    gold: dark ? "#d4a94c" : "#a67c1a",
    up: dark ? "#e05a4e" : "#c0392b",   // 涨-红
    down: dark ? "#3cb878" : "#1e8e5a", // 跌-绿
    muted: dark ? "#6c7d8e" : "#8a97a5",
    axis: dark ? "#3a4a5e" : "#dde3ea",
    text: dark ? "#dbe4ec" : "#1c2b36",
    text2: dark ? "#97a7b7" : "#5b6b7a",
  };
}

export function baseOption() {
  const c = chartColors();
  return {
    color: [c.navy, c.teal, c.gold, c.up, c.down, c.muted],
    textStyle: { color: c.text2, fontFamily: "inherit" },
    grid: { left: 46, right: 18, top: 34, bottom: 30, containLabel: true },
    tooltip: {
      trigger: "axis",
      backgroundColor: document.documentElement.dataset.theme === "dark" ? "#1d2835" : "#fff",
      borderColor: c.axis,
      textStyle: { color: c.text, fontSize: 12 },
    },
    legend: { textStyle: { color: c.text2, fontSize: 11 }, top: 0, icon: "roundRect", itemWidth: 12, itemHeight: 8 },
  };
}

export function drawChart(el, option) {
  if (!el || !window.echarts) return null;
  const existing = window.echarts.getInstanceByDom(el);
  if (existing) existing.dispose();
  const inst = window.echarts.init(el, null, { renderer: "canvas" });
  inst.setOption({ ...baseOption(), ...option });
  _instances.add(inst);
  return inst;
}

export function disposeAll() {
  for (const inst of _instances) { try { inst.dispose(); } catch {} }
  _instances.clear();
}

// 让所有 chart-box 随容器尺寸自适应
window.addEventListener("resize", () => {
  for (const inst of _instances) { try { inst.resize(); } catch {} }
});

// ---- 常用图 ----

export function lineBarOption(periods, series) {
  return {
    xAxis: { type: "category", data: periods, axisLine: { lineStyle: { color: chartColors().axis } } },
    yAxis: { type: "value", splitLine: { lineStyle: { color: chartColors().axis, type: "dashed" } } },
    series,
  };
}

export function donutOption(data, centerText = "") {
  const c = chartColors();
  return {
    tooltip: { trigger: "item", formatter: "{b}: {c} ({d}%)" },
    // scroll 型图例：窄容器放不下时自动分页，文字永不互相压字；环形上移让位
    legend: { type: "scroll", bottom: 0, itemWidth: 10, itemHeight: 8, itemGap: 8,
              padding: [4, 8],
              textStyle: { color: c.text2, fontSize: 11 } },
    series: [{
      type: "pie", radius: ["34%", "52%"], center: ["50%", "38%"],
      label: { show: false }, data,
      itemStyle: { borderColor: c.axis, borderWidth: 1 },
    }],
    graphic: centerText ? [{
      type: "text", left: "center", top: "33%",
      style: { text: centerText, fill: c.text, fontSize: 20, fontWeight: 700 },
    }] : [],
  };
}

export function toneOption(points) {
  const c = chartColors();
  return {
    xAxis: { type: "category", data: points.map((p) => p.date), axisLine: { lineStyle: { color: c.axis } } },
    yAxis: { type: "value", min: -100, max: 100, splitLine: { lineStyle: { color: c.axis, type: "dashed" } } },
    series: [{
      type: "line", data: points.map((p) => p.tone_score), smooth: true,
      symbolSize: 6, lineStyle: { width: 2.5, color: c.teal }, itemStyle: { color: c.teal },
      areaStyle: { color: c.teal, opacity: 0.08 },
    }],
    tooltip: { trigger: "axis" },
  };
}

// 同比增速（基于可比期间：只对相邻同类期间计算，缺失跳过）
export function yoySeries(rows, metric) {
  // rows: [{period, value}] 已按期间升序；只在同类型期间间计算 YoY
  const byKey = new Map(rows.filter((r) => r.value !== null).map((r) => [r.period, r.value]));
  const out = [];
  for (const r of rows) {
    if (r.value === null) { out.push(null); continue; }
    const [y, md] = r.period.split("-");
    const prev = `${+y - 1}-${md.slice(1)}`; // 去掉前导0的月日 → 同期去年
    const prevVal = byKey.get(`${+y - 1}-${md}`);
    out.push(prevVal && prevVal !== 0 ? +(((r.value - prevVal) / Math.abs(prevVal)) * 100).toFixed(1) : null);
  }
  return out;
}

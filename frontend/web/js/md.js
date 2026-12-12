// md.js：Markdown 渲染（marked + DOMPurify 消毒）+ 引用编号注入。
// 回答正文里的 [1] [2] 引用编号转为可点击跳转链接（citations 由调用方渲染）。
import { esc } from "./ui.js";

let _ready = false;
function ensure() {
  if (_ready) return;
  if (window.marked) {
    window.marked.setOptions({ breaks: true, gfm: true });
  }
  _ready = true;
}

function sanitize(html) {
  if (window.DOMPurify) {
    return window.DOMPurify.sanitize(html, {
      ADD_ATTR: ["target"],
      FORBID_TAGS: ["style", "iframe", "form", "input"],
    });
  }
  return html; // DOMPurify 缺失时降级（本地开发），生产 vendor 必带
}

/**
 * 把回答正文里的 [m_xxx 第N页] 原始引用转成 [1]/[2] 编号（与 citations 顺序对齐），
 * 返回 { md, links }：md 是替换后的 markdown 源，links 供 renderMarkdown 生成可点击上标。
 * citations 里没有的材料（白名单外）保留原样，不给它背书。
 */
export function prepareCites(content, citations, onPage) {
  const list = citations || [];
  const links = {};
  list.forEach((c, i) => {
    links[String(i + 1)] = {
      title: `${c.title || ""}${c.broker ? " · " + c.broker : ""}${(c.pages && c.pages[0]) ? " · p." + c.pages[0] : ""}`,
      onClick: () => {
        const page = c.pages && c.pages.length ? c.pages[0] : null;
        if (onPage) onPage(c, page);
      },
    };
  });
  const normalize = (mid) => {
    const pm = mid.match(/^p_(m_[A-Za-z0-9]+)_\d+$/);
    return pm ? pm[1] : mid;
  };
  const md = String(content || "").replace(
    /\[?(m_[A-Za-z0-9_]+)(?:[^\]\n]{0,40}?第?\s*(\d{1,4})\s*页?)?\]?/g,
    (m0, midRaw) => {
      const mid = normalize(midRaw);
      const idx = list.findIndex((c) => c.material_id === mid);
      return idx === -1 ? m0 : `[${idx + 1}]`;
    });
  return { md, links };
}
export function renderMarkdown(text, citeLinks = null) {
  ensure();
  let html;
  try {
    html = window.marked ? window.marked.parse(text || "") : `<p>${esc(text)}</p>`;
  } catch {
    html = `<p>${esc(text)}</p>`;
  }
  html = sanitize(html);
  if (citeLinks) {
    // [1] 或 【1】或 [1][2] → 引用上标按钮；只处理纯数字引用，避免误伤 markdown 链接
    html = html.replace(/\[(\d{1,2})\](?!\()/g, (m, n) => {
      if (citeLinks[n]) {
        return `<sup><button class="cite-chip" data-cite="${n}" title="查看引用 ${esc(citeLinks[n].title || "")}">${n}</button></sup>`;
      }
      return m;
    });
  }
  return html;
}

// 渲染后绑定引用点击：container 内 [data-cite] → citeLinks[n].onClick()
export function bindCitations(container, citeLinks) {
  container.querySelectorAll("[data-cite]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ref = citeLinks[btn.dataset.cite];
      if (ref && ref.onClick) ref.onClick();
    });
  });
}

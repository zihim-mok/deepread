// store.js：跨页面共享状态（登录/公司缓存/收藏/主题字号偏好）。
export const store = {
  user: null,
  companiesCache: null,       // 首页/列表共享的公司聚合数据
  companiesCacheAt: 0,
  favorites: JSON.parse(localStorage.getItem("dr_favs") || "[]"),
  currentCompany: null,       // 顶栏面包屑用
};

export function toggleFav(code) {
  const i = store.favorites.indexOf(code);
  if (i >= 0) store.favorites.splice(i, 1); else store.favorites.push(code);
  localStorage.setItem("dr_favs", JSON.stringify(store.favorites));
  return store.favorites.includes(code);
}

// 主题
export function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("dr_theme", theme);
}
export function initTheme() {
  applyTheme(localStorage.getItem("dr_theme") || "light");
}

// 字号
export function applyFontSize(fs) {
  document.documentElement.dataset.fs = fs;
  localStorage.setItem("dr_fs", fs);
}
export function initFontSize() {
  applyFontSize(localStorage.getItem("dr_fs") || "m");
}

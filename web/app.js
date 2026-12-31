const KEY_SNIPPET = [
  'curl -fsSL https://pacman.ltd/clansty.gpg | sudo pacman-key --add -',
  'sudo pacman-key --lsign-key FA898739089F6E0176BCDB8C7B4C66B707208BD7',
].join('\n');

const CONF_SNIPPET = [
  '[clansty]',
  'SigLevel = Required DatabaseOptional',
  'Server = https://pacman.ltd/archlinux/$arch',
].join('\n');

const I18N = {
  zh: {
    htmlLang: 'zh-CN',
    docTitle: '凌莞的 Arch Linux 源',
    brandName: '凌莞',
    titleSuffix: '的 Arch Linux 源',
    introHtml:
      '个人 <a href="https://archlinux.org/" target="_blank" rel="noopener noreferrer">Arch Linux</a> 软件源，提供 <b>x86_64 (x86-64-v3)</b> 与 <b>aarch64</b> 软件包，由 <a href="https://github.com/clansty/pacman.ltd" target="_blank" rel="noopener noreferrer">GitHub Actions</a> 自动构建并托管在 Cloudflare R2。',
    stepKeyLabel: '1. 导入并信任签名密钥',
    stepConfLabel: '2. 添加到 /etc/pacman.conf',
    copy: '复制',
    copied: '已复制',
    lastUpdated: '最后更新：',
    searchPlaceholder: '搜索包名或描述…',
    colName: '名称',
    colVersion: '版本',
    colBuildTime: '构建时间',
    loading: '正在加载仓库信息…',
    loadError: '加载仓库信息失败，请稍后重试。',
    emptyResult: '未找到匹配的软件包',
    notFound: '未找到该软件包',
    downloadPkg: '下载软件包',
    downloadSig: 'PGP 签名 (.sig)',
    version: '版本',
    upstream: '上游主页',
    source: '来源',
    pkgSize: '包大小',
    installSize: '安装大小',
    provides: '提供',
    conflicts: '冲突',
    depends: '依赖',
  },
  en: {
    htmlLang: 'en',
    docTitle: "Clansty's Arch Linux Repository",
    brandName: 'Clansty',
    titleSuffix: "'s Arch Linux Repository",
    introHtml:
      'Personal <a href="https://archlinux.org/" target="_blank" rel="noopener noreferrer">Arch Linux</a> repository providing <b>x86_64 (x86-64-v3)</b> and <b>aarch64</b> packages, automatically built via <a href="https://github.com/clansty/pacman.ltd" target="_blank" rel="noopener noreferrer">GitHub Actions</a> and hosted on Cloudflare R2.',
    stepKeyLabel: '1. Import and trust the signing key',
    stepConfLabel: '2. Add to /etc/pacman.conf',
    copy: 'Copy',
    copied: 'Copied',
    lastUpdated: 'Last updated: ',
    searchPlaceholder: 'Filter packages…',
    colName: 'Name',
    colVersion: 'Version',
    colBuildTime: 'Build Time',
    loading: 'Loading repository info…',
    loadError: 'Failed to load repository info.',
    emptyResult: 'No matching packages',
    notFound: 'Package not found',
    downloadPkg: 'Download package',
    downloadSig: 'PGP signature (.sig)',
    version: 'Version',
    upstream: 'Upstream',
    source: 'Source',
    pkgSize: 'Package size',
    installSize: 'Install size',
    provides: 'Provides',
    conflicts: 'Conflicts',
    depends: 'Depends',
  },
};

const SORT_STORAGE_KEY = 'pacman_ltd_sort';

const state = {
  lang: detectInitialLang(),
  arch: 'x86_64',
  query: '',
  sort: detectInitialSort(),
  selectedPkg: null,
  buildInfo: null,
};

const els = {
  container: document.getElementById('container'),
  brandLink: document.getElementById('brand-link'),
  introText: document.getElementById('intro-text'),
  lastUpdated: document.getElementById('last-updated'),
  archChooser: document.getElementById('arch-chooser'),
  archShadow: document.getElementById('arch-shadow'),
  searchInput: document.getElementById('search-input'),
  statusMessage: document.getElementById('status-message'),
  tableWrap: document.getElementById('table-wrap'),
  tableHead: document.querySelector('.pkg-table thead'),
  tbody: document.getElementById('pkg-tbody'),
  detailPanel: document.getElementById('package-detail'),
  detailBody: document.getElementById('detail-body'),
  closeDetail: document.getElementById('close-detail'),
};

function detectInitialLang() {
  try {
    const saved = localStorage.getItem('pacman_ltd_lang');
    if (saved === 'zh' || saved === 'en') return saved;
  } catch {
    // 忽略隐私模式下 localStorage 读取异常
  }
  return navigator.language.toLowerCase().startsWith('zh') ? 'zh' : 'en';
}

function detectInitialSort() {
  try {
    const saved = localStorage.getItem(SORT_STORAGE_KEY);
    if (saved) {
      const [field, order] = saved.split(':');
      if ((field === 'name' || field === 'buildTime') && (order === 'asc' || order === 'desc')) {
        return { field, order };
      }
    }
  } catch {
    // 忽略隐私模式下 localStorage 读取异常
  }
  return { field: 'name', order: 'asc' };
}

function saveSort(sort) {
  try {
    localStorage.setItem(SORT_STORAGE_KEY, `${sort.field}:${sort.order}`);
  } catch {
    // 忽略写入失败
  }
}

function compareNames(a, b) {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

function comparePackages(a, b, sort) {
  if (sort.field === 'buildTime') {
    const ta = Date.parse(a.buildTime || '');
    const tb = Date.parse(b.buildTime || '');
    const aInvalid = Number.isNaN(ta);
    const bInvalid = Number.isNaN(tb);
    // 缺失或非法构建时间无论升序降序都排在末尾
    if (aInvalid !== bInvalid) return aInvalid ? 1 : -1;
    if (!aInvalid && ta !== tb) {
      return sort.order === 'desc' ? tb - ta : ta - tb;
    }
    return compareNames(a.name, b.name);
  }
  const cmp = compareNames(a.name, b.name);
  return sort.order === 'desc' ? -cmp : cmp;
}

function updateSortHeaders() {
  document.querySelectorAll('.pkg-table th.sortable').forEach((th) => {
    const active = th.dataset.sort === state.sort.field;
    th.classList.toggle('sort-active', active);
    if (!active) {
      th.setAttribute('aria-sort', 'none');
    } else {
      th.setAttribute('aria-sort', state.sort.order === 'asc' ? 'ascending' : 'descending');
    }
  });
}

function escapeHtml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function formatDate(iso) {
  if (!iso) return '-';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '-';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatBytes(raw) {
  const bytes = Number(raw);
  if (!Number.isFinite(bytes) || bytes < 0) return '-';
  if (bytes === 0) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const idx = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  const val = bytes / 1024 ** idx;
  return `${idx === 0 ? val : val.toFixed(2)} ${units[idx]}`;
}

function updateArchShadow() {
  const activeTab = els.archChooser.querySelector(`.arch-tab[data-arch="${state.arch}"]`);
  if (!activeTab) return;
  els.archShadow.style.width = `${activeTab.offsetWidth}px`;
  // arch-shadow 本身带 left: 2px，因此只需减去初始 2px 偏移
  els.archShadow.style.transform = `translateX(${activeTab.offsetLeft - 2}px)`;
}

function applyLanguage() {
  const t = I18N[state.lang];
  document.documentElement.lang = t.htmlLang;
  document.title = t.docTitle;
  if (els.brandLink) els.brandLink.textContent = t.brandName;
  els.introText.innerHTML = t.introHtml;
  els.searchInput.placeholder = t.searchPlaceholder;

  document.querySelectorAll('[data-i18n]').forEach((node) => {
    const key = node.dataset.i18n;
    if (key && key in t) {
      node.textContent = t[key];
    }
  });

  document.querySelectorAll('.lang-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.lang === state.lang);
  });

  renderPackageList();
  renderDetail();
  requestAnimationFrame(updateArchShadow);
}

function renderPackageList() {
  const t = I18N[state.lang];
  updateSortHeaders();
  if (!state.buildInfo) return;

  els.lastUpdated.textContent = `${t.lastUpdated}${formatDate(state.buildInfo.buildTime)}`;

  for (const arch of ['x86_64', 'aarch64']) {
    const countNode = document.getElementById(`count-${arch}`);
    const list = state.buildInfo.packages?.[arch] || [];
    if (countNode) countNode.textContent = `(${list.length})`;
  }

  document.querySelectorAll('.arch-tab').forEach((tab) => {
    const selected = tab.dataset.arch === state.arch;
    tab.classList.toggle('selected', selected);
    tab.setAttribute('aria-selected', String(selected));
  });

  const list = state.buildInfo.packages?.[state.arch] || [];
  const q = state.query.trim().toLowerCase();
  const filtered = q
    ? list.filter(
        (pkg) =>
          pkg.name.toLowerCase().includes(q) ||
          (pkg.base && pkg.base.toLowerCase().includes(q)) ||
          (pkg.desc && pkg.desc.toLowerCase().includes(q)),
      )
    : list;

  if (filtered.length === 0) {
    els.tableWrap.hidden = true;
    els.statusMessage.hidden = false;
    els.statusMessage.textContent = t.emptyResult;
    return;
  }

  els.statusMessage.hidden = true;
  els.tableWrap.hidden = false;

  const sorted = [...filtered].sort((a, b) => comparePackages(a, b, state.sort));

  const activeName = state.selectedPkg?.arch === state.arch ? state.selectedPkg.name : null;
  els.tbody.innerHTML = sorted
    .map((pkg) => {
      const cls = pkg.name === activeName ? ' class="active-row"' : '';
      return `<tr${cls} data-pkg="${escapeHtml(pkg.name)}">
        <td>${escapeHtml(pkg.name)}</td>
        <td>${escapeHtml(pkg.version)}</td>
        <td>${escapeHtml(formatDate(pkg.buildTime))}</td>
      </tr>`;
    })
    .join('');

  requestAnimationFrame(updateArchShadow);
}

function renderTagRow(label, items) {
  if (!Array.isArray(items) || items.length === 0) return '';
  const lis = items.map((item) => `<li>${escapeHtml(item)}</li>`).join('');
  return `<tr><td>${escapeHtml(label)}</td><td><ul class="tag-list">${lis}</ul></td></tr>`;
}

function renderDetail() {
  const t = I18N[state.lang];
  if (!state.selectedPkg) {
    els.container.classList.remove('detail-open');
    els.detailPanel.setAttribute('aria-hidden', 'true');
    els.detailBody.innerHTML = '';
    return;
  }

  els.container.classList.add('detail-open');
  els.detailPanel.setAttribute('aria-hidden', 'false');

  if (!state.buildInfo) {
    els.detailBody.innerHTML = `<p class="status-message">${escapeHtml(t.loading)}</p>`;
    return;
  }

  const { arch, name } = state.selectedPkg;
  const pkg = (state.buildInfo.packages?.[arch] || []).find((p) => p.name === name);
  if (!pkg) {
    els.detailBody.innerHTML = `<h2 class="detail-title">${escapeHtml(name)}</h2><p class="detail-desc">${escapeHtml(t.notFound)}</p>`;
    return;
  }

  const pkgUrl = `/archlinux/${encodeURIComponent(arch)}/${encodeURIComponent(pkg.filename)}`;
  const sigUrl = `${pkgUrl}.sig`;
  const aurTarget = encodeURIComponent(pkg.base || pkg.name);

  els.detailBody.innerHTML = `
    <h2 class="detail-title">${escapeHtml(pkg.name)}</h2>
    <p class="detail-desc">${escapeHtml(pkg.desc || '')}</p>
    <div class="detail-actions">
      <a class="btn-primary" href="${pkgUrl}" download>${escapeHtml(t.downloadPkg)}</a>
      <a class="btn-secondary" href="${sigUrl}" download>${escapeHtml(t.downloadSig)}</a>
    </div>
    <table class="detail-table">
      <tbody>
        <tr><td>${escapeHtml(t.version)}</td><td><code>${escapeHtml(pkg.version)}</code></td></tr>
        ${pkg.url ? `<tr><td>${escapeHtml(t.upstream)}</td><td><a href="${escapeHtml(pkg.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(pkg.url)}</a></td></tr>` : ''}
        ${pkg.isAur ? `<tr><td>${escapeHtml(t.source)}</td><td><a href="https://aur.archlinux.org/packages/${aurTarget}/" target="_blank" rel="noopener noreferrer">AUR</a></td></tr>` : ''}
        <tr><td>${escapeHtml(t.pkgSize)}</td><td>${escapeHtml(formatBytes(pkg.csize))}</td></tr>
        <tr><td>${escapeHtml(t.installSize)}</td><td>${escapeHtml(formatBytes(pkg.isize))}</td></tr>
        ${renderTagRow(t.provides, pkg.provides)}
        ${renderTagRow(t.conflicts, pkg.conflicts)}
        ${renderTagRow(t.depends, pkg.depends)}
      </tbody>
    </table>
  `;
}

function syncFromHash() {
  const raw = window.location.hash.replace(/^#\/?/, '');
  if (!raw) {
    state.selectedPkg = null;
    renderPackageList();
    renderDetail();
    return;
  }
  const [arch, ...rest] = raw.split('/');
  const pkgName = decodeURIComponent(rest.join('/'));
  if ((arch === 'x86_64' || arch === 'aarch64') && pkgName) {
    state.arch = arch;
    state.selectedPkg = { arch, name: pkgName };
    renderPackageList();
    renderDetail();
  }
}

async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  ta.remove();
}

async function loadBuildInfo() {
  const res = await fetch('/build-info.json.gz');
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const buf = new Uint8Array(await res.arrayBuffer());
  // Cloudflare 或浏览器可能已按 Content-Encoding 自动解压，仅在保留 gzip 魔数时再用原生 DecompressionStream
  const isGzip = buf.length >= 2 && buf[0] === 0x1f && buf[1] === 0x8b;
  if (isGzip) {
    const stream = new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'));
    const text = await new Response(stream).text();
    return JSON.parse(text);
  }
  return JSON.parse(new TextDecoder().decode(buf));
}

document.querySelectorAll('.lang-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    const next = btn.dataset.lang;
    if (next !== 'zh' && next !== 'en') return;
    state.lang = next;
    try {
      localStorage.setItem('pacman_ltd_lang', next);
    } catch {
      // 忽略写入失败
    }
    applyLanguage();
  });
});

els.archChooser.addEventListener('click', (event) => {
  const tab = event.target.closest('.arch-tab');
  if (!tab) return;
  const arch = tab.dataset.arch;
  if (arch && arch !== state.arch) {
    state.arch = arch;
    renderPackageList();
  }
});

els.searchInput.addEventListener('input', () => {
  state.query = els.searchInput.value;
  renderPackageList();
});

els.tableHead.addEventListener('click', (event) => {
  const btn = event.target.closest('.sort-btn[data-sort]');
  if (!btn) return;
  const field = btn.dataset.sort;
  if (field !== 'name' && field !== 'buildTime') return;
  if (state.sort.field === field) {
    state.sort = { field, order: state.sort.order === 'asc' ? 'desc' : 'asc' };
  } else {
    state.sort = { field, order: field === 'buildTime' ? 'desc' : 'asc' };
  }
  saveSort(state.sort);
  renderPackageList();
});

els.tbody.addEventListener('click', (event) => {
  const row = event.target.closest('tr[data-pkg]');
  if (!row) return;
  const pkgName = row.dataset.pkg;
  if (!pkgName) return;
  window.location.hash = `#/${state.arch}/${encodeURIComponent(pkgName)}`;
});

els.closeDetail.addEventListener('click', () => {
  window.location.hash = '#/';
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && state.selectedPkg) {
    window.location.hash = '#/';
  }
});

document.querySelectorAll('.copy-btn').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const target = btn.dataset.copyTarget;
    const text = target === 'key' ? KEY_SNIPPET : CONF_SNIPPET;
    await copyText(text);
    const label = btn.querySelector('.copy-label');
    if (label) {
      label.textContent = I18N[state.lang].copied;
      setTimeout(() => {
        label.textContent = I18N[state.lang].copy;
      }, 1200);
    }
  });
});

window.addEventListener('hashchange', syncFromHash);
window.addEventListener('resize', updateArchShadow);

applyLanguage();
updateSortHeaders();
syncFromHash();

loadBuildInfo()
  .then((data) => {
    state.buildInfo = data;
    renderPackageList();
    renderDetail();
  })
  .catch(() => {
    els.statusMessage.hidden = false;
    els.statusMessage.textContent = I18N[state.lang].loadError;
  });

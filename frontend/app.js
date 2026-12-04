/* EH 收藏归档前端：原生 JS，无框架依赖。
   数据策略：后端一次性返回所有 meta.json，前端建内存索引，搜索/筛选全在本地。 */

// 全局错误兜底：脚本任何未捕获错误都显示在页面上，避免静默失效
window.addEventListener('error', (e) => {
  const box = document.getElementById('js-error');
  if (!box) return;
  box.textContent = `脚本错误：${e.message}（${e.filename?.split('/').pop() || ''}:${e.lineno}）`;
  box.classList.remove('hidden');
});

const state = {
  all: [], filtered: [], categories: new Map(),
  activeCategory: null, activeStatus: null, query: '', sort: 'gid',
  config: null, taskTimer: null, loading: true,
  odStatus: null,
};

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));
// 安全绑定：元素不存在时静默跳过，避免单个缺失元素让整个脚本崩溃
function on(sel, evt, fn, opts) {
  const el = $(sel);
  if (el) el.addEventListener(evt, fn, opts);
}

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[c]);
}

async function api(url, options = {}) {
  // 网络层失败（Failed to fetch，常见于 localhost 被代理间歇拦截）自动重试
  let res = null;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      res = await fetch(url, options);
      break;
    } catch (err) {
      if (attempt === 2) throw err;
      await new Promise(r => setTimeout(r, 400 * (attempt + 1)));
    }
  }
  if (res.status === 401 || res.status === 503) {
    location.replace('/static/login.html');
    throw new Error('需要登录');
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    let body = {};
    try { body = await res.json(); msg = body.error || msg; } catch (_) {}
    const err = new Error(msg);
    Object.assign(err, body);  // 保留 need_azure_app / recommended_redirect 等字段
    throw err;
  }
  const ct = res.headers.get('content-type') || '';
  return ct.includes('json') ? res.json() : res.text();
}

let toastTimer;
function toast(msg) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), 2600);
}

async function loadGalleries() {
  state.loading = true;
  showSkeleton();
  try {
    const [items, stats, od] = await Promise.all([
      api('/api/galleries'), api('/api/stats'), api('/api/onedrive/status')
    ]);
    state.all = items;
    state.odStatus = od;
    buildIndex();
    updateStats(stats);
    updateOdBanner(od, stats);
    showDiskInfo(stats);
    updateLastSync(stats);
    state.loading = false;
    applyFilters();
  } catch (err) {
    state.loading = false;
    $('#skeleton-grid').classList.add('hidden');
    $('#empty-title').textContent = '加载失败';
    $('#empty-desc').textContent =
      err.message === 'Failed to fetch'
        ? '浏览器无法连接服务。点右上角 ⚕ 诊断按钮查看具体原因（常见：localhost 被代理拦截）'
        : err.message;
    $('#empty-action').classList.add('hidden');
    $('#empty-retry').style.display = 'inline-block';
    $('#empty').classList.remove('hidden');
  }
}

function buildIndex() {
  state.categories = new Map();
  state.all.forEach((g) => {
    const c = g.favcat || '未分类';
    state.categories.set(c, (state.categories.get(c) || 0) + 1);
  });
  renderCategoryFilters();
  renderStatusFilters();
}

function renderStatusFilters() {
  const box = $('#status-filters');
  if (!box) return;
  const counts = { done: 0, pending: 0, gone: 0, failed: 0 };
  state.all.forEach((g) => {
    const st = (g.onedrive || {}).state || 'pending';
    if (st in counts) counts[st]++;
    else if (st === 'uploading' || st === 'missing') counts.pending++;
  });
  const defs = [['done', '已转存'], ['pending', '未转存'], ['gone', '已下架'], ['failed', '转存失败']];
  box.innerHTML =
    `<button class="chip ${state.activeStatus === null ? 'active' : ''}" data-status="">全部状态<span class="chip-count">${state.all.length}</span></button>` +
    defs.map(([k, label]) =>
      `<button class="chip st-${k} ${state.activeStatus === k ? 'active' : ''}" data-status="${k}">${label}<span class="chip-count">${counts[k]}</span></button>`
    ).join('');
  $$('#status-filters .chip').forEach((btn) => {
    btn.onclick = () => {
      state.activeStatus = btn.dataset.status || null;
      renderStatusFilters();
      applyFilters();
    };
  });
}

function updateStats(stats) {
  $('#stat-total').textContent = stats.total;
  $('#stat-cover').textContent = stats.with_cover;
  $('#stat-cat').textContent = Object.keys(stats.by_category || {}).length;
  const byOd = stats.by_onedrive || {};
  $('#stat-od').textContent = byOd.done || 0;
}

function updateOdBanner(od, stats) {
  const banner = $('#od-banner');
  banner.classList.toggle('connected', !!od.connected);
  $('#od-dot').style.background = od.connected ? 'var(--success)' : '';
  $('#od-banner-title').textContent = od.connected
    ? 'OneDrive 已连接' : 'OneDrive 未连接';
  const byOd = stats?.by_onedrive || {};
  const done = byOd.done || 0, failed = byOd.failed || 0;
  $('#od-banner-sub').textContent = od.connected
    ? `已转存 ${done} 个${failed ? ` · ${failed} 个失败` : ''} · 转存=下载原图打包上传云端，完成后删本地 zip`
    : '① 先抓取收藏夹 → ② 再连接这里转存到云端';
  $('#btn-od-auth').style.display = od.connected ? 'none' : '';
  $('#btn-od-upload-all').style.display = od.connected ? '' : 'none';
  $('#btn-od-verify').style.display = od.connected ? '' : 'none';
}

function renderCategoryFilters() {
  const box = $('#category-filters');
  const cats = Array.from(state.categories.entries()).sort((a, b) => b[1] - a[1]);
  const total = state.all.length;
  box.innerHTML =
    `<button class="chip ${state.activeCategory === null ? 'active' : ''}" data-cat="">全部<span class="chip-count">${total}</span></button>` +
    cats.map(([c, n]) =>
      `<button class="chip ${state.activeCategory === c ? 'active' : ''}" data-cat="${escapeHtml(c)}">${escapeHtml(c)}<span class="chip-count">${n}</span></button>`
    ).join('');
  $$('#category-filters .chip').forEach((btn) => {
    btn.onclick = () => {
      state.activeCategory = btn.dataset.cat || null;
      renderCategoryFilters();
      applyFilters();
    };
  });
}

function applyFilters() {
  const q = state.query.trim().toLowerCase();
  state.filtered = state.all.filter((g) => {
    if (state.activeCategory && (g.favcat || '未分类') !== state.activeCategory) return false;
    if (state.activeStatus) {
      const st = (g.onedrive || {}).state || 'pending';
      const norm = (st === 'uploading' || st === 'missing') ? 'pending' : st;
      if (norm !== state.activeStatus) return false;
    }
    if (!q) return true;
    const haystack = [g.title, g.title_jpn, g.favcat, g.category, (g.tags || []).join(' ')]
      .join(' ').toLowerCase();
    return haystack.includes(q);
  });
  const sorters = {
    gid: (a, b) => Number(b.gid) - Number(a.gid),
    title: (a, b) => (a.title || '').localeCompare(b.title || ''),
    posted: (a, b) => Number(b.posted || 0) - Number(a.posted || 0),
    pages: (a, b) => Number(b.filecount || 0) - Number(a.filecount || 0),
  };
  state.filtered.sort(sorters[state.sort] || sorters.gid);
  render();
}

function showSkeleton() {
  $('#gallery-grid').innerHTML = '';
  $('#empty').classList.add('hidden');
  const skel = $('#skeleton-grid');
  skel.innerHTML = Array.from({ length: 8 }, () =>
    `<div class="skeleton-card"><div class="skeleton-media skeleton"></div><div class="skeleton-line skeleton" style="width:85%"></div><div class="skeleton-line skeleton" style="width:55%"></div></div>`
  ).join('');
  skel.classList.remove('hidden');
}

function render() {
  $('#skeleton-grid').classList.add('hidden');
  $('#result-count').textContent = `${state.filtered.length} / ${state.all.length} 个画廊`;
  const grid = $('#gallery-grid');
  if (!state.filtered.length) {
    grid.innerHTML = '';
    $('#empty-title').textContent = state.query ? '没有匹配的结果' : '还没有数据';
    $('#empty-desc').textContent = state.query ? '试试换个关键词' : '点右上角「同步收藏」开始归档';
    $('#empty-action').classList.toggle('hidden', !!state.query);
    $('#empty').classList.remove('hidden');
    return;
  }
  $('#empty').classList.add('hidden');
  grid.innerHTML = state.filtered.map((g) => {
    const media = g.has_cover
      ? `<img class="card-cover" src="/api/cover/${g.gid}" alt="" loading="lazy">`
      : `<div class="card-placeholder">NO COVER</div>`;
    const badge = g.state === 'failed'
      ? '<span class="card-badge failed">失败</span>'
      : g.state === 'done'
        ? '<span class="card-badge done">已归档</span>'
        : '';
    const site = g.source_site === 'ex'
      ? '<span class="card-site ex">里站</span>'
      : '<span class="card-site">表站</span>';
    const odState = (g.onedrive || {}).state;
    const odBadge = odState === 'done'
      ? '<span class="card-od">☁ 已转存</span>'
      : odState === 'gone'
        ? '<span class="card-badge od-gone">已下架</span>'
        : odState === 'failed'
          ? '<span class="card-badge od-failed">转存失败</span>'
          : odState === 'uploading'
            ? '<span class="card-badge" style="color:var(--warning)">⟳ 转存中…</span>'
            : '';
    return `<article class="card" data-gid="${g.gid}">
      <div class="card-media">${media}${badge}${site}${odBadge}</div>
      <div class="card-body">
        <div class="card-title">${escapeHtml(g.title || g.title_jpn || `gid ${g.gid}`)}</div>
        <div class="card-meta">
          <span class="cat-tag">${escapeHtml(g.favcat || '未分类')}</span>
          <span class="page-count">${g.filecount || '?'} 页</span>
        </div>
      </div>
    </article>`;
  }).join('');
  $$('.card').forEach((card) => {
    card.onclick = () => {
      if (batchMode) toggleBatchSelect(card.dataset.gid, card);
      else openModal(card.dataset.gid);
    };
    card.classList.toggle('selected', batchSelected.has(card.dataset.gid));
  });
}

// ---- 批量操作 ----
let batchMode = false;
const batchSelected = new Set();
function updateBatchBar() {
  $('#batch-count').textContent = `已选 ${batchSelected.size} 个`;
  $('#batch-upload').disabled = batchSelected.size === 0;
  $('#batch-download').disabled = batchSelected.size === 0;
  $('#batch-delete').disabled = batchSelected.size === 0;
}
function toggleBatchSelect(gid, card) {
  if (batchSelected.has(gid)) { batchSelected.delete(gid); card.classList.remove('selected'); }
  else { batchSelected.add(gid); card.classList.add('selected'); }
  updateBatchBar();
}
function exitBatchMode() {
  batchMode = false;
  batchSelected.clear();
  $('#batchbar').classList.add('hidden');
  $('#btn-batch-mode').classList.remove('active');
  $$('.card').forEach(c => c.classList.remove('selected'));
}
function enterBatchMode() {
  batchMode = true;
  $('#batchbar').classList.remove('hidden');
  $('#btn-batch-mode').classList.add('active');
  updateBatchBar();
}
on('#btn-batch-mode', 'click', () => {
  if (batchMode) exitBatchMode(); else enterBatchMode();
});
on('#batch-all', 'click', () => {
  const cards = $$('.card');
  if (batchSelected.size === cards.length) { batchSelected.clear(); }
  else { cards.forEach(c => batchSelected.add(c.dataset.gid)); }
  cards.forEach(c => c.classList.toggle('selected', batchSelected.has(c.dataset.gid)));
  updateBatchBar();
});
on('#batch-upload', 'click', () => openArchiveModal([...batchSelected]));
on('#batch-download', 'click', async () => {
  try {
    const res = await api('/api/batch/download', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ gids: [...batchSelected] }),
    });
    updateTaskBar(res.task); $('#task-panel').classList.remove('hidden'); pollTask();
    toast(`已提交 ${res.count} 个下载`);
    exitBatchMode();
  } catch (err) { toast(err.message); }
});
on('#batch-delete', 'click', async () => {
  if (!confirm(`确定取消收藏选中的 ${batchSelected.size} 个画廊吗？\n\n① 从 EH 网站移除收藏（失败则保留本地，不会假取消）\n② 删除本地数据；已转存的会同时删除 OneDrive 文件\n\n此操作不可恢复。`)) return;
  try {
    const res = await api('/api/batch/delete', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ gids: [...batchSelected], delete_remote: true }),
    });
    updateTaskBar(res.task); $('#task-panel').classList.remove('hidden'); pollTask();
    toast(`已提交 ${res.count} 个取消收藏`);
    exitBatchMode();
  } catch (err) { toast(err.message); }
});
on('#batch-exit', 'click', exitBatchMode);

function openModal(gid) {
  const g = state.all.find((x) => x.gid === gid);
  if (!g) return;
  const hasCover = !!g.has_cover;
  $('#modal-cover').classList.toggle('hidden', !hasCover);
  $('#modal-cover-missing').classList.toggle('hidden', hasCover);
  if (hasCover) $('#modal-cover').src = `/api/cover/${g.gid}`;
  $('#modal-title').textContent = g.title || g.title_jpn || `gid ${g.gid}`;
  $('#modal-title-jpn').textContent = g.title_jpn && g.title_jpn !== g.title ? g.title_jpn : '';
  const odState = (g.onedrive || {}).state;
  const meta = [
    ['分类', g.favcat || '未分类'],
    ['站点', g.source_site === 'ex' ? '里站 ExHentai' : '表站 E-Hentai'],
    ['页数', g.filecount || '?'],
    ['评分', g.rating || '—'],
    ['状态', g.state || 'pending'],
    ['OneDrive', ({ done: '已转存', gone: '原画廊已从 EH 删除', failed: '转存失败', uploading: '上传中', pending: '未转存' })[odState] || '未转存'],
    ['GID', g.gid],
  ];
  const odErr = (g.onedrive || {}).error;
  if (odErr && (odState === 'failed' || odState === 'gone' || odState === 'missing')) {
    meta.push(['失败原因', odErr]);
  }
  $('#modal-meta').innerHTML = meta.map(([k, v]) =>
    `<div class="meta-item"><div class="meta-key">${k}</div><div class="meta-val">${escapeHtml(v)}</div></div>`
  ).join('');
  $('#modal-tags').innerHTML = (g.tags || []).slice(0, 40).map(
    (t) => `<span class="tag">${escapeHtml(t)}</span>`
  ).join('') || '<span class="muted">无标签</span>';
  const host = g.source_site === 'ex' ? 'exhentai.org' : 'e-hentai.org';
  $('#link-origin').href = `https://${host}/g/${g.gid}/${g.token || ''}/`;
  $('#btn-download-local').dataset.gid = g.gid;
  $('#btn-od-upload-one').dataset.gid = g.gid;
  $('#btn-view-online').dataset.gid = g.gid;
  $('#btn-delete-gallery').dataset.gid = g.gid;
  $('#btn-delete-gallery').dataset.remote = odState === 'done' ? '1' : '';
  $('#btn-delete-gallery').textContent = odState === 'done' ? '取消收藏（含云端文件）' : '取消收藏';
  // 已转存的不允许重复提交
  $('#btn-od-upload-one').disabled = odState === 'done';
  $('#btn-od-upload-one').textContent = odState === 'done'
    ? '☁ 已转存' : '☁ 转存到 OneDrive';
  // 打开 OneDrive 文件按钮：done/missing 时显示
  const openBtn = $('#btn-od-open');
  openBtn.style.display = (odState === 'done' || odState === 'missing') ? '' : 'none';
  openBtn.dataset.gid = g.gid;
  openBtn.textContent = odState === 'missing' ? '⚠ 检查 OneDrive 文件' : '↗ 打开 OneDrive 文件';
  $('#modal').classList.remove('hidden');
  document.body.style.overflow = 'hidden';
}

function closeModal() {
  $('#modal').classList.add('hidden');
  document.body.style.overflow = '';
}

async function openSettings() {
  try {
    state.config = await api('/api/config');
    $('#cfg-proxy').value = state.config.proxy || '';
    $('#cfg-delay').value = state.config.delay ?? 1.5;
    const sched = state.config.schedule || {};
    $('#cfg-max-pages').value = state.config.max_pages ?? 0;
    $('#cfg-download-delay').value = state.config.download_delay ?? 0.15;
    $('#cfg-download-workers').value = state.config.download_workers ?? 2;
    $('#cfg-stall-timeout').value = state.config.stall_timeout_sec ?? 600;
    $('#cfg-serial-mode').checked = !!state.config.serial_mode;
    $('#cfg-io-guard').checked = state.config.io_guard_enabled !== false;
    $('#cfg-fadvise').checked = !!state.config.fadvise_enabled;
    $('#cfg-pages-concurrency').value = state.config.pages_fetch_concurrency ?? 3;
    $('#cfg-pages-throttle').value = state.config.pages_fetch_throttle ?? 0.3;
    $('#cfg-max-pages-filter').value = state.config.max_pages_filter ?? 500;
    $('#cfg-io-high').value = state.config.io_guard_high ?? 55;
    $('#cfg-io-low').value = state.config.io_guard_low ?? 20;
    $('#cfg-sched-enabled').checked = !!sched.enabled;
    $('#cfg-sched-hours').value = sched.interval_hours ?? 24;
    $('#cfg-next-sync').textContent = sched.enabled && sched.next_run
      ? `下次同步：${new Date(sched.next_run * 1000).toLocaleString('zh-CN')}`
      : '定时同步未开启';
    $('#cfg-min-free').value = state.config.min_free_gb ?? 5;
    if (sched.next_run) {
      $('#sched-hint').textContent = `下次同步：${new Date(sched.next_run * 1000).toLocaleString('zh-CN')}`;
    }
    const od = state.config.onedrive || {};
    $('#cfg-od-provider').value = od.provider || 'global';
    $('#cfg-od-folder').value = od.folder || 'EH Archive';
    $('#cfg-od-redirect').value = od.redirect_uri || '';
    $('#cfg-od-quality').value = od.quality || 'original';
    $('#od-hint').textContent = od.provider === 'cn'
      ? '世纪互联只支持组织账号。需要填自己的 Azure 应用。'
      : '';
    // 检测访问模式：域名访问用粘贴授权码（无需 Azure 应用）
    try {
      const mode = await api('/api/onedrive/mode');
      const warn = $('#od-mode-warning');
      if (mode.needs_azure_app) {
        warn.classList.remove('hidden');
        $('#od-hint').textContent = `域名访问（${mode.host}）：点「连接 OneDrive」→ 登录微软 → 把地址栏整段网址粘回弹窗，无需注册 Azure 应用。`;
      } else {
        warn.classList.add('hidden');
        $('#od-hint').textContent = '点顶部「连接 OneDrive」→ 微软登录 → 同意即可。';
      }
    } catch (_) {}
    const required = {
      e: ['ipb_member_id', 'ipb_pass_hash', 'star'],
      ex: ['ipb_member_id', 'ipb_pass_hash', 'igneous', 'star'],
    };
    $('#cookie-forms').innerHTML = '<div class="cookie-grid">' + Object.keys(required).map((site) => {
      const existing = state.config.sites?.[site]?.cookies || {};
      return `<div class="site-block"><h4>${site === 'ex' ? '里站 EXHENTAI' : '表站 E-HENTAI'}</h4>` +
        required[site].map((k) =>
          `<label>${k}</label><input type="password" id="cookie-${site}-${k}" value="${escapeHtml(existing[k] || '')}" placeholder="${existing[k] ? '已保存，留空不修改' : ''}" autocomplete="off">`
        ).join('') + `</div>`;
    }).join('') + '</div>';
    $('#settings').classList.remove('hidden');
    document.body.style.overflow = 'hidden';
  } catch (err) { toast(`读取配置失败：${err.message}`); }
}

function closeSettings() {
  $('#settings').classList.add('hidden');
  document.body.style.overflow = '';
}

async function saveSettings() {
  const status = $('#save-status');
  status.textContent = '保存中…';
  try {
    for (const site of ['e', 'ex']) {
      const cookies = {};
      // 支持整段粘贴：任一个输入框里出现 k=v; k2=v2 格式时先解析
      const parsed = {};
      ['ipb_member_id', 'ipb_pass_hash', 'igneous', 'star'].forEach((k) => {
        const input = $(`#cookie-${site}-${k}`);
        const v = input?.value.trim() || '';
        if (!v) return;
        if (/[=;]/.test(v)) {
          v.split(/[;\n]+/).forEach(part => {
            const [key, ...rest] = part.trim().split('=');
            const kk = key.trim();
            if (kk && rest.length && ['ipb_member_id','ipb_pass_hash','igneous','star'].includes(kk)) {
              parsed[kk] = rest.join('=').trim();
            }
          });
        }
      });
      Object.assign(cookies, parsed);
      ['ipb_member_id', 'ipb_pass_hash', 'igneous', 'star'].forEach((k) => {
        const input = $(`#cookie-${site}-${k}`);
        const v = input?.value.trim() || '';
        if (v && !/[=;]/.test(v) && !v.includes('*')) cookies[k] = v;
      });
      if (Object.keys(cookies).length) {
        await api('/api/config/cookie', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ site, cookies }),
        });
      }
    }
    await api('/api/config/basic', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        max_pages: Number($('#cfg-max-pages').value) || 0,
        delay: Math.max(0.5, Number($('#cfg-delay').value) || 1.5),
        download_delay: Math.max(0, Number($('#cfg-download-delay').value) || 0),
        download_workers: Math.max(1, Math.min(16, Number($('#cfg-download-workers').value) || 2)),
        stall_timeout_sec: Math.max(60, Math.min(3600, Number($('#cfg-stall-timeout').value) || 600)),
        serial_mode: $('#cfg-serial-mode').checked,
        io_guard_enabled: $('#cfg-io-guard').checked,
        fadvise_enabled: $('#cfg-fadvise').checked,
        pages_fetch_concurrency: Math.max(1, Math.min(8, Number($('#cfg-pages-concurrency').value) || 3)),
        pages_fetch_throttle: Math.max(0, Math.min(3, Number($('#cfg-pages-throttle').value) || 0)),
        max_pages_filter: Math.max(0, Number($('#cfg-max-pages-filter').value) || 0),
        io_guard_high: Math.max(5, Math.min(100, Number($('#cfg-io-high').value) || 55)),
        io_guard_low: Math.max(1, Math.min(90, Number($('#cfg-io-low').value) || 20)),
      }),
    });
    await api('/api/config/schedule', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        enabled: $('#cfg-sched-enabled').checked,
        interval_hours: Number($('#cfg-sched-hours').value) || 24,
      }),
    });
    await api('/api/config/storage', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ min_free_gb: Number($('#cfg-min-free').value) || 5 }),
    });
    const odBody = {
      provider: $('#cfg-od-provider').value,
      folder: $('#cfg-od-folder').value.trim() || 'EH Archive',
      redirect_uri: $('#cfg-od-redirect').value.trim(),
      quality: $('#cfg-od-quality').value,
    };
    await api('/api/config/onedrive', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(odBody),
    });
    status.textContent = '已保存';
    toast('设置已保存（代理需改配置文件后重启）');
  } catch (err) {
    status.textContent = '保存失败';
    toast(`保存失败：${err.message}`);
  }
}

async function startSync() {
  try {
    const res = await api('/api/sync', { method: 'POST' });
    if (res.task) updateTaskBar(res.task);
    $('#task-panel').classList.remove('hidden');
    toast('同步任务已启动');
    pollTask();
  } catch (err) { toast(`启动失败：${err.message}`); }
}

function updateTaskBar(t) {
  $('#task-message').textContent = t.error ? `失败：${t.error}` : (t.message || '处理中…');
  $('#task-stage').textContent = t.stage ? `[${t.stage}]` : (t.queued ? '[排队中]' : '');
  const unit = t.type === 'upload' || t.type === 'verify' || t.type === 'delete' ? '本' : '项';
  $('#task-count').textContent = t.total ? `${t.count || 0}/${t.total} ${unit}` : (t.count ? `${t.count} ${unit}` : '');
  $('#task-pct').textContent = t.percent ? `${t.percent}%` : '';
  $('#btn-sync').disabled = false;  // 任务可排队，不再禁用
  $('#task-bar').style.width = `${Math.max(0, Math.min(100, t.percent || 0))}%`;
  renderQueue(t.queue || []);
  renderTaskDetail(t);
}
function formatElapsed(sec) {
  if (!sec || sec < 0) return '';
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  return m ? `${m}分${s}秒` : `${s}秒`;
}
function renderTaskDetail(t) {
  const box = $('#task-detail');
  if (!box) return;
  // 方式
  $('#task-method').textContent = t.method || (t.type === 'sync' ? '抓取收藏夹' : t.type || '');
  // 耗时
  const elapsed = t.started_at ? formatElapsed(Date.now()/1000 - t.started_at) : '';
  $('#task-elapsed').textContent = `${t.queue_pos ? `第 ${t.queue_pos} 位 · ` : ''}${elapsed ? `已运行 ${elapsed}` : ''}`;
  // 轨道
  const tracks = t.tracks || {};
  let html = '';
  if (tracks.download || tracks.upload) {
    const row = (key, label, icon) => {
      const x = tracks[key];
      if (!x) return '';
      const pct = x.percent || 0;
      const title = escapeHtml(x.title || '');
      return `<div class="task-track">
        <span class="task-track-label">${icon} ${label}</span>
        <span class="task-track-title" title="${title}">${title || x.gid || ''}</span>
        <span class="task-track-stage">${escapeHtml(x.stage || '')}${x.speed ? ` <b class="task-speed">${escapeHtml(x.speed)}</b>` : ''}</span>
        <span class="task-track-pct">${pct}%</span>
        <div class="task-track-bar"><div style="width:${Math.max(0,Math.min(100,pct))}%"></div></div>
      </div>`;
    };
    html = row('download', '下载', '↓') + row('upload', '上传', '↑');
  } else {
    // 单轨任务（同步/核对/下载/删除）：用当前状态
    html = `<div class="task-track">
      <span class="task-track-label">◉ 任务</span>
      <span class="task-track-title">${escapeHtml(t.message || '')}</span>
      <span class="task-track-stage">${escapeHtml(t.stage || '')}</span>
      <span class="task-track-pct">${t.percent || 0}%</span>
      <div class="task-track-bar"><div style="width:${Math.max(0,Math.min(100,t.percent||0))}%"></div></div>
    </div>`;
  }
  $('#task-tracks').innerHTML = html;
}
function renderQueue(queue) {
  const bar = $('#queuebar');
  if (!bar) return;
  bar.classList.toggle('hidden', queue.length === 0);
  $('#queue-count').textContent = queue.length ? `(${queue.length})` : '';
  $('#queue-list').innerHTML = queue.map((it, i) =>
    `<div class="queue-item"><span class="queue-order">${i + 1}</span><span class="queue-label">${escapeHtml(it.label || it.type)}</span><button class="queue-cancel" data-id="${it.id}" title="取消排队">×</button></div>`
  ).join('');
  $$('.queue-cancel').forEach(b => {
    b.onclick = async () => {
      try { await api(`/api/task/queue/cancel/${b.dataset.id}`, {method:'POST', body:'{}'}); }
      catch (err) { toast(err.message); }
    };
  });
}

function pollTask() {
  if (state.taskTimer) clearInterval(state.taskTimer);
  state.taskTimer = setInterval(async () => {
    try {
      const t = await api('/api/task');
      updateTaskBar(t);
      if (!t.running) {
        clearInterval(state.taskTimer);
        state.taskTimer = null;
        $('#task-bar').style.width = '100%';
        setTimeout(() => $('#task-panel').classList.add('hidden'), 2000);
        await loadGalleries();
        toast(t.error ? '同步失败' : '同步完成');
      }
    } catch (_) {}
  }, 1500);
}

async function downloadLocal() {
  const gid = $('#btn-download-local').dataset.gid;
  try {
    const res = await api(`/api/download/${gid}`, {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}',
    });
    closeModal();
    $('#task-panel').classList.remove('hidden');
    toast('开始从 OneDrive 下载到本地');
    pollDownload(gid);
  } catch (err) { toast(`下载失败：${err.message}`); }
}

function pollDownload(gid) {
  if (state.taskTimer) clearInterval(state.taskTimer);
  let tries = 0;
  state.taskTimer = setInterval(async () => {
    try {
      const t = await api('/api/task');
      updateTaskBar(t);
      if (!t.running) {
        clearInterval(state.taskTimer);
        state.taskTimer = null;
        if (t.error) {
          toast(`下载失败：${t.error}`);
        } else {
          toast('下载完成，已开始浏览器下载');
          const a = document.createElement('a');
          a.href = `/api/archive/${gid}`;
          a.download = '';
          document.body.appendChild(a);
          a.click();
          document.body.removeChild(a);
        }
        loadGalleries();
      }
      if (++tries > 300) { clearInterval(state.taskTimer); state.taskTimer = null; }
    } catch (_) {}
  }, 1000);
}

async function openDiag() {
  $('#diag-modal').classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  await runDiag();
}

function closeDiag() {
  $('#diag-modal').classList.add('hidden');
  document.body.style.overflow = '';
}

async function runDiag() {
  const content = $('#diag-content');
  content.innerHTML = '<div class="muted" style="padding:30px;text-align:center">检测中，正在访问 EH 站点确认状态…</div>';
  $('#diag-summary').innerHTML = '';
  try {
    const data = await api('/api/diagnostics');
    const s = data.summary || {};
    $('#diag-summary').innerHTML = `
      <div class="diag-count ok"><div class="num">${s.ok || 0}</div><div class="lbl">正常</div></div>
      <div class="diag-count warn"><div class="num">${s.warn || 0}</div><div class="lbl">需注意</div></div>
      <div class="diag-count error"><div class="num">${s.error || 0}</div><div class="lbl">异常</div></div>`;
    const icons = { ok: '✓', warn: '!', error: '×', skip: '—' };
    content.innerHTML = (data.sections || []).map(sec => `
      <div class="diag-section">
        <div class="diag-section-title">${escapeHtml(sec.section)}</div>
        ${(sec.items || []).map(it => `
          <div class="diag-item ${it.status}">
            <div class="diag-icon">${icons[it.status] || '·'}</div>
            <div class="diag-item-body">
              <div class="diag-item-name">${escapeHtml(it.name)}</div>
              <div class="diag-item-detail">${escapeHtml(it.detail)}</div>
              ${it.hint ? `<div class="diag-item-hint">↳ ${escapeHtml(it.hint)}</div>` : ''}
            </div>
          </div>`).join('')}
      </div>`).join('');
  } catch (err) {
    content.innerHTML = `<div class="diag-item error"><div class="diag-icon">×</div><div class="diag-item-body">
      <div class="diag-item-name">诊断请求失败</div><div class="diag-item-detail">${escapeHtml(err.message)}</div>
      <div class="diag-item-hint">如果显示 Failed to fetch，检查浏览器是否把 localhost 走了代理</div>
    </div></div>`;
  }
}

// ---- OneDrive 文件夹浏览器 ----
let folderPath = '';
async function browseFolders(path) {
  folderPath = path || '';
  $('#folder-current').textContent = '/' + folderPath;
  // 同步输入框：当前浏览到哪，保存文件夹就是哪（多级路径不会丢）
  $('#cfg-od-folder').value = folderPath;
  const list = $('#folder-list');
  list.innerHTML = '<div class="folder-empty">加载中…</div>';
  try {
    const data = await api('/api/onedrive/folders?path=' + encodeURIComponent(folderPath));
    if (!data.folders?.length) {
      list.innerHTML = '<div class="folder-empty">此目录没有子文件夹</div>';
      return;
    }
    list.innerHTML = data.folders.map(f =>
      `<div class="folder-item" data-path="${escapeHtml(f.path)}">▸ ${escapeHtml(f.name)}</div>`
    ).join('');
    $$('.folder-item').forEach(el => {
      // 单击即进入目录：browseFolders 会同步 folderPath + 输入框 + 列表，
      // 避免「选中子目录但当前目录没变」导致点「选择当前目录」时被旧路径覆盖成单级
      el.onclick = () => browseFolders(el.dataset.path);
    });
  } catch (err) {
    list.innerHTML = `<div class="folder-empty">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

async function odVerify() {
  try {
    const res = await api('/api/onedrive/verify', {
      method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}',
    });
    if (res.task) updateTaskBar(res.task);
    $('#task-panel').classList.remove('hidden');
    toast('开始核对远端文件');
    pollTask();
  } catch (err) { toast(`核对失败：${err.message}`); }
}

function showDiskInfo(stats) {
  const d = stats.disk || {};
  if (d.free_gb == null) { $('#disk-info').textContent = '无法读取磁盘信息'; return; }
  $('#disk-info').innerHTML =
    `磁盘剩余 <b style="color:var(--text)">${d.free_gb} GB</b> / ${d.total_gb} GB（已用 ${d.used_pct}%）　本地 zip ${stats.local_archives_size || '0 B'}` +
    `<div class="disk-bar"><div class="disk-bar-fill" style="width:${d.used_pct}%"></div></div>`;
}

function updateLastSync(stats) {
  const el = $('#last-sync-info');
  const s = stats.last_sync, u = stats.last_upload;
  if (!s && !u) { el.textContent = '还没有同步记录'; return; }
  const parts = [];
  if (s) parts.push(`① 抓取收藏夹：${s.time} · ${s.count} 个${s.trigger_label ? `（${s.trigger_label}）` : ''}`);
  if (u) parts.push(`② 转存 OneDrive：${u.time} · ${u.count} 个`);
  const sched = stats.scheduler;
  if (sched?.enabled && sched.next_run_str) {
    parts.push(`⏰ 下次定时同步：${sched.next_run_str}（每 ${sched.interval_hours} 小时）`);
  }
  el.innerHTML = parts.map(p => `<div>${escapeHtml(p)}</div>`).join('');
}

async function showHistory() {
  $('#history-modal').classList.remove('hidden');
  const body = $('#history-body');
  body.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const records = await api('/api/history');
    const labels = { sync: '① 抓取收藏夹', upload: '② 转存 OneDrive', download: '下载到本地', verify: '核对远端' };
    if (!records.length) { body.innerHTML = '<div class="muted">还没有记录</div>'; return; }
    body.innerHTML = records.slice(0, 30).map(r =>
      `<div class="diag-item ok" style="margin-bottom:6px">
        <div class="diag-icon">${r.action === 'sync' ? '①' : r.action === 'upload' ? '②' : '·'}</div>
        <div class="diag-item-body">
          <div class="diag-item-name">${escapeHtml(labels[r.action] || r.action)} · ${r.count} 个
            ${r.trigger_label ? `<span class="trigger-badge trigger-${escapeHtml(r.trigger || '')}">${escapeHtml(r.trigger_label)}</span>` : ''}
          </div>
          <div class="diag-item-detail">${escapeHtml(r.time_str)} ${escapeHtml(r.detail)}</div>
          ${r.gids?.length ? `<div class="muted" style="font-size:10px;margin-top:3px">gid: ${escapeHtml(r.gids.slice(0,8).join(', '))}${r.gids.length > 8 ? ` …共 ${r.gids.length} 个` : ''}</div>` : ''}
        </div>
      </div>`
    ).join('');
  } catch (err) { body.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`; }
}
function closeHistory() { $('#history-modal').classList.add('hidden'); }

let ehQuotaTimer = null;
let ehAccountCache = null;  // 横幅与详情共用同一份查询结果，避免时间差导致状态不一致
async function autoFetchEhQuota(force = false) {
  const text = $('#eh-quota-text');
  try {
    // 详情打开时可强制刷新；平时用缓存避免频繁请求
    const d = (force || !ehAccountCache) ? await api('/api/eh/account?site=e') : ehAccountCache;
    ehAccountCache = d;
    const lim = d.limits || {};
    const bal = d.balance || {};
    text.style.color = '';  // 重置上次可能设置的告警色
    text.title = '';
    if (lim.mode === 'account' && lim.used != null && lim.limit != null) {
      const pct = Math.min(100, Math.round(lim.used * 100 / lim.limit));
      text.textContent = `${lim.used.toLocaleString()} / ${lim.limit.toLocaleString()}（剩 ${(lim.limit - lim.used).toLocaleString()}）`;
      $('#eh-quota-mini').style.display = '';
      $('#eh-quota-fill').style.width = `${pct}%`;
      $('#eh-quota-fill').style.background = pct > 85 ? 'var(--danger)' : pct > 60 ? 'var(--warning)' : 'var(--success)';
    } else if (lim.mode === 'ip') {
      // 精确判断：「未受限」也包含「受限」二字，必须排除，否则永远误报受限
      const note = lim.note || '';
      const restricted = /受限|限制/.test(note) && !/未受限|未限制|不受限/.test(note);
      text.textContent = restricted ? 'IP 制 · ⚠ 当前受限' : 'IP 制 · 未受限';
      text.style.color = restricted ? 'var(--danger)' : 'var(--success)';
      $('#eh-quota-mini').style.display = 'none';
    } else {
      // 显示具体失败原因：优先用 access_state 明确分类
      const st = d.access_state;
      if (st === 'ip_limited' || st === 'ip_banned') {
        text.textContent = st === 'ip_limited' ? '⚠ EH IP 限流' : '⛔ EH 拒绝访问';
        text.style.color = 'var(--danger)';
        text.title = d.access_detail || '点击查看详情';
      } else if (st === 'cookie_invalid') {
        text.textContent = '🔑 EH Cookie 失效';
        text.style.color = 'var(--warning)';
        text.title = '到设置页重新填写 Cookie';
      } else if (st === 'network_error') {
        text.textContent = '⚡ EH 连接失败';
        text.style.color = 'var(--warning)';
        text.title = d.access_detail || '';
      } else {
      const errs = d.errors || [];
      const homeErr = errs.find(e => e.startsWith('home.php')) || errs[0];
      if (homeErr) {
        const m = homeErr.match(/HTTP\s+(\d+)/);
        const code = m ? m[1] : '';
        if (code === '429' || code === '403') {
          text.textContent = `EH 拒绝访问 (HTTP ${code})`;
          text.style.color = 'var(--danger)';
          text.title = '可能 IP 被限流/封禁：暂停请求或换出口 IP；点「详情」查看';
        } else if (/timed out|timeout|refused|unreachable|网络/i.test(homeErr)) {
          text.textContent = 'EH 连接失败';
          text.style.color = 'var(--warning)';
          text.title = homeErr;
        } else {
          text.textContent = '额度获取失败';
          text.style.color = 'var(--warning)';
          text.title = homeErr;
        }
      } else {
        text.textContent = '无法获取额度';
        text.title = 'EH 首页未返回可识别的额度信息，可能 Cookie 失效或页面改版';
      }
      }
    }
    if (bal.gp != null) text.title = `GP ${bal.gp.toLocaleString()} · Credits ${(bal.credits||0).toLocaleString()} · Hath ${(bal.hath||0).toLocaleString()}`;
  } catch (err) {
    text.textContent = '额度查询失败';
    text.title = err.message;
  }
}

async function odTokenExport() {
  try {
    const data = await api('/api/onedrive/token/export');
    const text = JSON.stringify(data, null, 2);
    // 优先用剪贴板 API，失败则显示在文本框供手动复制
    try {
      await navigator.clipboard.writeText(text);
      toast('token 已复制到剪贴板，粘到服务器设置页即可');
    } catch (_) {
      $('#od-token-import').value = text;
      toast('已填入下方文本框，请手动复制');
    }
  } catch (err) { toast(`导出失败：${err.message}`); }
}

async function odTokenImport(text) {
  const raw = (text ?? $('#od-token-import').value).trim();
  if (!raw) { toast('请先粘贴 token JSON'); return; }
  try {
    const res = await api('/api/onedrive/token/import', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ token: raw }),
    });
    toast(res.message || '导入成功');
    $('#od-token-import').value = '';
    closeSettings();
    await loadGalleries();
  } catch (err) { toast(`导入失败：${err.message}`); }
}

async function showEhAccount() {
  $('#eh-modal').classList.remove('hidden');
  const body = $('#eh-account-body');
  body.innerHTML = '<div class="muted">查询中（会访问 EH 账号页）…</div>';
  try {
    // 强制刷新并写入共享缓存，同时更新横幅 → 两处状态永远一致
    await autoFetchEhQuota(true);
    const d = ehAccountCache;
    const lim = d.limits || {};
    const bal = d.balance || {};
    let html = '';
    if (lim.mode === 'account' && lim.used != null && lim.limit != null) {
      const pct = Math.min(100, Math.round(lim.used * 100 / lim.limit));
      const left = lim.limit - lim.used;
      html += `<div class="quota-card">
        <div class="quota-title">图片额度（账户制）</div>
        <div class="quota-num">${lim.used.toLocaleString()} <span>/ ${lim.limit.toLocaleString()}</span></div>
        <div class="task-progress"><div class="task-bar" style="width:${pct}%"></div></div>
        <div class="muted" style="margin-top:6px">剩余 ${left.toLocaleString()} 点（已用 ${pct}%）${lim.reset_cost_gp ? ` · 重置需 ${lim.reset_cost_gp.toLocaleString()} GP` : ''}</div>
      </div>`;
    } else {
      // 额度解析不出时，用 access_state 明确告诉用户是 IP 问题还是 Cookie 问题
      const stateInfo = {
        ip_limited: ['⚠ IP 被限流（临时）', 'EH 请求频率超限。暂停 EH 请求 30–60 分钟，或到设置页换代理出口 IP。', 'var(--danger)'],
        ip_banned: ['⛔ IP/账号被封', 'EH 明确拒绝了访问。换出口 IP；若怀疑账号问题请查 EH 站内通知。', 'var(--danger)'],
        cookie_invalid: ['🔑 Cookie 失效', 'EH 返回登录页或未登录提示。请到设置页重新填写该站 Cookie。', 'var(--warning)'],
        network_error: ['⚡ 网络连接失败', '无法连接 EH（超时/拒绝）。检查服务器网络或代理配置。', 'var(--warning)'],
        unknown: ['? 状态不明确', (d.access_detail || '无法解析额度信息'), 'var(--muted)'],
      };
      const st = stateInfo[d.access_state] || stateInfo.unknown;
      html += `<div class="quota-card">
        <div class="quota-title" style="color:${st[2]}">${st[0]}</div>
        <div style="font-size:13px;line-height:1.7;margin-top:6px">${escapeHtml(st[1])}</div>
        ${lim.note ? `<div class="muted" style="margin-top:6px">${escapeHtml(lim.note)}</div>` : ''}
        ${lim.unlock_cost_gp ? `<div class="muted" style="margin-top:8px">可花 ${lim.unlock_cost_gp.toLocaleString()} GP 解锁 24 小时高分辨率额度</div>` : ''}
      </div>`;
    }
    const balItems = [
      ['GP', bal.gp != null ? bal.gp.toLocaleString() : '—'],
      ['Credits', bal.credits != null ? bal.credits.toLocaleString() : '—'],
      ['Hath', bal.hath != null ? bal.hath.toLocaleString() : '—'],
    ];
    html += '<div class="meta-grid" style="margin-top:14px">' + balItems.map(([k,v]) =>
      `<div class="meta-item"><div class="meta-key">${k}</div><div class="meta-val">${v}</div></div>`
    ).join('') + '</div>';
    if (d.errors?.length) html += `<p class="warn" style="font-size:11px">${escapeHtml(d.errors.join('; '))}</p>`;
    body.innerHTML = html;
  } catch (err) {
    body.innerHTML = `<div class="diag-item error"><div class="diag-icon">×</div><div class="diag-item-body">
      <div class="diag-item-name">查询失败</div><div class="diag-item-detail">${escapeHtml(err.message)}</div>
    </div></div>`;
  }
}

function closeEhModal() { $('#eh-modal').classList.add('hidden'); }

function showManualOAuth(res) {
  const modal = $('#od-manual-modal');
  modal.dataset.state = res.state || '';
  $('#od-manual-redirect').textContent = res.redirect_uri || 'http://localhost:53682/';
  $('#od-manual-code').value = '';
  modal.classList.remove('hidden');
  $('#od-manual-code').focus();
}

function closeManualOAuth() {
  $('#od-manual-modal').classList.add('hidden');
}

async function submitManualOAuth() {
  const code = $('#od-manual-code').value.trim();
  if (!code) { toast('请先粘贴地址栏中的授权码'); return; }
  const btn = $('#od-manual-submit');
  btn.disabled = true;
  btn.textContent = '提交中…';
  try {
    const res = await api('/api/onedrive/manual-code', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code, state: $('#od-manual-modal').dataset.state }),
    });
    if (res.ok) {
      closeManualOAuth();
      toast('OneDrive 授权成功');
      await loadGalleries();
    }
  } catch (err) {
    toast(`授权失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = '提交授权码';
  }
}

async function odAuth() {
  try {
    const res = await api('/api/onedrive/auth');
    window.open(res.url, '_blank', 'width=700,height=600');
    if (res.manual) {
      showManualOAuth(res);
      return;
    }
    toast('已打开微软登录窗口，登录同意后回到这里');
    // 轮询授权结果（回调服务器在 53682 端口接住 code）
    let tries = 0;
    const check = async () => {
      try {
        const st = await api('/api/onedrive/status');
        if (st.connected) {
          clearInterval(timer);
          document.removeEventListener('visibilitychange', onVisible);
          toast('OneDrive 授权成功');
          await loadGalleries();
          return true;
        }
      } catch (_) {}
      return false;
    };
    const onVisible = () => { if (!document.hidden) check(); };
    document.addEventListener('visibilitychange', onVisible);
    const timer = setInterval(async () => {
      tries++;
      if (await check()) return;
      if (tries > 90) {
        clearInterval(timer);
        document.removeEventListener('visibilitychange', onVisible);
        toast('授权超时，请重试');
      }
    }, 1500);
  } catch (err) {
    if (err.need_azure_app) {
      toast('请用「粘贴授权码」方式连接 OneDrive');
      openSettings();
    } else {
      toast(`授权失败：${err.message}`);
    }
  }
}

async function odUploadAll() {
  await openArchiveModal([], true);  // 全量模式：先选方式，再提交
}

async function odUploadOne() {
  const gid = $('#btn-od-upload-one').dataset.gid;
  await openArchiveModal(gid);  // 弹出转存方式选择
}

on('#search', 'input', (e) => { state.query = e.target.value; applyFilters(); });
on('#sort', 'change', (e) => { state.sort = e.target.value; applyFilters(); });
on('#btn-sync', 'click', startSync);
on('#btn-refresh', 'click', loadGalleries);
on('#empty-action', 'click', startSync);
on('#empty-retry', 'click', () => { $('#empty-retry').style.display = 'none'; loadGalleries(); });
on('#btn-settings', 'click', openSettings);
on('#btn-save-config', 'click', saveSettings);
on('#btn-download-local', 'click', downloadLocal);
on('#btn-od-auth', 'click', odAuth);
on('#od-manual-submit', 'click', submitManualOAuth);
on('#btn-od-upload-all', 'click', odUploadAll);
on('#btn-od-upload-one', 'click', odUploadOne);

async function deleteGallery() {
  const gid = $('#btn-delete-gallery').dataset.gid;
  if (!gid) return;
  const hasRemote = $('#btn-delete-gallery').dataset.remote === '1';
  const msg = hasRemote
    ? `确定取消收藏 ${gid} 吗？\n\n将同时删除：\n• 本地元数据、封面、zip\n• OneDrive 上对应的 zip 文件\n\n此操作不可恢复。`
    : `确定取消收藏 ${gid} 吗？\n\n将删除本地元数据、封面、zip。此操作不可恢复。`;
  if (!confirm(msg)) return;
  const btn = $('#btn-delete-gallery');
  btn.disabled = true;
  try {
    const res = await api('/api/gallery/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ gid, delete_remote: hasRemote }),
    });
    closeModal();
    toast(`已从 EH 移除收藏并删除本地 ${gid}${res.remote_deleted ? '（含云端文件）' : ''}`);
    await loadGalleries();
  } catch (err) { toast(`删除失败：${err.message}`); }
  finally { btn.disabled = false; }
}
on('#btn-delete-gallery', 'click', deleteGallery);

// ---- 在线观看 ----
let viewerState = { gid: null, page: 1, total: 0, title: '' };
const viewerCache = new Map();   // 预加载的图片 {gid:page -> Image}
function preloadPage(gid, page) {
  if (!page || page < 1 || (viewerState.total && page > viewerState.total)) return;
  const key = `${gid}:${page}`;
  if (viewerCache.has(key)) return;
  const img = new Image();
  img.src = `/api/view/${gid}/${page}`;
  viewerCache.set(key, img);
  if (viewerCache.size > 12) {
    const first = viewerCache.keys().next().value;
    viewerCache.delete(first);
  }
}
function openViewer(gid, title, pages) {
  viewerState = { gid, page: 1, total: pages || 0, title };
  viewerCache.clear();
  $('#viewer-title').textContent = title;
  $('#viewer').classList.remove('hidden');
  loadViewerPage();
}
function closeViewer() { $('#viewer').classList.add('hidden'); $('#viewer-img').src = ''; }
function loadViewerPage() {
  const { gid, page, total } = viewerState;
  $('#viewer-page').textContent = total ? `${page} / ${total}` : `第 ${page} 页`;
  $('#viewer-prev').disabled = page <= 1;
  $('#viewer-next').disabled = !!total && page >= total;
  $('#viewer-loading').classList.remove('hidden');
  $('#viewer-loading').textContent = '加载中…';
  const img = $('#viewer-img');
  img.style.opacity = '0.4';
  img.onload = () => { img.style.opacity = '1'; $('#viewer-loading').classList.add('hidden'); };
  img.onerror = () => { $('#viewer-loading').textContent = '加载失败（可能是额度受限或网络问题）'; img.style.opacity = '1'; };
  const key = `${gid}:${page}`;
  const cached = viewerCache.get(key);
  img.src = `/api/view/${gid}/${page}`;
  // 预加载后 3 页 + 前 1 页
  for (let d = 1; d <= 3; d++) preloadPage(gid, page + d);
  preloadPage(gid, page - 1);
}
function viewerGo(delta) {
  const p = viewerState.page + delta;
  if (p < 1 || (viewerState.total && p > viewerState.total)) return;
  viewerState.page = p;
  loadViewerPage();
}
let archiveSelected = { gid: null, method: 'pages', dltype: 'res' };
async function openArchiveModal(gids, isAll = false) {
  const list = Array.isArray(gids) ? gids : [gids];
  if (!isAll && (!list.length || !list[0])) return;
  // 全量模式：用第一个未转存画廊查价作示例，提交时不带 gids（后端按全部未 done 处理）
  let sampleGid = list[0];
  if (isAll) {
    const maxPages = Number(state.config?.max_pages_filter ?? 500);
    const pending = state.all.filter(g => {
      if ((g.onedrive || {}).state === 'done') return false;
      if (maxPages > 0 && Number(g.filecount || 0) > maxPages) return false;
      return true;
    });
    archiveSelected = { gids: [], method: 'pages', dltype: 'res', isAll: true };
    sampleGid = pending[0]?.gid || list[0];
    $('#archive-modal-title').textContent = `选择转存方式（全部 ${pending.length} 个未转存）`;
    $('#archive-info').textContent = pending.length ? '查询归档价格中…' : '没有待转存的画廊';
    $('#archive-modal').classList.remove('hidden');
    if (!pending.length) return;
  } else {
    archiveSelected = { gids: list, method: 'pages', dltype: 'res', isAll: false };
    const isBatch = list.length > 1;
    $('#archive-modal-title').textContent = isBatch ? `选择转存方式（${list.length} 个画廊）` : '选择转存方式';
    $('#archive-info').textContent = isBatch ? '批量归档价格按各画廊计算，这里以第一个为例…' : '查询归档价格中…';
    $('#archive-modal').classList.remove('hidden');
  }
  try {
    const info = await api(`/api/archive/info/${sampleGid}`);
    let html = `<label style="display:flex;gap:10px;align-items:center;padding:8px 0;cursor:pointer">
      <input type="radio" name="arc-method" value="pages" checked>
      <span>逐页下载（免费，吃图片额度）</span></label>`;
    if (info.available) {
      const r = info.resampled, o = info.original;
      html += `<label style="display:flex;gap:10px;align-items:center;padding:8px 0;cursor:pointer">
        <input type="radio" name="arc-method" value="archive">
        <span>归档下载 1280x：${r ? r.size_mib + ' MiB · ' + r.gp.toLocaleString() + ' GP' + ((isAll || list.length > 1) ? '/本' : '') : '价格未知'}</span></label>`;
      if (o) {
        html += `<label style="display:flex;gap:10px;align-items:center;padding:8px 0;cursor:pointer">
          <input type="radio" name="arc-method" value="archive-org">
          <span>归档下载 原图：${o.size_mib} MiB · ${o.gp.toLocaleString()} GP${(isAll || list.length > 1) ? '/本' : ''}</span></label>`;
      }
      html += '<p class="hint" style="margin-top:8px;color:var(--warning)">归档会扣 GP/Credits（每个画廊分别扣），确认后才真正扣费。</p>';
    } else {
      html += '<p class="hint" style="margin-top:8px">归档价格查询失败，仅能用逐页下载。</p>';
    }
    $('#archive-info').innerHTML = html;
    $$('input[name="arc-method"]').forEach(r => {
      r.onchange = () => {
        archiveSelected.method = r.value === 'pages' ? 'pages' : 'archive';
        archiveSelected.dltype = r.value === 'archive-org' ? 'org' : 'res';
      };
    });
  } catch (err) { $('#archive-info').textContent = `查询失败：${err.message}`; }
}
on('#archive-confirm', 'click', async () => {
  const btn = $('#archive-confirm');
  btn.disabled = true;
  try {
    const isBatch = archiveSelected.gids.length > 1;
    const url = (isBatch || archiveSelected.isAll) ? '/api/onedrive/upload-all'
                                                   : `/api/onedrive/upload/${archiveSelected.gids[0]}`;
    const payload = { method: archiveSelected.method, dltype: archiveSelected.dltype };
    if (isBatch) payload.gids = archiveSelected.gids;
    // 全量模式不带 gids → 后端处理所有未 done
    const res = await api(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    $('#archive-modal').classList.add('hidden');
    closeModal();
    if (batchMode) exitBatchMode();  // 批量动作执行完，退出批量选择模式
    if (res.task) updateTaskBar(res.task);
    $('#task-panel').classList.remove('hidden'); pollTask();
    toast(archiveSelected.method === 'archive' ? '归档转存已提交（会消耗点数）' : `已提交 ${res.count || 1} 个转存`);
  } catch (err) { toast(`提交失败：${err.message}`); }
  finally { btn.disabled = false; }
});
on('#btn-view-online', 'click', () => {
  const g = state.all.find(x => x.gid === $('#btn-view-online').dataset.gid);
  if (!g) return;
  closeModal();
  openViewer(g.gid, g.title || g.title_jpn || `gid ${g.gid}`, g.filecount || 0);
});
async function loadFavcats() {
  try {
    const d = await api('/api/favcats');
    const sel = $('#sel-favcat');
    const cur = sel.value;
    sel.innerHTML = '<option value="">移动到收藏夹…</option>' +
      d.categories.map(c => `<option value="fav${c.index}">${escapeHtml(c.name)}${c.count ? ` (${c.count})` : ''}</option>`).join('') +
      '<option value="delete">— 从 EH 移除收藏 —</option>';
    sel.value = cur;
  } catch (_) {}
}
on('#btn-move-favcat', 'click', async () => {
  const target = $('#sel-favcat').value;
  const gid = $('#btn-view-online').dataset.gid;
  if (!target) { toast('请先选择目标收藏夹'); return; }
  if (!gid) return;
  if (target === 'delete' && !confirm(`确定从 EH 收藏中移除 ${gid} 吗？\n（本地数据保留，可用「取消收藏」彻底删除）`)) return;
  const btn = $('#btn-move-favcat');
  btn.disabled = true;
  try {
    const res = await api('/api/favcat/move', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ gid, target }),
    });
    toast(res.detail || '已移动');
    await loadGalleries();
    closeModal();
  } catch (err) { toast(`操作失败：${err.message}`); }
  finally { btn.disabled = false; }
});

on('#viewer-back', 'click', closeViewer);
on('#viewer-close', 'click', closeViewer);
on('#viewer-prev', 'click', () => viewerGo(-1));
on('#viewer-next', 'click', () => viewerGo(1));
document.addEventListener('keydown', (e) => {
  if ($('#viewer').classList.contains('hidden')) return;
  if (e.key === 'ArrowLeft') viewerGo(-1);
  if (e.key === 'ArrowRight') viewerGo(1);
  if (e.key === 'Escape') closeViewer();
});
let touchX = null, touchMoved = false;
on('#viewer-stage', 'touchstart', (e) => { touchX = e.touches[0].clientX; touchMoved = false; }, {passive:true});
on('#viewer-stage', 'touchmove', (e) => {
  if (touchX !== null && Math.abs(e.touches[0].clientX - touchX) > 30) touchMoved = true;
}, {passive:true});
on('#viewer-stage', 'touchend', (e) => {
  if (touchX === null) return;
  const dx = e.changedTouches[0].clientX - touchX;
  if (Math.abs(dx) > 50) { viewerGo(dx < 0 ? 1 : -1); touchMoved = true; }
  touchX = null;
}, {passive:true});
on('#viewer-stage', 'click', (e) => {
  if (touchMoved) { touchMoved = false; return; }  // 滑动后不触发点击翻页
  const rect = e.currentTarget.getBoundingClientRect();
  const rel = (e.clientX - rect.left) / rect.width;
  if (rel < 0.32) viewerGo(-1);
  else if (rel > 0.68) viewerGo(1);
  // 中间 36% 不翻页（留给放大查看）
});
on('#task-panel-main', 'click', (e) => {
  // 点 X 是取消任务，不触发展开
  if (e.target.closest('#task-dismiss')) return;
  const detail = $('#task-detail');
  detail.classList.toggle('collapsed');
});
on('#queue-clear', 'click', async () => {
  try { const r = await api('/api/task/queue/clear', {method:'POST', body:'{}'}); toast(`已清空 ${r.cleared} 个排队任务`); }
  catch (err) { toast(err.message); }
});
on('#task-dismiss', 'click', async () => {
  try {
    await api('/api/task/cancel', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
    toast('已发送取消请求，任务将在当前步骤后停止');
  } catch (err) { toast(`取消失败：${err.message}`); }
  $('#task-panel').classList.add('hidden');
});
async function odOpen() {
  const gid = $('#btn-od-open').dataset.gid;
  try {
    const info = await api(`/api/onedrive/file/${gid}`);
    if (info.webUrl) window.open(info.webUrl, '_blank', 'noopener');
    else toast('该文件没有可用的打开链接');
  } catch (err) { toast(err.message); }
}

on('#btn-od-token-export', 'click', odTokenExport);
on('#btn-od-token-import', 'click', () => odTokenImport());
on('#btn-od-token-upload', 'click', () => $('#od-token-file').click());
on('#od-token-file', 'change', async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  try {
    const text = await file.text();
    JSON.parse(text);  // 提前校验
    await odTokenImport(text);
  } catch (err) { toast(`文件无效：${err.message}`); }
  e.target.value = '';
});
on('#btn-eh-account', 'click', showEhAccount);
on('#btn-history', 'click', showHistory);
on('#btn-od-open', 'click', odOpen);
on('#btn-browse-folders', 'click', () => {
  const box = $('#folder-browser');
  box.classList.toggle('hidden');
  // 从输入框当前路径打开（保留用户已选的多级路径）
  if (!box.classList.contains('hidden')) browseFolders($('#cfg-od-folder').value.trim());
});
on('#folder-up', 'click', () => {
  const parent = folderPath.includes('/') ? folderPath.substring(0, folderPath.lastIndexOf('/')) : '';
  browseFolders(parent);
});
on('#folder-select', 'click', () => {
  $('#cfg-od-folder').value = folderPath;
  $('#folder-browser').classList.add('hidden');
});
on('#btn-od-verify', 'click', odVerify);
on('#btn-diagnostics', 'click', openDiag);
on('#diag-rerun', 'click', runDiag);
on('#btn-logout', 'click', async () => {
  try {
    await api('/api/auth/logout', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
  } catch (_) {}
  location.replace('/static/login.html');
});
document.addEventListener('keydown', (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === 'k') { e.preventDefault(); $('#search').focus(); }
  if (e.key === 'Escape') { closeModal(); closeSettings(); }
});

loadGalleries();
// 显示运行版本（确认云端是否拉到最新镜像）
api('/api/auth/status').then(s => {
  if (s.version) $('#app-version').textContent = `版本 ${s.version}`;
}).catch(() => {});
// EH 额度自动查询：进页面即查，之后每 10 分钟刷新
autoFetchEhQuota();
if (ehQuotaTimer) clearInterval(ehQuotaTimer);
ehQuotaTimer = setInterval(() => autoFetchEhQuota(true), 10 * 60 * 1000);
api('/api/task').then((t) => { if (t.running) { $('#task-panel').classList.remove('hidden'); updateTaskBar(t); pollTask(); } }).catch(() => {});
loadFavcats();

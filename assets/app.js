// ---- Polyfills for very old Android browsers ----
if (!String.prototype.padStart) {
  String.prototype.padStart = function (n, c) {
    c = c || ' '; n = n - this.length;
    return n > 0 ? Array(n + 1).join(c) + this : this;
  };
}
if (!Object.values) {
  Object.values = function (o) { return Object.keys(o).map(function (k) { return o[k]; }); };
}
if (!Array.prototype.includes) {
  Array.prototype.includes = function (v) { return this.indexOf(v) !== -1; };
}
if (!String.prototype.includes) {
  String.prototype.includes = function (v) { return this.indexOf(v) !== -1; };
}

// Shared data layer + header for all pages
const PF = {};
function getCookie(name) {
  const m = document.cookie.match(new RegExp('(?:^|;\\s*)' + name + '=([^;]+)'));
  return m ? decodeURIComponent(m[1]) : '';
}
const PF_USER = getCookie('user') || 'default';
const PF_OWNER = getCookie('owner') === '1';
const LS = 'poultryFarmData_' + PF_USER;
const LS_LEGACY = 'poultryFarmData';

function freshData() { return { sales: [], expenses: [], birds: [], feed: [], health: [] }; }

function loadDB() {
  try {
    const d = JSON.parse(localStorage.getItem(LS) || localStorage.getItem(LS_LEGACY));
    if (!d) return fresh();
    if (!d.farms) {
      // Migrate old single-farm format
      const farm = { id: uid(), name: d.farmName || 'Thakaryan Poultry Farm', by: PF_USER };
      return { farms: [farm], active: farm.id, data: { [farm.id]: { sales: d.sales || [], expenses: d.expenses || [], birds: d.birds || [], feed: d.feed || [], health: d.health || [] } } };
    }
    if (!d.data) d.data = {};
    Object.values(d.data || {}).forEach(x => { if (x) delete x.loans; });
    if (!d.namesMigrated) {
      d.farms.forEach(f => { if (f.name === 'My Farm') f.name = 'Thakaryan Poultry Farm'; });
      ['Thakaryan Poultry Farm', 'Mitansh Poultry Farm'].forEach(n => {
        if (!d.farms.some(f => f.name === n)) {
          const nf = { id: uid(), name: n, by: PF_USER };
          d.farms.push(nf);
          d.data[nf.id] = freshData();
        }
      });
      d.namesMigrated = true;
      localStorage.setItem(LS, JSON.stringify(d));
    }
    return d;
  } catch { return fresh(); }
}
function fresh() {
  const f = { id: uid(), name: 'Thakaryan Poultry Farm', by: PF_USER };
  return { farms: [f], active: f.id, data: { [f.id]: freshData() } };
}
function uid() { return Date.now().toString(36) + Math.random().toString(36).slice(2, 6); }

PF.db = loadDB();

// ---- Server sync: shared multi-user data ----
function mergeVisible(srv, me) {
  const users = srv.users || {};
  const visible = u => u === me || u === srv.owner || srv.isOwner || (users[u] && users[u].accepted);
  const farms = [];
  const data = {};
  Object.keys(users).forEach(u => {
    if (!visible(u)) return;
    const d = users[u].data;
    if (!d || !d.farms) return;
    d.farms.forEach(f => {
      const farm = Object.assign({}, f, { by: f.by || u });
      farms.push(farm);
      if (d.data && d.data[f.id]) data[f.id] = d.data[f.id];
    });
  });
  if (farms.length === 0) return null;
  const myFarmIds = farms.filter(f => f.by === me).map(f => f.id);
  const ownActive = (users[me] && users[me].data && users[me].data.active);
  const active = myFarmIds.includes(ownActive) ? ownActive : (myFarmIds[0] || farms[0].id);
  return { farms, active, data, namesMigrated: true };
}

function ownDb() {
  const mine = PF.db.farms.filter(f => !f.by || f.by === PF_USER);
  const data = {};
  mine.forEach(f => { if (PF.db.data[f.id]) data[f.id] = PF.db.data[f.id]; });
  const active = PF.db.active === '__all' ? '__all' : (mine.some(f => f.id === PF.db.active) ? PF.db.active : (mine[0] ? mine[0].id : '__all'));
  return { farms: mine, active, data, namesMigrated: true };
}

PF.saveLocal = () => { try { localStorage.setItem(LS, JSON.stringify(PF.db)); } catch (e) { /* private mode / full storage */ } };

PF._dirty = false;
PF._seq = 0;
function postData() {
  if (typeof fetch === 'undefined') return Promise.resolve(null); // very old browser — localStorage only
  const seq = ++PF._seq;
  const payload = { data: ownDb() };
  const fw = sharedWrites();
  if (Object.keys(fw).length) payload.farmWrites = fw;
  return fetch('/api/data', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  }).then(r => { if (r.ok && seq === PF._seq) PF._dirty = false; return r; }).catch(() => null);
}

// Records/tombstones for farms owned by other users (shared entry)
function sharedWrites() {
  const out = {};
  PF.db.farms.forEach(f => {
    if (!f.by || f.by === PF_USER) return; // own farms go via 'data'
    const d = PF.db.data[f.id];
    if (!d) return;
    const dd = {};
    ['sales', 'expenses', 'birds', 'feed', 'health'].forEach(k => { dd[k] = d[k] || []; });
    const tomb = {};
    ['sales', 'expenses', 'birds', 'feed', 'health'].forEach(k => {
      const ids = (d._tomb || {})[k];
      if (ids && ids.length) tomb[k] = ids;
    });
    out[f.id] = { data: dd, tomb: tomb };
  });
  return out;
}

function addTomb(collection, id) {
  const f = PF.db.farms.find(x => x.id === PF.db.active);
  if (!f || !f.by || f.by === PF_USER) return;
  const d = PF.db.data[f.id];
  if (!d) return;
  d._tomb = d._tomb || {};
  d._tomb[collection] = d._tomb[collection] || [];
  if (d._tomb[collection].indexOf(id) === -1) d._tomb[collection].push(id);
}

async function syncFromServer() {
  try {
    // Retry any unsynced local changes first — never overwrite them with stale server data
    if (PF._dirty) {
      const up = await postData();
      if (!up || !up.ok) return; // still offline — keep local data, retry next cycle
    }
    const res = await fetch('/api/data');
    if (!res.ok) return;
    const srv = await res.json();
    const me = srv.me;
    const users = srv.users || {};
    const mySrv = users[me] && users[me].data;
    const local = loadDB();
    // First-time: upload localStorage data to server ONLY if server has no data at all.
    // (If server has data with empty farms, user was intentionally stripped — don't resurrect stale local farms.)
    if (mySrv == null && local.farms && local.farms.length) {
      const mine = ownDb();
      if (mine.farms.length) {
        await fetch('/api/data', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ data: mine })
        });
        users[me] = Object.assign({}, users[me], { data: mine });
      }
    }
    const merged = mergeVisible(srv, me);
    if (merged) {
      const prevActive = PF.db.active;
      if (prevActive === '__all' || merged.farms.some(f => f.id === prevActive)) merged.active = prevActive;
      PF.db = merged;
    }
    PF.saveLocal();
    if (typeof renderPage === 'function') renderPage();
    if (typeof renderHeader === 'function') renderHeader();
  } catch (e) { /* offline — localStorage data stays */ }
}
PF.syncFromServer = syncFromServer;
document.addEventListener('DOMContentLoaded', () => {
  syncFromServer();
  setInterval(syncFromServer, 15000); // auto-refresh shared data every 15s
});

PF.cur = function () {
  if (PF.db.active === '__all') {
    const out = freshData();
    PF.db.farms.forEach(f => {
      const d = PF.db.data[f.id];
      if (d) { out.sales.push(...(d.sales || [])); out.expenses.push(...(d.expenses || [])); out.birds.push(...(d.birds || [])); out.feed.push(...(d.feed || [])); out.health.push(...(d.health || [])); }
    });
    return out;
  }
  const d = PF.db.data[PF.db.active];
  if (!d) return freshData();
  ['sales', 'expenses', 'birds', 'feed', 'health'].forEach(k => { if (!d[k]) d[k] = []; });
  return d;
};

PF.isAll = () => PF.db.active === '__all';
PF.needFarm = () => {
  // Shared farms (owned by others) are writable — record-level 'by' checks protect entries
  if (PF.isAll()) { alert('Switch to a specific farm to make changes.'); return true; }
  return false;
};
PF.save = () => {
  PF.saveLocal();
  PF._dirty = true;
  postData();
};

PF.money = n => (n < 0 ? '-' : '') + '₹' + Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
PF.fmtDate = d => new Date(d + 'T00:00:00').toLocaleDateString();
PF.today = () => {
  const n = new Date();
  return n.getFullYear() + '-' + String(n.getMonth() + 1).padStart(2, '0') + '-' + String(n.getDate()).padStart(2, '0');
};
PF.freshData = freshData;
PF.uid = uid;
PF.esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function ownRecord(item) {
  return item && (!item.by || item.by === PF_USER);
}

PF.del = function (collection, id) {
  if (PF.needFarm()) return;
  const d = PF.cur();
  const item = (d[collection] || []).find(x => x.id === id);
  if (item && !ownRecord(item)) { alert('Ye record aapka nahi hai — delete allowed nahi.'); return; }
  d[collection] = d[collection].filter(x => x.id !== id);
  addTomb(collection, id);
  PF.save();
  if (typeof renderPage === 'function') renderPage();
};

PF.update = function (collection, id, fields) {
  if (PF.needFarm()) return;
  const item = PF.cur()[collection].find(x => x.id === id);
  if (item && !ownRecord(item)) { alert('Ye record aapka nahi hai — edit allowed nahi.'); return; }
  if (item) Object.assign(item, fields);
  PF.save();
  if (typeof renderPage === 'function') renderPage();
};

PF.delBirds = function (ids) {
  if (PF.needFarm()) return;
  const d = PF.cur();
  const removable = ids.filter(id => {
    const b = (d.birds || []).find(x => x.id === id);
    return !b || ownRecord(b);
  });
  if (!removable.length) { alert('Ye records aapke nahi hain — delete allowed nahi.'); return; }
  d.birds = d.birds.filter(b => !removable.includes(b.id));
  removable.forEach(id => addTomb('birds', id));
  PF.save();
  if (typeof renderPage === 'function') renderPage();
};

PF.farmName = () => {
  if (PF.isAll()) return 'All Farms (combined)';
  const f = PF.db.farms.find(x => x.id === PF.db.active);
  return f ? f.name : '';
};

// ---- Header injection ----
const NAV = [
  ['index.html', 'dashboard', 'Dashboard'],
  ['sales.html', 'sales', 'Sales'],
  ['expenses.html', 'expenses', 'Expenses'],
  ['birds.html', 'birds', 'Birds', true],
  ['feed.html', 'feed', 'Feed', true],
  ['health.html', 'health', 'Health', true],
  ['farms.html', 'farms', 'Farms'],
  ['about.html', 'about', 'About'],
  ['request.html', 'request', 'Request'],
];

function renderHeader() {
  const page = document.body.dataset.page || '';
  const links = NAV.map(([href, key, label]) =>
    `<a href="${href}" class="${key === page ? 'active' : ''}">${label}</a>`).join('');
  const sel = document.getElementById('farmSelect');
  if (sel) sel.innerHTML = `<option value="__all" ${PF.db.active === '__all' ? 'selected' : ''}>📊 All Farms (combined)</option>` +
    PF.db.farms.map(f => `<option value="${f.id}" ${f.id === PF.db.active ? 'selected' : ''}>${PF.esc(f.name)}</option>`).join('');
  const renBtn = document.getElementById('renameFarmBtn');
  const delBtn = document.getElementById('delFarmBtn');
  if (renBtn) renBtn.style.display = PF.isAll() ? 'none' : '';
  if (delBtn) delBtn.style.display = PF.isAll() ? 'none' : '';
  const ttl = document.getElementById('appTitle');
  if (ttl) ttl.textContent = PF.isAll() ? '🐔 Poultry Farm Manager' : '🐔 ' + PF.farmName();
}

function initHeader() {
  const el = document.getElementById('app-header');
  if (el) {
    el.innerHTML = `
      <header>
        <div class="top">
          <h1 id="appTitle">🐔 Poultry Farm Manager</h1>
          <div class="farm-row">
            <select id="farmSelect"></select>
            <button class="nav-btn" id="exportBtn" title="Export all data">⬇ Export</button>
            <button class="nav-btn" id="importBtn" title="Import data">⬆ Import</button>
            <a class="nav-btn" href="/logout" title="Logout">⏻ Logout</a>
            <input type="file" id="importFile" accept=".json" style="display:none">
          </div>
        </div>
        <nav>${NAV.filter(([, key]) => !(key === 'request' && !PF_OWNER)).map(([href, key, label, soon]) => soon
          ? `<span class="soon">${label} <small>(soon)</small></span>`
          : `<a href="${href}" data-nav="${key}">${label}</a>`).join('')}</nav>
      </header>`;
  }

  // Export/Import only for owner
  const expBtnH = document.getElementById('exportBtn');
  const impBtnH = document.getElementById('importBtn');
  if (!PF_OWNER) {
    if (expBtnH) expBtnH.style.display = 'none';
    if (impBtnH) impBtnH.style.display = 'none';
  }

  const sel = document.getElementById('farmSelect');
  if (sel) sel.addEventListener('change', e => {
    PF.db.active = e.target.value;
    PF.save();
    location.reload();
  });

  const addBtn = document.getElementById('addFarmBtn');
  if (addBtn) addBtn.addEventListener('click', () => {
    const name = prompt('New farm name:');
    if (!name || !name.trim()) return;
    const f = { id: uid(), name: name.trim(), by: PF_USER };
    PF.db.farms.push(f);
    PF.db.data[f.id] = freshData();
    PF.db.active = f.id;
    PF.save();
    location.reload();
  });

  const renBtn = document.getElementById('renameFarmBtn');
  if (renBtn) renBtn.addEventListener('click', () => {
    if (PF.isAll()) return;
    const f = PF.db.farms.find(x => x.id === PF.db.active);
    if (f && f.by && f.by !== PF_USER) { alert('Ye farm sirf dekhne ke liye hai — rename allowed nahi.'); return; }
    const name = prompt('Rename farm:', f.name);
    if (name && name.trim()) { f.name = name.trim(); PF.save(); location.reload(); }
  });

  const delBtn = document.getElementById('delFarmBtn');
  if (delBtn) delBtn.addEventListener('click', () => {
    if (PF.isAll()) return;
    const f = PF.db.farms.find(x => x.id === PF.db.active);
    if (f && f.by && f.by !== PF_USER) { alert('Ye farm sirf dekhne ke liye hai — delete allowed nahi.'); return; }
    if (!confirm(`Delete farm "${f.name}" and ALL its data? This cannot be undone.`)) return;
    PF.db.farms = PF.db.farms.filter(x => x.id !== PF.db.active);
    delete PF.db.data[PF.db.active];
    if (PF.db.farms.length === 0) {
      const nf = { id: uid(), name: 'Thakaryan Poultry Farm', by: PF_USER };
      PF.db.farms.push(nf); PF.db.data[nf.id] = freshData(); PF.db.active = nf.id;
    } else {
      const mine = PF.db.farms.find(f => !f.by || f.by === PF_USER);
      PF.db.active = mine ? mine.id : PF.db.farms[0].id;
    }
    PF.save();
    location.reload();
  });

  const expBtn = document.getElementById('exportBtn');
  if (expBtn) expBtn.addEventListener('click', () => {
    const blob = new Blob([JSON.stringify(PF.db, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'poultry-farm-backup-' + PF.today() + '.json';
    a.click();
    URL.revokeObjectURL(a.href);
  });

  const impBtn = document.getElementById('importBtn');
  const impFile = document.getElementById('importFile');
  if (impBtn && impFile) {
    impBtn.addEventListener('click', () => impFile.click());
    impFile.addEventListener('change', e => {
      const file = e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        try {
          const d = JSON.parse(reader.result);
          if (!d.farms || !d.data) throw new Error('bad file');
          if (!confirm('Import will REPLACE all current data. Continue?')) return;
          PF.db = d;
          if (!PF.db.farms.some(f => f.id === PF.db.active)) PF.db.active = PF.db.farms[0].id;
          PF.save();
          location.reload();
        } catch { alert('Invalid backup file.'); }
      };
      reader.readAsText(file);
      e.target.value = '';
    });
  }

  // Mark active nav link
  const page = document.body.dataset.page || '';
  document.querySelectorAll('nav a').forEach(a => {
    if (a.dataset.nav === page) a.classList.add('active');
  });
  renderHeader();
}

document.addEventListener('DOMContentLoaded', initHeader);

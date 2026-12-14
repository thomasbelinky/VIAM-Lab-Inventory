// Must equal VERSION in server.py. After a deploy, open tabs see the server's newer
// version, compare it with this, and offer a reload (see checkVersion at the bottom).
const PAGE_VERSION = '1.0.0';

let items = [];
let lookups = { categories: [], locations: [], manufacturers: [], suppliers: [] };
let currentView = 'list'; // 'list' or 'grid' ("Quick view")

// Per-item state that must survive re-renders (search filtering, refresh, etc.)
const stepValues = {};    // item id -> the +/- increment the user last set (default 1)
const pendingDelta = {};  // item id -> net delta clicked since the last successful save
const pendingTimers = {}; // item id -> debounce timer handle
let bulkMode = false;     // Bulk edit mode: +/- and "set" only change a local draft
const bulkBase = {};      // item id -> the quantity it had (on the server) before its first bulk edit
const photoVersion = {};  // item id -> timestamp of the last photo we attached ourselves,
                           // used only to cache-bust that one <img> so a paste/drop shows
                           // up immediately instead of the browser reusing a cached image
                           // that happens to share the same URL.

function thumbSrc(it) {
  if (!it.image_url) return '';
  const v = photoVersion[it.id];
  if (!v) return it.image_url;
  return it.image_url + (it.image_url.includes('?') ? '&' : '?') + 'v=' + v;
}

const SYNC_DELAY_MS = 700; // how long to wait after the last click before saving to Snipe-IT

async function load() {
  const [itemsRes, lookupsRes] = await Promise.all([
    fetch('/api/consumables'),
    fetch('/api/lookups'),
  ]);
  // Reloading (Refresh, after an Add/Edit, etc.) must not wipe in-progress bulk
  // edits: remember each draft quantity, then re-apply it on top of fresh data.
  const prevDrafts = {};
  if (bulkMode) {
    for (const id in bulkBase) {
      const prev = items.find(x => x.id === Number(id));
      if (prev) prevDrafts[id] = prev.qty;
    }
  }
  items = await itemsRes.json();
  for (const id in prevDrafts) {
    const it = items.find(x => x.id === Number(id));
    if (!it) { delete bulkBase[id]; continue; }
    bulkBase[id] = it.qty;
    it.qty = prevDrafts[id];
    if (it.qty === bulkBase[id]) delete bulkBase[id];
  }
  lookups = await lookupsRes.json();
  fillDatalist('dl-category', lookups.categories);
  fillDatalist('dl-location', lookups.locations);
  fillDatalist('dl-manufacturer', lookups.manufacturers);
  fillDatalist('dl-supplier', lookups.suppliers);
  render();
}

function fillDatalist(id, values) {
  document.getElementById(id).innerHTML = values.map(v => `<option value="${escapeHtml(v)}"></option>`).join('');
}

function render() {
  if (currentView === 'grid') renderGrid(); else renderList();
  updateBulkBar();
}

function filteredItems() {
  const q = document.getElementById('search').value.trim().toLowerCase();
  return items.filter(it => {
    if (!q) return true;
    return [it.name, it.category, it.location, it.manufacturer].join(' ').toLowerCase().includes(q);
  });
}

function renderList() {
  const list = document.getElementById('list');
  list.className = '';
  list.innerHTML = '';

  const filtered = filteredItems();

  if (filtered.length === 0) {
    list.innerHTML = '<div id="empty">No matching consumables.</div>';
    return;
  }

  for (const it of filtered) {
    const row = document.createElement('div');
    row.className = 'row';
    row.dataset.id = it.id;
    const step = stepValues[it.id] || 1;
    const isPending = !!pendingDelta[it.id];
    const thumb = it.image_url
      ? `<img class="thumb photo-target" src="${escapeHtml(thumbSrc(it))}" alt="" title="Click, then paste (⌘V) to replace" />`
      : `<button class="thumb-btn photo-target" title="Click, then paste (⌘V) to add">&#128247;</button>`;
    row.innerHTML = `
      <div class="thumb-wrap">
        ${thumb}
        <button class="thumb-upload-btn" title="Upload from file">&#8593;</button>
      </div>
      <div class="info">
        <div class="name">${escapeHtml(it.name || '(unnamed)')}</div>
        <div class="meta">${escapeHtml(it.category || '')}${it.location ? ' &middot; ' + escapeHtml(it.location) : ''}</div>
      </div>
      <div class="qty${isPending ? ' pending' : ''}" data-role="qty">${it.qty ?? 0}</div>
      <div class="delta" data-role="delta"></div>
      <div class="controls">
        <button class="step minus" title="Remove">&minus;</button>
        <input type="number" min="1" value="${step}" class="step-size" />
        <button class="step plus" title="Add">&plus;</button>
        <div class="set-wrap">
          <input type="number" min="0" placeholder="set&hellip;" />
          <button class="set-btn">Set</button>
        </div>
        <button class="edit-btn" title="Edit item details">Edit</button>
      </div>
    `;
    const stepInput = row.querySelector('.step-size');
    // Remember whatever increment they type -- it stays until they change it back themselves.
    stepInput.addEventListener('input', () => {
      const v = parseInt(stepInput.value, 10);
      stepValues[it.id] = (Number.isFinite(v) && v > 0) ? v : 1;
    });

    row.querySelector('.minus').onclick = () => bump(it, -currentStep(stepInput));
    row.querySelector('.plus').onclick = () => bump(it, currentStep(stepInput));

    const setInput = row.querySelector('.set-wrap input');
    row.querySelector('.set-btn').onclick = () => {
      if (setInput.value === '') return;
      setExact(it.id, parseInt(setInput.value, 10));
    };

    row.querySelector('.edit-btn').onclick = () => openEditModal(it);

    wirePhotoTarget(row.querySelector('.thumb-wrap'), it);
    bulkVisual(row, it.id);

    list.appendChild(row);
  }
}

// "Quick view" -- a grid of thumbnails. Each cell is the photo (or a
// placeholder) with a small +/- bar overlaid at the bottom center showing
// the current quantity; tapping the number lets you set it exactly.
function renderGrid() {
  const list = document.getElementById('list');
  list.className = 'grid';
  list.innerHTML = '';

  const filtered = filteredItems();

  if (filtered.length === 0) {
    list.className = '';
    list.innerHTML = '<div id="empty">No matching consumables.</div>';
    return;
  }

  for (const it of filtered) {
    const cell = document.createElement('div');
    cell.className = 'gcell';
    cell.dataset.id = it.id;
    const isPending = !!pendingDelta[it.id];
    const thumb = it.image_url
      ? `<img class="photo-target" src="${escapeHtml(thumbSrc(it))}" alt="" title="Click, then paste (⌘V) to replace" />`
      : `<div class="gthumb-placeholder photo-target" title="Click, then paste (⌘V) to add">&#128247;</div>`;
    cell.innerHTML = `
      <div class="gthumb-wrap">
        ${thumb}
        <button class="thumb-upload-btn" title="Upload from file">&#8593;</button>
        <span class="gdelta" data-role="delta"></span>
        <div class="gqty-bar">
          <button class="step minus" title="Remove">&minus;</button>
          <span class="gqty-num${isPending ? ' pending' : ''}" data-role="qty" title="Click to set exact quantity">${it.qty ?? 0}</span>
          <button class="step plus" title="Add">&plus;</button>
        </div>
      </div>
      <div class="gname">${escapeHtml(it.name || '(unnamed)')}</div>
      <div class="gmeta">${escapeHtml(it.category || '')}</div>
    `;

    const step = () => stepValues[it.id] || 1;
    cell.querySelector('.minus').onclick = () => bump(it, -step());
    cell.querySelector('.plus').onclick = () => bump(it, step());

    const qtyEl = cell.querySelector('.gqty-num');
    qtyEl.onclick = () => {
      const value = prompt(`Set exact quantity for ${it.name}:`, it.qty ?? 0);
      if (value === null || value.trim() === '') return;
      const n = parseInt(value, 10);
      if (Number.isFinite(n)) setExact(it.id, n);
    };

    wirePhotoTarget(cell.querySelector('.gthumb-wrap'), it);
    bulkVisual(cell, it.id);

    list.appendChild(cell);
  }
}

function currentStep(stepInput) {
  return Math.abs(parseInt(stepInput.value || '1', 10)) || 1;
}

// Clicking +/- updates the number on screen immediately (no network round trip),
// and only actually saves to Snipe-IT once clicking has stopped for SYNC_DELAY_MS.
// Repeated clicks in that window just add to the same pending delta, so ten fast
// clicks become one API call instead of ten.
function bump(it, delta) {
  if (bulkMode) { bulkSetLocal(it, (it.qty || 0) + delta); return; }
  it.qty = Math.max(0, (it.qty || 0) + delta);
  setQtyDisplay(it.id, it.qty, true);

  pendingDelta[it.id] = (pendingDelta[it.id] || 0) + delta;

  clearTimeout(pendingTimers[it.id]);
  pendingTimers[it.id] = setTimeout(() => flush(it.id), SYNC_DELAY_MS);
}

async function flush(id) {
  const delta = pendingDelta[id];
  delete pendingTimers[id];
  if (!delta) { setPending(id, false); return; }
  pendingDelta[id] = 0;

  try {
    const res = await fetch(`/api/consumables/${id}/adjust`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({delta})
    });
    if (!res.ok) throw new Error('bad response');
    const data = await res.json();
    const it = items.find(x => x.id === id);
    if (it) it.qty = data.new_qty; // reconcile with whatever Snipe-IT actually stored
    setQtyDisplay(id, data.new_qty, false);
    toast(`${data.name}: ${data.old_qty} → ${data.new_qty}`);
  } catch (e) {
    toast('Save failed — re-checking current values from Snipe-IT.');
    await load();
  }
}

async function setExact(id, qty) {
  const it = items.find(x => x.id === id);
  if (bulkMode) { if (it) bulkSetLocal(it, qty); return; }
  if (it) { it.qty = qty; setQtyDisplay(id, qty, true); }

  try {
    const res = await fetch(`/api/consumables/${id}/set`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({qty})
    });
    if (!res.ok) throw new Error('bad response');
    const data = await res.json();
    if (it) it.qty = data.new_qty;
    setQtyDisplay(id, data.new_qty, false);
    toast(`${data.name}: ${data.old_qty} → ${data.new_qty}`);
  } catch (e) {
    toast('Save failed — re-checking current values from Snipe-IT.');
    await load();
  }
}

function setQtyDisplay(id, qty, pending) {
  // Works whether the current view is the list (.row) or the grid (.gcell).
  const el = document.querySelector(`[data-id="${id}"] [data-role="qty"]`);
  if (el) {
    el.textContent = qty;
    el.classList.toggle('pending', pending);
  }
  setPending(id, pending);
}

function setPending(id, pending) {
  if (!pending) delete pendingDelta[id];
}

// Best-effort: if the tab closes while a change hasn't synced yet, fire it anyway.
window.addEventListener('beforeunload', (e) => {
  // Unapplied bulk edits only exist in this page, so warn before they're lost.
  if (bulkMode && Object.keys(bulkBase).length > 0) { e.preventDefault(); e.returnValue = ''; }
  for (const id in pendingDelta) {
    const delta = pendingDelta[id];
    if (delta) {
      navigator.sendBeacon(
        `/api/consumables/${id}/adjust`,
        new Blob([JSON.stringify({delta})], {type: 'application/json'})
      );
    }
  }
});

// --- Add new consumable ------------------------------------------------

const addModal = document.getElementById('addModal');
document.getElementById('addBtn').onclick = () => { clearAddForm(); addModal.classList.add('show'); };
document.getElementById('cancelAdd').onclick = () => addModal.classList.remove('show');

function clearAddForm() {
  ['f-name','f-category','f-manufacturer','f-model','f-location','f-min','f-cost','f-supplier','f-notes'].forEach(id => {
    document.getElementById(id).value = '';
  });
  document.getElementById('f-qty').value = 0;
  document.getElementById('f-photo').value = '';
}

document.getElementById('submitAdd').onclick = async () => {
  const name = document.getElementById('f-name').value.trim();
  const category = document.getElementById('f-category').value.trim();
  if (!name) { toast('Name is required.'); return; }
  if (!category) { toast('Category is required.'); return; }

  const body = {
    name,
    category,
    manufacturer: document.getElementById('f-manufacturer').value.trim(),
    model_number: document.getElementById('f-model').value.trim(),
    location: document.getElementById('f-location').value.trim(),
    qty: parseInt(document.getElementById('f-qty').value || '0', 10),
    min_amt: document.getElementById('f-min').value,
    purchase_cost: document.getElementById('f-cost').value,
    supplier: document.getElementById('f-supplier').value.trim(),
    notes: document.getElementById('f-notes').value.trim(),
  };

  const photoFile = document.getElementById('f-photo').files[0];
  if (photoFile) {
    body.image = await fileToDataUrl(photoFile);
  }

  const res = await fetch('/api/consumables', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const data = await res.json();
  if (!res.ok) { toast(data.error || 'Could not create item.'); return; }

  items.push(data);
  addModal.classList.remove('show');
  await load(); // refresh so any newly-created category/location shows up in the pickers next time
  toast(`Added ${data.name}.`);
};

// --- Edit existing consumable -------------------------------------------

const editModal = document.getElementById('editModal');
let editingId = null;

function openEditModal(it) {
  editingId = it.id;
  document.getElementById('e-name').value = it.name || '';
  document.getElementById('e-category').value = it.category || '';
  document.getElementById('e-manufacturer').value = it.manufacturer || '';
  document.getElementById('e-model').value = it.model_number || '';
  document.getElementById('e-location').value = it.location || '';
  document.getElementById('e-min').value = it.min_amt ?? '';
  document.getElementById('e-cost').value = it.purchase_cost ?? '';
  document.getElementById('e-supplier').value = it.supplier || '';
  document.getElementById('e-notes').value = it.notes || '';
  editModal.classList.add('show');
}

document.getElementById('cancelEdit').onclick = () => { editModal.classList.remove('show'); editingId = null; };

document.getElementById('submitEdit').onclick = async () => {
  if (editingId == null) return;
  const name = document.getElementById('e-name').value.trim();
  const category = document.getElementById('e-category').value.trim();
  if (!name) { toast('Name is required.'); return; }
  if (!category) { toast('Category is required.'); return; }

  const body = {
    name,
    category,
    manufacturer: document.getElementById('e-manufacturer').value.trim(),
    model_number: document.getElementById('e-model').value.trim(),
    location: document.getElementById('e-location').value.trim(),
    min_amt: document.getElementById('e-min').value,
    purchase_cost: document.getElementById('e-cost').value,
    supplier: document.getElementById('e-supplier').value.trim(),
    notes: document.getElementById('e-notes').value.trim(),
  };

  const res = await fetch(`/api/consumables/${editingId}`, {
    method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const data = await res.json();
  if (!res.ok) { toast(data.error || 'Could not save changes.'); return; }

  editModal.classList.remove('show');
  editingId = null;
  await load(); // refresh so any newly-created category/location/etc. shows up in the pickers next time
  toast(`Saved ${data.name}.`);
};

// --- Bulk edit mode -----------------------------------------------------
//
// Turn it on, then click +/- (or type an exact number) on as many items as you
// like. The numbers on screen change immediately but NOTHING is sent. "Apply
// all" sends every change in a single request; "Discard all" throws them away.

const bulkBtn = document.getElementById('bulkBtn');
const bulkBar = document.getElementById('bulkBar');

function bulkCount() { return Object.keys(bulkBase).length; }

function bulkSetLocal(it, newQty) {
  const before = it.qty || 0;
  if (!(it.id in bulkBase)) bulkBase[it.id] = before;
  it.qty = Math.max(0, newQty);
  if (it.qty === bulkBase[it.id]) delete bulkBase[it.id];

  const el = document.querySelector(`[data-id="${it.id}"]`);
  if (el) {
    const q = el.querySelector('[data-role="qty"]');
    if (q) q.textContent = it.qty;
    bulkVisual(el, it.id);
  }
  updateBulkBar();
}

// Outline + "+N"/"-N" badge on a row/cell that has an unapplied bulk change.
function bulkVisual(el, id) {
  const it = items.find(x => x.id === id);
  const changed = bulkMode && !!it && (id in bulkBase);
  const d = changed ? it.qty - bulkBase[id] : 0;
  el.classList.toggle('bulk-changed', changed);
  const badge = el.querySelector('[data-role="delta"]');
  if (badge) badge.textContent = changed ? (d > 0 ? '+' + d : '−' + Math.abs(d)) : '';
  const q = el.querySelector('[data-role="qty"]');
  if (q) q.classList.toggle('pending', changed || !!pendingDelta[id]);
}

function updateBulkBar() {
  const n = bulkCount();
  bulkBar.classList.toggle('show', bulkMode);
  document.getElementById('bulkSummary').textContent = n === 0
    ? 'Bulk edit — adjust any quantities, then apply them all at once.'
    : `${n} item${n === 1 ? '' : 's'} changed — not saved yet`;
  document.getElementById('bulkApply').disabled = n === 0;
  document.getElementById('bulkDiscard').disabled = n === 0;
}

function discardBulk() {
  for (const id in bulkBase) {
    const it = items.find(x => x.id === Number(id));
    if (it) it.qty = bulkBase[id];
    delete bulkBase[id];
  }
}

async function setBulkMode(on) {
  if (on === bulkMode) return;
  if (on) {
    // Push out any debounced single-item edits first so the baseline is current.
    for (const id of Object.keys(pendingTimers)) {
      clearTimeout(pendingTimers[id]);
      await flush(Number(id));
    }
    bulkMode = true;
  } else {
    if (bulkCount() > 0 && !confirm(`Discard ${bulkCount()} unsaved change${bulkCount() === 1 ? '' : 's'}?`)) return;
    discardBulk();
    bulkMode = false;
  }
  document.body.classList.toggle('bulk-on', bulkMode);
  bulkBtn.classList.toggle('active', bulkMode);
  bulkBtn.textContent = bulkMode ? 'Exit bulk edit' : 'Bulk edit';
  render();
}

bulkBtn.onclick = () => setBulkMode(!bulkMode);

document.getElementById('bulkDiscard').onclick = () => {
  if (bulkCount() === 0) return;
  discardBulk();
  render();
  toast('Changes discarded.');
};

document.getElementById('bulkApply').onclick = async () => {
  const changes = [];
  for (const id in bulkBase) {
    const it = items.find(x => x.id === Number(id));
    if (!it) continue;
    const delta = it.qty - bulkBase[id];
    if (delta !== 0) changes.push({id: Number(id), delta});
  }
  if (changes.length === 0) return;

  const applyBtn = document.getElementById('bulkApply');
  applyBtn.disabled = true;
  try {
    const res = await fetch('/api/consumables/bulk', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({changes})
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Bulk save failed');

    for (const r of data.results) {
      const it = items.find(x => x.id === r.id);
      if (it) it.qty = r.new_qty;   // reconcile with what Snipe-IT actually stored
      delete bulkBase[r.id];
    }
    // Anything that failed keeps its draft and stays highlighted so it can be retried.
    const failed = data.errors.length;
    render();
    toast(failed
      ? `Applied ${data.results.length}; ${failed} failed and ${failed === 1 ? 'is' : 'are'} still highlighted.`
      : `Applied ${data.results.length} change${data.results.length === 1 ? '' : 's'}.`);
  } catch (e) {
    toast('Bulk save failed — your changes are still here, try Apply again.');
    updateBulkBar();
  }
};

// --- Photo attach: file picker, click-to-arm + paste, and drag-and-drop --
//
// Three ways to get a photo onto an item, all funneling into attachPhoto():
//   1. The small upload button on a thumbnail opens a normal file picker.
//   2. Click a thumbnail to "arm" it (a ring highlights it), then Cmd+V /
//      Ctrl+V pastes whatever image is on the clipboard onto that item.
//   3. Drag an image file from Finder/Explorer straight onto a thumbnail.

let photoTargetId = null;
const photoFileInput = document.getElementById('photoFileInput');
function startPhotoUpload(id) {
  photoTargetId = id;
  photoFileInput.click();
}
photoFileInput.addEventListener('change', async () => {
  const file = photoFileInput.files[0];
  photoFileInput.value = '';
  if (!file || photoTargetId == null) return;
  await attachPhoto(photoTargetId, file);
});

async function attachPhoto(id, file) {
  const dataUrl = await fileToDataUrl(file);
  const res = await fetch(`/api/consumables/${id}/photo`, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({image: dataUrl})
  });
  const data = await res.json();
  if (!res.ok) { toast(data.error || 'Photo upload failed.'); return; }
  const it = items.find(x => x.id === id);
  if (it) it.image_url = data.image_url;
  // Cache-bust just this thumbnail: the server now returns the fresh URL,
  // but if it ever happens to match a previously-cached URL for this item
  // the browser could still show the old bytes, so re-render with a
  // one-off `?v=` on the <img src> for this id.
  photoVersion[id] = Date.now();
  render();
  toast('Photo saved.');
}

function fileToDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

// --- Click-to-arm + paste ---------------------------------------------

let armedItemId = null;
let armTimer = null;
const ARM_TIMEOUT_MS = 15000; // auto-disarm if nothing happens for a while

function armItem(id) {
  armedItemId = id;
  document.querySelectorAll('.thumb-wrap.armed, .gthumb-wrap.armed').forEach(el => el.classList.remove('armed'));
  const wrap = document.querySelector(`[data-id="${id}"] .thumb-wrap, [data-id="${id}"] .gthumb-wrap`);
  if (wrap) wrap.classList.add('armed');
  toast('Ready to paste — copy an image, then press ⌘V / Ctrl+V.');
  clearTimeout(armTimer);
  armTimer = setTimeout(disarm, ARM_TIMEOUT_MS);
}

function disarm() {
  armedItemId = null;
  clearTimeout(armTimer);
  document.querySelectorAll('.thumb-wrap.armed, .gthumb-wrap.armed').forEach(el => el.classList.remove('armed'));
}

// Wires up one thumbnail (list row or grid cell) for arm-to-paste, the small
// upload button, and drag-and-drop. `wrap` is the .thumb-wrap / .gthumb-wrap
// element; `it` is that row's item.
function wirePhotoTarget(wrap, it) {
  if (!wrap) return;

  const target = wrap.querySelector('.photo-target');
  if (target) target.onclick = () => armItem(it.id);

  const uploadBtn = wrap.querySelector('.thumb-upload-btn');
  if (uploadBtn) uploadBtn.onclick = (e) => { e.stopPropagation(); startPhotoUpload(it.id); };

  wrap.addEventListener('dragover', (e) => { e.preventDefault(); wrap.classList.add('dragover'); });
  wrap.addEventListener('dragleave', () => wrap.classList.remove('dragover'));
  wrap.addEventListener('drop', async (e) => {
    e.preventDefault();
    wrap.classList.remove('dragover');
    const file = e.dataTransfer.files && e.dataTransfer.files[0];
    if (file && file.type.startsWith('image/')) await attachPhoto(it.id, file);
  });
}

// A paste anywhere on the page attaches to whichever item is currently
// armed. If nothing is armed, or the clipboard has no image, this does
// nothing and normal paste behavior (e.g. into a text field) proceeds as
// usual.
window.addEventListener('paste', async (e) => {
  if (armedItemId == null) return;
  const dt = e.clipboardData || window.clipboardData;
  if (!dt) return;

  let imageItem = null;
  for (const dtItem of dt.items) {
    if (dtItem.type && dtItem.type.startsWith('image/')) { imageItem = dtItem; break; }
  }
  if (!imageItem) return;

  e.preventDefault();
  const file = imageItem.getAsFile();
  const targetId = armedItemId;
  disarm();
  await attachPhoto(targetId, file);
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && armedItemId != null) disarm();
});

// Clicking anywhere that isn't a thumbnail (or its upload button) disarms,
// so a stray later paste doesn't land on the wrong item.
document.addEventListener('click', (e) => {
  if (armedItemId == null) return;
  if (e.target.closest('.thumb-wrap, .gthumb-wrap, .thumb-upload-btn')) return;
  disarm();
});

// --- Import / Export -----------------------------------------------------

document.getElementById('exportBtn').onclick = () => { window.location.href = '/api/export'; };

const importFileInput = document.getElementById('importFileInput');
document.getElementById('importBtn').onclick = () => importFileInput.click();
importFileInput.addEventListener('change', async () => {
  const file = importFileInput.files[0];
  importFileInput.value = '';
  if (!file) return;

  toast('Importing…');
  // The CSV goes up as plain text (no multipart), which the stdlib server reads directly.
  const res = await fetch('/api/import', {
    method: 'POST', headers: {'Content-Type': 'text/csv'}, body: await file.text()
  });
  const data = await res.json();
  if (!res.ok) { toast(data.error || 'Import failed.'); return; }

  const summary = document.getElementById('importSummary');
  const parts = [];
  parts.push(`<div>${data.created.length} created, ${data.updated.length} updated.</div>`);
  if (data.created.length) parts.push(`<div>Created: ${data.created.map(escapeHtml).join(', ')}</div>`);
  if (data.updated.length) parts.push(`<div>Updated: ${data.updated.map(escapeHtml).join(', ')}</div>`);
  if (data.errors.length) {
    parts.push(`<div class="err">${data.errors.length} row(s) failed:</div>`);
    data.errors.forEach(e => parts.push(`<div class="err">Row ${e.row} (${escapeHtml(e.name || '')}): ${escapeHtml(e.error)}</div>`));
  }
  summary.innerHTML = parts.join('');
  document.getElementById('importModal').classList.add('show');
  await load();
});
document.getElementById('closeImport').onclick = () => document.getElementById('importModal').classList.remove('show');

// --- misc ------------------------------------------------------------------

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), 2600);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

document.getElementById('search').addEventListener('input', render);
document.getElementById('refresh').addEventListener('click', load);

// --- View toggle (List / Quick view grid) ---------------------------------

const viewListBtn = document.getElementById('viewListBtn');
const viewGridBtn = document.getElementById('viewGridBtn');
viewListBtn.onclick = () => setView('list');
viewGridBtn.onclick = () => setView('grid');

function setView(view) {
  currentView = view;
  viewListBtn.classList.toggle('active', view === 'list');
  viewGridBtn.classList.toggle('active', view === 'grid');
  render();
}

// --- Deploy awareness -------------------------------------------------------
// If the server has been updated since this page loaded, say so. It only offers a
// reload (never forces one) so unapplied Bulk edit changes aren't thrown away.

async function checkVersion() {
  try {
    const res = await fetch('/api/version');
    if (!res.ok) return;
    const data = await res.json();
    if (data.version && data.version !== PAGE_VERSION) showUpdateBanner(data.version);
  } catch (e) { /* server restarting mid-deploy; try again next tick */ }
}

function showUpdateBanner(newVersion) {
  if (document.getElementById('updateBanner')) return;
  const bar = document.createElement('div');
  bar.id = 'updateBanner';
  bar.innerHTML = `A new version (${escapeHtml(newVersion)}) is available. <button class="btn" id="reloadNow">Reload</button>`;
  document.body.appendChild(bar);
  document.getElementById('reloadNow').onclick = () => {
    if (bulkMode && bulkCount() > 0 && !confirm('You have unapplied bulk changes that a reload will discard. Reload anyway?')) return;
    window.location.reload();
  };
}

setInterval(checkVersion, 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) checkVersion(); });
checkVersion();

load();

'use strict';

const PAGE_SIZE = 50;
let offset = 0;
let total = 0;
let debounce = null;

const $ = (id) => document.getElementById(id);
const els = {
  q: $('q'), applied: $('applied'), status: $('status'), source: $('source'),
  remote: $('remote'), company: $('company'), location: $('location'),
  active: $('active'), sort: $('sort'), rows: $('rows'), empty: $('empty'),
  stats: $('stats'), banner: $('banner'), pageInfo: $('pageInfo'),
};

function filterParams() {
  const p = new URLSearchParams();
  const add = (key, value) => { if (value) p.set(key, value); };
  add('q', els.q.value.trim());
  add('applied', els.applied.value);
  add('status', els.status.value);
  add('source', els.source.value);
  add('remote', els.remote.value);
  add('company', els.company.value.trim());
  add('location', els.location.value.trim());
  add('active', els.active.value);
  add('sort', els.sort.value);
  return p;
}

function showBanner(message) {
  if (!message) { els.banner.classList.add('hidden'); return; }
  els.banner.textContent = message;
  els.banner.classList.remove('hidden');
}

// The server rejects mutating requests that are not application/json (a CSRF
// guard), so every call declares it, body or not.
async function api(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
  });
  const text = await res.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { error: text }; }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function fillSelect(select, values, labelPrefix) {
  const current = select.value;
  select.innerHTML = `<option value="">${labelPrefix}: any</option>`;
  for (const v of values) {
    if (!v) continue;
    const opt = document.createElement('option');
    opt.value = v;
    opt.textContent = v;
    select.appendChild(opt);
  }
  select.value = current;
}

async function loadFacets() {
  const f = await api('/api/facets');
  fillSelect(els.status, f.statuses || [], 'Status');
  fillSelect(els.source, f.sources || [], 'Source');
  fillSelect(els.remote, f.remote || [], 'Work type');
}

async function loadStats() {
  const s = await api('/api/stats');
  els.stats.innerHTML =
    `<b>${s.total}</b> tracked · <b>${s.applied}</b> applied · ` +
    `<b>${s.not_applied}</b> open to apply · <b>${s.added_today}</b> found today`;
}

function row(job) {
  const tr = document.createElement('tr');
  tr.className = (job.applied ? 'is-applied ' : '') + (job.active ? '' : 'is-inactive');

  const check = document.createElement('td');
  const box = document.createElement('input');
  box.type = 'checkbox';
  box.checked = !!job.applied;
  box.title = job.applied ? `Applied ${job.applied_at || ''}` : 'Mark as applied';
  box.addEventListener('change', async () => {
    box.disabled = true;
    try {
      const updated = await api(`/api/jobs/${job.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ applied: box.checked }),
      });
      Object.assign(job, updated);
      tr.replaceWith(row(job));
      loadStats();
    } catch (e) {
      box.checked = !box.checked;
      showBanner(`Could not update: ${e.message}`);
    } finally {
      box.disabled = false;
    }
  });
  check.appendChild(box);
  tr.appendChild(check);

  const role = document.createElement('td');
  role.className = 'role';
  const link = document.createElement('a');
  link.href = job.url || '#';
  link.target = '_blank';
  link.rel = 'noopener';
  link.textContent = job.title || '(untitled)';
  role.appendChild(link);
  if (job.salary || job.employment_type || job.remote) {
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = [job.employment_type, job.remote, job.salary].filter(Boolean).join(' · ');
    role.appendChild(meta);
  }
  tr.appendChild(role);

  const cell = (text) => {
    const td = document.createElement('td');
    td.textContent = text || '';
    return td;
  };
  tr.appendChild(cell(job.company));
  tr.appendChild(cell(job.location));

  const src = document.createElement('td');
  const tag = document.createElement('span');
  tag.className = 'tag';
  tag.textContent = job.source;
  src.appendChild(tag);
  tr.appendChild(src);

  tr.appendChild(cell(job.posted_at || (job.first_seen || '').slice(0, 10)));

  const statusTd = document.createElement('td');
  const select = document.createElement('select');
  select.className = 'status';
  for (const opt of (window.__statuses || ['new', 'applied'])) {
    const o = document.createElement('option');
    o.value = opt;
    o.textContent = opt;
    select.appendChild(o);
  }
  select.value = job.status;
  select.addEventListener('change', async () => {
    try {
      const updated = await api(`/api/jobs/${job.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ status: select.value }),
      });
      Object.assign(job, updated);
      tr.replaceWith(row(job));
      loadStats();
    } catch (e) {
      showBanner(`Could not update: ${e.message}`);
    }
  });
  statusTd.appendChild(select);
  tr.appendChild(statusTd);

  const notesTd = document.createElement('td');
  const notes = document.createElement('input');
  notes.className = 'notes';
  notes.value = job.notes || '';
  notes.placeholder = '—';
  notes.addEventListener('change', async () => {
    try {
      await api(`/api/jobs/${job.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ notes: notes.value }),
      });
      job.notes = notes.value;
    } catch (e) {
      showBanner(`Could not save notes: ${e.message}`);
    }
  });
  notesTd.appendChild(notes);
  tr.appendChild(notesTd);

  const actions = document.createElement('td');
  const del = document.createElement('button');
  del.className = 'del';
  del.textContent = '×';
  del.title = 'Remove from the list';
  del.addEventListener('click', async () => {
    if (!confirm(`Remove "${job.title}" from the list?`)) return;
    try {
      await api(`/api/jobs/${job.id}`, { method: 'DELETE' });
      tr.remove();
      loadStats();
    } catch (e) {
      showBanner(`Could not delete: ${e.message}`);
    }
  });
  actions.appendChild(del);
  tr.appendChild(actions);

  return tr;
}

async function loadJobs() {
  const params = filterParams();
  params.set('limit', PAGE_SIZE);
  params.set('offset', offset);
  $('exportLink').href = '/api/export.csv?' + filterParams().toString();

  try {
    const data = await api('/api/jobs?' + params.toString());
    total = data.total;
    els.rows.innerHTML = '';
    for (const job of data.jobs) els.rows.appendChild(row(job));

    const isEmpty = data.jobs.length === 0;
    els.empty.classList.toggle('hidden', !isEmpty);
    if (isEmpty) {
      els.empty.textContent = total === 0 && !params.get('q')
        ? 'No jobs yet. Hit “Refresh sources”, add one manually, or import from the browser bookmarklet.'
        : 'No jobs match these filters.';
    }

    const from = total === 0 ? 0 : offset + 1;
    const to = Math.min(offset + data.count, total);
    els.pageInfo.textContent = `${from}–${to} of ${total}`;
    $('prevBtn').disabled = offset === 0;
    $('nextBtn').disabled = to >= total;
  } catch (e) {
    showBanner(`Could not load jobs: ${e.message}`);
  }
}

function reload(resetPage = true) {
  if (resetPage) offset = 0;
  loadJobs();
}

function wireFilters() {
  els.q.addEventListener('input', () => {
    clearTimeout(debounce);
    debounce = setTimeout(() => reload(), 220);
  });
  for (const el of [els.applied, els.status, els.source, els.remote, els.active, els.sort]) {
    el.addEventListener('change', () => reload());
  }
  for (const el of [els.company, els.location]) {
    el.addEventListener('input', () => {
      clearTimeout(debounce);
      debounce = setTimeout(() => reload(), 220);
    });
  }
  $('clearBtn').addEventListener('click', () => {
    for (const el of [els.q, els.company, els.location]) el.value = '';
    for (const el of [els.applied, els.status, els.source, els.remote]) el.value = '';
    els.active.value = '1';
    els.sort.value = 'first_seen';
    reload();
  });
  $('prevBtn').addEventListener('click', () => { offset = Math.max(0, offset - PAGE_SIZE); loadJobs(); });
  $('nextBtn').addEventListener('click', () => { offset += PAGE_SIZE; loadJobs(); });
}

function wireRefresh() {
  $('refreshBtn').addEventListener('click', async () => {
    const btn = $('refreshBtn');
    btn.disabled = true;
    btn.textContent = 'Refreshing…';
    showBanner('');
    try {
      const report = await api('/api/refresh', { method: 'POST' });
      const lines = [`Refresh: +${report.inserted} new, ${report.updated} updated.`];
      for (const s of report.sources || []) {
        if (s.blocked || s.error || s.partial || !s.found) lines.push(`• ${s.source}: ${s.message}`);
      }
      showBanner(lines.length > 1 ? lines.join('\n') : '');
      await Promise.all([loadFacets(), loadStats()]);
      reload();
    } catch (e) {
      showBanner(`Refresh failed: ${e.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = 'Refresh sources';
    }
  });
}

function wireAddDialog() {
  const dialog = $('addDialog');
  $('addBtn').addEventListener('click', () => dialog.showModal());
  $('addForm').addEventListener('submit', async (event) => {
    if (event.submitter && event.submitter.value === 'cancel') return;
    const form = new FormData($('addForm'));
    const payload = {
      title: form.get('title'),
      company: form.get('company'),
      location: form.get('location'),
      url: form.get('url'),
      source: form.get('source') || 'manual',
      notes: form.get('notes'),
      applied: form.get('applied') === 'on',
    };
    try {
      await api('/api/jobs', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      $('addForm').reset();
      await Promise.all([loadFacets(), loadStats()]);
      reload();
    } catch (e) {
      showBanner(`Could not add job: ${e.message}`);
    }
  });
}

(async function start() {
  wireFilters();
  wireRefresh();
  wireAddDialog();
  try {
    const facets = await api('/api/facets');
    window.__statuses = facets.statuses || [];
    fillSelect(els.status, facets.statuses || [], 'Status');
    fillSelect(els.source, facets.sources || [], 'Source');
    fillSelect(els.remote, facets.remote || [], 'Work type');
  } catch (_) { /* filters still work without facets */ }
  await loadStats().catch(() => {});
  await loadJobs();
})();

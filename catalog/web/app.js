'use strict';
// Only the read-only DTO is fetched. No installer, credentials or host-path API.
const $ = (id) => document.getElementById(id);
const state = { data: null, category: 'All', view: 'catalog', opener: null };
const escapeHTML = (value) => String(value).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const list = (items) => `<ul>${items.map((item) => `<li>${escapeHTML(item)}</li>`).join('')}</ul>`;

function render() {
  const installed = state.view === 'installed';
  $('search').disabled = installed;
  $('filters').hidden = installed;
  $('results').setAttribute('aria-labelledby', installed ? 'installed-tab' : 'catalog-tab');
  $('intro').textContent = installed ? 'Installation inventory is not connected.' : `${state.data.catalog_id} · catalog revision ${state.data.catalog_version} · Candidate visibility is not installation readiness.`;
  if (installed) {
    $('count').textContent = 'Installed count unknown';
    $('results').innerHTML = '<div class="empty"><h2>Installed state is unknown</h2><p>No installation inventory or runtime backend is connected. This is not evidence that no applications are installed.</p><button id="back-catalog">Browse catalog</button></div>';
    $('back-catalog').addEventListener('click', () => { setView('catalog'); $('catalog-tab').focus(); });
    return;
  }
  const query = $('search').value.trim().toLocaleLowerCase();
  const apps = state.data.apps.filter((app) => (state.category === 'All' || app.category === state.category) && [app.name, app.category, app.description, ...app.requirements].join(' ').toLocaleLowerCase().includes(query));
  $('count').textContent = `${apps.length} of ${state.data.apps.length} candidates`;
  if (!apps.length) {
    $('results').innerHTML = '<div class="empty"><h2>No matching applications</h2><p>Try another name, purpose or prerequisite, or choose another category.</p></div>';
    return;
  }
  $('results').innerHTML = '<div class="comparison-head" aria-hidden="true"><span>APPLICATION</span><span>MINIMAL SETUP</span><span>AVAILABILITY</span><span>EXPLORE</span></div>' + apps.map((app) => `
    <article class="app-row" aria-labelledby="name-${escapeHTML(app.id)}">
      <div class="app-identity"><span class="app-mark" aria-hidden="true">${escapeHTML(app.mark)}</span><div><p class="eyebrow">${escapeHTML(app.category)}</p><h2 id="name-${escapeHTML(app.id)}">${escapeHTML(app.name)}</h2><p class="muted">${escapeHTML(app.description)}</p></div></div>
      <div class="requirements"><p class="mobile-label eyebrow">MINIMAL SETUP</p>${list(app.requirements)}</div>
      <div class="availability"><span class="pill ${app.bundled ? '' : 'pending'}">${app.bundled ? 'Bundled definition' : 'Candidate · pending'}</span><p class="muted">${app.bundled ? `Catalog entry revision ${escapeHTML(app.catalog_revision)}. Host qualification not observed.` : 'Not shipped in the selected catalog.'}</p><p class="unknown">Installed: unknown<br>Runtime: unknown</p></div>
      <div class="row-actions"><button class="details" data-app="${escapeHTML(app.id)}" aria-label="View ${escapeHTML(app.name)} details">View details <span aria-hidden="true">↗</span></button><button disabled aria-describedby="reason-${escapeHTML(app.id)}">Install unavailable</button><p id="reason-${escapeHTML(app.id)}" class="reason">${escapeHTML(app.disabled_reason)}</p></div>
    </article>`).join('');
  document.querySelectorAll('.details').forEach((button) => button.addEventListener('click', () => openDetails(button.dataset.app, button)));
}

function setView(view) {
  state.view = view;
  for (const name of ['catalog', 'installed']) {
    const button = $(`${name}-tab`);
    button.setAttribute('aria-selected', String(name === view));
    button.tabIndex = name === view ? 0 : -1;
  }
  render();
}

function openDetails(id, opener) {
  const app = state.data.apps.find((item) => item.id === id);
  state.opener = opener;
  const bindings = app.bindings.length ? `<h3>Declared storage policy</h3><p class="muted">From the selected bundled metadata. Container targets below are not host selections; no filesystem is inspected.</p><div class="binding-list">${app.bindings.map((binding) => `<div class="binding"><strong>${escapeHTML(binding.id)}</strong><code>${escapeHTML(binding.target)}</code><span>${escapeHTML(binding.kind)} · ${binding.read_only ? 'read-only' : 'writable'} · ${escapeHTML(binding.create_policy)}</span><span>Owner ${escapeHTML(binding.uid)}:${escapeHTML(binding.gid)} · mode ${escapeHTML(binding.mode)}${binding.mountpoint_required ? ' · existing mountpoint required' : ''}</span></div>`).join('')}</div>` : '<p class="muted">No reviewed storage policy is shipped for this candidate. The requirements above are descriptive, not a deployable specification.</p>';
  $('drawer-content').innerHTML = `<span class="pill ${app.bundled ? '' : 'pending'}">${app.bundled ? 'Bundled definition' : 'Candidate · pending'}</span><h2 id="drawer-title">${escapeHTML(app.name)}</h2><p>${escapeHTML(app.description)}</p><h3>Minimal setup requirements</h3>${list(app.requirements)}${bindings}<h3>Native first-run handoff</h3><p>${escapeHTML(app.handoff)}</p><h3>Qualification & observations</h3><p>${escapeHTML(app.qualification)}</p><p>Installed: unknown · Runtime: unknown. ${escapeHTML(state.data.observation_reason)}</p><h3>Configure & review</h3><p>No host, storage paths or approval inputs can be submitted in this read-only browser. No OIDC, user provisioning or household dashboard integration is an installation prerequisite.</p><div class="notice"><strong>Installation unavailable</strong><p id="drawer-reason">${escapeHTML(app.disabled_reason)}</p></div><div class="drawer-actions"><button disabled aria-describedby="drawer-reason">Review publication plan</button><button disabled aria-describedby="drawer-reason">Approve deployment</button></div><p class="muted">Publication and deployment will require separate approvals through the shared backend. No approval is recorded here.</p><a href="${escapeHTML(app.source)}" target="_blank" rel="noopener noreferrer">Upstream documentation ↗</a>`;
  $('drawer').showModal();
  $('close-drawer').focus();
  $('drawer').scrollTop = 0;
}

$('close-drawer').addEventListener('click', () => $('drawer').close());
$('drawer').addEventListener('close', () => { if (state.opener?.isConnected) state.opener.focus(); });
$('search').addEventListener('input', () => { if (state.data) render(); });
for (const view of ['catalog', 'installed']) {
  $(`${view}-tab`).addEventListener('click', () => { if (state.data) setView(view); });
  $(`${view}-tab`).addEventListener('keydown', (event) => {
    if (state.data && ['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const next = event.key === 'Home' ? 'catalog' : event.key === 'End' ? 'installed' : view === 'catalog' ? 'installed' : 'catalog';
      setView(next); $(`${next}-tab`).focus();
    }
  });
}

async function loadCatalog() {
  try {
    const response = await fetch('/api/catalog', { credentials: 'omit', cache: 'no-store' });
    if (!response.ok) throw new Error('unavailable');
    const data = await response.json();
    if (data.schema_version !== 1 || !Array.isArray(data.apps)) throw new Error('unsupported');
    state.data = data;
    const categories = ['All', ...new Set(data.apps.map((app) => app.category))];
    for (const category of categories) {
      const button = document.createElement('button');
      button.textContent = category;
      button.setAttribute('aria-pressed', String(category === state.category));
      button.addEventListener('click', () => {
        state.category = category;
        for (const peer of $('filters').children) peer.setAttribute('aria-pressed', String(peer === button));
        render();
      });
      $('filters').append(button);
    }
    render();
  } catch {
    $('intro').textContent = 'Catalog unavailable';
    $('count').textContent = '';
    $('results').innerHTML = '<div class="empty" role="alert"><h2>Could not read the catalog</h2><p>No availability, installed state or runtime health can be inferred. Check the local server and reload this page.</p></div>';
    $('search').disabled = true;
  } finally { $('results').setAttribute('aria-busy', 'false'); }
}
loadCatalog();

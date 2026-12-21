'use strict';
// A thin human-operated client. Backend plans/receipts remain the only authority.
(() => {
  const escape = (value) => String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const pretty = value => escape(JSON.stringify(value, null, 2));
  const client = {data: null, request: null, plan: null, observed: null, operation: null,
    resumed: false, uncertain: false, stop: false, busy: false, message: '', onObservation: null};
  const storageKey = 'wildstone-basic-request-v2';
  let app;

  function remember() {
    try { localStorage.setItem(storageKey, JSON.stringify(client.request)); }
    catch { client.message = 'Browser storage unavailable. Copy the nonsecret request handoff before closing; do not change its request ID.'; }
  }

  function init(data, onObservation) {
    client.data = data;
    client.onObservation = onObservation;
    try {
      const raw = localStorage.getItem(storageKey);
      if (raw) {
        const request = JSON.parse(raw);
        if (request.schema_version === 2 && request.catalog.id === 'audiobookshelf'
            && request.designated_host === data.designated_host && Array.isArray(request.bindings)) {
          client.request = request;
          client.resumed = true;
          client.message = 'Saved request restored, not its outcome or approvals. Fetch fresh status before any further action.';
        }
      }
    } catch { client.message = 'Saved request unavailable. Preserve your previous request JSON for operator status/recovery.'; }
  }

  function newRequest(selected) {
    return {schema_version: 2, request_id: crypto.randomUUID(),
      catalog: {id: selected.id, version: selected.catalog_revision, digest: selected.catalog_digest},
      project_name: selected.id, service_id: 'svc_' + crypto.randomUUID().replaceAll('-', ''),
      designated_host: client.data.designated_host,
      bindings: selected.bindings.map(binding => ({id: binding.id, path: ''})),
      options: {application_origin: selected.application_origin, timezone: 'UTC'}};
  }

  function mount(selected) {
    app = selected;
    if (!app.install_enabled) return;
    if (!client.request) client.request = newRequest(app);
    draw();
  }

  function draw() {
    const root = document.getElementById('installation');
    if (!root || !app) return;
    const request = client.request;
    const result = client.observed?.result;
    const frozen = client.busy || client.resumed || client.uncertain || client.stop
      || ['published', 'complete', 'recovery_required'].includes(result);
    const canPublish = !frozen;
    const canDeploy = !client.busy && !client.stop && !client.uncertain && !client.resumed && result === 'published';
    root.innerHTML = `<h3>Configure basic installation</h3>
      <p>No OIDC, account provisioning, Homarr or library integration is required. Only this selected catalog entry can execute; preflight may refuse on this host.</p>
      <form id="install-form"><fieldset ${frozen ? 'disabled' : ''}>
      <label>Request ID<input name="request-id" readonly value="${escape(request.request_id)}"></label>
      <label>Designated host<input readonly value="${escape(request.designated_host)}"></label>
      <label>Service ID<input readonly value="${escape(request.service_id)}"></label>
      ${app.bindings.map(binding => `<label>${escape(binding.id)} — canonical host path
        <input name="binding-${escape(binding.id)}" required autocomplete="off" placeholder="/absolute/existing-parent/leaf" value="${escape(request.bindings.find(b => b.id === binding.id)?.path || '')}">
        <small>${escape(binding.target)} · ${escape(binding.kind)} · ${escape(binding.create_policy)} · ${escape(binding.uid)}:${escape(binding.gid)} ${escape(binding.mode)}${binding.mountpoint_required ? ' · existing mountpoint required' : ''}</small></label>`).join('')}
      <label>Timezone<input name="timezone" required maxlength="128" value="${escape(request.options.timezone)}"></label>
      <label>Application origin (catalog-declared; not configured by publication)<input readonly value="${escape(request.options.application_origin)}"></label>
      </fieldset><div class="drawer-actions">
      <button type="submit" ${canPublish ? '' : 'disabled'}>Review publication plan</button>
      <button type="button" id="review-deploy" ${canDeploy ? '' : 'disabled'}>Review fresh deployment plan</button>
      <button type="button" id="fresh-status" ${client.busy ? 'disabled' : ''}>Fetch fresh status</button>
      </div></form>
      <p role="status" id="install-message">${escape(client.busy ? 'Waiting for the backend. No success or readiness inferred.' : client.message)}</p>
      ${client.stop || result === 'recovery_required' ? '<p class="notice" role="alert">Recovery required: stop. Preserve receipts, configuration and data. No automatic retry, rollback or repair is available.</p>' : ''}
      <section id="review">${reviewHTML()}</section>
      ${client.operation ? `<h3>Last operation response (not a fresh observation)</h3><pre id="operation-json">${escape(client.operationRaw)}</pre>` : ''}
      <h3>Fresh status for this submitted request only</h3>
      <p>Not a host inventory. Observations can become stale; use Fetch fresh status.</p>
      <pre id="observed-json">${client.observed ? escape(client.observedRaw) : 'Unknown — no fresh status received in this page.'}</pre>
      <section id="handoff">${handoffHTML()}</section>
      <details><summary>Nonsecret request / reload handoff</summary><p>Keep this exact request ID and the same private backend configuration/state root. Approvals are never saved or restored.</p><pre>${pretty(request)}</pre></details>`;
    document.getElementById('install-form').addEventListener('submit', event => {
      event.preventDefault();
      if (!canPublish || client.busy) return;
      const form = new FormData(event.currentTarget);
      request.bindings = app.bindings.map(binding => ({id: binding.id, path: String(form.get('binding-' + binding.id))}));
      request.options.timezone = String(form.get('timezone'));
      review('publish');
    });
    // Editing a configuration invalidates its review. Never reuse a displayed
    // digest for a different request or silently normalize host paths.
    document.getElementById('install-form').addEventListener('input', event => {
      if (frozen) return;
      const name = event.target.name;
      if (name.startsWith('binding-')) request.bindings.find(b => b.id === name.slice(8)).path = event.target.value;
      if (name === 'timezone') request.options.timezone = event.target.value;
      client.plan = null;
      document.getElementById('review').innerHTML = '';
    });
    document.getElementById('review-deploy').addEventListener('click', () => { if (canDeploy) review('deploy'); });
    document.getElementById('fresh-status').addEventListener('click', status);
    if (client.plan) {
      document.getElementById('confirm-plan').addEventListener('change', event => {
        document.getElementById('approve-plan').disabled = !event.target.checked || client.busy;
      });
      document.getElementById('approve-plan').addEventListener('click', approve);
    }
  }

  function reviewHTML() {
    const plan = client.plan;
    if (!plan) return '';
    return `<h3>Exact returned ${escape(plan.stage)} plan</h3>
      <p>Review all files, pins, host paths, effects and limitations below. Digest <code>${escape(plan.digest)}</code>. This artifact is unchanged; nothing has been approved.</p>
      <pre id="plan-json" tabindex="0">${escape(client.planRaw)}</pre>
      <label class="approval"><input id="confirm-plan" type="checkbox" ${client.busy ? 'disabled' : ''}>I reviewed this exact plan and approve this stage only.</label>
      <button id="approve-plan" disabled>Approve ${plan.stage === 'publish' ? 'publication' : 'deployment'} only</button>`;
  }

  function handoffHTML() {
    if (!client.observed?.handoff) return '<p>URL remains unverified. Publication does not configure Caddy or deploy the application. No URL readiness is inferred.</p>';
    const access = client.observed.handoff.private_access;
    const privateHTML = access?.status === 'available' ? `<h4>Operator-started private first-run access</h4>
      <p>The documented loopback SSH-forward software path passed isolated qualification. The host-side native status probe passed, but your actual client SSH connection remains unverified. The fields ssh_forward_status=unverified and operator_handoff_usable=false are per-client observations, not a software qualification failure or a claim that you connected.</p>
      <ol><li>On your trusted client, replace SSH_USER@SSH_HOST with your authorized SSH login to this Docker host (never the catalog host ID). Verify the host-key fingerprint through a trusted channel; do not disable host-key checking. Require authorized forwarding before connecting; if denied, stop and ask your host operator, do not change server policy or bypass trust checks.</li>
      <li>Run in a foreground terminal: <code>${escape(access.tunnel_command)}</code></li>
      <li>Keep that terminal open and visit <code>${escape(access.local_url)}</code> on the same client. Ctrl-C closes the tunnel. Native account setup is your separate action.</li>
      <li>On a local port conflict, stop this attempt and choose an unused loopback client port, changing only 18765 in the command and local URL. Never bind 0.0.0.0 or kill an unfamiliar process.</li>
      <li>After container recreation or a failed connection, use Fetch fresh status to rediscover the endpoint, then restart the tunnel with the new command. Do not retain container addresses as configuration.</li></ol>` :
      '<p><strong>Private access unavailable.</strong> Basic runtime readiness does not establish browser access. Fetch fresh status for read-only rediscovery; ask your host operator if it remains unavailable. Do not reinstall or replay deployment to repair access.</p>';
    return `<h3>Native first-run & backup handoff</h3>
      <p>Planned HTTPS URL is unverified; no Caddy route, DNS, TLS or client reachability is configured or verified here. No public ingress or host port is added.</p>
      ${privateHTML}
      <p>Native first-run/manual account setup is pending. Back up app-owned state and media separately; off-host backup and tested restore remain operator work.</p>
      <pre>${pretty(client.observed.handoff)}</pre>`;
  }

  async function post(path, body) {
    const response = await fetch('/api/install/' + path, {method: 'POST', credentials: 'omit', cache: 'no-store',
      headers: {'Content-Type': 'application/json', 'X-Wildstone-Operator': '1'}, body: JSON.stringify(body)});
    if (!response.ok) throw new Error('transport unavailable');
    // Preserve raw JSON digits: backend storage facts contain 64-bit integers
    // which JavaScript Number cannot round-trip. Approval uses string digests
    // only; the complete reviewed artifact is displayed from unchanged text.
    const raw = await response.text();
    return {value: JSON.parse(raw), raw};
  }

  async function run(action) {
    if (client.busy) return;
    client.busy = true;
    draw();
    try { await action(); }
    catch {
      client.plan = null;
      client.observed = null;
      client.uncertain = true;
      client.message = 'Outcome unknown: connection/backend failed. Do not resubmit writes. Preserve this request and fetch fresh status; uncertain recovery must stop.';
      client.onObservation?.();
    } finally { client.busy = false; draw(); }
  }

  async function readStatus() {
    client.plan = null;
    const response = await post('status', client.request);
    client.observed = response.value;
    client.observedRaw = response.raw;
    client.observedAt = new Date().toISOString();
    client.resumed = false;
    client.uncertain = !['published', 'complete', 'refused', 'recovery_required'].includes(client.observed.result);
    if (client.observed.result === 'recovery_required') client.stop = true;
    client.message = client.uncertain ? 'Status unknown; stop and preserve evidence.' : `Fresh request status: ${client.observed.result}.`;
    client.onObservation?.();
  }

  async function status() {
    remember();
    await run(readStatus);
  }

  async function review(stage) {
    client.plan = null;
    remember();
    await run(async () => {
      const response = await post('plan/' + stage, client.request);
      const plan = response.value;
      client.operation = plan;
      client.operationRaw = response.raw;
      if (plan.result === 'planned' && plan.stage === stage && /^[0-9a-f]{64}$/.test(plan.digest)
          && plan.request.request_id === client.request.request_id) {
        client.plan = plan;
        client.planRaw = response.raw;
        client.message = 'Review the exact plan, then explicitly approve this stage only. No writes have been approved.';
      } else {
        client.message = `No executable plan: ${plan.result}. Correct configuration if refused; recovery_required must stop.`;
        if (plan.result === 'recovery_required') client.stop = true;
      }
    });
  }

  async function approve() {
    const plan = client.plan;
    if (client.busy || client.stop || client.uncertain || !plan || !document.getElementById('confirm-plan')?.checked) return;
    // This is the ONLY approval construction site: a separate explicit human
    // click AFTER rendering the exact returned stage plan. Never persist it.
    const approval = {schema_version: 1, stage: plan.stage, request_id: plan.request.request_id,
      request_digest: plan.request_digest, plan_digest: plan.digest};
    client.plan = null; // consume review even if execution refuses or loses its response
    await run(async () => {
      const response = await post('execute', {request: client.request, approval});
      client.operation = response.value;
      client.operationRaw = response.raw;
      if (client.operation.result === 'recovery_required') client.stop = true;
      await readStatus(); // observation only; NEVER plan/approve the next stage here
    });
  }

  function installedHTML() {
    if (!client.observed) return '<div class="empty"><h2>Installed state is unknown</h2><p>No fresh status for a submitted request. This is not evidence that no applications are installed.</p></div>';
    return `<div class="empty"><h2>Submitted Audiobookshelf request</h2><p>Request ${escape(client.request.request_id)} · observed ${escape(client.observedAt)}. Not a full-host inventory.</p><pre>${escape(client.observedRaw)}</pre>${handoffHTML()}</div>`;
  }
  window.catalogInstall = {init, mount, installedHTML};
})();

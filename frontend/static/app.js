// homecloud's pages: one app with four views (Overview, Instances, Templates, New VM), switched
// in the browser without reloading. The data comes from one list that refreshes itself.
// Everything is built with textContent, never innerHTML, so nothing from the API is ever
// treated as markup.

const $ = id => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c != null && c !== false) node.append(c);
  return node;
}

function px(name, size) {
  return el('span', {}, PIXELS.svg(name, size));
}

const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;
const GB = 1024 ** 3;

// ---------- state ----------

let cfg = null;              // /api/config: templates, limits, Proxmox UI
let list = null;             // /api/vms: { proxmox, vms }
let usage = undefined;       // /api/node usage, or null when the node can't be read
let filter = 'all';
let tpl = null;              // the template picked on New VM

// ---------- status of one VM ----------

const STEP_TEXT = {
  ubuntu: { create: 'Creating', start: 'Starting', wait: 'Booting, running cloud-init', cleanup: 'Finishing up' },
  windows: { create: 'Creating', start: 'Starting', wait: 'Installing Windows (20–40 min)', cleanup: 'Finishing up' },
};

const isBusy = vm => vm.state === 'creating' || vm.state === 'deleting';

/** [dot class, ...text] for a VM's status. */
function status(vm) {
  if (vm.state === 'creating') return ['busy', STEP_TEXT[vm.os][vm.step] || 'Creating'];
  if (vm.state === 'deleting') return ['busy', vm.error ? 'Deleting (retrying)' : 'Deleting'];
  if (vm.state === 'failed') return ['bad', 'Failed'];
  if (vm.power === 'running') return ['ok', 'Running · ', uptimeClock(vm.uptime)];
  if (vm.power === 'stopped') return ['', 'Stopped'];
  return ['', vm.power || 'Unknown'];
}

/** One word for the fleet squares and filters. */
function kind(vm) {
  if (isBusy(vm)) return 'busy';
  if (vm.state === 'failed') return 'bad';
  return vm.power === 'running' ? 'running' : 'stopped';
}

// Uptime to the second, any length: "42s", "5m 03s", "2h 05m 03s", "100d 02h 05m 03s".
function uptime(s) {
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
  const p = n => String(n).padStart(2, '0');
  if (d) return `${d}d ${p(h)}h ${p(m)}m ${p(sec)}s`;
  if (h) return `${h}h ${p(m)}m ${p(sec)}s`;
  if (m) return `${m}m ${p(sec)}s`;
  return `${sec}s`;
}

// Proxmox reports uptime when the list loads; between loads, count up here every second.
function uptimeClock(seconds) {
  return el('span', { class: 'uptime', 'data-base': seconds, 'data-at': Date.now() }, uptime(seconds));
}
setInterval(() => {
  for (const node of document.querySelectorAll('.uptime')) {
    node.textContent = uptime(+node.dataset.base + (Date.now() - +node.dataset.at) / 1000);
  }
}, 1000);

// ---------- copy buttons ----------

function svgIcon(paths) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  for (const [k, v] of Object.entries({ width: 13, height: 13, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' })) svg.setAttribute(k, v);
  for (const d of paths) {
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', d);
    svg.append(path);
  }
  return svg;
}
const COPY_ICON = ['M8 8h11a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z', 'M4 16V5a1 1 0 0 1 1-1h11'];
const CHECK_ICON = ['M20 6 9 17l-5-5'];

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return; } catch { }
  // No clipboard API: the old way.
  const t = el('textarea', { style: 'position:fixed;opacity:0' });
  t.value = text; document.body.append(t); t.select(); document.execCommand('copy'); t.remove();
}

function copyButton(text, label) {
  const btn = el('button', { class: 'copy', type: 'button', title: label, 'aria-label': label }, svgIcon(COPY_ICON));
  btn.addEventListener('click', async () => {
    await copyText(text);
    btn.replaceChildren(svgIcon(CHECK_ICON)); btn.classList.add('done');
    setTimeout(() => { btn.replaceChildren(svgIcon(COPY_ICON)); btn.classList.remove('done'); }, 1500);
  });
  return btn;
}

// ---------- routing ----------

const VIEWS = { '/': 'overview', '/instances': 'instances', '/templates': 'templates', '/new': 'new' };
const TITLES = { overview: 'homecloud', instances: 'Instances · homecloud', templates: 'Templates · homecloud', new: 'New VM · homecloud' };

function currentView() {
  return VIEWS[location.pathname] || 'overview';
}

function show() {
  const view = currentView();
  for (const s of document.querySelectorAll('[data-view]')) s.hidden = s.dataset.view !== view;
  for (const a of document.querySelectorAll('[data-nav]')) {
    if (a.dataset.nav === view) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  document.title = TITLES[view];
  if (view === 'new' && cfg) {
    const want = new URLSearchParams(location.search).get('template');
    buildForm(want);
    $('name').focus();
  }
  if (view === 'templates' && cfg) buildTemplates();
  render();
}

function go(href) {
  if (href === location.pathname + location.search) return;
  history.pushState(null, '', href);
  window.scrollTo(0, 0);
  show();
}

document.addEventListener('click', e => {
  const a = e.target.closest('a[data-link]');
  if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
  e.preventDefault();
  go(a.getAttribute('href'));
});
window.addEventListener('popstate', show);

// ---------- sidebar ----------

function renderSidebar() {
  const sys = $('sys'), dot = sys.querySelector('.dot');
  if (!list) return;
  dot.className = 'dot ' + (list.proxmox ? 'ok' : 'bad');
  $('sys-text').textContent = list.proxmox ? 'Proxmox reachable' : 'Proxmox unreachable';
  $('nav-count').textContent = list.vms.length || '';
}

function cells(fraction, n = 20) {
  const lit = Math.round(Math.min(1, Math.max(0, fraction)) * n);
  const hot = fraction >= 0.85;
  return el('div', { class: 'cells', style: `--n:${n}` },
    Array.from({ length: n }, (_, i) => el('i', { class: i < lit ? (hot ? 'on hot' : 'on') : null })));
}

function usageLine(label, value, fraction, n) {
  return el('div', { class: 'usage-line' },
    el('div', { class: 'usage-label' }, el('span', {}, label), el('b', {}, value)),
    cells(fraction, n));
}

function renderUsage() {
  const body = $('usage-body');
  if (!usage) { body.replaceChildren(el('p', { class: 'usage-none' }, usage === null ? 'No data' : 'Loading…')); return; }
  const memGb = b => (b / GB).toFixed(0);
  body.replaceChildren(
    usageLine('CPU', `${Math.round(usage.cpu * 100)}% of ${usage.cpus}`, usage.cpu, 20),
    usageLine('Memory', `${memGb(usage.mem_used)} / ${memGb(usage.mem_total)} GB`, usage.mem_used / usage.mem_total, 20),
  );
}

// ---------- overview ----------

function greeting(vms) {
  if (!list.proxmox) return 'Proxmox isn’t answering';
  const busy = vms.filter(isBusy).length, failed = vms.filter(v => v.state === 'failed').length;
  const running = vms.filter(v => v.power === 'running').length;
  if (busy) return `Working on ${plural(busy, 'VM')}`;
  if (failed) return `${plural(failed, 'VM')} ${failed === 1 ? 'needs' : 'need'} a look`;
  if (!vms.length) return 'No VMs yet. Make the first one';
  if (running === vms.length) return `All ${plural(vms.length, 'VM')} running`;
  return `${running} of ${plural(vms.length, 'VM')} running`;
}

function renderOverview() {
  if (!list) return;
  const vms = list.vms;
  $('greeting').textContent = greeting(vms);

  // What's happening: the newest step of anything being made or deleted.
  const busy = vms.filter(isBusy);
  if (busy.length) {
    const vm = busy[0];
    $('activity-title').textContent = `${vm.name}: ${status(vm).slice(1).filter(t => typeof t === 'string').join('')}`;
    $('activity-text').textContent = vm.last_event || 'Starting…';
  } else {
    $('activity-title').textContent = 'Nothing in progress';
    $('activity-text').textContent = 'New and deleted VMs show their latest step here.';
  }

  // The fleet: one square per VM, in VM ID order, then empty slots to fill out the row.
  $('fleet-badge').textContent = plural(vms.length, 'VM');
  const count = k => vms.filter(v => kind(v) === k).length;
  const parts = [[count('running'), 'running'], [count('stopped'), 'stopped'], [count('busy'), 'in progress'],
    [count('bad'), 'failed']].filter(([n], i) => n || i < 2).map(([n, word]) => `${n} ${word}`);
  $('fleet-desc').textContent = vms.length
    ? `${parts.join(', ')}. One square per VM; hover for its name.`
    : 'Every VM on the node, one square each.';
  const slots = Math.max(32, Math.ceil(vms.length / 16) * 16);
  $('fleet').replaceChildren(...vms.map(v => el('i', { class: kind(v), title: `${v.name} · VM ${v.vmid ?? '…'}` })),
    ...Array.from({ length: slots - vms.length }, () => el('i', { class: 'slot' })));

  // Capacity: what running VMs are given, against the node's size when we know it.
  const on = vms.filter(v => v.power === 'running');
  const cores = on.reduce((n, v) => n + (v.cores || 0), 0), mem = on.reduce((n, v) => n + (v.memory_gb || 0), 0);
  const meters = $('meters');
  if (usage) {
    const totalMem = Math.round(usage.mem_total / GB);
    $('capacity-desc').textContent = 'vCPUs and memory given to running VMs, against what the node has. vCPUs can be overcommitted; memory shouldn’t be.';
    meters.replaceChildren(
      usageLine('vCPUs', `${cores} / ${usage.cpus}`, cores / usage.cpus, 24),
      usageLine('Memory', `${mem} / ${totalMem} GB`, mem / totalMem, 24));
  } else {
    $('capacity-desc').textContent = 'vCPUs and memory given to running VMs. The node’s own size shows up once homecloud can read it.';
    meters.replaceChildren(
      el('div', { class: 'usage-label' }, el('span', {}, 'vCPUs'), el('b', {}, String(cores))),
      el('div', { class: 'usage-label' }, el('span', {}, 'Memory'), el('b', {}, `${mem} GB`)));
  }
}

function renderTemplatePeek() {
  if (!cfg) return;
  $('tpl-badge').textContent = String(cfg.templates.length);
  $('tpl-peek').replaceChildren(...cfg.templates.map(t =>
    el('div', {}, el('span', {}, t.label), el('span', {}, `${t.cores} vCPU · ${t.memory_gb} GB · ${t.disk_gb} GB`))));
  const ubuntu = cfg.templates.find(t => t.kind === 'ubuntu');
  if (ubuntu) {
    $('hero-quick').setAttribute('href', `/new?template=${encodeURIComponent(ubuntu.id)}`);
    $('hero-quick').querySelector('strong').textContent = `Quickest: ${ubuntu.label}`;
  }
}

// ---------- instances ----------

// Open log panels, by VM ID. A panel stays open across refreshes and only fetches what's new.
const logs = new Map();

function logLine(e) {
  const t = new Date(e.at);
  return el('div', { class: 'log-line ' + e.level },
    el('time', { datetime: e.at, title: t.toLocaleString() }, t.toLocaleTimeString([], { hour12: false })),
    el('span', { class: 'log-msg' }, e.message));
}

function logText(l) {
  return l.lines.map(e => `${e.at}  ${e.level.toUpperCase().padEnd(5)}  ${e.message}`).join('\n');
}

function openLog(vmid, name) {
  const body = el('div', { class: 'log-body', role: 'log' }, el('div', { class: 'log-empty' }, 'Loading…'));
  const l = { after: 0, lines: [], body, scroll: null };
  const copy = el('button', { class: 'btn', type: 'button', onclick: async e => {
    await copyText(`homecloud log for ${name}\n` + logText(l));
    e.target.textContent = 'Copied'; setTimeout(() => { e.target.textContent = 'Copy log'; }, 1500);
  } }, 'Copy log');
  l.panel = el('div', { class: 'vm-log' },
    el('div', { class: 'log-head' }, el('span', { class: 'label' }, `Log · ${name}`), copy), body);
  logs.set(vmid, l);
}

async function loadLog(vmid) {
  const l = logs.get(vmid);
  const { events } = await auth.api(`/api/vms/${vmid}/events?after=${l.after}`);
  if (!events.length) {
    if (!l.lines.length) l.body.replaceChildren(el('div', { class: 'log-empty' }, 'Nothing logged yet.'));
    return;
  }
  const b = l.body, atBottom = !l.lines.length || b.scrollHeight - b.scrollTop - b.clientHeight < 24;
  if (!l.lines.length) b.replaceChildren();
  for (const e of events) { l.lines.push(e); b.append(logLine(e)); }
  l.after = events[events.length - 1].id;
  if (atBottom) b.scrollTop = b.scrollHeight;  // follow along, unless you've scrolled up to read
}

async function act(button, fn) {
  button.disabled = true;
  try { await fn(); await refresh(); }
  catch (e) { alert(e.message); }
  finally { button.disabled = false; }
}

function powerButton(vm, path, text) {
  return el('button', { class: 'btn', type: 'button', onclick: e =>
    act(e.target, () => auth.api(`/api/vms/${vm.vmid}/${path}`, { method: 'POST' })) }, text);
}

function osText(vm) {
  if (vm.label) return vm.label;
  return vm.windows == null ? '' : vm.windows ? 'Windows' : 'Linux';
}

function osIcon(vm) {
  if (vm.windows) return 'windows';
  return vm.os === 'ubuntu' ? 'ubuntu' : 'server';
}

function ipLine(vm) {
  if (!vm.ip) return null;
  // How to get in, for the VMs homecloud made (it knows their accounts).
  const how = !vm.homecloud ? null
    : vm.os === 'ubuntu' ? `ssh ubuntu@${vm.ip}` : `RDP or ssh Administrator@${vm.ip}`;
  return el('div', { class: 'vm-ip' },
    el('span', { class: 'mono' }, vm.ip), copyButton(vm.ip, 'Copy IP'),
    how && el('span', { class: 'vm-connect' }, how));
}

// The VM's page in the Proxmox UI. The hash is Proxmox's own "which resource is selected" state.
function proxmoxUrl(vm) {
  return `${cfg.proxmox_ui}/#v1:0:=qemu%2F${vm.vmid}:4:::::::`;
}

function vmRow(vm) {
  const [dot, ...text] = status(vm);
  const actions = [];
  if (vm.state === 'ready' && vm.power) {
    if (vm.power === 'running') actions.push(powerButton(vm, 'shutdown', 'Shut down'), powerButton(vm, 'reboot', 'Reboot'));
    else actions.push(powerButton(vm, 'start', 'Start'));
  }
  if (vm.vmid && vm.power && cfg) {
    actions.push(el('a', { class: 'btn', target: '_blank', rel: 'noopener', href: proxmoxUrl(vm),
      title: `VM ${vm.vmid} in the Proxmox UI` }, 'Proxmox ↗'));
  }
  if (vm.homecloud) {
    const open = logs.has(vm.vmid);
    actions.push(el('button', { class: 'btn', type: 'button', 'aria-expanded': String(open), onclick: () => {
      if (open) logs.delete(vm.vmid); else openLog(vm.vmid, vm.name);
      refresh();
    } }, open ? 'Hide log' : 'Log'));
  }
  if (vm.protected) {
    actions.push(el('button', { class: 'btn', type: 'button', disabled: '',
      title: 'Protection is on in Proxmox (Options → Protection)' }, 'Protected'));
  } else if (vm.state !== 'deleting') {
    actions.push(el('button', { class: 'btn danger', type: 'button', onclick: e => {
      if (confirm(`Delete ${vm.name} (VM ${vm.vmid})? Its disks are deleted too. This can't be undone.`)) {
        act(e.target, () => auth.api(`/api/vms/${vm.vmid}`, { method: 'DELETE' }));
      }
    } }, 'Delete'));
  }

  const sub = [osText(vm), vm.vmid && `VM ${vm.vmid}`].filter(Boolean).join(' · ');
  return el('div', { class: 'vm' },
    el('div', { class: 'vm-os' }, PIXELS.svg(osIcon(vm), 22)),
    el('div', {},
      el('div', { class: 'vm-name' }, vm.name),
      el('div', { class: 'vm-sub' }, sub),
      ipLine(vm),
    ),
    el('div', { class: 'vm-sub' }, vm.cores ? `${vm.cores} vCPU · ${vm.memory_gb} GB · ${vm.disk_gb} GB disk` : ''),
    el('div', {},
      el('div', { class: 'vm-status' }, el('span', { class: 'dot ' + dot }), el('span', {}, text)),
      vm.error && el('div', { class: 'vm-error' }, vm.error),
      // While it's working, the latest thing the worker did.
      !vm.error && vm.last_event && isBusy(vm) && el('div', { class: 'vm-last', title: vm.last_event }, vm.last_event),
    ),
    el('div', { class: 'vm-actions' }, actions),
  );
}

const FILTERS = {
  all: () => true,
  running: vm => vm.power === 'running',
  stopped: vm => vm.power !== 'running',
  homecloud: vm => vm.homecloud,
};

function renderInstances() {
  if (!list) return;
  $('pve-down').hidden = list.proxmox;
  const ids = new Set(list.vms.map(v => v.vmid));
  for (const id of logs.keys()) if (!ids.has(id)) logs.delete(id);  // VM's gone
  for (const l of logs.values()) l.scroll = l.body.scrollTop;  // re-adding a node resets it
  const shown = list.vms.filter(FILTERS[filter]);
  $('vms').replaceChildren(...(shown.length
    ? shown.flatMap(vm => logs.has(vm.vmid) ? [vmRow(vm), logs.get(vm.vmid).panel] : [vmRow(vm)])
    : [el('div', { class: 'empty' }, list.vms.length ? 'Nothing matches this filter.' : 'No VMs yet. Make one with New VM.')]));
  for (const l of logs.values()) if (l.scroll != null) l.body.scrollTop = l.scroll;
}

$('filters').addEventListener('click', e => {
  const b = e.target.closest('button[data-filter]');
  if (!b) return;
  filter = b.dataset.filter;
  for (const x of $('filters').children) x.setAttribute('aria-pressed', String(x === b));
  renderInstances();
});

// ---------- refreshing ----------

function render() {
  renderSidebar();
  renderUsage();
  const view = currentView();
  if (view === 'overview') { renderOverview(); renderTemplatePeek(); }
  if (view === 'instances') renderInstances();
}

let timer = null;
async function refresh() {
  clearTimeout(timer);
  try {
    list = await auth.api('/api/vms');
    if (currentView() === 'instances') {
      await Promise.all([...logs.keys()].map(id => loadLog(id).catch(() => {})));
    }
  } catch (e) {
    if (!list) $('vms').replaceChildren(el('div', { class: 'empty' }, 'Couldn’t load VMs: ' + e.message));
  }
  render();
  // Quick while something's happening, slow otherwise; not at all in a hidden tab.
  const busy = list && list.vms.some(isBusy);
  timer = setTimeout(() => document.hidden ? null : refresh(), busy ? 4000 : 15000);
}

async function refreshUsage() {
  try { usage = (await auth.api('/api/node')).usage; } catch { usage = null; }
  renderUsage();
  if (currentView() === 'overview') renderOverview();
}
setInterval(() => { if (!document.hidden) refreshUsage(); }, 30000);

document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); refreshUsage(); } });

// ---------- new VM ----------

const NOTES = {
  ubuntu: ['HOMECLOUD_SSH_KEYS isn’t set, so Ubuntu VMs can’t be made yet.',
    'Ubuntu cloud image. Sign in as ubuntu with your SSH key; there’s no password.'],
  windows: ['HOMECLOUD_WINDOWS_ADMIN_PASSWORD isn’t set, so Windows VMs can’t be made yet.',
    'Unattended install, 20–40 minutes. RDP in as Administrator with the password from Infisical, ' +
    'or ssh Administrator@ with your key. Ping and SSH are open.'],
};

function chooseTemplate(id) {
  const t = cfg.templates.find(t => t.id === id) || cfg.templates[0];
  tpl = t.id;
  for (const b of $('template-choices').children) b.setAttribute('aria-pressed', String(b.dataset.value === t.id));
  $('cores').max = cfg.limits.cores;
  $('memory_gb').min = t.min_memory_gb; $('memory_gb').max = cfg.limits.memory_gb;
  $('disk_gb').min = t.min_disk_gb; $('disk_gb').max = cfg.limits.disk_gb;
  $('cores').value = t.cores; $('memory_gb').value = t.memory_gb; $('disk_gb').value = t.disk_gb;
  const notReady = t.kind === 'windows' ? !cfg.windows_ready : !cfg.ubuntu_ready;
  $('template-note').textContent = NOTES[t.kind][notReady ? 0 : 1];
  $('create-submit').disabled = notReady;
}

function buildForm(want) {
  $('template-choices').replaceChildren(...cfg.templates.map(t =>
    el('button', { class: 'choice', type: 'button', 'data-value': t.id, onclick: () => chooseTemplate(t.id) },
      px(t.kind === 'windows' ? 'windows' : 'ubuntu', 34),
      el('span', {}, el('strong', {}, t.label), el('small', {}, `${t.cores} vCPU · ${t.memory_gb} GB · ${t.disk_gb} GB`)))));
  chooseTemplate(want || tpl || cfg.templates[0].id);
  $('create-error').hidden = true;
}

$('name').addEventListener('input', e => { e.target.value = e.target.value.toLowerCase(); });

$('create').addEventListener('submit', async e => {
  e.preventDefault();
  const f = e.target, err = $('create-error');
  err.hidden = true;
  $('create-submit').disabled = true;
  try {
    const made = await auth.api('/api/vms', { method: 'POST', body: JSON.stringify({
      name: $('name').value.trim(), template: tpl,
      cores: +f.cores.value, memory_gb: +f.memory_gb.value, disk_gb: +f.disk_gb.value,
    }) });
    $('name').value = '';
    // Straight to the list with its log open, so you can watch it come up.
    if (made.vmid) openLog(made.vmid, made.name);
    filter = 'all';
    for (const x of $('filters').children) x.setAttribute('aria-pressed', String(x.dataset.filter === 'all'));
    go('/instances');
    refresh();
  } catch (ex) {
    err.textContent = ex.message; err.hidden = false;
  } finally {
    $('create-submit').disabled = false;
  }
});

// ---------- templates ----------

function num(name, value, min, max) {
  return el('input', { name, type: 'number', value, min, max, required: '' });
}

function field(label, input) {
  return el('div', { class: 'field' }, el('label', {}, label, input));
}

function templateForm(t) {
  const err = el('span', { class: 'error-text', hidden: '' });
  const win = t.kind === 'windows';
  const form = el('form', { class: 'template panel', autocomplete: 'off' },
    el('div', { class: 'template-head' }, px(win ? 'windows' : 'ubuntu', 22),
      el('strong', {}, t.label), el('small', {}, t.id)),
    el('div', { class: 'row' },
      field('Name', el('input', { name: 'label', type: 'text', value: t.label, maxlength: 40, required: '' })),
      field('vCPUs', num('cores', t.cores, 1, cfg.limits.cores)),
      field('Memory (GB)', num('memory_gb', t.memory_gb, t.min_memory_gb, cfg.limits.memory_gb)),
      field('Disk (GB)', num('disk_gb', t.disk_gb, t.min_disk_gb, cfg.limits.disk_gb)),
    ),
    win && el('div', { class: 'row' },
      field('Install ISO', el('input', { name: 'iso', type: 'text', class: 'mono', value: t.iso, required: '' })),
      field('Edition (image index)', num('image_index', t.image_index, 1, 20)),
    ),
    el('div', { class: 'actions' }, el('button', { class: 'btn primary', type: 'submit' }, 'Save'), err),
  );
  form.addEventListener('submit', async e => {
    e.preventDefault();
    const f = e.target, button = f.querySelector('button');
    err.hidden = true; button.disabled = true;
    try {
      await auth.api(`/api/templates/${t.id}`, { method: 'PUT', body: JSON.stringify({
        label: f.label.value.trim(), cores: +f.cores.value, memory_gb: +f.memory_gb.value, disk_gb: +f.disk_gb.value,
        iso: win ? f.iso.value.trim() : null, image_index: win ? +f.image_index.value : null,
      }) });
      cfg = await auth.api('/api/config');
      buildTemplates();
    } catch (ex) {
      err.textContent = ex.message; err.hidden = false; button.disabled = false;
    }
  });
  return form;
}

function buildTemplates() {
  $('template-list').replaceChildren(...cfg.templates.map(templateForm));
}

// ---------- start ----------

$('sign-out').onclick = () => auth.signOut();

(async () => {
  show();
  try {
    cfg = await auth.api('/api/config');
    $('node-name').textContent = cfg.proxmox_node;
    $('proxmox-link').href = cfg.proxmox_ui;
  } catch {
    $('create-submit').disabled = true;
  }
  show();
  refresh();
  refreshUsage();
})();

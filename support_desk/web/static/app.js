/* Support desk front end. All state comes from the server (GET /api/state) and
   every action calls the JSON API, then re-renders from the response.
   UI-only state (view, selection, filters, open panels) stays in the browser. */

import { $, $$, esc, multiline, icon, avatar, initialsOf, api, makeFormatters, ago, duration, safeUrl } from './lib.js';

/* ------------------------------------------------------------------ state */

let D = null;                       // the last /api/state response
let fmt = makeFormatters('UTC');
const articles = new Map();         // article id -> article object, 'loading' or 'missing'
const unsent = new Map();           // ticket id -> {blocks:{index:text}, closing?, manual?}
const saveTimers = new Map();
let saveChain = Promise.resolve(true);
let busy = false;

const UI_KEY = 'support-desk:ui';
const PROMPT_KEY = 'support-desk:brand-prompt-dismissed';
const ui = Object.assign(
  { view: 'mine', selected: null, search: '', filter: 'active', tab: 'conversation' },
  (() => { try { return JSON.parse(sessionStorage.getItem(UI_KEY)) || {}; } catch { return {}; } })(),
  { sources: false, sourceIndex: 0, routeEdit: null, specialist: false, note: '', preview: null, previewKey: '', brandForm: null, brandFile: null, sup: null, supPreview: null, supKey: '' },
);
function persistUi() {
  try { sessionStorage.setItem(UI_KEY, JSON.stringify({ view: ui.view, selected: ui.selected, search: ui.search, filter: ui.filter, tab: ui.tab })); } catch { /* storage unavailable */ }
}

const VIEWS = { mine: 'My tickets', all: 'All tickets', attention: 'Needs attention', team: 'Team overview', settings: 'Settings' };
const COLOR_LABELS = { nav: 'Sidebar', ink: 'Text', muted: 'Muted text', line: 'Lines', accent: 'Accent', 'accent-soft': 'Accent, soft', canvas: 'Background', green: 'Positive', red: 'Warning' };
const RESERVED_VARS = new Set(['radius', 'font', 'heading']);
const LOGO_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/svg+xml'];
const MAX_LOGO = 512 * 1024;

/* ---------------------------------------------------------------- lookups */

const isDemo = () => D?.mode === 'demo';
const me = () => D?.me?.staff_id || null;
const canSwitch = () => !!D?.me?.can_switch_staff;
const isAdmin = () => D?.me?.role === 'admin';
const staff = id => D.team.staff.find(s => s.id === id) || {
  id, name: id === 'system' ? 'System' : (id || 'Unknown'), first_name: id === 'system' ? 'System' : (id || 'Unknown'),
  initials: id === 'system' ? 'SY' : initialsOf(id), color: 'slate', role: '', languages: [], skills: [], load: 0,
};
const ticket = () => D?.tickets?.find(t => t.id === ui.selected) || null;
const company = t => t.account?.company || (t.customer_email || '').split('@')[1] || 'No account';
// The first-response clock stops at the first approved reply: an answered ticket is never "due".
const dueSoon = t => !t.first_response_at && t.deadline_minutes != null && t.deadline_minutes < 30;
const flags = t => t.attention || [];
const attention = t => t.status !== 'Resolved' && (t.needs_review || t.pending || dueSoon(t) || t.unsupported || flags(t).length > 0);
const isSupervisor = id => !!id && (D.team.fallback_supervisors || []).includes(id);
const owned = () => D.tickets.filter(t => t.owner === me() && t.status !== 'Resolved');
const incomingFor = id => D.tickets.filter(t => t.pending?.to_id === id);
const enc = encodeURIComponent;
const cited = b => b.article_id != null && b.passage != null;

function visible() {
  let rows = D.tickets.filter(t => ui.view === 'mine' ? t.owner === me() || t.pending?.to_id === me() : ui.view === 'attention' ? attention(t) : true);
  if (ui.filter === 'active') rows = rows.filter(t => t.status !== 'Resolved');
  else if (ui.filter === 'resolved') rows = rows.filter(t => t.status === 'Resolved');
  else if (ui.filter === 'urgent') rows = rows.filter(t => t.status !== 'Resolved' && (t.priority === D.team.priorities[0] || dueSoon(t)));
  const q = ui.search.trim().toLowerCase();
  if (q) rows = rows.filter(t => [t.external_id, t.subject, company(t), t.customer_name, staff(t.owner).name].some(v => String(v || '').toLowerCase().includes(q)));
  return rows;
}

function timeLabel(t) {
  if (t.status === 'Resolved') return 'Resolved';
  if (t.approved.length || t.first_response_at) return 'Awaiting customer';
  const n = t.deadline_minutes;
  if (n == null) return 'No response target';
  if (n < 0) return `${duration(n)} overdue`;
  if (t.sla_breached) return 'Breach recorded';
  return `${duration(n)} to respond`;
}

/* ------------------------------------------------------------------ brand */

let appliedVars = [];
let brandSig = '';
function applyBrand(b) {
  const sig = JSON.stringify(b);
  if (sig === brandSig) return;
  brandSig = sig;
  const style = document.documentElement.style;
  appliedVars.forEach(k => style.removeProperty('--' + k));
  appliedVars = [];
  for (const [k, v] of Object.entries(b.colors || {})) {
    if (/^[a-z][a-z0-9-]{0,31}$/.test(k) && /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(v) && !RESERVED_VARS.has(k)) {
      style.setProperty('--' + k, v);
      appliedVars.push(k);
    }
  }
  document.title = brandTitle(b);
  const fav = $('#favicon');
  if (fav) fav.href = b.logo_url || 'data:,';
  const theme = $('meta[name="theme-color"]');
  if (theme && b.colors?.nav) theme.content = b.colors.nav;
}
const brandTitle = b => (b.company_name ? `${b.company_name} · ${b.product_name}` : b.product_name);
function brandMark(b, cls = 'brand-mark') {
  if (b.logo_url) return `<span class="${cls} has-logo"><img src="${esc(b.logo_url)}" alt=""></span>`;
  return `<span class="${cls}">${esc((b.company_name || b.product_name || '?').trim().charAt(0).toUpperCase())}</span>`;
}

/* ----------------------------------------------------------------- server */

function remember(t) {
  t._serverText = t.draft.map(b => b.text);
  const u = unsent.get(t.id);
  if (u) {
    for (const [i, text] of Object.entries(u.blocks)) {
      const b = t.draft[+i];
      if (!b) continue;
      if (cited(b) && text !== b.text) { b.needs_recheck = true; b.recheck_note = null; }
      b.text = text;
    }
    if ('closing' in u) t.closing = u.closing;
    if ('manual' in u) t.manual = u.manual;
  }
  return t;
}

let firstLoad = true;
async function refresh() {
  const data = await api('GET', '/api/state');
  if (data.me.must_change_password) {
    D = data;
    applyBrand(D.brand);
    renderPasswordScreen();
    return;
  }
  const wasForced = D?.me?.must_change_password;
  data.tickets.forEach(remember);
  D = data;
  if ((firstLoad || wasForced) && !me() && ui.view === 'mine') ui.view = 'all';
  firstLoad = false;
  fmt = makeFormatters(D.team.timezone);
  applyBrand(D.brand);
  render();
}

function replaceTicket(t) {
  remember(t);
  const i = D.tickets.findIndex(x => x.id === t.id);
  if (i >= 0) D.tickets[i] = t; else D.tickets.unshift(t);
  return t;
}

/* Run a ticket action. In demo mode, or when other tickets or workload change, reload the whole state. */
async function mutate(path, body, { reload = false, success } = {}) {
  if (busy) return null;
  busy = true;
  try {
    const t = await api('POST', path, body);
    if (t && t.id) replaceTicket(t);
    if (reload || isDemo()) await refresh(); else render();
    if (success) toast(typeof success === 'function' ? success(t) : success);
    return t;
  } catch (e) {
    toast(e.message);
    return null;
  } finally {
    busy = false;
  }
}

/* --------------------------------------------------------- draft saving */

function queueEdit(t, patch) {
  const u = unsent.get(t.id) || { blocks: {} };
  if (patch.block !== undefined) u.blocks[patch.block] = patch.text;
  if (patch.closing !== undefined) u.closing = patch.closing;
  if (patch.manual !== undefined) u.manual = patch.manual;
  unsent.set(t.id, u);
  clearTimeout(saveTimers.get(t.id));
  saveTimers.set(t.id, setTimeout(() => flush(t.id), 700));
}

function flush(tid) {
  clearTimeout(saveTimers.get(tid));
  saveTimers.delete(tid);
  saveChain = saveChain.then(() => save(tid), () => save(tid));
  return saveChain;
}

async function flushAll() {
  let ok = true;
  for (const tid of [...unsent.keys()]) ok = (await flush(tid)) && ok;
  return ok;
}

const recheckSig = t => (t ? t.draft.map(b => `${b.needs_recheck}|${b.recheck_note || ''}|${b.check_note || ''}`).join(',') + `|${t.closing_check || ''}` : '');

async function save(tid) {
  const u = unsent.get(tid);
  if (!u) return true;
  unsent.delete(tid);
  const body = { blocks: Object.entries(u.blocks).map(([index, text]) => ({ index: +index, text })) };
  if ('closing' in u) body.closing = u.closing;
  if ('manual' in u) body.manual = u.manual;
  try {
    const before = recheckSig(D.tickets.find(t => t.id === tid));
    const t = replaceTicket(await api('POST', `/api/tickets/${enc(tid)}/draft`, body));
    if (recheckSig(t) !== before && !document.activeElement?.matches?.('.draft-body textarea')) render();
    return true;
  } catch (e) {
    if (e.status === 0) {
      // Network problem: keep the text and try again shortly. Newer typing wins.
      const newer = unsent.get(tid) || { blocks: {} };
      unsent.set(tid, { ...u, ...newer, blocks: { ...u.blocks, ...newer.blocks } });
      clearTimeout(saveTimers.get(tid));
      saveTimers.set(tid, setTimeout(() => flush(tid), 4000));
      toast('Your reply could not be saved yet. Retrying when the server is reachable.');
    } else {
      toast('Your edit was not saved: ' + e.message);
      refresh().catch(() => {});
    }
    return false;
  }
}

/* ----------------------------------------------------------------- render */

const SCROLLERS = ['.ticket-rows', '.detail-scroll', '.source-cards', '.team-mode'];

function snapshot() {
  const el = document.activeElement;
  let key = null;
  if (el && el !== document.body && $('#app').contains(el)) {
    if (el.id) key = '#' + CSS.escape(el.id);
    else if (el.dataset.draftIndex !== undefined) key = `[data-draft-index="${el.dataset.draftIndex}"]`;
    else if (el.dataset.colorKey) key = `[data-color-key="${CSS.escape(el.dataset.colorKey)}"]`;
    else if (el.dataset.action) {
      key = `[data-action="${CSS.escape(el.dataset.action)}"]`;
      for (const a of ['id', 'view', 'index', 'tab']) if (el.dataset[a] !== undefined) key += `[data-${a}="${CSS.escape(el.dataset[a])}"]`;
    }
  }
  const scroll = {};
  for (const s of SCROLLERS) { const n = $(s); if (n) scroll[s] = [n.scrollTop, n.scrollLeft]; }
  let start = null, end = null;
  try { start = el.selectionStart; end = el.selectionEnd; } catch { /* not a text field */ }
  return { key, start, end, scroll, place: ui.view + '|' + ui.selected };
}

function restore(s) {
  if (s.place === ui.view + '|' + ui.selected) {
    for (const [sel, [top, left]] of Object.entries(s.scroll)) { const n = $(sel); if (n) { n.scrollTop = top; n.scrollLeft = left; } }
  }
  if (s.key) {
    const el = $(s.key, $('#app'));
    if (el) {
      el.focus({ preventScroll: true });
      if (s.start != null) { try { el.setSelectionRange(s.start, s.end); } catch { /* not a text field */ } }
    }
  }
}

function render() {
  if (!D) return;
  if (D.me.must_change_password) { renderPasswordScreen(); return; }
  const list = visible();
  const workspace = !['team', 'settings'].includes(ui.view);
  if (workspace && !list.some(t => t.id === ui.selected)) { ui.selected = list[0]?.id || null; ui.tab = 'conversation'; }
  persistUi();
  const snap = snapshot();
  const t = workspace ? ticket() : null;
  $('#app').innerHTML = `${renderSidebar()}<div class="app-body">${renderTopbar()}${renderIntakeFailures()}<main class="main-content ${workspace ? '' : 'team-mode'}">${
    ui.view === 'team' ? renderTeam() : ui.view === 'settings' ? renderSettings() : renderList(list) + (t ? renderTicket(t) : renderBlank())
  }</main></div>`;
  restore(snap);
  resizeDrafts();
  if (t) { ensurePreview(t); ensureSupPreview(t); ensureArticles(t); }
  if (ui.view === 'settings' && isAdmin()) ensureAccounts();
}

/* Admin only: incoming ticket events that failed after their retries (from /api/state). */
function renderIntakeFailures() {
  const failed = (isAdmin() && D.intake?.failed_events) || [];
  if (!failed.length) return '';
  const total = Number(D.intake.failed) || failed.length;
  const category = e => String(e.error || 'Unknown error').split(':')[0].slice(0, 60);
  const rows = failed.slice(0, 5).map(e => `<li>Event ${esc(e.id)} · ${esc(e.external_id)} · ${esc(fmt.stamp(e.updated_at || e.received_at))} · ${esc(category(e))}</li>`).join('');
  return `<div class="read-only-notice intake-failures" role="alert"><b>${esc(total)} incoming ticket event${total === 1 ? '' : 's'} failed to process.</b> A redelivery from the ticketing system retries it; details are in the server log.<ul>${rows}</ul></div>`;
}

function navButton(view, ico, count) {
  const label = VIEWS[view];
  return `<button class="nav-link ${ui.view === view ? 'active' : ''}" data-action="nav" data-view="${view}" aria-label="${label}" title="${label}" ${ui.view === view ? 'aria-current="page"' : ''}>${icon(ico)}<span>${label}</span>${count !== undefined ? `<span class="nav-count">${count}</span>` : ''}</button>`;
}

function renderSidebar() {
  const b = D.brand;
  const title = b.company_name || b.product_name;
  const sub = b.company_name ? b.product_name : '';
  const bottom = isDemo()
    ? `<div class="demo-pill"><span></span> DEMO MODE</div><p>${esc(D.now_label)}</p>
       <button class="sidebar-reset" data-action="simulate">${icon('plus')} Simulate a new ticket</button>
       <button class="sidebar-reset" data-action="reset">${icon('reset')} Reset demo</button>`
    : `<div class="demo-pill live"><span></span> LIVE</div><p>${D.capabilities.ticketing ? `Connected to ${esc(D.capabilities.ticketing)}` : 'No ticketing system configured'}<br>Tickets arrive by webhook</p>`;
  return `<aside class="sidebar"><a class="brand" href="#" data-action="home" aria-label="${esc(title)} home">${brandMark(b)}<span class="brand-text">${esc(title)}${sub ? `<span class="brand-sub">${esc(sub)}</span>` : ''}</span></a>
    <div class="workspace-label">WORKSPACE<span class="live-dot"></span></div>
    <nav aria-label="Main navigation">${navButton('mine', 'inbox', owned().length + incomingFor(me()).length)}${navButton('all', 'all', D.tickets.filter(t => t.status !== 'Resolved').length)}${navButton('attention', 'flag', D.tickets.filter(attention).length)}${navButton('team', 'team')}${navButton('settings', 'settings')}</nav>
    <div class="sidebar-note"><div class="note-symbol">${icon('spark')}</div><b>A little less busywork.</b><p>Clear ownership.<br>Better answers.<br>People in control.</p></div>
    <div class="sidebar-bottom">${bottom}</div></aside>`;
}

function renderTopbar() {
  const showPrompt = isAdmin() && D.brand.source === 'default' && !localStorage.getItem(PROMPT_KEY) && ui.view !== 'settings';
  const prompt = showPrompt
    ? `<span class="brand-prompt"><button class="brand-prompt-link" data-action="nav" data-view="settings" title="Upload your brand kit in Settings">${icon('upload')}<span>Upload your brand</span></button><button class="brand-prompt-close" data-action="dismiss-brand-prompt" aria-label="Dismiss the brand upload prompt" title="Dismiss">${icon('close')}</button></span>`
    : '';
  const demo = isDemo()
    ? `<span class="demo-badge" title="${esc(D.now_label)}"><i></i>Demo mode<span class="demo-badge-time"> · ${esc(D.now_label)}</span></span>
       <button class="icon-button mobile-reset" data-action="simulate" aria-label="Simulate a new ticket" title="Simulate a new ticket">${icon('plus')}</button>
       <button class="icon-button mobile-reset" data-action="reset" aria-label="Reset demo" title="Reset demo">${icon('reset')}</button>`
    : '';
  const current = me();
  let who;
  if (canSwitch()) {
    const options = (current ? '' : '<option value="" selected>Choose a teammate</option>') + D.team.staff.map(s => `<option value="${esc(s.id)}" ${s.id === current ? 'selected' : ''}>${esc(s.name)}</option>`).join('');
    who = `<label class="view-as"><span class="view-as-label">Working as</span><select id="viewer" aria-label="Working as">${options}</select>${icon('chevron')}</label>`;
  } else {
    who = `<span class="signed-in" title="Signed in as ${esc(D.me.user)}"><span class="view-as-label">Signed in as</span><b>${esc(current ? staff(current).name : D.me.user)}</b>${current ? '' : '<small>Admin</small>'}</span>`;
  }
  return `<header class="topbar"><div class="breadcrumb">Workspace <span>/</span> <strong>${VIEWS[ui.view]}</strong></div><div class="top-right">${prompt}${demo}<span class="header-divider"></span>
    ${who}${current ? avatar(staff(current)) : ''}
    <form class="logout-form" method="post" action="/logout"><button class="icon-button" type="submit" aria-label="Log out" title="Log out">${icon('logout')}</button></form></div></header>`;
}

const priorityTag = t => `<span class="priority ${esc(String(t.priority).toLowerCase())}"><i></i>${esc(t.priority)}</span>`;
const tierTiny = tier => esc(String(tier).length > 8 ? String(tier).slice(0, 3).toUpperCase() : String(tier).toUpperCase());

function renderList(list) {
  const noTickets = D.tickets.length === 0;
  const empty = noTickets && !isDemo()
    ? `<div class="empty-state">${icon('inbox')}<h3>No tickets yet</h3><p>Tickets arrive from your ticketing system by webhook. Each one appears here with an owner already assigned.</p></div>`
    : ui.view === 'mine' && !me()
      ? `<div class="empty-state">${icon('inbox')}<h3>No tickets of your own</h3><p>You are signed in as the admin. Log in with a rep account to work on tickets.</p></div>`
      : `<div class="empty-state">${icon('inbox')}<h3>All clear here</h3><p>${ui.search ? 'No tickets match your search.' : 'No tickets in this view.'}</p><button class="text-button" data-action="clear-filters">Clear filters</button></div>`;
  const opt = (v, l) => `<option value="${v}" ${ui.filter === v ? 'selected' : ''}>${l}</option>`;
  return `<section class="ticket-list" aria-label="Ticket queue"><div class="list-heading"><div><p class="eyebrow">YOUR SUPPORT WORKSPACE</p><h1>${VIEWS[ui.view]} <span>${list.length}</span></h1></div></div>
    <div class="list-tools"><label class="search-box">${icon('search')}<input id="search" type="search" placeholder="Search tickets" value="${esc(ui.search)}" aria-label="Search tickets"></label>
    <div class="queue-controls"><label><select id="filter" aria-label="Filter tickets">${opt('active', 'Active tickets')}${opt('urgent', 'Urgent / due soon')}${opt('resolved', 'Resolved')}${opt('all', 'All statuses')}</select></label><span>${icon('clock')} Next response</span></div></div>
    <div class="ticket-rows">${list.length ? list.map(renderRow).join('') : empty}${resolvedNote()}</div>
    <div class="queue-footer"><span class="live-dot"></span> Every ticket has an owner</div></section>`;
}

/* The state lists every unresolved ticket but only the most recent resolved ones. */
function resolvedNote() {
  if (!['resolved', 'all'].includes(ui.filter)) return '';
  const shown = D.tickets.filter(t => t.status === 'Resolved').length, total = D.resolved_total ?? shown;
  return total > shown ? `<p class="section-caption resolved-cap">Showing the ${esc(shown)} most recent of ${esc(total)} resolved tickets. Older ones are in your ticketing system.</p>` : '';
}

function renderRow(t) {
  const incoming = t.pending?.to_id === me();
  return `<button class="ticket-row ${t.id === ui.selected ? 'selected' : ''}" data-action="select-ticket" data-id="${esc(t.id)}" aria-current="${t.id === ui.selected}"><div class="row-top"><span>${esc(t.external_id)}</span><span>${esc(ago(t.created_at, D.now))}</span></div>
    <div class="row-title">${esc(t.subject)}</div><p class="row-preview">${esc(t.preview)}</p>
    <div class="row-customer"><span class="customer-dot">${esc(initialsOf(t.customer_name))}</span><span>${esc(company(t))}</span><span class="tier-tiny">${tierTiny(t.tier)}</span></div>
    <div class="row-bottom">${priorityTag(t)}<span class="deadline ${dueSoon(t) && !t.approved.length && t.status !== 'Resolved' ? 'urgent' : ''}">${icon('clock')}${esc(timeLabel(t))}</span>${incoming ? '<span class="incoming-dot" title="Handoff awaiting your acceptance"></span>' : t.needs_review ? '<span class="review-dot" title="Needs review"></span>' : ''}</div>
    ${incoming ? '<div class="incoming-label">Handoff awaiting your acceptance</div>' : flags(t).length ? `<div class="attention-label" title="${esc(flags(t).map(f => f.text).join(' · '))}">${icon('warning')} ${esc(flags(t)[0].text)}${flags(t).length > 1 ? ` <b>+${flags(t).length - 1}</b>` : ''}</div>` : ''}</button>`;
}

function renderBlank() {
  if (D.tickets.length === 0 && !isDemo()) {
    const sys = D.capabilities.ticketing;
    return `<section class="blank-workspace">${brandMark(D.brand, 'big-brand')}<h2>Waiting for the first ticket.</h2><p class="blank-text">New tickets arrive by webhook from ${sys ? esc(sys) : 'your ticketing system'}. Point its webhook at <code>/webhooks/${esc(sys || '{ticketing}')}</code> on a public HTTPS address. Each ticket gets an owner on arrival.</p></section>`;
  }
  return `<section class="blank-workspace">${brandMark(D.brand, 'big-brand')}<h2>A little breathing room.</h2><p>Select a ticket or explore the team queue.</p></section>`;
}

function renderTicket(t) {
  const owner = staff(t.owner), isOwner = !!me() && t.owner === me();
  const sync = t.sync_error ? `<span class="sync-error" title="${esc(t.sync_error)}">${icon('warning')} Ticketing update pending</span>`
    : t.sync_warning ? `<span class="sync-error" title="${esc(t.sync_warning)}">${icon('warning')} Assignee not synced</span>` : '';
  const shield = t.account?.source === 'crm' && t.account?.id ? icon('shield') : '';
  return `<section class="ticket-workspace ${ui.sources ? 'has-sources' : ''}" aria-label="Selected ticket"><div class="ticket-detail">
    <div class="ticket-header"><div class="ticket-meta"><span class="ticket-id">${esc(t.external_id)}</span><span>·</span>${icon(t.channel === 'Email' ? 'mail' : 'inbox')}<span>${esc(t.channel)}</span><span>·</span><span>${esc(ago(t.created_at, D.now))}</span>${sync}<span class="status-pill ${esc(t.status.toLowerCase())}"><i></i>${esc(t.status)}</span></div>
    <h2>${esc(t.subject)}</h2>
    <div class="ticket-people"><span class="customer-avatar">${esc(initialsOf(t.customer_name))}</span><div><b>${esc(t.customer_name)}</b><span>${esc(company(t))}</span></div><div class="owner-info">${avatar(owner, 'small')}<span>Owner <b>${esc(owner.name)}</b></span></div></div></div>
    <div class="detail-scroll">
    <section class="account-strip" aria-label="Account context"><div><span>ACCOUNT</span><b>${esc(company(t))} ${shield}</b></div><div><span>PLAN</span><b>${esc(t.tier)}</b></div><div><span>SEATS</span><b>${esc(t.account?.seats ?? '-')}</b></div><div><span>CSM</span><b>${esc(t.account?.csm || '-')}</b></div><button class="icon-button" data-action="account" aria-label="View account details">${icon('external')}</button></section>
    ${renderAttention(t, isOwner)}${renderRouting(t, isOwner)}
    <div class="content-tabs" role="tablist"><button role="tab" aria-selected="${ui.tab === 'conversation'}" class="${ui.tab === 'conversation' ? 'active' : ''}" data-action="tab" data-tab="conversation">Conversation <span>${t.messages.length + t.approved.length}</span></button><button role="tab" aria-selected="${ui.tab === 'activity'}" class="${ui.tab === 'activity' ? 'active' : ''}" data-action="tab" data-tab="activity">Activity ${t.history.length ? `<span>${t.history.length}</span>` : ''}</button><span class="private-note">${icon('shield')} Internal AI review stays private</span></div>
    ${ui.tab === 'activity' ? renderHistory(t) : renderConversation(t) + renderComposer(t, isOwner) + (isDemo() ? renderTicketingLog(t) : '')}
    </div>
    <footer class="ticket-footer"><span>${icon('shield')} ${t.pending ? 'Ownership stays with ' + esc(owner.name) + ' until acceptance' : 'Human approval before every reply'}</span><button class="text-button" data-action="resolve" ${!isOwner || t.pending ? 'disabled' : ''}>${t.status === 'Resolved' ? 'Reopen ticket' : 'Mark resolved'} ${icon('check')}</button></footer>
    </div>${ui.sources ? renderSources(t) : ''}</section>`;
}

/* ---------------------------------------------------------------- routing */

const fieldsOf = t => ({ inquiry: t.inquiry, skill: t.skill, language: t.language, tier: t.tier });
const previewKey = (t, f, sp) => JSON.stringify([t.id, t.owner, f, sp]);

function languages(t, f) {
  const out = [];
  const add = l => { if (l && !out.includes(l)) out.push(l); };
  add(f.language); add(t.language);
  (D.team.languages || []).forEach(add);
  return out;
}

function fieldSelect(label, name, value, options, disabled) {
  const opts = options.includes(value) ? options : [value, ...options];
  return `<label class="reason-select"><span>${label}</span><select aria-label="Routing ${label.toLowerCase()}" data-route-field="${name}" ${disabled ? 'disabled' : ''}>${opts.map(o => `<option value="${esc(o)}" ${o === value ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select>${icon('chevron')}</label>`;
}

function renderRouting(t, isOwner) {
  const fields = ui.routeEdit || fieldsOf(t);
  const dirty = !!ui.routeEdit;
  const disabled = !isOwner || !!t.pending || t.status === 'Resolved';
  const skills = D.team.inquiry_types[fields.inquiry] || [fields.skill];
  const reasons = t.assigned_why.length ? t.assigned_why.map(esc).join(' <span>·</span> ') : 'Assignment reasons';
  const heading = t.reassigned_by
    ? `<button class="reassigned-label" data-action="show-history">Reassigned by ${esc(staff(t.reassigned_by).first_name)} ${icon('history')}</button>`
    : `<span class="automatic-tag">${t.routing_confirmed ? 'Reviewed by rep' : 'Automatically assigned'}</span>`;
  let lower;
  if (t.pending) {
    const p = t.pending;
    const action = p.to_id === me()
      ? `<span class="pending-actions"><button class="text-button" data-action="cancel-handoff">Decline</button><button class="primary small-button" data-action="accept-handoff">Accept handoff</button></span>`
      : isOwner ? '<button class="text-button" data-action="cancel-handoff">Cancel request</button>' : '';
    lower = `<div class="handoff-pending"><div>${icon('clock')}<span><b>Awaiting ${esc(staff(p.to_id).name)}${p.fallback ? ' · coverage coordination' : ''}</b><small>${esc(p.fields.inquiry)} → ${esc(p.fields.skill)}${p.note ? ' · ' + esc(p.note) : ''}</small></span></div>${action}</div>`;
  } else if (dirty) {
    const key = previewKey(t, fields, ui.specialist);
    const r = ui.previewKey === key ? ui.preview : null;
    let dest;
    if (!r) dest = `<div class="destination-heading"><div><span>SUGGESTED RECIPIENT</span><b>Finding the right teammate…</b></div></div>`;
    else if (r.error) dest = `<div class="destination-heading"><div><span>NO PREVIEW</span><b>${esc(r.error)}</b></div></div>`;
    else {
      const p = staff(r.person.id);
      dest = `<div class="destination-heading">${avatar(p, 'small')}<div><span>${r.fallback ? 'COVERAGE COORDINATION' : 'SUGGESTED RECIPIENT'}</span><b>${esc(r.person.name)} <small>${esc(r.person.role)}</small></b></div><span class="destination-load">${p.load ?? 0} active</span></div><p>${esc(r.why.join(' · '))}</p>`;
    }
    lower = `<div class="reassign-preview" aria-live="polite">${dest}<label class="specialist-check"><input id="specialist-only" type="checkbox" ${ui.specialist ? 'checked' : ''}> Require a specialist</label>
      <input class="handoff-note" id="handoff-note" placeholder="${fields.tier !== t.tier ? `Why the plan changes from ${esc(t.tier)} to ${esc(fields.tier)} (required)` : 'Add a handoff note (optional)'}" value="${esc(ui.note)}" aria-label="Handoff note" maxlength="2000">
      <div class="reassign-actions"><span>Current owner stays responsible until accepted.</span><button class="text-button" data-action="cancel-routing">Cancel</button><button class="primary small-button" data-action="reassign" ${r && !r.error ? '' : 'disabled'}>Reassign ${icon('arrow')}</button></div></div>`;
  } else {
    const label = t.routing_confirmed ? 'Inquiry reviewed' : t.intake_pending ? 'AI suggestion pending · routed on defaults' : t.confidence != null ? `Inquiry suggestion · ${esc(t.confidence)}% confidence` : 'No AI suggestion · defaults applied';
    const reasons = t.needs_review && !t.routing_confirmed && (t.review_reasons || []).length ? `<p class="section-caption review-reasons">${t.review_reasons.map(esc).join(' · ')}</p>` : '';
    lower = `<div class="classification-review"><span>${icon('spark')} ${label}${t.needs_review && !t.routing_confirmed ? '<b class="needs-review-text">Needs review</b>' : ''}</span><button class="text-button" data-action="confirm-routing" ${disabled || t.routing_confirmed ? 'disabled' : ''}>${t.routing_confirmed ? 'Confirmed' : `Confirm inquiry ${icon('check')}`}</button></div>${reasons}`;
  }
  return `<section class="routing-card" aria-label="Assignment reasons"><div class="routing-heading"><span class="routing-title">${icon('arrow')} ${isOwner ? 'Why assigned to me?' : `Why assigned to ${esc(staff(t.owner).first_name)}?`}</span>${heading}</div>
    <p class="routing-help">${isOwner ? 'Review the reasons. Change a category to find the right teammate.' : 'Assignment reasons for ' + esc(staff(t.owner).name) + '.'}</p>
    <div class="reason-chips">${fieldSelect('Inquiry', 'inquiry', fields.inquiry, Object.keys(D.team.inquiry_types), disabled)}${fieldSelect('Skill', 'skill', fields.skill, skills, disabled)}${fieldSelect('Language', 'language', fields.language, languages(t, fields), disabled)}${fieldSelect('Plan', 'tier', fields.tier, D.team.tiers, disabled)}</div>
    <div class="routing-bottom"><button class="operational-reason" data-action="routing-info" aria-label="Why this ticket was assigned: show all reasons">${icon('check')} ${reasons} ${icon('chevron')}</button>${!dirty && !disabled ? `<button class="text-button" data-action="specialist">Specialist handoff ${icon('arrow')}</button>` : ''}</div>
    ${lower}${renderSupervisor(t)}
    <div class="priority-review"><label>Response priority <select id="priority" aria-label="Response priority" ${disabled ? 'disabled' : ''}>${D.team.priorities.map(p => `<option value="${esc(p)}" ${t.priority === p ? 'selected' : ''}>${esc(p)}</option>`).join('')}</select></label><span>${t.priority_confirmed ? 'Reviewed by rep' : t.hold_priority ? 'Suggestion · not sent to the ticketing system until confirmed' : 'AI suggestion · awaiting review'}</span><button class="text-button" data-action="confirm-priority" ${disabled || t.priority_confirmed ? 'disabled' : ''}>${t.priority_confirmed ? 'Confirmed' : 'Confirm priority'}</button></div></section>`;
}

/* Why a supervisor should look at the ticket (owner away, fallback owner, plan lowered, on-call needed). */
function renderAttention(t, isOwner) {
  const list = flags(t);
  if (!list.length) return '';
  const onCall = list.some(f => f.code === 'escalation') && isOwner && !t.pending && !ui.routeEdit;
  return `<section class="attention-card" aria-label="Needs attention"><div>${icon('warning')}<b>Needs attention</b></div><ul>${list.map(f => `<li>${esc(f.text)}</li>`).join('')}</ul>${onCall ? `<button class="text-button" data-action="find-on-call">Find an on-call rep ${icon('arrow')}</button>` : ''}</section>`;
}

/* Supervisors move a ticket at once, with a reason. The ordinary handoff above is unchanged. */
const supKey = t => JSON.stringify([t.id, t.owner, ui.sup?.fields, ui.sup?.to || '']);

function renderSupervisor(t) {
  if (!isSupervisor(me()) || t.status === 'Resolved') return '';
  if (!ui.sup) return `<div class="supervisor-bar"><span>${icon('shield')} Supervisor</span><button class="text-button" data-action="sup-open">Reassign now ${icon('arrow')}</button></div>`;
  const f = ui.sup.fields;
  const r = ui.supKey === supKey(t) ? ui.supPreview : null;
  let dest;
  if (!r) dest = `<div class="destination-heading"><div><span>NEW OWNER</span><b>Checking the routing rules…</b></div></div>`;
  else if (r.error) dest = `<div class="destination-heading"><div><span>NOT POSSIBLE</span><b>${esc(r.error)}</b></div></div>`;
  else {
    const p = staff(r.person.id);
    dest = `<div class="destination-heading">${avatar(p, 'small')}<div><span>${r.fallback ? 'SUPERVISOR FALLBACK' : 'NEW OWNER'}</span><b>${esc(r.person.name)} <small>${esc(r.person.role)}</small></b></div><span class="destination-load">${esc(p.load ?? 0)} active</span></div><p>${esc(r.why.join(' · '))}</p>`;
  }
  const sel = (label, name, value, options) => `<label class="reason-select"><span>${esc(label)}</span><select aria-label="Reassign ${esc(label.toLowerCase())}" data-sup-field="${esc(name)}">${(options.includes(value) ? options : [value, ...options]).map(o => `<option value="${esc(o)}" ${o === value ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select>${icon('chevron')}</label>`;
  const people = `<label class="reason-select"><span>To</span><select id="sup-to" aria-label="Reassign to"><option value="">Routing rules choose</option>${D.team.staff.filter(s => s.id !== t.owner).map(s => `<option value="${esc(s.id)}" ${ui.sup.to === s.id ? 'selected' : ''}>${esc(s.name)}</option>`).join('')}</select>${icon('chevron')}</label>`;
  return `<div class="reassign-preview supervisor-reassign" aria-live="polite"><p class="section-caption">Supervisor reassignment: ownership moves at once, without waiting for acceptance. A pending handoff is cancelled. The reason is recorded in the activity.</p>
    <div class="reason-chips">${people}${sel('Inquiry', 'inquiry', f.inquiry, Object.keys(D.team.inquiry_types))}${sel('Skill', 'skill', f.skill, D.team.inquiry_types[f.inquiry] || [f.skill])}${sel('Language', 'language', f.language, languages(t, f))}${sel('Plan', 'tier', f.tier, D.team.tiers)}</div>
    ${dest}<input class="handoff-note" id="sup-reason" placeholder="Reason for the reassignment (required)" value="${esc(ui.sup.reason)}" aria-label="Reason for the reassignment" maxlength="2000">
    <div class="reassign-actions"><span>${esc(staff(t.owner).name)} stops owning the ticket now.</span><button class="text-button" data-action="sup-cancel">Cancel</button><button class="primary small-button" data-action="sup-reassign" ${r && !r.error ? '' : 'disabled'}>Reassign now ${icon('arrow')}</button></div></div>`;
}

let supSeq = 0;
function ensureSupPreview(t) {
  if (!ui.sup) return;
  const key = supKey(t);
  if (ui.supKey === key) return;
  ui.supKey = key;
  ui.supPreview = null;
  const seq = ++supSeq;
  api('POST', `/api/tickets/${enc(t.id)}/reassign-preview`, { fields: ui.sup.fields, to_id: ui.sup.to || null })
    .then(r => { if (seq === supSeq) { ui.supPreview = r; render(); } })
    .catch(e => { if (seq === supSeq) { ui.supPreview = { error: e.message }; render(); } });
}

let previewSeq = 0;
function ensurePreview(t) {
  if (!ui.routeEdit || t.pending) return;
  const key = previewKey(t, ui.routeEdit, ui.specialist);
  if (ui.previewKey === key) return;
  ui.previewKey = key;
  ui.preview = null;
  const seq = ++previewSeq;
  api('POST', `/api/tickets/${enc(t.id)}/route-preview`, { fields: ui.routeEdit, specialist: ui.specialist })
    .then(r => { if (seq === previewSeq) { ui.preview = r; render(); } })
    .catch(e => { if (seq === previewSeq) { ui.preview = { error: e.message }; render(); } });
}

function resetRouting() { ui.routeEdit = null; ui.specialist = false; ui.note = ''; ui.preview = null; ui.previewKey = ''; ui.sup = null; ui.supPreview = null; ui.supKey = ''; }

/* ----------------------------------------------------------- conversation */

function sourceNumbers(sources) {
  const nums = new Map();
  sources.forEach(s => { const k = `${s.article_id}|${s.passage}`; if (!nums.has(k)) nums.set(k, nums.size + 1); });
  return nums;
}

function renderApproved(t, r) {
  const who = staff(r.actor);
  const nums = sourceNumbers(r.sources);
  const seen = new Set();
  const sources = r.sources.filter(s => { const k = `${s.article_id}|${s.passage}`; if (seen.has(k)) return false; seen.add(k); return true; });
  let status;
  if (isDemo()) status = `<div class="note-status ok">${icon('shield')} Approved in the demo. Nothing was sent.</div>`;
  else if (r.note_ref) status = `<div class="note-status ok">${icon('note')} Saved as an internal note on the ticket. Send it from your ticketing tool.</div>`;
  else status = `<div class="note-status error">${icon('warning')} <span>${r.note_error ? 'The internal note was not saved: ' + esc(r.note_error) : 'The internal note has not been saved yet.'}</span><button class="secondary small-button" data-action="retry-note">${icon('reset')} Retry internal note</button></div>`;
  return `<article class="message rep-message"><div class="message-heading">${avatar(who, 'small')}<b>${esc(who.name)}</b><span class="sent-tag">${icon('check')} Approved</span><span class="message-time">${esc(fmt.stamp(r.time, D.now))}</span></div>
    <div class="message-text">${multiline(r.body)}</div>
    ${sources.length ? `<div class="approved-sources"><span class="approved-sources-label">${icon('book')} Sources</span><ol>${sources.map(s => `<li><button class="approved-source" data-action="open-article" data-article="${esc(s.article_id)}" data-quote="${esc(s.passage)}"><span class="citation-marker citation-${(nums.get(`${s.article_id}|${s.passage}`) - 1) % 3}">${nums.get(`${s.article_id}|${s.passage}`)}</span><span><b>${esc(s.title || s.article_id)}</b>${s.quote ? `<q>${esc(s.quote)}</q>` : ''}${s.status === 'missing' ? '<small>No longer in the knowledge base · quoted as confirmed</small>' : s.status === 'unverified' ? '<small>Could not be re-read at approval · quoted as reviewed</small>' : ''}</span></button></li>`).join('')}</ol></div>` : ''}
    ${status}</article>`;
}

function renderConversation(t) {
  const initials = esc(initialsOf(t.customer_name));
  const msgs = t.messages.map(m => m.sender === 'rep'
    ? `<article class="message rep-message"><div class="message-heading"><b>Representative</b><span class="message-time">${esc(fmt.stamp(m.time, D.now))}</span></div><div class="message-text">${multiline(m.text)}</div></article>`
    : `<article class="message customer-message"><div class="message-heading"><span class="customer-avatar">${initials}</span><b>${esc(t.customer_name)}</b><span class="message-time">${esc(fmt.stamp(m.time, D.now))}</span></div><div class="message-text">${multiline(m.text)}</div></article>`);
  return `<section class="conversation" aria-label="Customer conversation">${msgs.join('')}${t.approved.map(r => renderApproved(t, r)).join('')}</section>`;
}

const HISTORY = {
  requested: h => `requested a handoff to ${esc(staff(h.to_id).name)}`,
  accepted: () => 'accepted the handoff',
  cancelled: () => 'cancelled the handoff',
  reassigned: h => `reassigned the ticket from ${esc(staff(h.from_id).name)} to ${esc(staff(h.to_id).name)}`,
  tier: () => 'changed the plan tier',
  routing: () => 'confirmed the inquiry',
  priority: h => (h.before ? 'changed the priority' : 'confirmed the priority'),
  approved: () => 'approved a reply',
  resolved: () => 'resolved the ticket',
  reopened: () => 'reopened the ticket',
  regenerated: () => 'regenerated the draft',
  edited: () => 'edited the reply',
  deleted: () => 'deleted a paragraph',
  checked: () => 'confirmed a source check',
  rechecked: () => 'asked the AI to recheck a claim',
};
const SYSTEM_TITLES = { assigned: 'Ticket assigned', sync: 'Ticketing system', note: 'Internal note', draft: 'Reply draft', intake: 'Automatic intake', source: 'Knowledge base source' };

function renderHistory(t) {
  const items = t.history.slice().reverse().map(h => {
    let title, text = h.text;
    if (h.type === 'assigned') { title = h.to_id ? `Ticket assigned to ${esc(staff(h.to_id).name)}` : esc(h.text); text = h.to_id ? 'Automatic assignment from account, language, inquiry and shift records.' : ''; }
    else if (h.actor === 'system' || !HISTORY[h.type]) title = esc(SYSTEM_TITLES[h.type] || h.type);
    else { title = `${esc(staff(h.actor).name)} ${HISTORY[h.type](h)}`; if (text.toLowerCase() === HISTORY[h.type](h).toLowerCase()) text = ''; }
    const change = h.before && h.after ? `<br><span>${esc(h.before)} → ${esc(h.after)}</span>` : h.after ? `<br><span>Now ${esc(h.after)}</span>` : h.before ? `<br><span>Was ${esc(h.before)}</span>` : '';
    return `<div class="activity-item"><span class="activity-dot ${['accepted', 'approved'].includes(h.type) ? 'green' : ''}"></span><div><b>${title}</b>${text || change ? `<p>${esc(text)}${change}</p>` : ''}<small>${esc(fmt.stamp(h.time, D.now))}</small></div></div>`;
  });
  return `<section class="activity-section"><h3>Ticket activity</h3><p class="section-caption">Who changed what, and why.</p>${items.join('') || '<p class="section-caption">No activity yet.</p>'}</section>`;
}

function renderComposer(t, isOwner) {
  if (t.status === 'Resolved') return `<div class="resolved-notice">${icon('check')} This ticket is resolved. Reopen it to continue the conversation.</div>`;
  const hasDraft = t.draft.length > 0;
  const refs = new Set(t.draft.filter(cited).map(b => b.article_id));
  const replied = t.approved.length > 0;
  const recheck = t.draft.some(b => b.needs_recheck);
  const closingCheck = hasDraft && !!t.closing_check;
  const canDraft = D.capabilities.model && D.capabilities.kb;
  const viewer = me();
  const readOnly = !isOwner
    ? `<div class="read-only-notice">${!viewer ? 'You are signed in as the admin. Log in with a rep account to work on tickets.' : `Viewing ${esc(staff(t.owner).name)}’s ticket. ${t.pending?.to_id === viewer ? 'Accept the handoff to reply.' : canSwitch() ? 'Switch to the owner to edit and approve.' : 'Only the owner edits and approves the reply.'}`}</div>` : '';
  const body = hasDraft
    ? t.draft.map((b, i) => `<div class="draft-paragraph ${ui.sources && ui.sourceIndex === i ? 'source-selected' : ''}" data-paragraph="${i}"><textarea data-draft-index="${i}" aria-label="Reply paragraph ${i + 1}" ${!isOwner ? 'readonly' : ''} maxlength="5000">${esc(b.text)}</textarea>${cited(b) ? `<button class="citation-marker citation-${i % 3} ${b.needs_recheck ? 'needs-recheck' : ''}" data-action="citation" data-index="${i}" title="${b.needs_recheck ? 'Recheck this claim against its source' : 'Show supporting quote'}" aria-label="Show source ${i + 1}">${i + 1}</button>` : ''}${b.needs_recheck ? `<span class="recheck-label">${esc(recheckLabel(b))}</span>` : ''}${isOwner ? `<button class="text-button delete-paragraph" data-action="delete-block" data-index="${i}" aria-label="Delete paragraph ${i + 1}">${icon('close')} Delete paragraph</button>` : ''}</div>`).join('')
      + `<textarea id="closing" class="closing-input" aria-label="Reply sign-off" ${!isOwner ? 'readonly' : ''} maxlength="2000">${esc(t.closing)}</textarea>`
      + (closingCheck ? `<div class="closing-check">${icon('warning')} <span>${esc(t.closing_check)}</span>${isOwner ? `<button class="secondary small-button" data-action="closing-checked">${icon('check')} I checked the sign-off</button>` : ''}</div>` : '')
    : `<textarea id="manual-reply" class="manual-input" placeholder="Write your reply here…" aria-label="Manual reply" ${!isOwner ? 'readonly' : ''} maxlength="20000">${esc(t.manual)}</textarea>`;
  const status = recheck ? 'Flagged claims need a source recheck' : closingCheck ? 'The sign-off needs your confirmation' : hasDraft ? (isDemo() ? 'Grounded in the demo knowledge base' : 'Grounded in your knowledge base') : 'Written and approved by you';
  const regen = canDraft ? `<button class="text-button" data-action="regenerate" ${!isOwner ? 'disabled' : ''}>${icon('reset')} ${hasDraft ? 'Regenerate' : 'Get AI draft'}</button>` : '';
  const hint = recheck ? 'Recheck the flagged claims in the sources panel before approving.'
    : closingCheck ? 'Confirm or change the sign-off before approving.'
    : isDemo() ? 'Approval is recorded in the demo. Nothing is sent.' : 'Approval saves the reply as an internal note. Send it from your ticketing tool.';
  return `<section class="composer ${!hasDraft ? 'manual-composer' : ''}" aria-label="Reply composer"><div class="composer-top"><div>${icon(hasDraft ? 'spark' : 'mail')}<b>${hasDraft ? 'AI reply draft' : replied ? 'Write a follow-up' : 'Your reply'}</b>${hasDraft ? '<span class="draft-badge">For your review</span>' : ''}</div>${refs.size ? `<button class="sources-toggle ${ui.sources ? 'active' : ''}" data-action="sources" aria-expanded="${ui.sources}">${icon('book')} ${refs.size} ${refs.size === 1 ? 'source' : 'sources'}</button>` : ''}</div>
    ${!hasDraft && t.unsupported && !replied ? `<div class="unsupported-notice">${icon('book')}<div><b>No supporting answer found</b><p>The knowledge base does not cover this specific request. Write a reply or bring in a specialist.</p></div></div>` : ''}
    ${readOnly}<div class="reply-recipient"><span>To</span> ${esc(t.customer_name)} <small>&lt;${esc(t.customer_email)}&gt;</small></div>
    <div class="draft-body">${body}</div>
    <div class="composer-status"><span id="source-status">${icon('shield')} ${status}</span>${regen}</div>
    <div class="composer-actions"><span id="approve-hint">${hint}</span><button class="primary send-button" data-action="approve" ${!isOwner || recheck || closingCheck ? 'disabled' : ''}>${icon('check')} Approve</button></div></section>`;
}

function renderTicketingLog(t) {
  const entries = (D.demo?.ticketing_log?.[t.id] || []).slice().reverse();
  const items = entries.map(e => {
    const p = e.payload || {};
    if (e.kind === 'private_note') {
      return `<li><div class="log-head">${icon('note')}<b>Private note added</b><small>${esc(fmt.stamp(e.time, D.now))}</small></div><details><summary>Show note text</summary><pre>${esc(p.text)}</pre></details></li>`;
    }
    const parts = [`Assignee: ${p.owner ? esc(p.owner) : 'not mapped to a ticketing account'}`, `Inquiry type: ${esc(p.inquiry)}`, `Priority: ${esc(p.priority)}`];
    return `<li><div class="log-head">${icon('arrow')}<b>Ticket fields updated</b><small>${esc(fmt.stamp(e.time, D.now))}</small></div><p>${parts.join(' · ')}</p></li>`;
  });
  return `<section class="ticketing-log" aria-label="Ticketing system (simulated)"><div class="ticketing-log-heading">${icon('plug')}<b>Ticketing system (simulated)</b><span>What the desk would write back to this ticket</span></div>${items.length ? `<ol>${items.join('')}</ol>` : '<p class="ticketing-log-empty">Nothing written back yet. Routing changes, priority changes and approvals appear here.</p>'}</section>`;
}

/* ---------------------------------------------------------------- sources */

function recheckLabel(b) {
  if (b.source_status === 'changed') return 'Source changed · recheck';
  if (b.source_status === 'missing') return 'Source removed · recheck';
  if (b.check_note) return 'Flagged by the support check · confirm';
  return 'Edited · recheck source';
}

/* The saved copy of the source, with the supporting sentences marked. Every piece is escaped. */
function markedQuote(text, quotes) {
  let out = esc(text);
  for (const q of quotes || []) {
    const e = esc(q);
    if (e && out.includes(e)) out = out.replace(e, `<mark>${e}</mark>`);
  }
  return out;
}

function ensureArticles(t) {
  if (!ui.sources && !t.draft.length) return;
  for (const b of t.draft) if (cited(b) && b.snapshot == null && !articles.has(b.article_id)) loadArticle(b.article_id).then(() => render(), () => render());
}

async function loadArticle(id) {
  const cur = articles.get(id);
  if (cur && cur !== 'loading') return cur;
  if (cur === 'loading') return new Promise(res => setTimeout(() => res(loadArticle(id)), 150));
  articles.set(id, 'loading');
  try {
    const a = await api('GET', `/api/articles/${enc(id)}`);
    articles.set(id, a);
    return a;
  } catch (e) {
    articles.set(id, 'missing');
    throw e;
  }
}

function renderSources(t) {
  const close = `<button class="icon-button" data-action="close-sources" aria-label="Close sources">${icon('close')}</button>`;
  const blocks = t.draft.map((b, i) => [b, i]).filter(([b]) => cited(b));
  if (!blocks.length) return `<aside class="sources-panel" aria-label="Knowledge base sources"><div class="sources-heading"><h3>Sources</h3>${close}</div><div class="empty-state">${icon('book')}<p>No cited draft is currently open.</p></div></aside>`;
  const isOwner = t.owner === me();
  const cards = blocks.map(([b, i]) => {
    const a = articles.get(b.article_id);
    const recheck = b.needs_recheck && isOwner
      ? `<div class="source-recheck"><p>${esc(b.check_note || 'Your reply changed. Verify that this quote still supports it.')}</p>${b.recheck_note ? `<p class="recheck-note">${icon('spark')} <span><b>AI check, advisory:</b> ${esc(b.recheck_note)}</span></p>` : ''}<div class="source-recheck-actions">${D.capabilities.model ? `<button class="secondary" data-action="ask-recheck" data-index="${i}">${icon('spark')} Ask AI to recheck</button>` : ''}<button class="secondary" data-action="mark-checked" data-index="${i}">${icon('check')} I checked this claim</button></div></div>`
      : '';
    let inner;
    if (b.snapshot != null) {
      const status = b.source_status === 'changed' ? `<p class="source-changed">${icon('warning')} The source changed after the draft was made. This is the current text.</p>${b.previous_snapshot ? `<details class="source-previous"><summary>Text when the draft was made</summary><p>${esc(b.previous_snapshot)}</p></details>` : ''}`
        : b.source_status === 'missing' ? `<p class="source-changed">${icon('warning')} No longer in the knowledge base. This is the copy saved with the draft.</p>`
        : b.source_status === 'unverified' ? `<p class="source-changed">${icon('warning')} The knowledge base could not be re-read. This is the copy saved with the draft.</p>` : '';
      inner = `<div class="source-article-meta">${esc(b.article_id)}${b.source_heading ? ` <span>·</span> ${esc(b.source_heading)}` : ''}</div><h4>${esc(b.source_title || b.article_id)}</h4>${status}
        <button class="quote-button" aria-label="Highlight reply passage ${i + 1}" data-action="highlight-claim" data-index="${i}"><blockquote>“${markedQuote(b.snapshot, b.quotes)}”</blockquote></button>
        ${b.source_status !== 'missing' ? `<button class="article-link" data-action="open-article" data-article="${esc(b.article_id)}" data-quote="${esc(b.passage)}">Read the current article ${icon('external')}</button>` : ''}`;
    } else if (!a || a === 'loading') inner = `<div class="source-article-meta">${esc(b.article_id)}</div><p class="source-loading">Loading the source…</p>`;
    else if (a === 'missing') inner = `<div class="source-article-meta">${esc(b.article_id)}</div><p class="source-loading">This article could not be loaded from the knowledge base.</p>`;
    else {
      const q = a.passages[b.passage];
      inner = `<div class="source-article-meta">${esc(a.id)}${a.section ? ` <span>·</span> ${esc(a.section)}` : ''}</div><h4>${esc(a.title)}</h4>
        <button class="quote-button" aria-label="Highlight reply passage ${i + 1}" data-action="highlight-claim" data-index="${i}"><blockquote>“${esc(q ? q.text : 'This passage is no longer in the article.')}”</blockquote></button>
        ${a.updated ? `<div class="source-updated">Reviewed ${esc(a.updated)}</div>` : ''}<button class="article-link" data-action="open-article" data-article="${esc(a.id)}" data-quote="${esc(b.passage)}">Read full article ${icon('external')}</button>`;
    }
    return `<article class="source-card citation-${i % 3} ${ui.sourceIndex === i ? 'active' : ''}" id="source-card-${i}"><button class="source-claim" data-action="highlight-claim" data-index="${i}"><span class="citation-marker">${i + 1}</span><span>PASSAGE ${i + 1}</span>${icon('arrow')}</button>${inner}${recheck}</article>`;
  });
  const kb = isDemo() ? 'Maintained knowledge base <span class="mock-kb">DEMO</span>' : `Knowledge base <span class="mock-kb">${esc(String(D.capabilities.kb || '').toUpperCase())}</span>`;
  return `<aside class="sources-panel" aria-label="Knowledge base sources"><div class="sources-heading"><div><p class="eyebrow">CHECK THE ANSWER</p><h3>Supporting sources</h3></div>${close}</div>
    <p class="source-intro">Each number connects a reply paragraph to the section it cites, as saved with the draft. Marked sentences point at the support; you confirm it.</p><div class="kb-health"><span class="live-dot"></span> ${kb}</div>
    <div class="source-cards">${cards.join('')}</div><div class="source-bottom">${icon('shield')} Source markers stay internal. Open a full article to review its context.</div></aside>`;
}

/* ------------------------------------------------------------------ team */

function renderTeam() {
  const active = D.tickets.filter(t => t.status !== 'Resolved');
  const pending = active.filter(t => t.pending);
  const urgent = active.filter(t => dueSoon(t));
  const zone = String(D.team.timezone).split('/').pop().replace(/_/g, ' ');
  const rows = D.team.staff.map(s => {
    const focus = s.skills.slice(0, 2).join(', ') || s.qualifications.join(', ') || 'Coverage & triage';
    const incoming = incomingFor(s.id).length;
    const person = `${avatar(s)}<span><b>${esc(s.name)}</b><small>${esc(s.role)}</small></span>`;
    return `<tr><td>${canSwitch() ? `<button class="person-button" data-action="view-rep" data-id="${esc(s.id)}" title="Work as ${esc(s.name)}">${person}</button>` : `<span class="person-button">${person}</span>`}</td><td>${esc(focus)}</td><td>${esc(s.languages.slice(0, 2).join(', '))}</td><td><span class="shift-status ${s.available ? '' : 'off'}"><i></i>${esc(s.shift || 'Any time')}${s.available ? '' : ' · off shift'}</span></td><td><div class="load-indicator"><span style="width:${Math.min(90, Number(s.load) * 16)}px"></span><b>${esc(s.load)}</b>${s.waiting ? `<small title="Replied, waiting for the customer: not counted as active">+${esc(s.waiting)} waiting</small>` : ''}</div></td><td>${incoming || '-'}</td></tr>`;
  }).join('');
  return `<section class="team-page"><div class="team-page-heading"><div><p class="eyebrow">THE BIG PICTURE</p><h1>A clear view of the team.</h1><p>Every ticket owned. Every handoff visible.</p></div><span class="snapshot">${icon('clock')} ${esc(isDemo() ? D.now_label : 'Updated ' + fmt.time(D.now))}</span></div>
    <div class="stats-grid"><article><span>Active tickets</span><b>${active.length}</b><small>Across all representatives</small></article><article><span>Waiting for acceptance</span><b>${pending.length}</b><small>Original owner stays accountable</small></article><article><span>Needs a response soon</span><b class="${urgent.length ? 'red-text' : ''}">${urgent.length}</b><small>Under 30 minutes or overdue</small></article><article><span>Unowned tickets</span><b class="green-text">${active.filter(t => !t.owner).length}</b><small>Ownership is always retained</small></article></div>
    <div class="team-section-heading"><h2>People & workload</h2>${canSwitch() ? '<span>Select a person to work as them</span>' : ''}</div>
    <div class="team-table-wrap"><table class="team-table"><thead><tr><th>Representative</th><th>Focus</th><th>Languages</th><th>Shift · ${esc(zone)}</th><th>Active tickets · incoming handoffs count</th><th>Incoming</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="team-bottom-note">${icon('shield')} ${isDemo() ? 'Demo queue counts. These are simulated interactions, not measured results.' : 'Counts come from the tickets in this desk. Availability follows the shifts in the team file.'}</div></section>`;
}

/* --------------------------------------------------------------- settings */

const hex6 = v => { const m = /^#([0-9a-f]{3})$/i.exec(v || ''); return m ? '#' + m[1].split('').map(c => c + c).join('') : (v || '#000000'); };

function brandForm() {
  if (!ui.brandForm) ui.brandForm = { product_name: D.brand.product_name, company_name: D.brand.company_name, colors: { ...D.brand.colors } };
  return ui.brandForm;
}

function renderSettings() {
  const c = D.capabilities;
  const conn = [
    ['Mode', isDemo() ? 'Demo, with simulated connectors' : 'Live'],
    ['Ticketing system', c.ticketing || 'Not configured'],
    ['CRM', c.crm || 'Not configured'],
    ['Knowledge base', c.kb || 'Not configured'],
    ['AI model', c.model ? 'Configured' : 'Not configured. Replies are written manually.'],
  ];
  let signedIn;
  if (canSwitch()) signedIn = `Signed in as <b>${esc(D.me.user)}</b>. Working as <b>${esc(me() ? staff(me()).name : 'nobody yet')}</b>.`;
  else if (me()) signedIn = `Signed in as <b>${esc(D.me.user)}</b>, linked to <b>${esc(staff(me()).name)}</b>. Ticket actions are recorded under this person.`;
  else signedIn = `Signed in as <b>${esc(D.me.user)}</b>, the admin. Ticket work needs a rep account.`;
  const connections = `<article class="settings-card"><div class="settings-card-heading"><h2>Connections</h2><span class="settings-tag">Read only</span></div>
    <dl class="connections">${conn.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>
    <p class="settings-note">${icon('plug')} Connections are set with environment variables when the desk starts. ${isDemo() ? 'Demo mode uses simulated connectors and makes no network calls.' : 'Real webhooks need a public HTTPS address.'}</p>
    <p class="settings-note">${icon('shield')} <span>${signedIn}</span></p></article>`;
  if (!isAdmin()) {
    return `<section class="team-page settings-page"><div class="team-page-heading"><div><p class="eyebrow">SETTINGS</p><h1>Your account.</h1><p>Your password and the connections of this desk.</p></div></div>
    <div class="settings-grid"><article class="settings-card"><div class="settings-card-heading"><h2>Change password</h2></div>${passwordForm('own-password-form', 'Change password')}</article>${connections}</div></section>`;
  }
  return `<section class="team-page settings-page"><div class="team-page-heading"><div><p class="eyebrow">SETTINGS</p><h1>Make the desk your own.</h1><p>Brand kit, team accounts and connections for this desk.</p></div></div>
  <div class="settings-grid">${renderBrandCard()}${connections}</div>${renderAccounts()}</section>`;
}

function renderBrandCard() {
  const b = D.brand, f = brandForm();
  const colorKeys = Object.keys(f.colors).length ? Object.keys(f.colors) : Object.keys(COLOR_LABELS);
  const previewVars = colorKeys.map(k => `--${k}:${hex6(f.colors[k] || '#000000')}`).join(';');
  const previewName = f.company_name || f.product_name || 'Your product';
  const logo = ui.brandFile ? ui.brandFile.url : b.logo_url;
  const mark = logo ? `<span class="brand-mark has-logo"><img src="${esc(logo)}" alt=""></span>` : `<span class="brand-mark">${esc(previewName.charAt(0).toUpperCase())}</span>`;
  return `<article class="settings-card"><div class="settings-card-heading"><h2>Brand kit</h2><span class="settings-tag">${b.source === 'uploaded' ? 'Your brand' : 'Default brand'}</span></div>
    <div class="brand-preview" style="${esc(previewVars)}" aria-label="Brand preview"><div class="brand-preview-nav">${mark}<span>${esc(previewName)}${f.company_name ? `<small>${esc(f.product_name)}</small>` : ''}</span></div><div class="brand-preview-body"><span class="brand-preview-chip">My tickets <i>4</i></span><span class="brand-preview-row"><b>Example ticket</b><small>2h 10m to respond</small></span><span class="primary small-button" aria-hidden="true">${icon('check')} Approve</span></div></div>
    <form id="brand-form" class="brand-form">
      <div class="form-row"><label for="brand-product">Product name</label><input id="brand-product" name="product_name" maxlength="60" value="${esc(f.product_name)}" required></div>
      <div class="form-row"><label for="brand-company">Company name <small>optional</small></label><input id="brand-company" name="company_name" maxlength="60" value="${esc(f.company_name)}"></div>
      <fieldset class="color-grid"><legend>Colours</legend>${colorKeys.map(k => `<label class="color-field"><input type="color" data-color-key="${esc(k)}" value="${esc(hex6(f.colors[k]))}" aria-label="${esc(COLOR_LABELS[k] || k)} colour"><span>${esc(COLOR_LABELS[k] || k)}<small>${esc(hex6(f.colors[k]))}</small></span></label>`).join('')}</fieldset>
      <div class="form-row"><label for="brand-logo">Logo</label><input id="brand-logo" name="logo" type="file" accept=".png,.jpg,.jpeg,.webp,.svg,image/png,image/jpeg,image/webp,image/svg+xml"><small class="form-hint">PNG, JPEG, WebP or SVG, up to 512 KB. SVG files are cleaned of scripts and external links.${ui.brandFile ? `<br>Selected: <b>${esc(ui.brandFile.file.name)}</b>` : ''}</small></div>
      <div class="form-actions"><button type="button" class="secondary" data-action="brand-reset" ${b.source === 'default' ? 'disabled' : ''}>${icon('reset')} Reset to default brand</button><button type="button" class="text-button" data-action="brand-discard">Discard changes</button><button type="submit" class="primary">${icon('upload')} Save brand kit</button></div>
    </form></article>`;
}

/* --------------------------------------------------------------- accounts */

const MIN_PASSWORD = 10;
let accountsData = null;            // {users, admin_user}, 'loading' or {error}

function ensureAccounts() {
  if (accountsData) return;
  loadAccounts();
}

async function loadAccounts() {
  accountsData = 'loading';
  try { accountsData = await api('GET', '/api/users'); }
  catch (e) { accountsData = { error: e.message }; }
  if (ui.view === 'settings') render();
}

function passwordForm(id, submitLabel, { current = true, extra = '' } = {}) {
  return `<form id="${id}" class="brand-form password-form" novalidate>${extra}
    ${current ? `<div class="form-row"><label for="${id}-current">Current password</label><input id="${id}-current" name="current_password" type="password" autocomplete="current-password" required maxlength="256"></div>` : ''}
    <div class="form-row"><label for="${id}-new">New password</label><input id="${id}-new" name="new_password" type="password" autocomplete="new-password" required minlength="${MIN_PASSWORD}" maxlength="256" aria-describedby="${id}-hint"><small class="form-hint" id="${id}-hint">At least ${MIN_PASSWORD} characters.</small></div>
    <div class="form-row"><label for="${id}-repeat">Repeat the new password</label><input id="${id}-repeat" name="repeat" type="password" autocomplete="new-password" required maxlength="256"></div>
    <p class="form-error" role="alert" id="${id}-error"></p>
    <div class="form-actions"><button type="submit" class="primary">${icon('check')} ${esc(submitLabel)}</button></div></form>`;
}

/* Read and check the password fields of a form. Returns null and shows the problem when they do not pass. */
function readPasswords(form, { current = true } = {}) {
  const v = name => form.elements[name]?.value ?? '';
  const out = { new_password: v('new_password') };
  if (current) out.current_password = v('current_password');
  let problem = '';
  if (current && !out.current_password) problem = 'Enter your current password.';
  else if (out.new_password.length < MIN_PASSWORD) problem = `Use at least ${MIN_PASSWORD} characters.`;
  else if (out.new_password !== v('repeat')) problem = 'The two new passwords are not the same.';
  formError(form, problem);
  return problem ? null : out;
}

function formError(form, message) {
  const el = form.querySelector('.form-error');
  if (el) el.textContent = message || '';
}

function accountStatus(u) {
  if (!u) return '<span class="account-status none">No account</span>';
  if (!u.active) return '<span class="account-status off">Deactivated</span>';
  if (u.must_change_password) return '<span class="account-status pending">Active · password not yet changed</span>';
  return '<span class="account-status on">Active</span>';
}

function renderAccounts() {
  const heading = `<div class="settings-card-heading"><h2>Team accounts</h2><span class="settings-tag">Admin only</span></div>
    <p class="settings-note">${icon('shield')} <span>Each rep logs in with their own account and always works as the staff member it is linked to. The admin account (<b>${esc(D.me.user)}</b>) comes from the environment and is not listed here.${isDemo() ? ' In demo mode, try it: create an account, log out, and log in with it.' : ''}</span></p>`;
  if (!accountsData || accountsData === 'loading') return `<article class="settings-card accounts-card">${heading}<p class="source-loading">Loading accounts…</p></article>`;
  if (accountsData.error) return `<article class="settings-card accounts-card">${heading}<p class="form-error">${esc(accountsData.error)}</p><button class="secondary" data-action="accounts-reload">${icon('reset')} Try again</button></article>`;
  const users = accountsData.users;
  const known = new Set(D.team.staff.map(s => s.id));
  const rows = [];
  const actions = (u, s, offerCreate) => {
    const out = [];
    if (offerCreate) out.push(`<button class="secondary small-button" data-action="account-create" data-staff="${esc(s.id)}">${icon('plus')} Create account</button>`);
    if (u) {
      const label = esc(u.username);
      out.push(`<button class="text-button" data-action="account-reset" data-id="${esc(u.id)}" aria-label="Reset the password of ${label}">Reset password</button>`);
      out.push(u.active
        ? `<button class="text-button" data-action="account-active" data-id="${esc(u.id)}" data-active="false" aria-label="Deactivate ${label}">Deactivate</button>`
        : `<button class="text-button" data-action="account-active" data-id="${esc(u.id)}" data-active="true" aria-label="Reactivate ${label}">Reactivate</button>`);
      out.push(`<button class="text-button danger-text" data-action="account-delete" data-id="${esc(u.id)}" aria-label="Delete ${label}">Delete</button>`);
    }
    return `<div class="account-actions">${out.join('')}</div>`;
  };
  const personCell = s => `<span class="person-button">${avatar(s)}<span><b>${esc(s.name)}</b><small>${esc(s.role)}</small></span></span>`;
  for (const s of D.team.staff) {
    const linked = users.filter(u => u.staff_id === s.id).sort((a, b) => Number(b.active) - Number(a.active));
    const hasActive = linked.some(u => u.active);
    if (!linked.length) rows.push(`<tr><td>${personCell(s)}</td><td><span class="muted-text">-</span></td><td>${accountStatus(null)}</td><td>${actions(null, s, true)}</td></tr>`);
    linked.forEach((u, i) => rows.push(`<tr><td>${personCell(s)}</td><td><b class="account-name">${esc(u.username)}</b></td><td>${accountStatus(u)}</td><td>${actions(u, s, i === 0 && !hasActive)}</td></tr>`));
  }
  for (const u of users.filter(x => !x.staff_id || !known.has(x.staff_id))) {
    const who = u.role === 'admin' ? 'Admin account' : `Not in the team file (${esc(u.staff_id)})`;
    rows.push(`<tr><td><span class="muted-text">${who}</span></td><td><b class="account-name">${esc(u.username)}</b></td><td>${accountStatus(u)}</td><td>${actions(u, null, false)}</td></tr>`);
  }
  return `<article class="settings-card accounts-card">${heading}
    <div class="team-table-wrap accounts-wrap"><table class="team-table accounts-table"><caption class="visually-hidden">Staff members from the team file and their login accounts</caption><thead><tr><th scope="col">Staff member</th><th scope="col">User name</th><th scope="col">Status</th><th scope="col">Actions</th></tr></thead><tbody>${rows.join('')}</tbody></table></div></article>`;
}

const userById = id => (accountsData?.users || []).find(u => String(u.id) === String(id));

function createAccountModal(staffId) {
  const free = D.team.staff.filter(s => !(accountsData?.users || []).some(u => u.staff_id === s.id && u.active));
  const options = free.map(s => `<option value="${esc(s.id)}" ${s.id === staffId ? 'selected' : ''}>${esc(s.name)}</option>`).join('');
  const extra = `<div class="form-row"><label for="account-create-form-staff">Staff member</label><select id="account-create-form-staff" name="staff_id" required>${options}</select></div>
    <div class="form-row"><label for="account-create-form-user">User name</label><input id="account-create-form-user" name="username" autocomplete="off" required minlength="3" maxlength="64" pattern="[A-Za-z0-9][A-Za-z0-9._@\\-]{2,63}" aria-describedby="account-create-form-user-hint"><small class="form-hint" id="account-create-form-user-hint">3 to 64 characters: letters, digits, dot, dash, underscore or @. Not case sensitive.</small></div>`;
  showModal('Create a rep account', `<div class="explanation"><p>Give the rep a first password. They must choose their own password when they first log in. The password is not shown again.</p></div>${passwordForm('account-create-form', 'Create account', { current: false, extra })}`);
  $('#account-create-form-user')?.focus();
}

function resetPasswordModal(u) {
  showModal(`Reset the password of ${u.username}`, `<div class="explanation"><p>Set a new first password. ${esc(u.username)} is logged out and must choose their own password at the next login. The password is not shown again.</p></div>${passwordForm('account-reset-form', 'Reset password', { current: false, extra: `<input type="hidden" name="user_id" value="${esc(u.id)}">` })}`);
  $('#account-reset-form-new')?.focus();
}

async function accountCall(method, path, body, success) {
  if (busy) return false;
  busy = true;
  try {
    await api(method, path, body);
    closeModal();
    toast(success);
    await loadAccounts();
    return true;
  } catch (e) {
    const form = $('#modal-root form');
    if (form) formError(form, e.message); else toast(e.message);
    return false;
  } finally { busy = false; }
}

async function submitCreateAccount(form) {
  const pw = readPasswords(form, { current: false });
  if (!pw) return;
  const username = form.elements.username.value.trim();
  const staffId = form.elements.staff_id.value;
  if (!username) { formError(form, 'Enter a user name.'); return; }
  await accountCall('POST', '/api/users', { username, password: pw.new_password, staff_id: staffId, role: 'rep' },
    `Account ${username} created for ${staff(staffId).name}. They choose their own password at first login.`);
}

async function submitResetPassword(form) {
  const pw = readPasswords(form, { current: false });
  if (!pw) return;
  const u = userById(form.elements.user_id.value);
  if (!u) return;
  await accountCall('POST', `/api/users/${enc(u.id)}/password`, { password: pw.new_password }, `Password reset for ${u.username}.`);
}

async function submitOwnPassword(form) {
  const pw = readPasswords(form);
  if (!pw || busy) return;
  busy = true;
  try {
    await api('POST', '/api/account/password', pw);
    form.reset();
    toast('Password changed.');
    await refresh();
  } catch (e) { formError(form, e.message); } finally { busy = false; }
}

function renderPasswordScreen() {
  const b = D.brand;
  $('#app').innerHTML = `<main class="password-screen"><div class="password-card">${brandMark(b)}<h1>Choose your own password</h1>
    <p>You are logged in as <b>${esc(D.me.user)}</b> with a password set by your admin. Choose a new one to continue.</p>
    ${passwordForm('forced-password-form', 'Save and continue')}
    <form class="logout-form" method="post" action="/logout"><button class="text-button" type="submit">${icon('logout')} Log out</button></form></div></main>`;
  $('#forced-password-form-current')?.focus();
}

async function saveBrand() {
  const f = brandForm();
  if (!String(f.product_name || '').trim()) { toast('Enter a product name.'); return; }
  const data = new FormData();
  data.append('product_name', f.product_name.trim());
  data.append('company_name', String(f.company_name || '').trim());
  data.append('colors', JSON.stringify(f.colors));
  if (ui.brandFile) data.append('logo', ui.brandFile.file, ui.brandFile.file.name);
  if (busy) return;
  busy = true;
  try {
    D.brand = await api('POST', '/api/brand', data);
    clearBrandForm();
    applyBrand(D.brand);
    render();
    toast('Brand kit saved.');
  } catch (e) { toast(e.message); } finally { busy = false; }
}

function clearBrandForm() {
  if (ui.brandFile) URL.revokeObjectURL(ui.brandFile.url);
  ui.brandForm = null;
  ui.brandFile = null;
}

function pickLogo(input) {
  const file = input.files?.[0];
  if (!file) return;
  const ext = file.name.split('.').pop().toLowerCase();
  if (!LOGO_TYPES.includes(file.type) && !['png', 'jpg', 'jpeg', 'webp', 'svg'].includes(ext)) { toast('The logo must be a PNG, JPEG, WebP or SVG image.'); input.value = ''; return; }
  if (file.size > MAX_LOGO) { toast('The logo must be at most 512 KB.'); input.value = ''; return; }
  if (ui.brandFile) URL.revokeObjectURL(ui.brandFile.url);
  ui.brandFile = { file, url: URL.createObjectURL(file) };
  render();
}

/* ------------------------------------------------------------------ modal */

let returnFocus = null;
function showModal(title, body, actions = '') {
  const root = $('#modal-root');
  if (!root.children.length) returnFocus = document.activeElement;
  root.innerHTML = `<div class="modal-backdrop"><section class="modal" role="dialog" aria-modal="true" aria-labelledby="modal-title"><div class="modal-heading"><h2 id="modal-title">${esc(title)}</h2><button class="icon-button" data-action="close-modal" aria-label="Close dialog">${icon('close')}</button></div>${body}${actions ? `<div class="modal-actions">${actions}</div>` : ''}</section></div>`;
  (root.querySelector('.modal-actions .primary') || root.querySelector('button'))?.focus();
}
function closeModal() {
  const root = $('#modal-root');
  if (!root.children.length) return;
  root.innerHTML = '';
  if (returnFocus?.isConnected) returnFocus.focus();
  returnFocus = null;
}
const modalOpen = () => $('#modal-root').children.length > 0;

async function articleModal(id, quote) {
  let a;
  try { a = await loadArticle(id); } catch (e) { toast(e.message); return; }
  const q = Number(quote);
  const words = a.passages.reduce((n, p) => n + p.text.split(/\s+/).length, 0);
  const url = a.url && safeUrl(a.url);
  showModal(a.title, `<div class="article-modal-meta">${esc(a.id)}${a.section ? ' · ' + esc(a.section) : ''} · ${Math.max(1, Math.round(words / 200))} min read${a.updated ? `<br>Reviewed ${esc(a.updated)}` : ''}${isDemo() ? ' · Demo knowledge base article' : ''}${url ? `<br><a href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open in the knowledge base ${icon('external')}</a>` : ''}</div>
    <div class="article-body">${a.passages.map((p, i) => `<section class="${i === q ? 'quoted-section' : ''}" ${i === q ? 'id="quoted-section"' : ''}><h3>${esc(p.heading)}</h3><p>${esc(p.text)}</p>${i === q ? '<small>Quoted in this reply</small>' : ''}</section>`).join('')}</div>`);
  requestAnimationFrame(() => $('#quoted-section')?.scrollIntoView({ block: 'nearest' }));
}

/* ------------------------------------------------------------------ toast */

let toastTimer;
function toast(message) {
  const el = $('#toast');
  el.textContent = message;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 4600);
}

/* ---------------------------------------------------------------- actions */

function resizeDrafts() {
  $$('.draft-body textarea').forEach(el => { el.style.height = 'auto'; el.style.height = Math.max(el.scrollHeight, el.id === 'manual-reply' ? 130 : 0) + 'px'; });
}

function goView(view) {
  ui.view = view;
  ui.search = '';
  ui.filter = 'active';
  resetRouting();
  render();
}

function selectTicket(id) {
  if (ui.selected && ui.selected !== id) flush(ui.selected);
  ui.selected = id;
  resetRouting();
  ui.sourceIndex = 0;
  ui.tab = 'conversation';
  render();
}

async function workAs(id, { view } = {}) {
  if (!id || busy) return;
  if (!(await flushAll())) return;
  busy = true;
  try {
    await api('POST', '/api/me', { staff_id: id });
    resetRouting();
    if (view) { ui.view = view; ui.search = ''; ui.filter = 'active'; }
    await refresh();
    const incoming = incomingFor(id)[0];
    if (incoming && ['mine', 'all', 'attention'].includes(ui.view)) { ui.selected = incoming.id; render(); }
    toast(`Working as ${staff(id).name}.`);
  } catch (e) { toast(e.message); await refresh().catch(() => {}); } finally { busy = false; }
}

const tpath = (t, action) => `/api/tickets/${enc(t.id)}/${action}`;

async function handle(action, el) {
  const t = ticket();
  switch (action) {
    case 'home': goView('mine'); break;
    case 'nav': goView(el.dataset.view); break;
    case 'refresh': refresh().catch(e => toast(e.message)); break;
    case 'reload': window.location.reload(); break;
    case 'clear-filters': ui.search = ''; ui.filter = 'all'; render(); break;
    case 'select-ticket': selectTicket(el.dataset.id); break;
    case 'tab': ui.tab = el.dataset.tab; render(); break;
    case 'sources': ui.sources = !ui.sources; render(); break;
    case 'close-sources': ui.sources = false; render(); break;
    case 'citation': case 'highlight-claim':
      ui.sources = true; ui.sourceIndex = Number(el.dataset.index); render();
      requestAnimationFrame(() => {
        $(`#source-card-${ui.sourceIndex}`)?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        $(`[data-paragraph="${ui.sourceIndex}"]`)?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      });
      break;
    case 'open-article': articleModal(el.dataset.article, el.dataset.quote); break;
    case 'close-modal': closeModal(); break;
    case 'show-history': ui.tab = 'activity'; render(); break;
    case 'account': {
      const a = t.account || {};
      const source = a.source === 'crm' ? `Structured account record · ${esc(isDemo() ? 'demo CRM' : D.capabilities.crm || 'CRM')}` : 'No account was found in the CRM. The default plan applies.';
      showModal('Trusted account details', `<div class="account-modal"><p>${icon('shield')} ${source}</p><dl><dt>Account</dt><dd>${esc(a.company || '-')}</dd><dt>Account ID</dt><dd>${esc(a.id || '-')}</dd><dt>Plan</dt><dd>${esc(a.tier || D.team.default_tier)}</dd><dt>Seats</dt><dd>${esc(a.seats ?? '-')}</dd><dt>CSM</dt><dd>${esc(a.csm || '-')}</dd><dt>Contact</dt><dd>${esc(t.customer_name)}<br>${esc(t.customer_email)}</dd></dl><small>Plan and language corrections in the routing card are ticket-level overrides; they do not modify the account record.</small></div>`);
      break;
    }
    case 'routing-info': {
      const owner = staff(t.owner);
      const restricted = Object.keys(D.team.restricted || {});
      const list = restricted.length > 1 ? restricted.slice(0, -1).join(', ') + ' and ' + restricted.at(-1) : restricted.join('');
      showModal('How this assignment works', `<div class="explanation"><p><b>${esc(owner.name)}</b> owns this ticket for these reasons:</p><ul class="why-list">${t.assigned_why.map(r => `<li>${icon('check')}<span>${esc(r)}</span></li>`).join('') || '<li><span>No reasons were recorded.</span></li>'}</ul>
        <p>Eligibility is checked before workload: language, shift, inquiry type and skill${list ? `, and ${esc(list)} follow their restricted paths first` : ''}. Among eligible teammates, the one with the fewest active tickets is chosen.</p>
        <p>When no teammate meets the requirements, a supervisor coordinates qualified coverage. A request stays with its original owner until accepted.</p>
        <small>${isDemo() ? 'Demo mode: availability and workloads come from the frozen demo snapshot.' : `Shifts are read in ${esc(D.team.timezone)}.`}</small></div>`);
      break;
    }
    case 'specialist': ui.routeEdit = fieldsOf(t); ui.specialist = true; render(); break;
    case 'find-on-call': ui.routeEdit = fieldsOf(t); ui.specialist = false; render(); break;
    case 'sup-open': ui.sup = { fields: fieldsOf(t), to: '', reason: '' }; ui.supKey = ''; render(); break;
    case 'sup-cancel': ui.sup = null; ui.supPreview = null; ui.supKey = ''; render(); break;
    case 'sup-reassign': {
      if (!ui.sup) break;
      if (!ui.sup.reason.trim()) { toast('Give a reason for the reassignment.'); $('#sup-reason')?.focus(); break; }
      if (!(await flushAll())) return;
      const r = await mutate(tpath(t, 'reassign'), { fields: ui.sup.fields, to_id: ui.sup.to || null, reason: ui.sup.reason }, { reload: true, success: x => `Reassigned to ${staff(x.owner).name}.` });
      if (r) { resetRouting(); render(); }
      break;
    }
    case 'cancel-routing': resetRouting(); render(); break;
    case 'reassign': {
      if (!(await flushAll())) return;
      const fields = ui.routeEdit || fieldsOf(t), specialist = ui.specialist, note = ui.note;
      const r = await mutate(tpath(t, 'handoff'), { fields, specialist, note }, { success: x => `Handoff requested from ${staff(x.pending?.to_id).name}. You stay the owner until they accept.` });
      if (r) { resetRouting(); render(); }
      break;
    }
    case 'accept-handoff':
      if (!(await flushAll())) return;
      await mutate(tpath(t, 'handoff/accept'), undefined, { reload: true, success: x => `Handoff accepted. You now own ${x.external_id}.` });
      break;
    case 'cancel-handoff': await mutate(tpath(t, 'handoff/cancel'), undefined, { reload: true, success: 'Handoff cancelled. Ownership unchanged.' }); break;
    case 'confirm-routing': await mutate(tpath(t, 'confirm-routing'), undefined, { success: 'Inquiry confirmed.' }); break;
    case 'confirm-priority': await mutate(tpath(t, 'confirm-priority'), undefined, { success: 'Priority confirmed.' }); break;
    case 'resolve':
      if (!(await flushAll())) return;
      await mutate(tpath(t, t.status === 'Resolved' ? 'reopen' : 'resolve'), undefined, { reload: true, success: x => (x.status === 'Resolved' ? 'Ticket resolved.' : 'Ticket reopened.') });
      break;
    case 'approve':
      if (!(await flushAll())) return;
      ui.sources = false;
      if (!(await mutate(tpath(t, 'approve'), undefined, {
        success: x => (isDemo() ? 'Approved in the demo. Nothing was sent.' : x.note_pending ? 'Approved. The internal note could not be saved yet: retry it from the conversation.' : 'Approved. Saved as an internal note on the ticket.'),
      }))) {
        // A changed or missing source is recorded on the ticket when approval is refused: show it.
        await refresh().catch(() => {});
        if (ticket()?.draft.some(b => b.needs_recheck)) { ui.sources = true; render(); }
      }
      break;
    case 'retry-note': await mutate(tpath(t, 'retry-note'), undefined, { success: x => (x.note_pending ? 'The internal note still could not be saved.' : 'Saved as an internal note on the ticket.') }); break;
    case 'mark-checked': {
      if (!(await flushAll())) return;
      await mutate(tpath(t, `draft/${Number(el.dataset.index)}/checked`), undefined, { success: 'Source recheck recorded. You still approve the final reply.' });
      break;
    }
    case 'delete-block': {
      const i = Number(el.dataset.index);
      showModal('Delete this paragraph?', `<div class="explanation"><p>${esc(t.draft[i]?.text || '')}</p><p>The paragraph is removed from the reply. The deletion is recorded in the ticket activity. Regenerate to get a new draft.</p></div>`,
        `<button class="secondary" data-action="close-modal">Keep it</button><button class="primary danger" data-action="confirm-delete-block" data-index="${i}">Delete paragraph</button>`);
      break;
    }
    case 'confirm-delete-block': {
      closeModal();
      if (!(await flushAll())) return;
      ui.sourceIndex = 0;
      await mutate(tpath(t, `draft/${Number(el.dataset.index)}/delete`), undefined, { success: 'Paragraph deleted.' });
      break;
    }
    case 'closing-checked': {
      if (!(await flushAll())) return;
      await mutate(tpath(t, 'closing/checked'), undefined, { success: 'Sign-off confirmed. You still approve the final reply.' });
      break;
    }
    case 'ask-recheck': {
      if (!(await flushAll())) return;
      toast('Asking the AI model to compare the claim with its source…');
      await mutate(tpath(t, `draft/${Number(el.dataset.index)}/recheck`), undefined, { success: 'AI check added. It is advisory: confirm the claim yourself.' });
      break;
    }
    case 'regenerate':
      showModal(t.draft.length ? 'Replace this reply?' : 'Get an AI draft?', `<div class="explanation"><p>${t.draft.length || t.manual ? 'Regenerating replaces your current reply, including your edits, with a new draft from the knowledge base.' : 'The AI drafts a reply from the knowledge base. Every claim cites its source.'} Routing decisions and approved replies are kept.</p></div>`,
        `<button class="secondary" data-action="close-modal">Keep editing</button><button class="primary" data-action="confirm-regenerate">${t.draft.length ? 'Replace draft' : 'Get AI draft'}</button>`);
      break;
    case 'confirm-regenerate': {
      closeModal();
      clearTimeout(saveTimers.get(t.id));
      await saveChain.catch(() => {});
      unsent.delete(t.id);
      ui.sourceIndex = 0;
      await mutate(tpath(t, 'regenerate'), undefined, { success: x => (x.draft.length ? 'New draft ready for your review.' : 'No supporting answer was found. Write the reply or hand off to a specialist.') });
      break;
    }
    case 'view-rep': if (canSwitch()) workAs(el.dataset.id, { view: 'mine' }); break;
    case 'accounts-reload': loadAccounts(); break;
    case 'account-create': createAccountModal(el.dataset.staff); break;
    case 'account-reset': { const u = userById(el.dataset.id); if (u) resetPasswordModal(u); break; }
    case 'account-active': {
      const u = userById(el.dataset.id);
      if (!u) break;
      if (el.dataset.active === 'true') { await accountCall('POST', `/api/users/${enc(u.id)}/active`, { active: true }, `${u.username} can log in again.`); break; }
      showModal(`Deactivate ${u.username}?`, `<div class="explanation"><p>${esc(u.username)} is logged out at their next request and cannot log in until the account is reactivated. Their tickets and history stay as they are.</p></div>`,
        `<button class="secondary" data-action="close-modal">Keep active</button><button class="primary" data-action="confirm-account-deactivate" data-id="${esc(u.id)}">Deactivate</button>`);
      break;
    }
    case 'confirm-account-deactivate': { const u = userById(el.dataset.id); if (u) await accountCall('POST', `/api/users/${enc(u.id)}/active`, { active: false }, `${u.username} is deactivated.`); break; }
    case 'account-delete': {
      const u = userById(el.dataset.id);
      if (!u) break;
      showModal(`Delete ${u.username}?`, `<div class="explanation"><p>This removes the account and logs ${esc(u.username)} out. It cannot be undone. Tickets and their history are kept; you can create a new account for the staff member later.</p></div>`,
        `<button class="secondary" data-action="close-modal">Keep account</button><button class="primary danger" data-action="confirm-account-delete" data-id="${esc(u.id)}">Delete account</button>`);
      break;
    }
    case 'confirm-account-delete': { const u = userById(el.dataset.id); if (u) await accountCall('DELETE', `/api/users/${enc(u.id)}`, undefined, `Account ${u.username} deleted.`); break; }
    case 'simulate': {
      if (busy) return;
      busy = true;
      try {
        const x = await api('POST', '/api/demo/simulate-ticket', {});
        ui.view = x.owner === me() ? 'mine' : 'all';
        ui.search = ''; ui.filter = 'active'; ui.selected = x.id; ui.tab = 'conversation'; ui.sources = false;
        resetRouting();
        await refresh();
        toast(`New ticket ${x.external_id} arrived and was assigned to ${staff(x.owner).name}.`);
      } catch (e) { toast(e.message); } finally { busy = false; }
      break;
    }
    case 'reset':
      showModal('Reset the demo workspace?', '<div class="explanation"><p>This clears ticket edits, approvals, handoffs and simulated tickets, then restores the original sample tickets.</p></div>',
        '<button class="secondary" data-action="close-modal">Keep my changes</button><button class="primary" data-action="confirm-reset">Reset demo</button>');
      break;
    case 'confirm-reset': {
      closeModal();
      if (busy) return;
      busy = true;
      try {
        saveTimers.forEach(clearTimeout); saveTimers.clear(); unsent.clear();
        await api('POST', '/api/demo/reset', {});
        Object.assign(ui, { view: 'mine', search: '', filter: 'active', sources: false, tab: 'conversation', selected: null });
        resetRouting();
        await refresh();
        toast('Demo reset. Ready for a fresh walkthrough.');
      } catch (e) { toast(e.message); } finally { busy = false; }
      break;
    }
    case 'dismiss-brand-prompt': try { localStorage.setItem(PROMPT_KEY, '1'); } catch { /* storage unavailable */ } render(); break;
    case 'brand-discard': clearBrandForm(); render(); break;
    case 'brand-reset':
      showModal('Reset to the default brand?', '<div class="explanation"><p>This removes your uploaded logo, names and colours. The default brand kit is used again.</p></div>',
        '<button class="secondary" data-action="close-modal">Keep my brand</button><button class="primary" data-action="confirm-brand-reset">Reset brand</button>');
      break;
    case 'confirm-brand-reset':
      closeModal();
      try { D.brand = await api('DELETE', '/api/brand'); clearBrandForm(); applyBrand(D.brand); render(); toast('Default brand restored.'); } catch (e) { toast(e.message); }
      break;
    default: break;
  }
}

/* ----------------------------------------------------------------- events */

document.addEventListener('click', e => {
  const el = e.target.closest('[data-action]');
  if (el) {
    e.preventDefault();
    if (!el.disabled) handle(el.dataset.action, el).catch(err => toast(err.message));
  } else if (e.target.classList.contains('modal-backdrop')) closeModal();
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    if (modalOpen()) closeModal();
    else if (ui.sources && !e.target.matches('input,textarea,select')) { ui.sources = false; render(); }
  }
  if (e.key === 'Tab' && modalOpen()) {
    const focusable = $$('#modal-root button, #modal-root a[href], #modal-root input, #modal-root select, #modal-root textarea, #modal-root summary').filter(x => !x.disabled);
    const first = focusable[0], last = focusable.at(-1);
    if (!first) return;
    if (!$('#modal-root').contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
});

document.addEventListener('input', e => {
  const el = e.target, t = ticket();
  if (el.id === 'search') { ui.search = el.value; render(); return; }
  if (el.id === 'handoff-note') { ui.note = el.value; return; }
  if (el.id === 'sup-reason') { if (ui.sup) ui.sup.reason = el.value; return; }
  if (el.dataset.colorKey) {
    brandForm().colors[el.dataset.colorKey] = el.value;
    const preview = $('.brand-preview');
    if (preview) preview.style.setProperty('--' + el.dataset.colorKey, el.value);
    const small = el.parentElement.querySelector('small');
    if (small) small.textContent = el.value;
    return;
  }
  if (el.id === 'brand-product' || el.id === 'brand-company') { brandForm()[el.name] = el.value; return; }
  if (!t) return;
  if (el.dataset.draftIndex !== undefined) {
    const i = Number(el.dataset.draftIndex), b = t.draft[i];
    if (!b) return;
    const was = b.needs_recheck;
    b.text = el.value;
    if (cited(b) && el.value !== t._serverText?.[i]) { b.needs_recheck = true; b.recheck_note = null; }
    queueEdit(t, { block: i, text: el.value });
    resizeDrafts();
    if (b.needs_recheck !== was && !e.isComposing) render();
  } else if (el.id === 'manual-reply') {
    t.manual = el.value; queueEdit(t, { manual: el.value }); resizeDrafts();
  } else if (el.id === 'closing') {
    t.closing = el.value; t.closing_edited = true; queueEdit(t, { closing: el.value }); resizeDrafts();
  }
});

document.addEventListener('change', e => {
  const el = e.target, t = ticket();
  if (el.id === 'viewer') { if (canSwitch()) workAs(el.value); return; }
  if (el.id === 'filter') { ui.filter = el.value; render(); return; }
  if (el.id === 'brand-logo') { pickLogo(el); return; }
  if (!t) return;
  if (el.dataset.supField && ui.sup) {
    ui.sup.fields = { ...ui.sup.fields, [el.dataset.supField]: el.value };
    if (el.dataset.supField === 'inquiry') ui.sup.fields.skill = (D.team.inquiry_types[el.value] || [])[0] || '';
    render();
  } else if (el.id === 'sup-to' && ui.sup) {
    ui.sup.to = el.value; render();
  } else if (el.dataset.routeField) {
    if (!ui.routeEdit) ui.routeEdit = fieldsOf(t);
    ui.routeEdit[el.dataset.routeField] = el.value;
    if (el.dataset.routeField === 'inquiry') ui.routeEdit.skill = (D.team.inquiry_types[el.value] || [])[0] || '';
    render();
  } else if (el.id === 'specialist-only') {
    ui.specialist = el.checked; render();
  } else if (el.id === 'priority') {
    const before = t.priority;
    mutate(tpath(t, 'priority'), { priority: el.value }, { success: x => `Priority changed from ${before} to ${x.priority}. The deadline still starts at arrival.` }).then(r => { if (!r) render(); });
  }
});

document.addEventListener('submit', e => {
  // Only the logout forms post natively; every other form is handled here and never leaves the page.
  // getAttribute, because a field named "id" or "method" would shadow the form's own properties.
  if ((e.target.getAttribute('method') || '').toLowerCase() !== 'post') e.preventDefault();
  const id = e.target.getAttribute('id');
  if (id === 'brand-form') { e.preventDefault(); saveBrand(); }
  else if (id === 'own-password-form' || id === 'forced-password-form') { e.preventDefault(); submitOwnPassword(e.target); }
  else if (id === 'account-create-form') { e.preventDefault(); submitCreateAccount(e.target); }
  else if (id === 'account-reset-form') { e.preventDefault(); submitResetPassword(e.target); }
});

window.addEventListener('resize', resizeDrafts);
window.addEventListener('beforeunload', () => { for (const tid of unsent.keys()) flush(tid); });
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') flushAll(); });

/* Live mode: new tickets arrive by webhook, so reload the state now and then
   (every 30 s, or every 5 s while a new ticket's AI suggestion is still pending). */
let lastPoll = Date.now();
setInterval(() => {
  if (!D || isDemo() || D.me.must_change_password || busy || modalOpen() || unsent.size || document.visibilityState !== 'visible') return;
  if (document.activeElement?.matches?.('input,textarea,select')) return;
  if (Date.now() - lastPoll < 30000 && !(D.tickets || []).some(t => t.intake_pending)) return;
  lastPoll = Date.now();
  refresh().catch(() => {});
}, 5000);

refresh().catch(e => {
  $('#app').innerHTML = `<div class="load-error"><h1>The desk could not load.</h1><p>${esc(e.message)}</p><button class="primary" data-action="reload">Try again</button></div>`;
});

'use strict';
const $ = id => document.getElementById(id);
const fragment = location.hash.slice(1);
if (fragment) { sessionStorage.setItem('apbx-store-session', fragment); history.replaceState(null, '', location.pathname); }
const session = sessionStorage.getItem('apbx-store-session') || '';
let roster = {repositories: [], installed: [], seats: []}, filter = 'all', busy = false, refreshing = false, selected = null;
const descriptions = new Map();
const node = (tag, text, cls) => {const el = document.createElement(tag); if (text !== undefined) el.textContent = text; if (cls) el.className = cls; return el;};
const button = (text, action, cls) => {const b = node('button', text, cls); b.type = 'button'; b.addEventListener('click', action); return b;};
async function api(path, payload) {
  const response = await fetch('api/' + path, {method: payload ? 'POST' : 'GET', headers: {'X-APBX-Store-Session': session, ...(payload ? {'Content-Type': 'application/json'} : {})}, body: payload ? JSON.stringify(payload) : undefined, cache: 'no-store'});
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : 'Plugin operation refused.');
  return data;
}
function status(message, error = false) { $('notice').textContent = message; $('notice').className = error ? 'state error' : ''; }
function items() {
  const result = [];
  for (const repo of roster.repositories) for (const entry of repo.entries) {
    const installed = roster.installed.find(row => row.id === entry.id && row.wheel_sha256 === entry.wheel?.sha256 && row.provenance?.catalog?.url === repo.url && row.provenance?.commit === entry.source?.commit);
    result.push({entry, repo, installed});
  }
  for (const installed of roster.installed) if (!result.some(item => item.installed === installed)) {
    const display = installed.manifest?.display || {};
    result.push({entry: {id: installed.id, name: display.name || installed.id, description: display.description || 'Installed package', version: installed.version}, installed});
  }
  return result;
}
function icon(entry) {
  const el = node('div', undefined, 'icon');
  const fallback = () => {
    const image = node('img'); image.alt = ''; image.src = 'cm-logo.webp'; el.replaceChildren(image);
  };
  if (typeof entry.icon_data === 'string' && /^data:image\/(png|jpeg|webp);base64,/.test(entry.icon_data)) {
    const image = node('img'); image.alt = ''; image.addEventListener('error', fallback); image.src = entry.icon_data; el.append(image);
  } else fallback();
  return el;
}
function seat(item) { return roster.seats.find(row => row.plugin_id === item.entry.id); }
function name(item) { return item.entry.name || item.entry.id; }
function state(item) {
  if (item.installed) return seat(item) ? `Installed · Seat ${seat(item).state}` : 'Installed';
  if (item.repo?.error) return 'Catalog needs refresh';
  if (item.entry.compatible === false) return 'Incompatible';
  if (roster.installed.some(row => row.id === item.entry.id)) return 'Another version installed';
  return 'Available';
}
function stateLabel(item) {
  const warning = !item.installed && state(item) !== 'Available';
  return node('span', state(item), warning ? 'state warning' : 'state');
}
function action(item) {
  const b = button(item.installed ? 'Uninstall' : 'Install', () => perform(item), item.installed ? '' : 'primary');
  b.disabled = busy || (!item.installed && (!item.repo || !!item.repo.error || item.entry.compatible === false || roster.installed.some(row => row.id === item.entry.id))) || (!!item.installed && !!seat(item) && seat(item).state !== 'off');
  return b;
}
function header(item) {
  const h = node('div', undefined, 'card-head'), text = node('div');
  text.append(node('h3', name(item)), node('div', item.entry.version ? 'Version ' + item.entry.version : item.entry.id, 'meta'));
  h.append(icon(item.entry), text); return h;
}
function render() {
  const grid = $('cards'); grid.replaceChildren();
  const search = $('search').value.toLowerCase();
  const rows = items().filter(item => (filter !== 'installed' || item.installed) && `${name(item)} ${item.entry.description} ${item.entry.id}`.toLowerCase().includes(search));
  for (const item of rows) {
    const card = node('article', undefined, 'card'), footer = node('div', undefined, 'actions');
    footer.append(action(item), button('Details', () => showDetail(item)), stateLabel(item));
    card.append(header(item), node('p', item.entry.description, 'description'), footer); grid.append(card);
  }
  if (!rows.length) grid.append(node('p', roster.repositories.length ? 'No matching plugins.' : 'No catalogs yet. Add a Git catalog using /plugins in Agent PBX.'));
  if (selected && $('detail').open) {
    const current = items().find(item => item.entry.id === selected.entry.id && item.repo?.url === selected.repo?.url);
    if (current) showDetail(current); else { $('detail').close(); selected = null; }
  }
}
function descriptionKey(item) {
  return item.repo ? JSON.stringify([item.repo.url, item.repo.commit_id, item.entry.id]) : null;
}
function repositoryDescription(item, area) {
  const key = descriptionKey(item);
  if (!key || item.repo.error) return;
  const existing = descriptions.get(key);
  if (!existing) {
    descriptions.set(key, {loading: true});
    api('description', {url: item.repo.url, commit: item.repo.commit_id, entry_id: item.entry.id})
      .then(data => descriptions.set(key, data))
      .catch(() => descriptions.set(key, {unavailable: true}))
      .finally(() => {
        if ($('detail').open && selected && descriptionKey(selected) === key) showDetail(selected);
      });
  }
  const result = descriptions.get(key);
  if (result.loading) {
    area.append(node('p', 'Loading repository description…', 'meta'));
    return;
  }
  if (result.readme_description) {
    area.append(node('h3', 'From the plugin repository'));
    for (const paragraph of result.readme_description.split(/\n\s*\n/)) {
      const formatted = paragraph.replace(/\*\*([^*]+)\*\*/g, '$1').replace(/`([^`]+)`/g, '$1');
      area.append(node('p', formatted.replace(/(?<!\n)\n(?!\n)/g, ' ')));
    }
  }
  if (result.repository_description) {
    area.append(node('h3', 'Repository description'), node('p', result.repository_description));
  }
  if (!result.readme_description && !result.repository_description) {
    area.append(node('p', 'Repository description is unavailable.', 'meta'));
  }
}
function showDetail(item) {
  selected = item;
  const area = $('detail-content'); area.replaceChildren(header(item), node('p', item.entry.description));
  if (item.entry.full_description) area.append(node('h3', 'About this plugin'), node('p', item.entry.full_description));
  const guide = item.installed?.manifest?.help;
  if (!item.entry.full_description && typeof guide?.summary === 'string') area.append(node('p', guide.summary));
  repositoryDescription(item, area);
  if (item.entry.source) area.append(node('p', 'Source: ' + item.entry.source.url + ' · ' + item.entry.source.tag, 'meta'));
  if (item.repo) area.append(node('p', 'Catalog: ' + item.repo.url, 'meta'));
  if (item.installed && seat(item) && seat(item).state !== 'off') area.append(node('p', 'Turn this managed seat Off in Agent PBX before uninstalling.'));
  const footer = node('div', undefined, 'actions'); footer.append(action(item), stateLabel(item)); area.append(footer);
  if (!$('detail').open) $('detail').showModal();
}
function confirmReview(title, details, label) {
  const dialog = $('approval'); $('approval-title').textContent = title;
  $('review-content').replaceChildren(...details.map(text => node('p', text)));
  $('approve').textContent = label; dialog.showModal();
  return new Promise(resolve => {
    $('approve').onclick = () => {dialog.close(); resolve(true);};
    $('cancel').onclick = () => {dialog.close(); resolve(false);};
    dialog.oncancel = event => {event.preventDefault(); dialog.close(); resolve(false);};
  });
}
async function perform(item) {
  if (busy) return;
  busy = true; if ($('detail').open) $('detail').close(); selected = null; render();
  try {
    if (item.installed) {
      const ok = await confirmReview('Uninstall ' + name(item) + '?', ['This removes the installed plugin, its plugin-owned runs, local managed seat state and the verified retained conversation. Owner workspace files and notes are preserved. Turn the seat off and settle outstanding work first.'], 'Uninstall');
      if (!ok) return;
      status('Uninstalling ' + name(item) + '…');
      roster = await api('uninstall', {plugin_id: item.entry.id, expected: item.installed.artifact, confirm: item.entry.id});
    } else {
      status('Verifying package for ' + name(item) + '…');
      const review = await api('review', {url: item.repo.url, commit: item.repo.commit_id, entry_id: item.entry.id});
      const ok = await confirmReview('Install ' + name(item) + '?', [`Version ${review.version} · ${review.source.tag}`, `Source: ${review.source.url}\nCommit: ${review.source.commit}\nWheel: ${review.wheel_sha256}\nArtifact: ${review.artifact}`, 'Requested providers: ' + (review.capabilities.join(', ') || 'None'), 'Managed seat capabilities: ' + (review.managed_capabilities.join(', ') || 'None')], 'Install');
      if (!ok) {status('Installation canceled.'); return;}
      status('Installing ' + name(item) + '…');
      roster = await api('install', {plugin_id: item.entry.id, artifact: review.artifact, expected: null, reviewed_capabilities: review.capabilities, reviewed_managed_capabilities: review.managed_capabilities});
    }
    status((item.installed ? 'Uninstalled ' : 'Installed ') + name(item) + '.');
  } catch (e) {status(e.message, true);}
  finally {busy = false; render(); await refresh();}
}
async function refresh() {
  if (busy || refreshing) return;
  refreshing = true;
  try {const data = await api('roster'); if (busy) return; const changed = JSON.stringify(data) !== JSON.stringify(roster); roster = data; $('connection').textContent = 'Connected · Local'; if (changed || !$('cards').children.length) render();}
  catch (e) {$('connection').textContent = 'Disconnected'; status(e.message, true);}
  finally {refreshing = false;}
}
$('search').addEventListener('input', render);
for (const key of ['all', 'installed']) $(key).onclick = () => {filter = key; for (const tab of ['all', 'installed']) $(tab).classList.toggle('selected', tab === key); render();};
$('refresh').onclick = refresh;
$('close').onclick = () => {$('detail').close(); selected = null;};
refresh(); setInterval(refresh, 4000);

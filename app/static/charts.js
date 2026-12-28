window.RadioPages = window.RadioPages || {};
window.RadioPages.charts = () => {
const filters = document.querySelector('#chart-filters');
const controls = document.querySelector('#chart-controls');
const compact = window.matchMedia('(max-width: 760px)');
const resizeControls = () => { controls.open = !compact.matches; };
resizeControls(); compact.addEventListener('change', resizeControls);
const once = document.querySelector('#skyrock-once');
const radioChoices = [...document.querySelectorAll('[data-chart-radio]')];
const initial = new URLSearchParams(location.search);
if (once) once.checked = !initial.has('toutes');
const initialIds = (initial.get('station_ids') || initial.get('station_id') || '').split(',');
radioChoices.forEach(input => { input.checked = initialIds.includes(input.value); });
const chosenIds = () => radioChoices.filter(input => input.checked).map(input => input.value).sort((a, b) => Number(a) - Number(b));
// Without a choice, Skyrock's local antennas are left out: they repeat Skyrock.
function selectedIds() { const ids = chosenIds(); return ids.length || !once?.checked ? ids : once.dataset.stations.split(',').sort((a, b) => Number(a) - Number(b)); }
function stationParams(params) {
  const ids = selectedIds();
  if (ids.length === 1) params.set('station_id', ids[0]);
  else if (ids.length > 1) params.set('station_ids', ids.join(','));
}
const podium = document.querySelector('#chart-podium');
const list = document.querySelector('#chart-list');
const status = document.querySelector('#chart-status');
let days = new URLSearchParams(location.search).get('days') || '7';
if (!['1', '7', '30', 'all'].includes(days)) days = '7';
let pending, retryTimer;
let chartVersion = 0;
let renderedChart = null;
let chartScope = {};
let failures = 0, pendingPolls = 0;
let shownView = null, shownStatus = '';
// The page itself carries the ranking of a first visit: shown without another request.
let initialChart = null;
try { initialChart = JSON.parse(document.querySelector('#chart-initial')?.textContent || 'null'); } catch (_) { initialChart = null; }

function node(tag, text = '', className = '') {
  const result = document.createElement(tag);
  result.textContent = text;
  result.className = className;
  return result;
}
function copy(track) {
  const text = node('div', '', 'track-copy');
  text.append(node('strong', track.title), node('small', track.artist || window.RadioI18n.t("ui.133df509234a")));
  return text;
}
function count(track) {
  return node('span', window.RadioI18n.plural('airplay.one', 'airplay.other', track.plays), 'play-count');
}
// Ranks of the period before: asked once per view, the ranking never waits for them.
let movement = null, movementWanted = null, shownTracks = [];
const movementView = () => `${selectedIds().join(',')}:${days}:${window.MusicFilters.key()}`;
async function loadMovement() {
  const view = movementView(), note = document.querySelector('#chart-movement-note');
  if (days === 'all') { note.hidden = true; return; }
  if (movementWanted === view) return;
  movementWanted = view;
  try {
    const data = await window.RadioUI.read('/api/discover/movement', {period: days, station_ids: selectedIds().join(',')});
    if (view !== movementView() || !podium.isConnected) return;
    movement = {view, ranks: data.ranks, kept: data.kept};
    note.textContent = window.RadioI18n.t(`chart.movement_${days}`); note.hidden = !Object.keys(data.ranks).length;
    renderChart(shownTracks);
  } catch (_) { movementWanted = null; }
}
function renderChart(tracks) {
  shownTracks = tracks;
  const signature = JSON.stringify([chartScope, tracks, movement?.view === movementView() && movement.ranks]);
  if (signature === renderedChart) return;
  renderedChart = signature;
  const cards = [];
  const rows = [];
  tracks.forEach((track, index) => {
    const rank = index + 1;
    const link = node('button');
    link.type = 'button';
    const detailTrack = {...track, history_scope: {...chartScope}, station_id: selectedIds().length === 1 ? selectedIds()[0] : null};
    link.addEventListener('click', () => window.TrackCatalog.open(detailTrack, {previewQueue: tracks}));
    link.setAttribute('aria-label', window.RadioI18n.t("ui.3de4c767b8b4", {p0: (rank), p1: (track.title), p2: (track.artist || window.RadioI18n.t("ui.133df509234a")), p3: (track.plays)}));
    const place = node('span', String(rank), 'song-rank');
    const before = movement?.view === movementView() && track.metadata?.track_id && Object.keys(movement.ranks).length
      ? window.RadioUI.badge(rank, movement.ranks[track.metadata.track_id], movement.kept) : null;
    if (before) place.append(before);
    link.className = index < 3 ? 'podium-detail song-copy' : 'chart-row song-copy';
    const share = node('span', '', 'share'), fill = node('span'); fill.style.width = `${100 * track.plays / tracks[0].plays}%`; share.append(fill);
    link.append(copy(track), count(track), share);
    const row = node(index < 3 ? 'article' : 'div', '', `${index < 3 ? 'podium-card' : 'chart-track'} song-row`);
    row.append(place, window.RadioUI.playable(track, tracks), link, window.TrackYouTube.button(track, () => window.TrackCatalog.open(detailTrack, {youtube: true, previewQueue: tracks})),
      window.RadioFavourites.button(track), window.RadioUI.more(detailTrack, {previewQueue: tracks}));
    (index < 3 ? cards : rows).push(row);
  });
  podium.replaceChildren(...cards);
  list.replaceChildren(...rows);
  if (!tracks.length) list.append(node('p', window.RadioI18n.t("ui.50bd7ac3ece8"), 'empty'));
  status.textContent = tracks.length ? window.RadioI18n.t("ui.8f7f0c04bc93", {p0: (tracks.length)}) : window.RadioI18n.t("ui.1d37e42be836");
}
function setScope(value) {
  chartScope = {...value};
  const exact = window.MusicFilters.apply(new URLSearchParams(chartScope));
  exact.set('view', 'tracks'); exact.set('sort', 'frequency'); window.MusicFilters.exports(exact);
  window.RadioPlaylists?.configure(chartScope);
}
function datedStatus(value, staleAfter = 60) {
  // Long periods refresh less often; the API states how old each may get.
  return window.RadioI18n.t(Date.now() - Date.parse(value) > staleAfter * 1000 ? 'ranking.stale' : 'ranking.updated', {time: new Date(value).toLocaleString(window.RadioI18n?.locale || 'fr-FR')});
}
async function loadChart(force = false) {
  clearTimeout(retryTimer);
  if (pending) pending.abort();
  pending = new AbortController();
  const version = ++chartVersion;
  const params = new URLSearchParams({limit: '20'});
  stationParams(params);
  if (days !== 'all') params.set('since', new Date(Math.floor(Date.now() / 30000) * 30000 - Number(days) * 86400000).toISOString());
  chartScope = Object.fromEntries(params);
  delete chartScope.limit;
  window.MusicFilters.apply(params);
  const exportParams = new URLSearchParams(params);
  exportParams.set('view', 'tracks'); exportParams.set('sort', 'frequency');
  window.MusicFilters.exports(exportParams);
  window.RadioPlaylists?.configure(chartScope);
  const shared = new URLSearchParams({days});
  stationParams(shared);
  if (!chosenIds().length) { shared.delete('station_id'); shared.delete('station_ids'); if (once && !once.checked) shared.set('toutes', '1'); }
  history.replaceState(null, '', `/classement?${shared}${location.hash}`);
  document.querySelector('[data-chart-all]').setAttribute('aria-pressed', String(!chosenIds().length));
  if (once) once.closest('.switch-card').hidden = chosenIds().length > 0;
  const periods = {'1': window.RadioI18n.t("ui.68294a9a19aa"), '7': window.RadioI18n.t("ui.1ffaa48893f1"), '30': window.RadioI18n.t("ui.558ee1cbc179"), all: window.RadioI18n.t("ui.0dd29de4afba")};
  controls.querySelector('summary').textContent = window.RadioI18n.t("ui.7b3d0d0c9bf0", {p0: (periods[days]), p1: (chosenIds().length ? chosenIds().length + window.RadioI18n.t("ui.0e97c9b48c9b") : window.RadioI18n.t("ui.f34cfabe0946"))});
  document.querySelector('#chart-subtitle').textContent = `${chosenIds().length ? radioChoices.filter(input => input.checked).map(input => input.parentElement.textContent.trim()).join(', ') : window.RadioI18n.t("ui.3d7e6d53866b")} · ${periods[days]}`;
  document.querySelectorAll('[data-days]').forEach(button => {
    const active = button.dataset.days === days;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
  const cacheKey = `chart:${selectedIds().join(',')}:${days}:${window.MusicFilters.key()}`;
  // What is on screen, whatever the blacklist revision: a changed revision reloads anyway.
  const view = `${selectedIds().join(',')}:${days}:${window.MusicFilters.key().replace(/^[^:]*:/, '')}`;
  const show = snapshot => {
    failures = 0;
    chartScope = {...chartScope, until: snapshot.until};
    if (snapshot.since) chartScope.since = snapshot.since; else delete chartScope.since;
    setScope(chartScope);
    if (window.MusicFilters.ready()) window.RadioCache.put(cacheKey, {items: snapshot.items, scope: {...chartScope}, calculated_at: snapshot.calculated_at, stale_after: snapshot.stale_after});
    renderChart(snapshot.items);
    shownView = view;
    loadMovement();
    shownStatus = status.textContent = window.RadioI18n.t(snapshot.stale ? 'ranking.stale' : 'ranking.updated', {time: new Date(snapshot.calculated_at).toLocaleString(window.RadioI18n?.locale || 'fr-FR')});
    // Prepared under a previous blacklist: the next publication follows within seconds.
    pendingPolls = snapshot.pending ? pendingPolls + 1 : 0;
    if (snapshot.pending) retryTimer = setTimeout(() => loadChart(true), Math.min(30000, 1000 * 2 ** Math.min(pendingPolls - 1, 5)));
  };
  const embedded = initialChart;
  initialChart = null;
  if (embedded?.snapshot && embedded.days === days && embedded.stations.join(',') === selectedIds().join(',') && !window.MusicFilters.personal()) {
    show(embedded.snapshot);
    list.setAttribute('aria-busy', 'false');
    return;
  }
  const cached = window.MusicFilters.ready() ? window.RadioCache.get(cacheKey) : null;
  if (cached) {
    setScope(cached.data.scope || chartScope);
    renderChart(cached.data.items || cached.data);
    shownView = view;
    shownStatus = status.textContent = datedStatus(cached.data.calculated_at || new Date(cached.time).toISOString(), cached.data.stale_after);
  }
  list.setAttribute('aria-busy', 'true');
  if (!cached) status.textContent = window.RadioI18n.t(shownView === view ? "ui.92b44edc9279" : "ui.e99216f56f83");
  try {
    const preparedParams = new URLSearchParams(params); preparedParams.delete('since'); preparedParams.set('period', days);
    const response = await window.MusicFilters.live(`/api/stats/prepared?${preparedParams}`, {signal: pending.signal, cache: 'no-store'});
    if (!response.ok) {
      const error = new Error(window.RadioI18n.t("ui.1855e03b96c6"));
      // Busy or preparing: wait as asked, then try again; a refused filter is final.
      error.retry = response.status === 429 || response.status >= 500;
      error.after = Number(response.headers?.get?.('Retry-After')) || 0;
      throw error;
    }
    const snapshot = await response.json();
    if (version === chartVersion) show(snapshot);
  } catch (error) {
    if (error.name === 'AbortError' || version !== chartVersion) return;
    failures++;
    if (error.retry !== false) {
      const delay = Math.min(30000, Math.max(error.after * 1000 || 0, 2000 * 2 ** Math.min(failures - 1, 4)));
      retryTimer = setTimeout(() => loadChart(true), delay);
    }
    if (shownView === view && error.retry !== false) {
      // Keep this view on screen: a passing failure is not worth an alarming message.
      status.textContent = window.RadioI18n.t('ranking.pending', {status: shownStatus});
      return;
    }
    // Never leave another period or selection on screen as if it were this one.
    renderedChart = shownView = null;
    podium.replaceChildren();
    list.replaceChildren();
    status.textContent = error.retry === false ? error.message : window.RadioI18n.t('ranking.retrying');
    if (error.retry !== false && failures < 3) return;
    const retry = node('button', window.RadioI18n.t("ui.af273d956b5b"), 'text-button');
    retry.type = 'button';
    retry.addEventListener('click', () => loadChart(true));
    list.replaceChildren(retry);
  } finally {
    if (version === chartVersion) list.setAttribute('aria-busy', 'false');
  }
}
once?.addEventListener('change', () => loadChart());
filters.addEventListener('submit', event => event.preventDefault());
filters.querySelectorAll('[data-days]').forEach(button => button.addEventListener('click', () => { days = button.dataset.days; loadChart(); }));
radioChoices.forEach(input => input.addEventListener('change', () => loadChart()));
filters.querySelector('[data-chart-all]').addEventListener('click', () => {
  radioChoices.forEach(input => { input.checked = false; }); loadChart();
});
const timer = window.setInterval(() => { if (!document.hidden) loadChart(true); }, 30000);
const onVisibility = () => { if (!document.hidden) loadChart(true); };
document.addEventListener('visibilitychange', onVisibility);
const onFilters = () => loadChart(true);
window.addEventListener('radio:filterschange', onFilters);
window.addEventListener('radio:catalogchange', onFilters);
loadChart();

return () => {
  chartVersion++;
  pending?.abort(); clearTimeout(retryTimer);
  compact.removeEventListener('change', resizeControls);
  window.clearInterval(timer);
  document.removeEventListener('visibilitychange', onVisibility);
  window.removeEventListener('radio:filterschange', onFilters);
  window.removeEventListener('radio:catalogchange', onFilters);
};

};

window.RadioPages = window.RadioPages || {};
window.RadioPages.home = () => {
  const ui = window.RadioUI, t = ui.t, find = selector => document.querySelector(selector);
  const stations = [...document.querySelectorAll('[data-tune]')], controller = new AbortController();
  let selected = null, shown = '';
  function tune(button, chosen = false) {
    selected = button; shown = '';
    stations.forEach((node, index) => {
      const active = node === button; node.setAttribute('aria-pressed', String(active));
      if (active) find('.dial-needle').style.left = `${(index + .5) * 100 / stations.length}%`;
    });
    const play = find('.tuner-play'), {tune: id, name, url} = button.dataset;
    Object.assign(play.dataset, {id, name, url});
    find('#tuner-play-label').textContent = t('stations.listen', {station: name});
    const history = find('#tuner-history'); history.href = `/radio?station_id=${id}`; history.setAttribute('aria-label', t('stations.history_of', {station: name}));
    if (chosen) try { localStorage.setItem('radio-tuned', id); } catch (_) { /* Optional. */ }
    window.RadioPlayer.sync(); render();
  }
  function render() {
    if (!selected) return;
    const entry = window.RadioStations.observation(selected.dataset.tune), track = entry?.track;
    const signature = JSON.stringify([entry?.status, track, entry?.observed_at]);
    if (signature === shown) return;
    shown = signature;
    find('#tuner-title').textContent = track?.title || selected.dataset.name;
    find('#tuner-artist').textContent = track?.artist || '';
    find('#tuner-status').textContent = !entry ? t('stations.loading') : !track ? t('stations.unavailable')
      : t(entry.status === 'current' ? 'home.live_since' : 'home.last_known', {time: ui.when(entry.observed_at)});
    const cover = find('.tuner-cover'); cover.disabled = !track;
    cover.setAttribute('aria-label', track ? t('ui.b04c6850d768', {p0: track.title}) : t('stations.unavailable'));
    cover.replaceChildren(ui.cover(track || {title: selected.dataset.name}));
    cover.onclick = track ? () => window.TrackCatalog.open(track) : null;
    find('#tuner-favourite').replaceChildren(...(track ? [window.RadioFavourites.button(track)] : []));
  }
  stations.forEach(button => button.addEventListener('click', () => tune(button, true)));
  if (stations.length) {
    let saved = null; try { saved = localStorage.getItem('radio-tuned'); } catch (_) { /* Optional. */ }
    const current = window.RadioPlayer.station()?.id || saved;
    tune(stations.find(node => node.dataset.tune === String(current)) || stations[0]);
    selected.scrollIntoView({block: 'nearest', inline: 'center'});
  }
  function top(snapshot) {
    const list = find('#home-top'), items = snapshot.items.slice(0, 5);
    list.replaceChildren(...items.map((track, index) => ui.row(track, {rank: index + 1, queue: items, note: window.RadioI18n.plural('airplay.one', 'airplay.other', track.plays)})));
    find('#home-top-status').textContent = items.length ? '' : t('ui.1d37e42be836');
  }
  async function loadTop() {
    let embedded = null;
    try { embedded = JSON.parse(find('#chart-initial')?.textContent || 'null'); } catch (_) { /* Ask the API. */ }
    if (embedded?.snapshot && !window.MusicFilters.personal()) { top(embedded.snapshot); return; }
    const main = stations.map(node => node.dataset.tune).sort((a, b) => a - b).join(',');
    try { top(await ui.read('/api/stats/prepared', {period: '7', limit: '20', ...(main ? {station_ids: main} : {})}, controller.signal)); }
    catch (error) { if (error.name !== 'AbortError') find('#home-top-status').textContent = t('ranking.retrying'); }
  }
  async function discoveries() {
    try {
      const data = await ui.read('/api/discover/home', {}, controller.signal);
      find('#rising-list').replaceChildren(...data.rising.map(track => ui.tile(track, {queue: data.rising, note: ui.el('span', t('home.places', {count: track.places}), 'movement up')})));
      find('#home-rising').hidden = !data.rising.length;
      const fresh = data.fresh.slice(0, 5);
      find('#fresh-list').replaceChildren(...fresh.map(track => ui.row(track, {queue: fresh, note: t('home.first_heard', {date: new Date(track.first_at).toLocaleDateString(window.RadioI18n.locale, {day: 'numeric', month: 'long'})})})));
      find('#home-fresh').hidden = !fresh.length;
    } catch (_) { /* Extra sections: the page is complete without them. */ }
  }
  async function favourites() {
    const tracks = window.RadioFavourites.tracks().slice(0, 40), section = find('#home-favourites');
    if (!tracks.length) { section.hidden = true; return; }
    try {
      const data = await ui.read('/api/discover/last', {tracks: tracks.map(item => item.track_id).sort().join(',')}, controller.signal);
      const today = new Date().toDateString();
      const played = tracks.filter(item => data.items[item.track_id] && new Date(data.items[item.track_id].detected_at).toDateString() === today)
        .sort((a, b) => Date.parse(data.items[b.track_id].detected_at) - Date.parse(data.items[a.track_id].detected_at)).slice(0, 4);
      find('#home-favourites-list').replaceChildren(...played.map(track => ui.row(track, {queue: played, note: `${data.items[track.track_id].station_name}, ${ui.when(data.items[track.track_id].detected_at)}`})));
      section.hidden = !played.length;
    } catch (_) { /* Kept as it was. */ }
  }
  const reload = () => { loadTop(); discoveries(); favourites(); };
  window.addEventListener('radio:nowplaying', render);
  window.addEventListener('radio:filterschange', reload);
  window.addEventListener('radio:favouriteschange', favourites);
  reload();
  return () => {
    controller.abort();
    window.removeEventListener('radio:nowplaying', render);
    window.removeEventListener('radio:filterschange', reload);
    window.removeEventListener('radio:favouriteschange', favourites);
  };
};

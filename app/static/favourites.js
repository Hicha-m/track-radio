// Favourites and named selections live in this browser only, like hidden titles.
window.RadioFavourites = (() => {
  const keys = {tracks: 'radio-favourite-tracks-v1', stations: 'radio-favourite-stations-v1', selections: 'radio-selections-v1', alerts: 'radio-favourite-alerts'};
  const limit = 300;
  const id = value => /^[a-f0-9]{64}$/.test(value || '');
  const trackId = track => track?.metadata?.track_id || track?.track_id || null;
  function stored(key, check) {
    try { const value = JSON.parse(localStorage.getItem(key) || '[]'); return Array.isArray(value) ? value.filter(check) : []; } catch (_) { return []; }
  }
  const validTrack = item => item && id(item.track_id) && typeof item.title === 'string' && item.title.length <= 500;
  let tracks, stations, selections;
  function restore() {
    tracks = stored(keys.tracks, validTrack).slice(0, limit);
    stations = stored(keys.stations, Number.isInteger);
    selections = stored(keys.selections, item => item && typeof item.name === 'string' && Array.isArray(item.tracks))
      .slice(0, 50).map(item => ({name: item.name.slice(0, 80), tracks: item.tracks.filter(validTrack).slice(0, 100)}));
  }
  function save(name, value) {
    try { localStorage.setItem(keys[name], JSON.stringify(value)); } catch (_) { /* Kept for this visit. */ }
    sync(); window.dispatchEvent(new Event('radio:favouriteschange'));
  }
  const compact = track => ({track_id: trackId(track), title: track.title, artist: track.artist || null,
    metadata: {track_id: trackId(track), cover_url: track.metadata?.cover_url || null, preview_url: track.metadata?.preview_url || null, provider: track.metadata?.provider || null}});
  const has = track => tracks.some(item => item.track_id === trackId(track));
  function toggle(track) {
    if (!trackId(track)) return;
    if (has(track)) tracks = tracks.filter(item => item.track_id !== trackId(track));
    else tracks = [compact(track), ...tracks].slice(0, limit);
    save('tracks', tracks);
  }
  function toggleStation(station) {
    stations = stations.includes(station) ? stations.filter(item => item !== station) : [...stations, station];
    save('stations', stations);
  }
  function button(track) {
    const result = document.createElement('button'); result.type = 'button'; result.className = 'icon-button favourite-button';
    result.dataset.favourite = trackId(track) || ''; result.dataset.title = track.title; result.disabled = !trackId(track);
    result.append(window.RadioUI.icon('heart'));
    result.addEventListener('click', event => { event.stopPropagation(); toggle(track); });
    paint(result); return result;
  }
  function paint(node) {
    const active = tracks.some(item => item.track_id === node.dataset.favourite);
    node.setAttribute('aria-pressed', String(active));
    node.setAttribute('aria-label', window.RadioI18n.t(active ? 'favourites.remove' : 'favourites.add', {title: node.dataset.title}));
  }
  function sync() {
    document.querySelectorAll('[data-favourite]').forEach(paint);
    document.querySelectorAll('[data-favourite-station]').forEach(node => node.setAttribute('aria-pressed', String(stations.includes(Number(node.dataset.favouriteStation)))));
  }
  function addToSelection(name, track) {
    const found = selections.find(item => item.name === name);
    if (found) { if (!found.tracks.some(item => item.track_id === trackId(track))) found.tracks = [...found.tracks, compact(track)].slice(0, 100); }
    else selections = [...selections, {name, tracks: track ? [compact(track)] : []}].slice(0, 50);
    save('selections', selections);
  }
  function removeFromSelection(name, track) {
    const found = selections.find(item => item.name === name); if (!found) return;
    found.tracks = found.tracks.filter(item => item.track_id !== trackId(track)); save('selections', selections);
  }
  function removeSelection(name) { selections = selections.filter(item => item.name !== name); save('selections', selections); }
  document.addEventListener('click', event => {
    const node = event.target.closest('[data-favourite-station]');
    if (node) toggleStation(Number(node.dataset.favouriteStation));
  });
  window.addEventListener('storage', event => { if (Object.values(keys).includes(event.key) || event.key === null) { restore(); sync(); window.dispatchEvent(new Event('radio:favouriteschange')); } });
  window.addEventListener('radio:pagechange', sync);

  // While the site is open, say when a favourite starts on one of the stations.
  let alerts = false, announced = null, names = null;
  try { alerts = localStorage.getItem(keys.alerts) === 'true'; } catch (_) { /* Off by default. */ }
  async function setAlerts(value) {
    if (value && 'Notification' in window && Notification.permission === 'default') await Notification.requestPermission();
    alerts = value; announced = null;
    try { localStorage.setItem(keys.alerts, String(value)); } catch (_) { /* This visit only. */ }
    if (value) watch();
  }
  async function watch() {
    if (!alerts || !tracks.length) return;
    try {
      const data = await window.RadioUI.read('/api/stations/now-playing');
      names ||= Object.fromEntries((await (await fetch('/api/stations')).json()).map(item => [item.id, item.name]));
      const playing = data.items.filter(item => item.status === 'current' && item.track && has(item.track));
      const current = new Set(playing.map(item => `${item.station_id}:${trackId(item.track)}`));
      // The first reading only sets the scene: what already plays is not news.
      if (announced) for (const item of playing) {
        if (announced.has(`${item.station_id}:${trackId(item.track)}`)) continue;
        const text = window.RadioI18n.t('alerts.playing', {title: item.track.title, station: names[item.station_id] || ''});
        if ('Notification' in window && Notification.permission === 'granted') {
          try { new Notification('track-radio', {body: text, icon: '/static/apple-touch-icon.png', tag: trackId(item.track)}); } catch (_) { window.RadioUI.notify(text); }
        } else window.RadioUI.notify(text);
      }
      announced = current;
    } catch (_) { /* The next reading tries again. */ }
  }
  window.setInterval(watch, 60000);
  restore();
  return {button, has, toggle, sync, trackId, tracks: () => tracks, stations: () => stations, selections: () => selections, addToSelection, removeFromSelection, removeSelection, alerts: () => alerts, setAlerts};
})();

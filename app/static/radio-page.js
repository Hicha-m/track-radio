window.RadioPages = window.RadioPages || {};
window.RadioPages.radio = () => {
  const ui = window.RadioUI, t = ui.t, root = document.querySelector('#station-page');
  const find = selector => root.querySelector(selector), id = root.dataset.stationId, controller = new AbortController();
  const {signal} = controller;
  const status = find('#timeline-status'), more = find('#timeline-more'), dial = find('#what-dial'), date = find('#what-date');
  let page = 1, snapshot = null, dayPlays = [], dayVersion = 0;
  function live() {
    const entry = window.RadioStations.observation(id), track = entry?.track;
    find('#station-now').textContent = !entry ? t('stations.loading') : !track ? t('stations.unavailable')
      : t(entry.status === 'current' ? 'stations.playing' : 'stations.last_song', {title: track.title, artist: track.artist || '—', time: ui.when(entry.observed_at)});
  }
  function line(play, queue) {
    const row = ui.row({...play, station_id: Number(id)}, {queue}), time = ui.el('time', new Date(play.detected_at).toLocaleTimeString(window.RadioI18n.locale, {hour: '2-digit', minute: '2-digit'}));
    time.dateTime = play.detected_at; row.prepend(time); return row;
  }
  async function timeline(append = false) {
    if (!append) { page = 1; snapshot = null; }
    status.textContent = append ? '' : t('stations.history_loading');
    try {
      const data = await ui.read('/api/explore', {view: 'plays', sort: 'newest', station_id: id, page: String(page), page_size: '25', ...(snapshot ? {snapshot_id: String(snapshot)} : {})}, signal);
      snapshot = data.snapshot_id;
      const nodes = []; let day = append ? find('#timeline').dataset.day : '';
      for (const play of data.items) {
        const label = new Date(play.detected_at).toLocaleDateString(window.RadioI18n.locale, {weekday: 'long', day: 'numeric', month: 'long'});
        if (label !== day) { nodes.push(ui.el('li', label, 'timeline-day')); day = label; }
        nodes.push(line(play, data.items));
      }
      find('#timeline').dataset.day = day;
      if (append) find('#timeline').append(...nodes); else find('#timeline').replaceChildren(...nodes);
      status.textContent = append || data.items.length ? '' : t('stations.history_empty'); more.hidden = !data.has_more;
    } catch (error) { if (error.name !== 'AbortError') status.textContent = t('stations.history_error'); }
  }
  more.addEventListener('click', () => { page++; timeline(true); });
  async function figures() {
    try {
      const data = await ui.read('/api/discover/station', {station_id: id}, signal), list = find('#station-figures');
      list.replaceChildren(...[[data.plays, t('stations.week_plays')], [data.unique_tracks, t('stations.week_unique')], [data.unique_tracks ? (data.plays / data.unique_tracks).toLocaleString(window.RadioI18n.locale, {maximumFractionDigits: 1}) : '—', t('stations.week_ratio')]].map(([value, label]) => {
        const box = ui.el('div'); box.append(ui.el('dd', typeof value === 'number' ? ui.number(value) : value), ui.el('dt', label)); return box;
      }));
      find('#station-top').replaceChildren(...data.top.map((track, index) => ui.row({...track, station_id: Number(id)}, {rank: index + 1, queue: data.top, note: window.RadioI18n.plural('airplay.one', 'airplay.other', track.plays)})));
    } catch (_) { /* The timeline remains. */ }
  }
  const clock = minutes => `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;
  const chosen = () => { const at = new Date(`${date.value}T00:00:00`); at.setMinutes(Number(dial.value)); return at; };
  function nearest() {
    find('#what-clock').textContent = clock(Number(dial.value));
    dial.setAttribute('aria-valuetext', clock(Number(dial.value)));
    const target = chosen().getTime(), list = find('#what-result');
    // The song on air at that minute: the last one started by then; the next as a second guess.
    const before = dayPlays.filter(play => Date.parse(play.detected_at) <= target + 59999).slice(-1)[0];
    const after = dayPlays.find(play => Date.parse(play.detected_at) > target + 59999);
    const found = [before, after].filter(play => play && Math.abs(Date.parse(play.detected_at) - target) < 20 * 60000);
    list.replaceChildren(...(found.length ? found.map(play => line(play, found)) : [ui.el('li', t('what.nothing'), 'empty')]));
  }
  // An hour around the chosen time is enough, and always fits in one page.
  async function around() {
    const at = chosen(), ticket = ++dayVersion;
    if (Number.isNaN(at.getTime())) return;
    try {
      const data = await ui.read('/api/explore', {view: 'plays', sort: 'oldest', station_id: id, page_size: '100', since: new Date(at.getTime() - 1800000).toISOString(), until: new Date(at.getTime() + 1800000).toISOString()}, signal);
      if (ticket !== dayVersion) return;
      dayPlays = data.items; nearest();
    } catch (error) { if (error.name !== 'AbortError' && ticket === dayVersion) find('#what-result').replaceChildren(ui.el('li', error.message, 'empty')); }
  }
  const local = day => `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, '0')}-${String(day.getDate()).padStart(2, '0')}`;
  function setDay(offset) {
    const day = new Date(); day.setDate(day.getDate() - offset); date.value = local(day); mark(); around();
  }
  function mark() {
    root.querySelectorAll('[data-day]').forEach(button => { const day = new Date(); day.setDate(day.getDate() - Number(button.dataset.day)); button.setAttribute('aria-pressed', String(local(day) === date.value)); });
  }
  root.querySelectorAll('[data-day]').forEach(button => button.addEventListener('click', () => setDay(Number(button.dataset.day))));
  date.max = local(new Date()); date.addEventListener('change', () => { mark(); around(); });
  let wait; dial.addEventListener('input', () => { find('#what-clock').textContent = clock(Number(dial.value)); clearTimeout(wait); wait = setTimeout(around, 200); });
  const now = new Date(); dial.value = now.getHours() * 60 + now.getMinutes(); find('#what-clock').textContent = clock(Number(dial.value)); setDay(0);
  const reload = () => { timeline(); figures(); around(); };
  window.addEventListener('radio:nowplaying', live); window.addEventListener('radio:filterschange', reload);
  live(); timeline(); figures();
  return () => { controller.abort(); clearTimeout(wait); window.removeEventListener('radio:nowplaying', live); window.removeEventListener('radio:filterschange', reload); };
};

window.RadioPages = window.RadioPages || {};
window.RadioPages.library = () => {
  const ui = window.RadioUI, t = ui.t, find = selector => document.querySelector(selector), controller = new AbortController();
  const store = window.RadioFavourites;
  let last = {}, opened = null;
  function mosaic(tracks) { const art = ui.el('span', '', 'mosaic'); for (let i = 0; i < 4; i++) art.append(ui.cover(tracks[i] || {title: '♫'})); return art; }
  function selectionTile(name, note, art, action) {
    const line = ui.el('li', '', 'tile'), button = ui.el('button', '', 'tile-button'), copy = ui.el('span', '', 'song-copy'); button.type = 'button';
    copy.append(ui.el('strong', name), ui.el('span', note)); button.append(art, copy); button.addEventListener('click', action); line.append(button); return line;
  }
  function render() {
    const tracks = store.tracks();
    find('#favourites').replaceChildren(...(tracks.length ? tracks.map(track => ui.row(track, {queue: tracks, note: last[track.track_id] ? `${last[track.track_id].station_name}, ${ui.when(last[track.track_id].detected_at)}` : ''})) : [ui.el('li', t('favourites.empty'), 'empty')]));
    find('#favourites-play').hidden = !tracks.some(track => track.metadata.preview_url);
    const selections = store.selections(), daily = ui.el('span', '', 'tile-symbol'); daily.append(ui.icon('spark', 40));
    const add = ui.el('span', '', 'tile-symbol outline'); add.append(ui.icon('plus', 36));
    find('#selections').replaceChildren(
      selectionTile(t('home.daily'), t('home.daily_short'), daily, () => window.RadioPlaylists.openDaily()),
      ...selections.map(item => selectionTile(item.name, window.RadioI18n.plural('selections.one', 'selections.other', item.tracks.length), mosaic(item.tracks), () => { opened = item.name; render(); find('#selection-open').scrollIntoView({block: 'nearest'}); })),
      selectionTile(t('selections.new'), '', add, create));
    const selection = selections.find(item => item.name === opened), box = find('#selection-open'); box.hidden = !selection;
    if (selection) {
      const head = ui.el('div', '', 'section-heading'), actions = ui.el('div', '', 'actions');
      const play = ui.el('button', t('favourites.play'), 'button'); play.type = 'button'; play.onclick = () => start(selection.tracks); play.disabled = !selection.tracks.some(track => track.metadata.preview_url);
      const remove = ui.el('button', t('selections.delete'), 'text-button'); remove.type = 'button'; remove.onclick = () => store.removeSelection(selection.name);
      actions.append(play, remove); head.append(ui.el('h3', selection.name), actions);
      const list = ui.el('ul', '', 'rows');
      list.append(...(selection.tracks.length ? selection.tracks.map(track => { const row = ui.row(track, {queue: selection.tracks}); row.lastElementChild.replaceWith(ui.more(track, {selection: selection.name, previewQueue: selection.tracks})); return row; }) : [ui.el('li', t('selections.empty'), 'empty')]));
      box.replaceChildren(head, list);
    }
    const favourites = store.stations(); let count = 0;
    document.querySelectorAll('[data-library-station]').forEach(node => { node.hidden = !favourites.includes(Number(node.dataset.libraryStation)); if (!node.hidden) count++; });
    find('#favourite-stations-empty').hidden = count > 0;
  }
  function start(tracks) { const first = tracks.find(track => track.metadata.preview_url); if (first) window.RadioPlayer.preview(first, window.RadioPlayer.previewUrl(first), tracks); }
  function create() {
    const dialog = ui.sheet(t('selections.new')), head = ui.el('div', '', 'sheet-head'); head.append(ui.el('h2', t('selections.new')), ui.closeButton(dialog));
    dialog.append(ui.el('div', '', 'grip'), head, window.TrackMenu.creator(name => { opened = name; store.addToSelection(name); dialog.close(); })); dialog.showModal();
  }
  async function plays() {
    const tracks = store.tracks().slice(0, 60); if (!tracks.length) return;
    try { last = (await ui.read('/api/discover/last', {tracks: tracks.map(item => item.track_id).sort().join(',')}, controller.signal)).items; render(); } catch (_) { /* Without the last play. */ }
  }
  find('#favourites-play').addEventListener('click', () => start(store.tracks()));
  const alerts = find('#favourite-alerts'); alerts.checked = store.alerts();
  alerts.addEventListener('change', async () => {
    await store.setAlerts(alerts.checked);
    if (alerts.checked && 'Notification' in window && Notification.permission === 'denied') find('#alerts-note').textContent = t('alerts.denied');
  });
  window.addEventListener('radio:favouriteschange', render); window.addEventListener('radio:filterschange', plays);
  render(); plays();
  return () => { controller.abort(); window.removeEventListener('radio:favouriteschange', render); window.removeEventListener('radio:filterschange', plays); };
};

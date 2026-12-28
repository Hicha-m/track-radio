// Every action on a song behind one « ⋯ » button.
window.TrackMenu = (() => {
  const ui = window.RadioUI, t = ui.t;
  function open(track, options = {}) {
    const dialog = ui.sheet(t('menu.more', {title: track.title}), 'track-menu');
    const head = ui.el('div', '', 'sheet-head'), copy = ui.el('div', '', 'song-copy');
    copy.append(ui.el('strong', track.title), ui.el('span', track.artist || t('ui.133df509234a')));
    head.append(ui.cover(track), copy, ui.closeButton(dialog));
    const list = ui.el('ul', '', 'menu-list');
    function item(icon, label, action, note = '') {
      const line = ui.el('li'), button = ui.el('button', '', 'menu-line'); button.type = 'button';
      const text = ui.el('span'); text.append(ui.el('b', label)); if (note) text.append(ui.el('small', note));
      button.append(ui.icon(icon), text);
      button.addEventListener('click', () => { dialog.close(); action(); });
      line.append(button); list.append(line);
    }
    const favourite = window.RadioFavourites.has(track);
    item('text', t('menu.sheet'), () => window.TrackCatalog.open(track, options));
    item('heart', t(favourite ? 'favourites.remove' : 'favourites.add', {title: track.title}), () => window.RadioFavourites.toggle(track));
    if (options.selection) item('x', t('selections.remove_track'), () => window.RadioFavourites.removeFromSelection(options.selection, track));
    else item('list', t('selections.add'), () => choose(track));
    item('play', t('youtube.full_song'), () => window.TrackCatalog.open(track, {...options, youtube: true}));
    const link = ui.el('li'), search = ui.el('a', '', 'menu-line'); search.href = window.TrackCatalog.searchUrl(track);
    const label = ui.el('span'); label.append(ui.el('b', t('menu.plays'))); search.append(ui.icon('clock'), label);
    search.addEventListener('click', () => dialog.close()); link.append(search); list.append(link);
    if (window.RadioAdmin.authenticated()) item('tag', t('menu.not_music'), () => hide(track, true), t('menu.not_music_note'));
    else item('eyeoff', t('ui.23114e119215'), () => hide(track, false), t('menu.hide_note'));
    dialog.append(ui.el('div', '', 'grip'), head, list); dialog.showModal();
  }
  function hide(track, global) { window.MusicFilters.hide(track, global).catch(error => ui.notify(error.message)); }
  function choose(track) {
    const dialog = ui.sheet(t('selections.add'));
    const head = ui.el('div', '', 'sheet-head'); head.append(ui.el('h2', t('selections.add')), ui.closeButton(dialog));
    const list = ui.el('ul', '', 'menu-list');
    for (const selection of window.RadioFavourites.selections()) {
      const line = ui.el('li'), button = ui.el('button', '', 'menu-line'), text = ui.el('span'); button.type = 'button';
      text.append(ui.el('b', selection.name), ui.el('small', window.RadioI18n.plural('selections.one', 'selections.other', selection.tracks.length)));
      button.append(ui.icon('list'), text);
      button.addEventListener('click', () => { window.RadioFavourites.addToSelection(selection.name, track); dialog.close(); });
      line.append(button); list.append(line);
    }
    dialog.append(ui.el('div', '', 'grip'), head, list, creator(name => { window.RadioFavourites.addToSelection(name, track); dialog.close(); }));
    dialog.showModal();
  }
  function creator(done) {
    const form = ui.el('form', '', 'inline-form'), label = ui.el('label', t('selections.name')), input = ui.el('input'); input.required = true; input.maxLength = 80;
    const create = ui.el('button', t('selections.create'), 'button primary'); create.type = 'submit'; label.append(input); form.append(label, create);
    form.addEventListener('submit', event => { event.preventDefault(); if (input.value.trim()) done(input.value.trim()); });
    return form;
  }
  return {open, creator};
})();

// Small shared pieces: icons, song rows, sheets. Text always goes through textContent.
window.RadioUI = (() => {
  const t = (key, params) => window.RadioI18n.t(key, params);
  const version = document.body.dataset.assetVersion;
  function el(tag, text = '', className = '') {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function icon(name, size = 22) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'icon'); svg.setAttribute('width', size); svg.setAttribute('height', size); svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `/static/icons.svg?v=${version}#${name}`);
    svg.append(use); return svg;
  }
  function iconButton(name, label, action) {
    const button = el('button', '', 'icon-button'); button.type = 'button';
    button.setAttribute('aria-label', label); button.append(icon(name)); button.addEventListener('click', action);
    return button;
  }
  // The same title always keeps the same colour when it has no artwork.
  function shade(text) { let sum = 0; for (const character of text) sum = (sum * 31 + character.codePointAt(0)) >>> 0; return sum % 8; }
  function cover(track, className = '') {
    const art = el('span', '', `song-cover shade-${shade(track.title || '')} ${className}`); art.setAttribute('aria-hidden', 'true');
    art.append(el('b', (track.title || '♫').trim().slice(0, 1).toUpperCase()));
    if (track.metadata?.cover_url) {
      const image = el('img'); image.alt = ''; image.loading = 'lazy'; image.referrerPolicy = 'no-referrer';
      image.onerror = () => image.remove(); image.src = track.metadata.cover_url; art.append(image);
    }
    return art;
  }
  function playable(track, queue = [], className = '') {
    const wrap = el('span', '', `cover-play ${className}`);
    wrap.append(cover(track));
    const controls = window.TrackCatalog.playButton(track, null, false, queue);
    wrap.append(controls);
    if (controls.firstElementChild.disabled) wrap.classList.add('no-preview');
    return wrap;
  }
  function more(track, options) {
    return iconButton('more', t('menu.more', {title: track.title}), () => window.TrackMenu.open(track, options));
  }
  function row(track, {rank = null, badge = null, note = '', queue = [], extra = null} = {}) {
    const line = el('li', '', 'song-row');
    if (rank !== null) {
      const place = el('span', String(rank), 'song-rank'); if (badge) place.append(badge); line.append(place);
    }
    const open = el('button', '', 'song-copy'); open.type = 'button';
    open.append(el('strong', track.title), el('span', track.artist || t('ui.133df509234a')));
    if (note) open.append(el('small', note));
    open.addEventListener('click', () => window.TrackCatalog.open(track, {previewQueue: queue}));
    line.append(playable(track, queue), open);
    if (extra) line.append(extra);
    line.append(window.RadioFavourites.button(track), more(track, {previewQueue: queue}));
    return line;
  }
  function tile(track, {note = '', queue = []} = {}) {
    const line = el('li', '', 'tile'); line.append(playable(track, queue, 'large'));
    if (note) line.append(note);
    const open = el('button', '', 'song-copy'); open.type = 'button';
    open.append(el('strong', track.title), el('span', track.artist || t('ui.133df509234a')));
    open.addEventListener('click', () => window.TrackCatalog.open(track, {previewQueue: queue}));
    line.append(open); return line;
  }
  function badge(rank, previous, kept) {
    const places = previous ? previous - rank : 0;
    // Outside the ranks kept for the previous period, the song may only have been lower.
    const [text, kind, label] = previous
      ? places > 0 ? [`▲ ${places}`, 'up', t('chart.up', {count: places})]
        : places < 0 ? [`▼ ${-places}`, 'down', t('chart.down', {count: -places})] : ['=', 'same', t('chart.same')]
      : kept ? ['▲', 'up', t('chart.entered')] : [t('chart.new'), 'new', t('chart.new_long')];
    const node = el('span', text, `movement ${kind}`); node.title = label; node.setAttribute('aria-label', label); node.setAttribute('role', 'img');
    return node;
  }
  function sheet(label, className = '') {
    const dialog = el('dialog', '', `sheet ${className}`); dialog.setAttribute('aria-label', label);
    dialog.addEventListener('close', () => dialog.remove());
    window.RadioDialogs.dismissOutside(dialog); document.body.append(dialog);
    return dialog;
  }
  function closeButton(dialog) { return iconButton('x', t('ui.711e5f2e198d'), () => dialog.close()); }
  function bars(items, label, value) {
    const list = el('ul', '', 'hbars'), max = Math.max(1, ...items.map(value));
    for (const item of items) {
      const line = el('li'), head = el('span', '', 'hbar-head'), track = el('span', '', 'hbar'), fill = el('span');
      head.append(el('span', label(item)), el('b', number(value(item)))); fill.style.width = `${100 * value(item) / max}%`;
      track.append(fill); line.append(head, track); list.append(line);
    }
    return list;
  }
  const number = value => Number(value).toLocaleString(window.RadioI18n.locale);
  function when(value) {
    const date = new Date(value), now = new Date();
    const time = date.toLocaleTimeString(window.RadioI18n.locale, {hour: '2-digit', minute: '2-digit'});
    const days = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()) - new Date(date.getFullYear(), date.getMonth(), date.getDate())) / 86400000);
    if (days === 0) return t('time.today', {time});
    if (days === 1) return t('time.yesterday', {time});
    return t('time.date', {date: date.toLocaleDateString(window.RadioI18n.locale, {day: 'numeric', month: 'long'}), time});
  }
  // Exclusions first, then the request: a hidden title is never counted.
  async function read(path, params = {}, signal) {
    const query = window.MusicFilters.apply(new URLSearchParams(params));
    const response = await window.MusicFilters.fetch(`${path}?${query}`, {signal});
    if (!response.ok) throw new Error(t('app.unavailable'));
    return response.json();
  }
  function notify(text) {
    const notice = document.querySelector('#navigation-status'); notice.textContent = text; notice.hidden = false;
    clearTimeout(notify.timer); notify.timer = setTimeout(() => { notice.hidden = true; }, 5000);
  }
  return {t, el, icon, iconButton, cover, playable, row, tile, badge, more, sheet, closeButton, bars, number, when, read, notify};
})();

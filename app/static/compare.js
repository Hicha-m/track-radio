window.RadioPages = window.RadioPages || {};
window.RadioPages.compare = () => {
  const ui = window.RadioUI, t = ui.t, form = document.querySelector('#compare-form'), status = document.querySelector('#compare-status'), result = document.querySelector('#compare-result');
  const {a, b} = form.elements, params = new URLSearchParams(location.search);
  let controller = new AbortController();
  if (!a || !a.options.length) return () => {};
  if (params.get('a')) a.value = params.get('a');
  if (params.get('b')) b.value = params.get('b');
  if (a.selectedIndex < 0) a.selectedIndex = 0;
  if (b.selectedIndex < 0 || a.value === b.value) b.selectedIndex = a.selectedIndex === 0 ? Math.min(1, b.options.length - 1) : 0;
  const name = select => select.selectedOptions[0].textContent;
  function own(items, station) {
    const section = ui.el('section', '', 'page-section'), list = ui.el('ul', '', 'rows');
    list.append(...(items.length ? items.map(track => ui.row(track, {queue: items, note: window.RadioI18n.plural('airplay.one', 'airplay.other', track.plays)})) : [ui.el('li', t('compare.none'), 'empty')]));
    section.append(ui.el('h2', t('compare.only', {station})), list); return section;
  }
  function render(data) {
    const only = [data.total_a - data.shared, data.total_b - data.shared];
    const headline = ui.el('h2', window.RadioI18n.plural('compare.shared_one', 'compare.shared_other', data.shared), 'compare-headline');
    const band = ui.el('div', '', 'overlap-band'); band.setAttribute('role', 'img');
    band.setAttribute('aria-label', t('compare.summary', {a: name(a), b: name(b), only_a: only[0], shared: data.shared, only_b: only[1]}));
    [[only[0], 'side-a'], [data.shared, 'side-both'], [only[1], 'side-b']].forEach(([value, side]) => { const part = ui.el('span', '', side); part.style.flexGrow = value; band.append(part); });
    const legend = ui.el('ul', '', 'overlap-legend');
    [[only[0], name(a), 'side-a'], [data.shared, t('compare.common'), 'side-both'], [only[1], name(b), 'side-b']].forEach(([value, label, side]) => { const line = ui.el('li', '', side); line.append(ui.el('b', ui.number(value)), ui.el('span', label)); legend.append(line); });
    const common = ui.el('section', '', 'page-section'), list = ui.el('ul', '', 'rows');
    list.append(...(data.common.length ? data.common.map(track => ui.row(track, {queue: data.common, note: `${name(a)} ${track.plays_a}, ${name(b)} ${track.plays_b}`})) : [ui.el('li', t('compare.none'), 'empty')]));
    common.append(ui.el('h2', t('compare.common_title')), list);
    const columns = ui.el('div', '', 'split'); columns.append(own(data.only_a, name(a)), own(data.only_b, name(b)));
    result.replaceChildren(headline, band, legend, common, columns);
  }
  async function load() {
    controller.abort(); controller = new AbortController(); const {signal} = controller;
    if (a.value === b.value) { result.replaceChildren(); status.textContent = t('compare.different'); return; }
    history.replaceState(null, '', `/comparer?a=${a.value}&b=${b.value}`);
    status.textContent = t('compare.period');
    try { const data = await ui.read('/api/discover/compare', {station_a: a.value, station_b: b.value}, signal); if (!signal.aborted) render(data); }
    catch (error) { if (error.name !== 'AbortError') status.textContent = error.message; }
  }
  form.addEventListener('submit', event => event.preventDefault());
  form.addEventListener('change', load);
  document.querySelector('#compare-swap').addEventListener('click', () => { [a.value, b.value] = [b.value, a.value]; load(); });
  window.addEventListener('radio:filterschange', load); load();
  return () => { controller.abort(); window.removeEventListener('radio:filterschange', load); };
};

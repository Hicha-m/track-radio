// « Musique ou pas ? »: one tap per title, and every decision can be reversed.
window.RadioMusicReview = {mount(root) {
  const ui = window.RadioUI, t = ui.t, list = root.querySelector('#music-review-list'), status = root.querySelector('#music-review-status');
  const previous = root.querySelector('[data-review-previous]'), next = root.querySelector('[data-review-next]');
  let state = 'review', page = 1, ticket = 0;
  async function load() {
    const current = ++ticket;
    try {
      const data = await window.RadioAdmin.request(`/api/admin/music?state=${state}&page=${page}`);
      if (current !== ticket || !root.isConnected) return;
      if (!data.items.length && page > 1) { page--; load(); return; }
      list.replaceChildren(...data.items.map(line)); previous.disabled = page <= 1; next.disabled = !data.has_more;
      root.querySelector('[data-review-page]').textContent = t('ui.dfeb8707a5c4', {p0: page});
      status.textContent = data.total ? window.RadioI18n.plural('review.count_one', 'review.count_other', data.total) : t('review.empty');
    } catch (error) { if (current === ticket) status.textContent = error.message; }
  }
  function line(item) {
    const row = ui.el('li', '', 'review-row'), copy = ui.el('div', '', 'song-copy'), actions = ui.el('div', '', 'actions');
    copy.append(ui.el('strong', item.title), ui.el('span', item.artist || t('ui.133df509234a')), ui.el('small', [item.station, ui.when(item.last_seen_at)].filter(Boolean).join(', ')));
    if (state === 'decided') copy.append(ui.el('span', t(item.kind === 'music' ? 'review.is_music' : 'review.not_music'), 'tag'));
    for (const music of [true, false]) {
      const button = ui.el('button', t(music ? 'review.is_music' : 'review.not_music'), `button ${state === 'review' && music ? 'primary' : ''}`); button.type = 'button';
      button.onclick = async () => {
        actions.querySelectorAll('button').forEach(node => { node.disabled = true; });
        try { await window.RadioAdmin.request(`/api/admin/music/${item.id}`, {music}); await window.MusicFilters.refresh(); await load(); }
        catch (error) { status.textContent = error.message; actions.querySelectorAll('button').forEach(node => { node.disabled = false; }); }
      };
      actions.append(button);
    }
    row.append(copy, actions); return row;
  }
  root.querySelectorAll('[data-review-state]').forEach(button => button.addEventListener('click', () => {
    state = button.dataset.reviewState; page = 1;
    root.querySelectorAll('[data-review-state]').forEach(node => node.setAttribute('aria-pressed', String(node === button))); load();
  }));
  previous.addEventListener('click', () => { page--; load(); }); next.addEventListener('click', () => { page++; load(); });
  load();
}};

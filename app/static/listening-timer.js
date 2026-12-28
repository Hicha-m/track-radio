// Sleep timer and radio alarm: both need this tab to stay open.
(() => {
  const ui = window.RadioUI, t = ui.t, storage = 'radio-alarm-v1';
  let sleepAt = null, alarm = null, rang = '';
  try { const saved = JSON.parse(localStorage.getItem(storage) || 'null'); if (saved && /^\d{2}:\d{2}$/.test(saved.time) && /^https?:\/\//.test(saved.station?.url)) alarm = saved; } catch (_) { /* No alarm. */ }
  const label = (selector, text) => document.querySelectorAll(selector).forEach(node => { node.textContent = text; });
  function show() {
    label('[data-sleep-label]', sleepAt ? t('sleep.left', {count: Math.max(1, Math.ceil((sleepAt - Date.now()) / 60000))}) : t('sleep.title'));
    label('[data-alarm-label]', alarm ? t('alarm.at', {time: alarm.time}) : t('alarm.title'));
  }
  function tick() {
    if (sleepAt && Date.now() >= sleepAt) { sleepAt = null; window.RadioPlayer.pause(); }
    if (alarm) {
      const now = new Date(), time = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`, stamp = `${now.toDateString()} ${time}`;
      if (time === alarm.time && rang !== stamp) { rang = stamp; window.RadioPlayer.listen(alarm.station); }
    }
    show();
  }
  function head(dialog, title) { const node = ui.el('div', '', 'sheet-head'); node.append(ui.el('h2', title), ui.closeButton(dialog)); return node; }
  function openSleep() {
    const dialog = ui.sheet(t('sleep.title')), list = ui.el('div', '', 'chips');
    for (const minutes of [15, 30, 45, 60, 90]) {
      const button = ui.el('button', t('sleep.minutes', {count: minutes}), 'chip'); button.type = 'button';
      button.onclick = () => { sleepAt = Date.now() + minutes * 60000; show(); dialog.close(); }; list.append(button);
    }
    dialog.append(ui.el('div', '', 'grip'), head(dialog, t('sleep.title')), ui.el('p', t('sleep.note'), 'hint'), list);
    if (sleepAt) { const off = ui.el('button', t('sleep.off'), 'button'); off.type = 'button'; off.onclick = () => { sleepAt = null; show(); dialog.close(); }; dialog.append(off); }
    dialog.showModal();
  }
  function openAlarm() {
    const dialog = ui.sheet(t('alarm.title')), form = ui.el('form', '', 'inline-form'), station = window.RadioPlayer.station() || alarm?.station;
    dialog.append(ui.el('div', '', 'grip'), head(dialog, t('alarm.title')), ui.el('p', t('alarm.note'), 'hint'));
    if (!station) dialog.append(ui.el('p', t('alarm.choose')));
    else {
      const time = ui.el('label', t('alarm.time', {station: station.name})), input = ui.el('input'); input.type = 'time'; input.required = true; input.value = alarm?.time || '07:00'; time.append(input);
      const save = ui.el('button', t('alarm.save'), 'button primary'); save.type = 'submit'; form.append(time, save); dialog.append(form);
      form.onsubmit = event => { event.preventDefault(); alarm = {time: input.value, station: {id: station.id, url: station.url, name: station.name}}; rang = ''; keep(); dialog.close(); };
    }
    if (alarm) { const off = ui.el('button', t('alarm.off'), 'button'); off.type = 'button'; off.onclick = () => { alarm = null; keep(); dialog.close(); }; dialog.append(off); }
    dialog.showModal();
  }
  function keep() { try { if (alarm) localStorage.setItem(storage, JSON.stringify(alarm)); else localStorage.removeItem(storage); } catch (_) { /* This visit only. */ } show(); }
  document.addEventListener('click', event => {
    if (event.target.closest('[data-open-sleep]')) openSleep();
    else if (event.target.closest('[data-open-alarm]')) openAlarm();
    else if (event.target.closest('[data-open-current]')) { const track = window.RadioPlayer.current(); if (track) { document.querySelector('#now-playing-mode').close(); window.TrackCatalog.open(track); } else ui.notify(t('stations.unavailable')); }
  });
  window.setInterval(tick, 5000); show();
})();

// Installation as an application: offline page and « Install » button in the settings.
(() => {
  const button = document.querySelector('#install-app');
  let invitation = null;
  navigator.serviceWorker?.register('/service-worker.js').catch(() => { /* The site works without it. */ });
  window.addEventListener('beforeinstallprompt', event => { invitation = event; button.hidden = false; });
  window.addEventListener('appinstalled', () => { invitation = null; button.hidden = true; });
  button.addEventListener('click', async () => {
    const asked = invitation;
    if (!asked) return;
    // An invitation can only be shown once: the browser sends another one if refused.
    invitation = null; button.hidden = true;
    await asked.prompt();
  });
})();

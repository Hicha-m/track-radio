const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');
const source = readFileSync('app/static/filters.js', 'utf8');

function create({authenticated = false, stored = [], request, fetch: fetchImpl, session} = {}) {
  const storage = {'radio-hidden-tracks-v1': JSON.stringify(stored)};
  const events = [];
  const listeners = {};
  let clears = 0;
  const window = {
    RadioI18n: {t: (key, params = {}) => JSON.parse(readFileSync("app/locales/fr.json", "utf8"))[key]?.replace(/\{(\w+)\}/g, (match, name) => String(params[name] ?? match)) || key},
    RadioAdmin: {authenticated: () => authenticated, request},
    RadioCache: {clear: () => clears++},
    addEventListener: (name, callback) => { listeners[name] = callback; },
    dispatchEvent: event => { events.push(event.type); listeners[event.type]?.(event); },
    setInterval: () => {},
  };
  runInNewContext(source, {
    window, document: {querySelectorAll: () => [], addEventListener: () => {}},
    localStorage: {getItem: key => storage[key], setItem: (key, value) => { storage[key] = value; }},
    URLSearchParams, DOMException, Event,
    ...(session ? {sessionStorage: {getItem: key => session[key] ?? null, setItem: (key, value) => { session[key] = value; }}} : {}),
    fetch: fetchImpl || (async () => ({ok: true, json: async () => ({revision: 'initial'})})),
  });
  return {filters: window.MusicFilters, storage, events, clears: () => clears,
    setAdmin: value => { authenticated = value; window.dispatchEvent(new Event('radio:adminchange')); }};
}
const track = {artist: 'Artist', title: 'Song'};

test('personal hiding is isolated between browsers and survives admin use', async () => {
  const one = create(); const two = create();
  await one.filters.hide(track);
  assert.equal(one.filters.apply(new URLSearchParams()).get('exclusions'), JSON.stringify([track]));
  assert.equal(two.filters.apply(new URLSearchParams()).get('exclusions'), null);
  const before = JSON.stringify([track]);
  const admin = create({authenticated: true, stored: [track], request: async () => ({revision: 'new'})});
  await admin.filters.hide({title: 'Global'});
  assert.equal(admin.storage['radio-hidden-tracks-v1'], before);
  assert.ok(admin.events.includes('radio:globalfilterschange'));
});

test('admin hiding waits for server and failures never become personal exclusions', async () => {
  let complete;
  const admin = create({authenticated: true, request: () => new Promise(resolve => { complete = resolve; })});
  let finished = false;
  const saving = admin.filters.hide(track).then(() => { finished = true; });
  assert.equal(finished, false);
  assert.equal(admin.events.length, 0);
  complete({revision: 'saved'}); await saving;
  assert.equal(finished, true);
  assert.equal(admin.storage['radio-hidden-tracks-v1'], '[]');
  const expired = create({request: async () => { throw new Error('Session expirée'); }});
  await assert.rejects(expired.filters.hide(track, true), /Session expirée/);
  assert.equal(expired.storage['radio-hidden-tracks-v1'], '[]');
  assert.equal(expired.events.length, 0);
});

test('global revision invalidates caches and rejects responses already in flight', async () => {
  let body;
  const browser = create({authenticated: true, request: async () => ({revision: 'updated'}), fetch: async url => ({
    ok: true, json: () => url.includes('/revision') ? Promise.resolve({revision: 'initial'}) : new Promise(resolve => { body = resolve; }),
  })});
  await browser.filters.refresh();
  const oldKey = browser.filters.key();
  const response = await browser.filters.fetch('/api/explore');
  const reading = response.json();
  await browser.filters.hide(track);
  body({items: [track]});
  await assert.rejects(reading, {name: 'AbortError'});
  assert.notEqual(browser.filters.key(), oldKey);
  assert.equal(browser.clears(), 2);
});

test('a revision check started before a mutation cannot restore the old revision', async () => {
  let finish;
  const browser = create({authenticated: true, request: async () => ({revision: 'new'}), fetch: async () => ({
    ok: true, json: () => new Promise(resolve => { finish = resolve; }),
  })});
  const checking = browser.filters.refresh();
  await Promise.resolve();
  await browser.filters.hide(track);
  const key = browser.filters.key();
  finish({revision: 'old'}); await checking;
  assert.equal(browser.filters.key(), key);
});

test('admin applies the same personal query and promotes a snapshot without removing preferences', async () => {
  const calls = [];
  const stored = [track, {artist: 'SKYROCK', title: '100% Francais'}];
  const browser = create({authenticated: true, stored, request: async (url, body) => {
    calls.push({url, body}); return {revision: 'promoted'};
  }});
  const params = browser.filters.apply(new URLSearchParams());
  assert.deepEqual(JSON.parse(params.get('exclusions')), stored);
  await browser.filters.promotePersonal();
  assert.equal(calls[0].url, '/api/admin/exclusions/bulk');
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].body)), {items: stored});
  assert.deepEqual(JSON.parse(browser.storage['radio-hidden-tracks-v1']), stored);
  assert.ok(browser.events.includes('radio:globalfilterschange'));
  const visitor = create({stored});
  await assert.rejects(visitor.filters.promotePersonal(), /administrateur requise/);
});


test('only authentication transitions invalidate filters, preserving in-flight catalogue reads', () => {
  const browser = create({stored: [track]});
  browser.setAdmin(false);
  assert.equal(browser.clears(), 0);
  browser.setAdmin(true);
  assert.equal(browser.clears(), 1);
  browser.setAdmin(true);
  assert.equal(browser.clears(), 1);
  browser.setAdmin(false);
  assert.equal(browser.clears(), 2);
  assert.deepEqual(JSON.parse(browser.filters.apply(new URLSearchParams()).get('exclusions')), [track]);
});

test('fresh server-filtered reads do not wait for revision; caches wait until it is known', async () => {
  let finish;
  const browser = create({fetch: async url => ({ok: true,
    json: () => url.includes('/revision') ? new Promise(resolve => { finish = resolve; }) : Promise.resolve({items: []}),
  })});
  const checking = browser.filters.refresh();
  await Promise.resolve();
  assert.equal(browser.filters.ready(), false);
  const response = await browser.filters.live('/api/stations/now-playing');
  assert.deepEqual(await response.json(), {items: []});
  finish({revision: 'first'}); await checking;
  assert.equal(browser.filters.ready(), true);
  assert.equal(browser.clears(), 1);
  assert.ok(!browser.events.includes('radio:filterschange'));
});

test('a reload reuses the tab revision and invalidates caches only when it changed', async () => {
  const known = 'a'.repeat(64);
  const unchanged = {'radio-blacklist-revision-v1': known};
  const same = create({session: unchanged, fetch: async () => ({ok: true, json: async () => ({revision: known})})});
  // Cached results can be shown at once, before the check answers.
  assert.equal(same.filters.ready(), true);
  await same.filters.refresh();
  assert.equal(same.clears(), 0);
  assert.ok(!same.events.includes('radio:filterschange'));
  const updated = 'b'.repeat(64);
  const moved = {'radio-blacklist-revision-v1': known};
  const changed = create({session: moved, fetch: async () => ({ok: true, json: async () => ({revision: updated})})});
  await changed.filters.refresh();
  assert.equal(changed.clears(), 1);
  assert.ok(changed.events.includes('radio:filterschange'));
  assert.equal(moved['radio-blacklist-revision-v1'], updated);
  const invalid = create({session: {'radio-blacklist-revision-v1': '<script>'}});
  assert.equal(invalid.filters.ready(), false);
});

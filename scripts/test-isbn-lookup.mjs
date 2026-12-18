import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../assets/js/app.js', import.meta.url), 'utf8');
const code = app.slice(app.indexOf('    const isbnLookupBtn ='), app.indexOf('    // --- Date Added (`created`) helpers ---'));
const ISBN = '9780804429573';

function field(value = '') {
  const listeners = new Map();
  return {
    value, hidden: false, disabled: false, textContent: '',
    addEventListener(name, callback) { listeners.set(name, callback); },
    dispatch(name, event = {}) { return listeners.get(name)?.(event); },
    setAttribute() {}, removeAttribute() {}, setCustomValidity() {}, focus() {}
  };
}

function response(status, metadata = {}) {
  return { status, ok: status === 200, json: async () => ({ provider: 'Goodreads', metadata }) };
}

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

function editor(fetch) {
  const nodes = new Map();
  const timers = new Map();
  let nextTimer = 0;
  const state = {
    AbortController, fetch,
    document: { getElementById(id) { if (!nodes.has(id)) nodes.set(id, field()); return nodes.get(id); } },
    books: [], viewOnly: false, pendingCoverBlob: null, pendingCoverColor: '',
    manualCoverLoading: false, coverEditVersion: 0,
    invalidPublicationDate: () => false,
    resetCoverUploadState() { state.coverEditVersion++; state.pendingCoverBlob = null; },
    syncCoverColorUI(value) { state.coverColorInput.value = value; },
    setTimeout(callback) { const id = ++nextTimer; timers.set(id, callback); return id; },
    clearTimeout(id) { timers.delete(id); },
  };
  for (const name of ['inputId', 'inputTitle', 'inputAuthor', 'inputYear', 'inputFirstPublished',
    'inputPages', 'inputSummary', 'inputIsbn', 'inputCover', 'coverColorInput']) state[name] = field();
  const api = vm.runInNewContext(code + '\n({ lookupBookIsbn, canonicalIsbn, resetIsbnLookup })', state);
  state.inputIsbn.value = ISBN;
  return { state, api, timers, button: nodes.get('book-isbn-lookup'), status: nodes.get('book-isbn-status') };
}

test('ISBN checksums and ISBN-10 equivalents match the server representation', () => {
  const { api } = editor();
  assert.equal(api.canonicalIsbn('0-8044-2957-x'), ISBN);
  assert.equal(api.canonicalIsbn('978 0 8044 2957 3'), ISBN);
  assert.equal(api.canonicalIsbn('9780804429574'), '');
  assert.equal(api.canonicalIsbn('9780bad4429573'), '');
  assert.equal(api.canonicalIsbn('9798892426374'), '9798892426374');
});

test('default lookup fills available fields while preserving manual values', async () => {
  const requests = [];
  const { state, api, status } = editor(async url => {
    requests.push(url);
    return response(200, { title: 'Provider title', author: 'An Author', pages: 123 });
  });
  state.inputTitle.value = 'Manual title';
  await api.lookupBookIsbn();
  assert.deepEqual(requests, ['api/isbn?isbn=' + ISBN]);
  assert.equal(state.inputTitle.value, 'Manual title');
  assert.equal(state.inputAuthor.value, 'An Author');
  assert.equal(state.inputYear.value, '');
  assert.match(status.textContent, /Found in Goodreads/);
});

test('duplicate equivalents and invalid ISBNs never reach the provider', async () => {
  const { state, api, status } = editor(() => { throw new Error('Unexpected request'); });
  state.books = [{ id: 'existing', isbn: '0-8044-2957-X', title: 'Duplicate' }];
  await api.lookupBookIsbn();
  assert.match(status.textContent, /already in your library/);
  state.inputIsbn.value = '9780804429574';
  await api.lookupBookIsbn();
  assert.match(status.textContent, /valid ISBN/);
});

test('manual edits made during a pending request survive metadata population', async () => {
  const result = deferred();
  const { state, api } = editor(() => result.promise);
  const pending = api.lookupBookIsbn();
  state.inputTitle.value = 'Typed while loading';
  result.resolve(response(200, { title: 'Provider title', author: 'An Author' }));
  await pending;
  assert.equal(state.inputTitle.value, 'Typed while loading');
  assert.equal(state.inputAuthor.value, 'An Author');
});

test('changing ISBN clears untouched metadata and preserves manual edits', async () => {
  const { state, api } = editor(async () => response(200, { title: 'Provider title', author: 'An Author' }));
  await api.lookupBookIsbn();
  state.inputTitle.value = 'My revised title';
  state.inputIsbn.value = '9780140328721';
  state.inputIsbn.dispatch('input');
  assert.equal(state.inputTitle.value, 'My revised title');
  assert.equal(state.inputAuthor.value, '');
});

test('closing and reopening the form discards a late response', async () => {
  const old = deferred();
  let count = 0;
  const { state, api } = editor(() => ++count === 1 ? old.promise : Promise.resolve(response(200, { title: 'New title' })));
  const pending = api.lookupBookIsbn();
  api.resetIsbnLookup();
  state.inputIsbn.value = '9780140328721';
  await api.lookupBookIsbn();
  old.resolve(response(200, { title: 'Stale title', author: 'Stale author' }));
  await pending;
  assert.equal(state.inputTitle.value, 'New title');
  assert.equal(state.inputAuthor.value, '');
});

test('missing and unavailable providers allow retry and manual entry', async () => {
  for (const statusCode of [404, 502]) {
    const { api, status, button } = editor(async () => response(statusCode));
    await api.lookupBookIsbn();
    assert.match(status.textContent, statusCode === 404 ? /No matching edition/ : /unavailable/);
    assert.equal(button.disabled, false);
  }
});

test('timeout aborts the request and releases the lookup button', async () => {
  const { api, timers, status, button } = editor((url, { signal }) => new Promise((resolve, reject) => {
    signal.addEventListener('abort', () => reject(new Error('Aborted')));
  }));
  const pending = api.lookupBookIsbn();
  [...timers.values()][0]();
  await pending;
  assert.equal(button.disabled, false);
  assert.match(status.textContent, /unavailable/);
  assert.equal(timers.size, 0);
});

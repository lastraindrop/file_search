import assert from 'node:assert/strict';
import { setTimeout as delay } from 'node:timers/promises';

const legacy = new Map([['fctx_api_token', 'old']]);
const session = new Map();
globalThis.localStorage = { removeItem: key => legacy.delete(key) };
globalThis.sessionStorage = {
    getItem: key => session.get(key),
    setItem: (key, value) => session.set(key, value),
    removeItem: key => session.delete(key),
};
let prompts = 0;
globalThis.window = {
    location: {protocol: 'https:', host: 'localhost'},
    prompt: () => { prompts++; return null; },
};
globalThis.document = { querySelector: () => null };
const { _fetch, setApiToken } = await import('../static/js/api.js');
const { buildWsUrl } = await import('../static/js/state.js');
assert.equal(legacy.size, 0);
globalThis.fetch = async () => new Response('unauthorized', {status: 401});
for (let i = 0; i < 2; i++) {
    await assert.rejects(_fetch('/test'), /unauthorized/);
    await delay(80);
}
assert.equal(prompts, 1);
assert.ok(setApiToken(' session-token '));
assert.equal(new URL(buildWsUrl('/ws/search')).searchParams.get('token'), 'session-token');
globalThis.fetch = async (_, options) => {
    assert.equal(options.headers['X-API-Token'], 'session-token');
    return new Response('ok');
};
await _fetch('/test');
assert.ok(setApiToken(''));
assert.equal(session.size, 0);

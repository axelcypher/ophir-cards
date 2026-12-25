// Sending what was changed without a connection. Until the server has it, the queue in the browser
// is the only place these changes exist in, so nothing may leave it that was not saved.
import assert from 'node:assert/strict';
import { describe, test } from 'node:test';
import { loadScripts } from './scripts.mjs';

const ANSWERS = {
  saved: [200, '{"quantity":1}'],
  gone: [400, '{"error":"Diese Karte gibt es nicht mehr"}'],
  signedOut: [401, '{"error":"authentication required"}'],
  badGateway: [502, '<html><body><h1>502 Bad Gateway</h1></body></html>'],
};
const change = (card, userId = 7) => ({ userId, payload: { variant_id: card, delta: 1 } });

// Account 7 sends the queue to a server that gives the listed answers one after the other, then
// none at all. The queue is an array here; the browser's own database is part of the smoke test.
async function send(changes, ...answers) {
  const queue = changes.map((item, index) => ({ id: index + 1, ...item })), sent = [], said = [];
  const fetch = async (url, options) => {
    if (!answers.length) throw new TypeError('Failed to fetch');
    const [status, body] = ANSWERS[answers.shift()];
    sent.push(JSON.parse(options.body).variant_id);
    return { status, ok: status < 400, headers: { get: () => null }, json: async () => JSON.parse(body) };
  };
  const page = loadScripts(['js/core.js', 'js/offline.js'], { fetch });
  Object.assign(page.context, {
    listOfflineMutations: async () => [...queue], removeOfflineMutation: async id => { queue.splice(queue.findIndex(item => item.id === id), 1); },
    toast: message => said.push(message), refreshCurrentView: async () => {}, updateOfflineIndicator: async () => {},
  });
  page.run('state.boot={user:{id:7}}');
  await page.run('syncOfflineQueue()');
  return { sent, said, kept: queue.map(item => item.payload.variant_id) };
}

describe('changes made without a connection', () => {
  test('leave the queue as the server saves them', async () => {
    assert.deepEqual(await send([change('a'), change('b')], 'saved', 'saved'), { sent: ['a', 'b'], said: ['Offline-Änderungen synchronisiert'], kept: [] });
  });

  test('stay, from the first one that did not get through, when the connection is lost again', async () => {
    assert.deepEqual(await send([change('a'), change('b'), change('c')], 'saved'), { sent: ['a'], said: [], kept: ['b', 'c'] });
  });

  test('stay when the session has ended meanwhile', async () => {
    assert.deepEqual(await send([change('a'), change('b')], 'signedOut'), { sent: ['a'], said: [], kept: ['a', 'b'] });
  });

  test('of another account on this device are neither sent nor dropped', async () => {
    assert.deepEqual(await send([change('theirs', 9), change('a')], 'saved', 'saved'), { sent: ['a'], said: ['Offline-Änderungen synchronisiert'], kept: ['theirs'] });
  });

  test('one the server refuses is named and does not hold up the others', async () => {
    assert.deepEqual(await send([change('a'), change('b')], 'gone', 'saved'), {
      sent: ['a', 'b'], said: ['Offline-Änderung verworfen: Diese Karte gibt es nicht mehr', 'Offline-Änderungen synchronisiert'], kept: [],
    });
  });

  test('stay when a proxy answers for a server that is restarting', { todo: 'BUG OC-8: a 502 from the proxy counts as a refusal, so every queued change is thrown away' }, async () => {
    assert.deepEqual((await send([change('a'), change('b')], 'badGateway', 'badGateway')).kept, ['a', 'b']);
  });
});

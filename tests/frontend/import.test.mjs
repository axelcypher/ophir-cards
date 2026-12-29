// Reading a backup file in the import dialog: what the page passes on is all the server can restore.
import assert from 'node:assert/strict';
import { describe, test } from 'node:test';
import { loadScripts } from './scripts.mjs';

const card = { variant_id: 'vcard-1', quantity: 2 };
const BACKUP = {
  format_version: 2, collection: [card],
  decks: [{ name: 'Feuer', cards: [card] }], watchlists: [{ name: 'Merkliste', is_default: 1, entries: [card] }],
  trade_sheets: [{ name: 'Mai', kind: 'WTS', cards: [card] }], deals: [{ partner: 'alice', status: 'done', cards: [{ side: 'give', ...card }] }],
};

// Chooses the files one after the other and presses "Prüfen": what the dialog says, what is sent.
async function check(...files) {
  return checkWith([], ...files);
}

async function checkWith(rows, ...files) {
  const nodes = new Map(), sent = [], said = [];
  const node = () => ({ innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} } });
  const document = { querySelector: selector => nodes.get(selector) ?? nodes.set(selector, node()).get(selector), querySelectorAll: () => [], addEventListener() {} };
  const fetch = async (url, options) => { sent.push({ url, body: JSON.parse(options.body) }); return { status: 200, ok: true, headers: { get: () => null }, json: async () => rows }; };
  const page = loadScripts(['js/core.js', 'js/import.js'], { document, fetch });
  Object.assign(page.context, { toast: message => said.push(message), files: files.map(content => ({ name: 'backup.json', text: async () => (typeof content === 'string' ? content : JSON.stringify(content)) })) });
  await page.run(`(async()=>{importMode='json';for(const file of files)await handleImportJsonFile(file);await previewImport()})()`);
  return { sent, said, label: nodes.get('#import-json-filename').textContent, preview: nodes.get('#import-preview')?.innerHTML };
}

describe('a backup file', () => {
  test('is passed on with its decks, watchlists, sheets and deals', async () => {
    const { sent, label } = await check(BACKUP);
    assert.equal(label, 'backup.json · 1 Einträge · 1 Decks · 1 Watchlists · 1 Sheets · 1 Vorgänge');
    assert.equal(sent.length, 1);
    assert.equal(sent[0].url, '/api/import/json/preview');
    for (const part of ['collection', 'decks', 'watchlists', 'trade_sheets', 'deals']) assert.deepEqual(sent[0].body[part], BACKUP[part], part);
  });

  test('is previewed as text, whatever stands in it', async () => {
    const row = { line: 1, original: '<b>1</b>', number: '<b>2</b>', language: '<b>3</b>', quantity: 1, status: 'not_found', message: '<b>4</b>' };
    const { preview } = await checkWith([row], BACKUP);
    assert.ok(preview.includes('&lt;b&gt;3&lt;/b&gt;') && !preview.includes('<b><b>') && !preview.includes('<b>3'), preview);
  });

  test('of the first version is a bare list of cards', async () => {
    const { collection, ...others } = (await check([card])).sent[0].body;
    assert.deepEqual([collection, Object.values(others).flat()], [[card], []]);
  });

  test('that cannot be read is refused, and the one chosen before is not sent in its place', async () => {
    const { sent, said, label } = await check(BACKUP, '{"collection": [{"variant');
    assert.deepEqual([sent, said, label], [[], ['Die Datei ist kein gültiges JSON-Backup.'], '']);
  });
});

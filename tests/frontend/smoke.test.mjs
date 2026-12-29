// Drives the real app in a headless Chrome: every view renders, and the things people do most
// (adding cards, opening a card, lists, decks, sheets, admin) work end to end without a single
// error in the console.
//
//   node --test tests/frontend/
//
// Needs Chrome (CHROME_BIN overrides the lookup) and the Python test requirements; set
// OPHIR_PYTHON when "python" is not the interpreter that has them.
import assert from 'node:assert/strict';
import { after, before, describe, test } from 'node:test';
import { chromePath, sleep, startBrowser, startServer } from './harness.mjs';

const EMBER8 = 'vcard-print-ember8-en-normal';
const TIDE8 = 'vcard-print-tide8-en-normal';
const skip = !chromePath() && !process.env.CI ? 'Chrome not found' : false;

describe('app in the browser', { skip }, () => {
  let server, page;

  before(async () => {
    server = await startServer();
    page = await startBrowser();
    await page.login(server.base, 'demo', 'demo-pass');
    await page.evaluate(`(setActiveGame('vcard'),1)`);
    await page.route('dashboard');
  });
  after(async () => { await page?.close(); server?.stop(); });

  const noProblems = () => assert.deepEqual(page.problems.splice(0), []);
  const owned = async variantId => (await page.evaluate(`api('/api/collection/entries/${variantId}')`)).reduce((sum, entry) => sum + entry.quantity, 0);
  const text = selector => page.evaluate(`document.querySelector(${JSON.stringify(selector)})?.innerText`);

  test('starts on the dashboard of the signed-in user', async () => {
    assert.equal(await text('#user-name'), 'Alex Morgan');
    assert.equal(await page.evaluate(`state.route`), 'dashboard');
    assert.ok(await page.evaluate(`document.querySelectorAll('[data-dashboard-route]').length>=4`));
    noProblems();
  });

  test('every view renders for every game', async () => {
    for (const game of ['vcard', 'lorcana', 'one-piece']) {
      await page.evaluate(`(setActiveGame(${JSON.stringify(game)}),1)`);
      for (const route of ['game', 'game-cards', 'collection', 'watchlist', 'decks', 'sheets', 'settings', 'dashboard']) {
        await page.route(route, route === 'game' || route === 'game-cards' ? game : undefined);
        assert.equal(await page.evaluate(`document.body.dataset.route`), route);
        assert.ok(await page.evaluate(`document.querySelector('#content').innerText.trim().length>20`), `${game}/${route} is empty`);
        assert.deepEqual(page.problems.splice(0), [], `${game}/${route}`);
      }
    }
    await page.evaluate(`(setActiveGame('vcard'),1)`);
  });

  test('the page behind an open dialog stands still', async () => {
    // Regression: the dialog's backdrop blur was redone every frame while the reel kept moving.
    await page.route('dashboard');
    const reel = () => page.evaluate(`getComputedStyle(document.querySelector('#home-banner-track')).animationPlayState`);
    assert.equal(await reel(), 'running');
    await page.evaluate(`openCard('vcard-card-ember8',${JSON.stringify(EMBER8)})`);
    await page.waitFor(`document.querySelector('#card-dialog [data-tab]')`);
    assert.equal(await reel(), 'paused');
    await page.evaluate(`(closeOverlay('card-modal'),1)`);
    assert.equal(await reel(), 'running');
    noProblems();
  });

  test('the dashboard catches up with a change without starting its reel again', async () => {
    const copies = () => page.evaluate(`state.boot.games.find(game=>game.id==='vcard').copies`);
    const before = await copies();
    await page.evaluate(`post('/api/collection',{variant_id:${JSON.stringify(EMBER8)},delta:1})`);
    await page.route('dashboard');
    await page.evaluate(`(window.reelBefore=document.querySelector('#home-banner-track'),1)`);
    await page.waitFor(`[...document.querySelectorAll('.dashboard-summary *')].some(node=>node.textContent.trim()===${JSON.stringify(String(before + 1))})`, { message: 'the new count to be shown' });
    assert.ok(await page.evaluate(`window.reelBefore===document.querySelector('#home-banner-track')`));
    await page.evaluate(`post('/api/collection',{variant_id:${JSON.stringify(EMBER8)},delta:-1})`);
    await page.route('dashboard');
    await page.waitFor(`state.boot.games.find(game=>game.id==='vcard').copies===${before}`);
    noProblems();
  });

  test('a card that fails to load says so, but not over the card opened after it', async () => {
    await page.evaluate(`(window.realFetch=fetch,window.fetch=(url,...rest)=>String(url?.url||url).endsWith('/api/cards/broken')?new Promise(resolve=>{window.failCard=()=>resolve(new Response('{"error":"Serverfehler"}',{status:500,headers:{'Content-Type':'application/json'}}))}):realFetch(url,...rest),1)`);
    try {
      await page.evaluate(`(openCard('broken','broken'),failCard(),1)`);
      await page.waitFor(`document.querySelector('#card-dialog [data-load-retry]')`, { message: 'the error to be shown' });
      await page.evaluate(`(document.querySelector('#card-dialog [data-load-close]').click(),1)`);
      assert.ok(await page.evaluate(`document.querySelector('#card-modal').classList.contains('hidden')`));
      await page.evaluate(`(openCard('broken','broken'),openCard('vcard-card-ember8',${JSON.stringify(EMBER8)}))`);
      await page.evaluate(`(failCard(),new Promise(done=>setTimeout(done,50)))`);
      assert.ok(await page.evaluate(`Boolean(document.querySelector('#card-dialog [data-tab]'))&&!document.querySelector('[data-load-retry]')`));
    } finally { await page.evaluate(`(window.fetch=realFetch,closeOverlay('card-modal'),1)`); }
    noProblems();
  });

  test('the edit switch fits into the collapsed sidebar and still works there', async () => {
    // Regression: in the collapsed sidebar the whole panel was shown and spilled over the page.
    const measure = () => page.evaluate(`(()=>{const rail=document.querySelector('.sidebar').getBoundingClientRect(),panel=document.querySelector('#edit-panel').getBoundingClientRect();
      return {inside:panel.left>=rail.left&&panel.right<=rail.right,visible:panel.width>20,copy:getComputedStyle(document.querySelector('.edit-panel-copy')).display}})()`);
    assert.deepEqual(await measure(), { inside: true, visible: true, copy: 'block' });
    await page.evaluate(`(document.body.classList.add('sidebar-collapsed'),1)`);
    try {
      await sleep(350);   // the sidebar animates to its new width
      assert.deepEqual(await measure(), { inside: true, visible: true, copy: 'none' });
      // The account menu is a popup of its own: its entries keep their text in the narrow rail.
      await page.evaluate(`document.querySelector('#user-avatar').click()`);
      const menu = await page.evaluate(`[...document.querySelectorAll('#user-popup [role="menuitem"]')].filter(item=>item.getBoundingClientRect().width>0).map(item=>({text:item.querySelector('span:last-child').innerText,label:item.querySelector('span:last-child').getBoundingClientRect().width>20}))`);
      assert.deepEqual(menu.map(item => item.label), menu.map(() => true), JSON.stringify(menu));
      assert.deepEqual(menu.map(item => item.text), ['Einstellungen', 'Import / Export', 'Abmelden']);
      await page.evaluate(`document.querySelector('#user-avatar').click()`);
      await page.evaluate(`document.querySelector('#edit-panel').click()`);
      assert.equal(await page.evaluate(`state.edit`), true);
      await page.evaluate(`document.querySelector('#edit-panel').click()`);
      assert.equal(await page.evaluate(`state.edit`), false);
    } finally { await page.evaluate(`(document.body.classList.remove('sidebar-collapsed'),1)`); await sleep(350); }
    // In edit mode the top bar shows a pencil in the theme's green, not a filled box; a click on it ends edit mode.
    await page.evaluate(`(setEditMode(true),1)`);
    const badge = await page.evaluate(`(()=>{const badge=document.querySelector('#edit-indicator'),icon=badge.querySelector('svg'),box=badge.getBoundingClientRect(),style=getComputedStyle(badge);
      return {shown:style.display!=='none',round:style.borderRadius,size:Math.round(box.width)+'x'+Math.round(box.height),icon:Math.round(icon.getBoundingClientRect().width),fill:getComputedStyle(icon).fill,sameAsBrand:style.color===getComputedStyle(document.querySelector('.primary-button')||badge).backgroundColor||style.color}})()`);
    assert.deepEqual({ shown: badge.shown, round: badge.round, size: badge.size, icon: badge.icon, fill: badge.fill }, { shown: true, round: '50%', size: '38x38', icon: 17, fill: 'none' });
    await page.evaluate(`document.querySelector('#edit-indicator').click()`);
    assert.equal(await page.evaluate(`state.edit`), false);
    assert.equal(await page.evaluate(`getComputedStyle(document.querySelector('#edit-indicator')).display`), 'none');
    // With the full panel, only the switch itself toggles.
    await page.evaluate(`document.querySelector('.edit-panel-copy').click()`);
    assert.equal(await page.evaluate(`state.edit`), false);
    noProblems();
  });

  test('choosing another game keeps the view that is open', async () => {
    const choose = async game => {
      await page.evaluate(`(()=>{document.querySelector('#content').firstElementChild?.setAttribute('data-previous-view','');const select=document.querySelector('#global-game-filter');select.value=${JSON.stringify(game)};select.dispatchEvent(new Event('change'))})()`);
      await page.waitFor(`state.activeGameId===${JSON.stringify(game)}&&!document.querySelector('#content .page-loader')`);
      return page.evaluate(`state.route`);
    };
    for (const route of ['dashboard', 'collection', 'watchlist', 'decks', 'sheets']) {
      await page.route(route);
      assert.equal(await choose('lorcana'), route);
      await page.waitFor(`!document.querySelector('#content [data-previous-view]')`, { message: `${route} to be drawn again for the other game` });
      assert.equal(await choose('vcard'), route);
    }
    await page.route('game-cards', 'vcard');
    assert.equal(await choose('lorcana'), 'game-cards');
    await page.waitFor(`state.game?.id==='lorcana'&&/LORCANA/i.test(document.querySelector('#content').innerText)`, { message: 'all cards of the other game' });
    // A single set belongs to its game: the other game's sets take its place.
    await page.route('set', 'vcard-test');
    assert.equal(await choose('lorcana'), 'game');
    // Settings do not depend on the game; what is typed there stays.
    await page.route('settings');
    await page.evaluate(`(document.querySelector('#account-display-name').value='not saved yet',1)`);
    assert.equal(await choose('vcard'), 'settings');
    assert.equal(await page.evaluate(`document.querySelector('#account-display-name').value`), 'not saved yet');
    await page.route('dashboard');
    noProblems();
  });

  test('leaving a view while it loads does not let it draw over the next one', async () => {
    // Regression: the sheets view fetched its options first and then put its loading placeholder
    // over whatever view had been opened in the meantime -- for good.
    for (const slow of ['sheets', 'decks', 'collection', 'watchlist', 'game-cards']) {
      await page.evaluate(`(sheetView.options=null,routeTo(${JSON.stringify(slow)}${slow === 'game-cards' ? `,'vcard'` : ''}),routeTo('settings'),1)`);
      await sleep(700);
      assert.equal(await page.evaluate(`document.body.dataset.route`), 'settings');
      assert.ok(await page.evaluate(`!document.querySelector('#content .page-loader')&&/Einstellungen|Settings/.test(document.querySelector('#content').innerText)`), `${slow} drew over the settings`);
    }
    noProblems();
  });

  test('a set lists its cards', async () => {
    await page.route('set', 'vcard-test');
    await page.waitFor(`document.querySelectorAll('.card-tile').length>=20`);
    assert.match(await text('#content'), /Ember \(PL8\)/);
    noProblems();
  });

  test('quick clicks on the add button all count', async () => {
    await page.evaluate(`(setEditMode(true),1)`);
    await page.route('set', 'vcard-test');
    const button = `document.querySelector('.quantity-control[data-variant="${EMBER8}"] button[data-delta="1"]')`;
    await page.waitFor(button);
    // Three clicks without waiting for any answer in between.
    await page.evaluate(`(()=>{const add=${button};add.click();add.click();add.click()})()`);
    await page.waitFor(`document.querySelector('.quantity-control[data-variant="${EMBER8}"] b').textContent==='3'`, { message: 'the tile to show 3' });
    await page.waitFor(`api('/api/collection/entries/${EMBER8}').then(entries=>entries.reduce((sum,entry)=>sum+entry.quantity,0)===3)`, { message: 'the server to have 3' });
    await page.evaluate(`${button.replace('data-delta="1"', 'data-delta="-1"')}.click()`);
    await page.waitFor(`api('/api/collection/entries/${EMBER8}').then(entries=>entries.reduce((sum,entry)=>sum+entry.quantity,0)===2)`);
    assert.equal(await page.evaluate(`document.querySelector('.quantity-control[data-variant="${EMBER8}"] b').textContent`), '2');
    await page.evaluate(`(setEditMode(false),1)`);
    noProblems();
  });

  test('a VCard tile adds the Holo too, and the switch moves the buttons to the 1st Edition', async () => {
    const HOLO = 'vcard-print-ember8-en-holo', FIRST = 'vcard-print-ember8-en-1st-edition';
    const controls = () => page.evaluate(`[...document.querySelectorAll('.card-tile[data-identity="vcard-card-ember8"] .quantity-control')].map(control=>control.dataset.variant)`);
    const owned = variant => `api('/api/collection/entries/${variant}').then(entries=>entries.reduce((sum,entry)=>sum+entry.quantity,0))`;
    await page.evaluate(`(setEditMode(true),1)`);
    await page.route('set', 'vcard-test');
    assert.deepEqual(await controls(), [HOLO, EMBER8]);
    await page.evaluate(`document.querySelector('.quick-add.foil[data-variant="${HOLO}"]').click()`);
    await page.waitFor(`${owned(HOLO)}.then(count=>count===1)`, { message: 'the Holo to be added' });
    await page.evaluate(`document.querySelector('[data-tile-edition="first"]').click()`);
    await page.waitFor(`document.querySelector('.card-tile[data-identity="vcard-card-ember8"] .quantity-control')?.dataset.variant==='${FIRST}'`, { message: 'the buttons to count the 1st Edition' });
    assert.deepEqual(await controls(), [FIRST], 'this card has no 1st Edition Holo in the test catalogue');
    // The choice is kept for the account.
    await page.waitFor(`api('/api/bootstrap').then(boot=>boot.settings.tileEditions?.vcard==='first')`, { message: 'the choice to be saved' });
    await page.evaluate(`document.querySelector('[data-tile-edition="base"]').click()`);
    await page.waitFor(`document.querySelectorAll('.card-tile[data-identity="vcard-card-ember8"] .quantity-control').length===2`);
    await page.evaluate(`post('/api/collection',{variant_id:'${HOLO}',delta:-1})`);
    await page.waitFor(`${owned(HOLO)}.then(count=>count===0)`);
    await page.evaluate(`(setEditMode(false),1)`);
    noProblems();
  });

  test('the collection shows what was added', async () => {
    await page.route('collection');
    await page.waitFor(`document.querySelectorAll('.card-tile').length===1`);
    assert.match(await text('.card-tile'), /Ember \(PL8\)/);
    noProblems();
  });

  test('a card opens with its tabs, and a price can be entered by hand', async () => {
    await page.evaluate(`openCard('vcard-card-ember8',${JSON.stringify(EMBER8)})`);
    await page.waitFor(`document.querySelector('#card-dialog .modal-tabs, #card-dialog [data-tab]')`);
    const tabs = await page.evaluate(`[...document.querySelectorAll('#card-dialog [data-tab]')].map(button=>button.dataset.tab)`);
    assert.ok(tabs.length >= 3 && tabs.includes('market'), `tabs: ${tabs}`);
    for (const tab of tabs) {
      await page.evaluate(`document.querySelector('#card-dialog [data-tab="${tab}"]').click()`);
      assert.ok(await page.evaluate(`document.querySelector('#card-dialog .modal-content').innerText.trim().length>20`), tab);
    }
    // In one step: the reload that follows an earlier test's change can put the loader in between.
    await page.evaluate(`(()=>{state.modalTab='market';renderCardModal();document.querySelector('#manual-price-input').value='4,50';document.querySelector('#manual-price-form').requestSubmit()})()`);
    await page.waitFor(`state.modalVariant?.price===4.5&&document.querySelector('#manual-price-remove')`, { message: 'the manual price to be shown' });
    assert.equal(await page.evaluate(`api('/api/collection?game_id=vcard').then(data=>data.stats.value)`), 9);
    await page.evaluate(`document.querySelector('#manual-price-remove').click()`);
    await page.waitFor(`state.modalVariant?.price==null&&!document.querySelector('#manual-price-remove')`);
    await page.evaluate(`(closeOverlay('card-modal'),1)`);
    noProblems();
  });

  test('the card stage is light in both appearances', async () => {
    // The spotlight, the reflection and the foil effects are made for a light backdrop.
    const stageTone = async light => {
      await page.evaluate(`(document.body.classList.toggle('mobile-light',${light}),1)`);
      return page.evaluate(`(()=>{const stage=document.querySelector('.card-stage'),tone=getComputedStyle(stage).getPropertyValue('--mt-stage-top').trim(),panel=getComputedStyle(document.querySelector('.modal-side')).getPropertyValue('--ink').trim();
        const value=parseInt(tone.slice(1,3),16);return {light:value>200,panelInk:panel}})()`);
    };
    await page.evaluate(`openCard('vcard-card-ember8',${JSON.stringify(EMBER8)})`);
    await page.waitFor(`document.querySelector('#card-dialog .card-stage')`);
    const dark = await stageTone(false), bright = await stageTone(true);
    assert.equal(dark.light, true, 'dark appearance');
    assert.equal(bright.light, true, 'light appearance');
    assert.notEqual(dark.panelInk, bright.panelInk, 'the panel next to the stage follows the appearance');
    await page.evaluate(`(document.body.classList.remove('mobile-light'),closeOverlay('card-modal'),1)`);
    noProblems();
  });

  test('closing a card while it reloads in the background is harmless', async () => {
    // Regression: the refresh that follows a change finished after the dialog was closed and
    // then failed on the card that was no longer there.
    await page.evaluate(`openCard('vcard-card-ember8',${JSON.stringify(EMBER8)})`);
    await page.waitFor(`document.querySelector('#card-dialog [data-tab]')`);
    await page.evaluate(`(openCard('vcard-card-ember8',${JSON.stringify(EMBER8)},true),closeOverlay('card-modal'),1)`);
    await sleep(600);
    assert.equal(await page.evaluate(`state.modalCard`), null);
    noProblems();
  });

  test('a card can be put on a watchlist and shows up there', async () => {
    await page.evaluate(`post('/api/watchlist',{variant_id:${JSON.stringify(EMBER8)}})`);
    await page.route('watchlist');
    await page.waitFor(`document.querySelectorAll('.card-tile').length===1`);
    assert.match(await text('.list-tabs'), /Merkliste/);
    noProblems();
  });

  test('a deck can be created and filled', async () => {
    await page.route('decks');
    await page.evaluate(`document.querySelector('#new-deck, #first-deck, [data-new-deck]').click()`);
    await page.waitFor(`state.deckId&&!document.querySelector('#content .page-loader')`, { message: 'the new deck to open' });
    const deckId = await page.evaluate(`state.deckId`);
    await page.evaluate(`post('/api/decks/${deckId}/cards',{variant_id:${JSON.stringify(EMBER8)},zone:'auto',delta:2}).then(()=>renderDeckbuilder(true))`);
    await page.waitFor(`document.querySelector('#content').innerText.includes('Ember (PL8)')`);
    noProblems();
  });

  test('a sheet can be built from the collection and renders as an image', async () => {
    await page.evaluate(`(sheetView.tab='sheets',1)`);
    await page.route('sheets');
    await page.evaluate(`document.querySelector('#first-sheet, #new-sheet').click()`);
    await page.waitFor(`state.sheetId&&document.querySelector('#sheet-picker-list [data-pick]')`, { message: 'the picker to list the collection' });
    await page.evaluate(`document.querySelector('#sheet-picker-list [data-pick="${EMBER8}"]').click()`);
    await page.waitFor(`document.querySelectorAll('#sheet-entries .sheet-entry').length===1`);
    await page.waitFor(`(()=>{const image=document.querySelector('#sheet-preview img');return image&&image.complete&&image.naturalWidth>300})()`, { message: 'the rendered sheet image' });
    assert.match(await page.evaluate(`document.querySelector('#sheet-text').value`), /Ember \(PL8\)/);
    assert.deepEqual(await page.evaluate(`[...document.querySelectorAll('[data-sheet-source]')].map(button=>button.dataset.sheetSource)`), ['collection', 'duplicates', 'surplus']);
    // For sale, for trade, or both -- never neither.
    const kind = () => page.evaluate(`sheetView.payload.sheet.kind`);
    const press = which => page.evaluate(`document.querySelector('[data-sheet-kind="${which}"]').click()`);
    await press('WTT');
    await page.waitFor(`sheetView.payload.sheet.kind==='WTS/WTT'&&document.querySelector('#sheet-text').value.startsWith('**[WTS/WTT]')`, { message: 'the sheet to be both' });
    await press('WTS');
    await page.waitFor(`sheetView.payload.sheet.kind==='WTT'`);
    await press('WTT');
    await sleep(300);
    assert.equal(await kind(), 'WTT', 'the last one cannot be switched off');
    // The other side: a sheet of cards that are looked for, picked from the watchlists or the catalogue.
    // Only one side's kinds are shown; switching it carries trade over to trade for.
    assert.equal(await page.evaluate(`document.querySelector('[data-sheet-kind="WTTF"]')`), null, 'the other side is hidden');
    await page.evaluate(`document.querySelector('[data-sheet-side="wanted"]').click()`);
    await page.waitFor(`sheetView.payload.sheet.kind==='WTTF'&&document.querySelector('[data-sheet-source="catalog"]')`, { message: 'the picker to offer the wanted sources' });
    assert.deepEqual(await page.evaluate(`[...document.querySelectorAll('[data-sheet-source]')].map(button=>button.dataset.sheetSource)`), ['watchlist', 'catalog']);
    await press('WTB');
    await page.waitFor(`sheetView.payload.sheet.kind==='WTB/WTTF'&&document.querySelector('#sheet-text').value.startsWith('**[WTB/WTTF]')`);
    await page.evaluate(`document.querySelector('[data-sheet-source="catalog"]').click()`);
    await page.evaluate(`(()=>{const input=document.querySelector('#sheet-picker-q');input.value='Tide';input.dispatchEvent(new Event('input'))})()`);
    await page.waitFor(`document.querySelector('#sheet-picker-list [data-pick="vcard-print-tide8-en-normal"]')`, { message: 'a card that is not owned to be found in the catalogue' });
    await page.evaluate(`document.querySelector('#sheet-picker-list [data-pick="vcard-print-tide8-en-normal"]').click()`);
    await page.waitFor(`sheetView.payload.cards.some(card=>card.variant_id==='vcard-print-tide8-en-normal')`);
    assert.ok(!(await page.evaluate(`document.querySelector('#sheet-entries').innerText`)).includes('Nur 0×'), 'no stock warning on a wanted sheet');
    await page.evaluate(`document.querySelector('[data-sheet-side="offer"]').click()`);
    await page.waitFor(`sheetView.payload.sheet.kind==='WTS/WTT'&&document.querySelector('[data-sheet-source="collection"]')`, { message: 'the sheet to go back to the offer side' });
    noProblems();
  });

  describe('the highlights reel on the dashboard', () => {
    const reel = `document.querySelector('#home-banner-track')`;
    const position = () => page.evaluate(`new DOMMatrix(getComputedStyle(${reel}).transform).m41`);
    const moves = async () => { const before = await position(); await sleep(700); return (await position()) < before - 0.5; };
    const open = async () => {
      await page.route('dashboard');
      await page.waitFor(`${reel}?.querySelector('.banner-card')&&!document.querySelector('#home-banner').classList.contains('hidden')`, { message: 'the reel to show cards' });
      await sleep(150);   // the animation is restarted two frames after the cards are in
    };

    test('moves, and stops under a resting mouse pointer', async () => {
      await open();
      assert.ok(await moves());
      const spot = await page.evaluate(`(()=>{const box=${reel}.parentElement.getBoundingClientRect();return {x:box.left+60,y:box.top+box.height/2}})()`);
      await page.send('Input.dispatchMouseEvent', { type: 'mouseMoved', ...spot });
      await sleep(100);
      assert.equal(await moves(), false);
      await page.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 5, y: 5 });
      await sleep(100);
      assert.ok(await moves());
      noProblems();
    });

    test('with animations reduced it stands still and can be scrolled by hand', async () => {
      await page.motion('reduce');
      try {
        await open();
        assert.equal(await moves(), false);
        const row = await page.evaluate(`(()=>{const view=${reel}.parentElement;return {overflow:getComputedStyle(view).overflowX,copies:[...${reel}.children].filter(group=>getComputedStyle(group).display!=='none').length}})()`);
        assert.deepEqual(row, { overflow: 'auto', copies: 1 });
        // ... unless the user wants it to move regardless.
        await page.route('settings');
        await page.evaluate(`document.querySelector('#banner-always-moving').click()`);
        await page.waitFor(`state.boot.settings.homeBanner?.alwaysMoving===true`);
        await open();
        assert.ok(await moves());
        await page.evaluate(`post('/api/settings',{homeBanner:{}}).then(()=>{state.boot.settings.homeBanner={}})`);
      } finally { await page.motion('no-preference'); }
      noProblems();
    });
  });

  test('a comment on a linked post shows up in the inbox', async () => {
    await page.evaluate(`(state.sheetId=null,sheetView.tab='sheets',1)`);
    await page.route('sheets');
    await page.waitFor(`document.querySelector('.sheet-overview-card')`, { message: 'the sheet made by an earlier test' });
    await page.evaluate(`document.querySelector('.sheet-overview-card').click()`);
    await page.waitFor(`document.querySelector('#sheet-post-form')`, { message: 'the posts section of the sheet' });
    await page.evaluate(`post('/api/trade-sheets/'+state.sheetId+'/cards',{variant_id:${JSON.stringify(EMBER8)},quantity:1})`);
    await page.evaluate(`(()=>{document.querySelector('#sheet-post-url').value='https://www.reddit.com/r/vcardtrades/comments/1abc23/wts/';document.querySelector('#sheet-post-form').requestSubmit()})()`);
    await page.waitFor(`document.querySelector('[data-post-check]')`, { message: 'the linked post to be listed' });
    assert.match(await page.evaluate(`document.querySelector('.sheet-post').innerText`), /wird beobachtet/);
    await page.evaluate(`document.querySelector('[data-post-check]').click()`);
    await page.waitFor(`document.querySelector('.sheet-post-new')?.innerText==='1 neu'`, { message: 'the new comment to be counted on the post' });
    await page.waitFor(`(()=>{const badge=document.querySelector('.nav-item [data-inbox-count]');return badge.textContent==='1'&&!badge.classList.contains('hidden')})()`, { message: 'the badge in the menu' });
    assert.match(await page.evaluate(`document.querySelector('.sheet-post').innerText`), /\[WTS\] Test post/);
    // The inbox is on the "Verkäufe" tab, the one "Verkauf & Tausch" opens with.
    await page.evaluate(`(state.sheetId=null,sheetView.tab='sales',renderSheets(),1)`);
    await page.waitFor(`document.querySelector('.inbox-item')`, { message: 'the comment in the inbox' });
    const item = await page.evaluate(`(()=>{const entry=document.querySelector('.inbox-item');return {text:entry.innerText,link:entry.querySelector('a').href,match:entry.querySelector('.inbox-match')?.innerText,markup:entry.querySelector('p').innerHTML}})()`);
    assert.match(item.text, /u\/buyer_one/);
    assert.equal(item.markup, 'I would take the Ember PL8 today', 'the comment is shown as text');
    assert.equal(item.match, 'Ember (PL8)');
    assert.equal(item.link, 'https://www.reddit.com/r/vcardtrades/comments/1abc23/wts/c1/');
    await page.evaluate(`document.querySelector('[data-inbox-done]').click()`);
    await page.waitFor(`!document.querySelector('.inbox-item')&&document.querySelector('.nav-item [data-inbox-count]').classList.contains('hidden')`, { message: 'the inbox to be empty again' });
    noProblems();
  });

  test('the Reddit name is a setting of the account', async () => {
    await page.evaluate(`(state.sheetId=null,state.dealId=null,sheetView.tab='sheets',1)`);
    await page.route('sheets');
    await page.waitFor(`document.querySelector('[data-sheet-settings="trade"]')`, { message: 'the settings button of the sheets page' });
    await page.evaluate(`document.querySelector('[data-sheet-settings="trade"]').click()`);
    await page.evaluate(`(()=>{document.querySelector('#reddit-username').value='u/Demo_Seller';document.querySelector('#reddit-username-save').click()})()`);
    await page.waitFor(`api('/api/bootstrap').then(boot=>boot.settings.redditUsername==='Demo_Seller')`, { message: 'the name to be saved without its prefix' });
    await page.evaluate(`(()=>{document.querySelector('#reddit-username').value='no spaces allowed';document.querySelector('#reddit-username-save').click()})()`);
    await sleep(300);
    assert.equal(await page.evaluate(`state.boot.settings.redditUsername`), 'Demo_Seller');
    await page.evaluate(`closeSettingsModal()`);
    noProblems();
  });

  test('a post in a listed subreddit that fits a sheet shows up in the inbox', async () => {
    await page.evaluate(`(state.sheetId=null,state.dealId=null,sheetView.tab='sheets',1)`);
    await page.route('sheets');
    await page.evaluate(`openTradeSettings()`);
    await page.waitFor(`document.querySelector('#reddit-community-form')`, { message: 'the list of subreddits in the settings' });
    await page.evaluate(`(()=>{document.querySelector('#reddit-community-name').value='https://www.reddit.com/r/VcardTrades/';document.querySelector('#reddit-community-form').requestSubmit()})()`);
    await page.waitFor(`document.querySelector('.community-row')`, { message: 'the subreddit to be listed' });
    assert.match(await page.evaluate(`document.querySelector('.community-row').innerText`), /r\/vcardtrades\s+noch nicht geprüft/);
    await sleep(3500);   // the stand-in source asks for a pause of two seconds after the earlier test's request
    await page.evaluate(`document.querySelector('[data-community-check]').click()`);
    await page.waitFor(`/geprüft/.test(document.querySelector('.community-row small')?.innerText||'')&&!/noch nicht/.test(document.querySelector('.community-row small').innerText)`, { message: 'the subreddit to be read' });
    await page.waitFor(`(()=>{const badge=document.querySelector('.nav-item [data-inbox-count]');return badge.textContent==='1'&&!badge.classList.contains('hidden')})()`, { message: 'the find to be counted in the menu' });
    // The sheet says where it is looked for, and can keep out of it.
    // The inbox is on the "Verkäufe" tab, where a find can become a deal.
    await page.evaluate(`(closeSettingsModal(),state.sheetId=null,sheetView.tab='sales',1)`);
    await page.route('sheets');
    await page.waitFor(`document.querySelector('.inbox-item.is-find')`, { message: 'the find in the inbox of the sales tab' });
    const find = await page.evaluate(`(()=>{const entry=document.querySelector('.inbox-item.is-find');return entry&&{title:entry.querySelector('h4').innerText,body:entry.querySelector('p').innerHTML,match:entry.querySelector('.inbox-match').innerText,link:entry.querySelector('a').href}})()`);
    assert.match(find.title, /^\[US\] \[H\] (PayPal \[W\] Ember PL8|Ember PL8 \[W\] PayPal)$/);
    assert.equal(find.body, 'see pictures', 'the post is shown as text');
    assert.match(find.match, /^Ember \(PL8\)\s*(gesucht|angeboten)$/);
    assert.match(find.link, /^https:\/\/www\.reddit\.com\/r\/vcardtrades\/comments\/(want1|have1)\/post\/$/);
    await page.evaluate(`document.querySelector('.inbox-item.is-find [data-inbox-sheet]').click()`);
    await page.waitFor(`document.querySelector('[data-scout-community]')`, { message: 'the subreddits of the sheet' });
    assert.deepEqual(await page.evaluate(`[...document.querySelectorAll('[data-scout-community]')].map(chip=>chip.innerText+':'+chip.getAttribute('aria-pressed'))`), ['r/vcardtrades:true']);
    await page.evaluate(`document.querySelector('#sheet-scout-switch').click()`);
    await page.waitFor(`document.querySelector('#sheet-scout-switch')?.getAttribute('aria-checked')==='false'&&sheetView.payload.sheet.scout===0`, { message: 'the search to be switched off for the sheet' });
    await page.evaluate(`document.querySelector('#sheet-scout-switch').click()`);
    await page.waitFor(`sheetView.payload.sheet.scout===1`);
    await page.evaluate(`post('/api/inbox/done',{}).then(()=>refreshInboxCount())`);
    noProblems();
  });

  test('a deal is entered by hand, finished, and leaves a record on the card', async () => {
    await page.evaluate(`(window.confirm=()=>true,state.sheetId=null,state.dealId=null,1)`);
    await page.evaluate(`post('/api/collection',{variant_id:${JSON.stringify(TIDE8)},quantity:3})`);
    await page.evaluate(`(sheetView.tab='sheets',1)`);
    await page.route('sheets');
    await page.evaluate(`document.querySelector('[data-sheet-tab="sales"]').click()`);
    await page.waitFor(`document.querySelector('#new-deal')&&document.querySelector('#sales-deals')`, { message: 'the sales tab with its deals' });
    await page.evaluate(`document.querySelector('#new-deal').click()`);
    await page.waitFor(`document.querySelector('#deal-partner')`, { message: 'the new deal' });
    await page.evaluate(`(()=>{const input=document.querySelector('#deal-partner');input.value='Kim vom Stammtisch';input.dispatchEvent(new Event('change'))})()`);
    await page.waitFor(`/Kim vom Stammtisch/.test(document.querySelector('.deal-title')?.innerText||'')`, { message: 'the partner in the title' });
    await page.evaluate(`(()=>{const input=document.querySelector('[data-deal-search="give"]');input.value='Tide';input.dispatchEvent(new Event('input'))})()`);
    await page.waitFor(`document.querySelector('[data-deal-found="give"] [data-deal-pick]')`, { message: 'the card to be found' });
    await page.evaluate(`document.querySelector('[data-deal-found="give"] [data-deal-pick=${JSON.stringify(TIDE8)}]').click()`);
    await page.waitFor(`document.querySelector('[data-deal-side="give"] .deal-card')`, { message: 'the card on the deal' });
    assert.match(await text('[data-deal-side="give"] .deal-card'), /Tide \(PL8\)[\s\S]*3× in der Sammlung/);
    assert.match(await text('.deal-title'), /^Verkauf · Kim vom Stammtisch$/);
    await page.evaluate(`(()=>{const input=document.querySelector('.deal-card .deal-price input');input.value='4,50';input.dispatchEvent(new Event('change'))})()`);
    await page.waitFor(`document.querySelector('[data-deal-take="money_in"]')`, { message: 'the offer to take the cards\' value as the sum' });
    await page.evaluate(`document.querySelector('[data-deal-take="money_in"]').click()`);
    await page.waitFor(`document.querySelector('#deal-money-in')?.value==='4,5'`, { message: 'the sum' });
    await page.evaluate(`document.querySelector('[data-deal-action="reserved"]').click()`);
    await page.waitFor(`document.querySelector('.deal-status')?.innerText.toUpperCase()==='RESERVIERT'`);
    assert.equal(await owned(TIDE8), 3, 'reserved cards stay in the collection');
    await page.evaluate(`document.querySelector('[data-deal-action="done"]').click()`);
    await page.waitFor(`document.querySelector('.deal-status')?.innerText.toUpperCase()==='ABGESCHLOSSEN'`);
    assert.equal(await owned(TIDE8), 2);
    assert.equal(await page.evaluate(`document.querySelector('#deal-partner').disabled`), true, 'a finished deal is the record');
    assert.match(await text('.deal-events'), /Angelegt[\s\S]*Reserviert[\s\S]*Abgeschlossen/);
    await page.evaluate(`document.querySelector('#deal-back').click()`);
    await page.waitFor(`document.querySelector('.deal-row')`, { message: 'the deal in the list' });
    assert.match(await text('.deal-row'), /Verkauf · Kim vom Stammtisch[\s\S]*1× Tide \(PL8\)[\s\S]*\+4,50/);
    assert.match(await text('ophir-stat-pill.ebay-summary'), /Einnahmen\s*4,50/i, 'the numbers of the tab count the deal');
    // The card remembers it.
    await page.evaluate(`(state.modalTab='collection',openCard('vcard-card-tide8',${JSON.stringify(TIDE8)}))`);
    await page.waitFor(`document.querySelector('.card-deal')`, { message: 'the deal in the card\'s detail view' });
    assert.match(await text('.card-deal'), /1× abgegeben an Kim vom Stammtisch[\s\S]*4,50/);
    await page.evaluate(`(closeOverlay('card-modal'),1)`);
    // Later tests count what is in the collection.
    await page.evaluate(`post('/api/collection',{variant_id:${JSON.stringify(TIDE8)},quantity:0})`);
    noProblems();
  });

  test('search finds cards by name', async () => {
    await page.evaluate(`doSearch('Tide')`);
    await page.waitFor(`document.querySelector('#search-results')?.innerText.includes('Tide (PL8)')`);
    noProblems();
  });

  test('a change made while offline is queued and sent once the connection is back', async () => {
    await page.evaluate(`(setEditMode(true),1)`);
    await page.route('set', 'vcard-test');
    const before = await owned(EMBER8);
    await page.offline(true);
    await page.evaluate(`document.querySelector('.quantity-control[data-variant="${EMBER8}"] button[data-delta="1"]').click()`);
    await page.waitFor(`listOfflineMutations().then(items=>items.length===1)`, { message: 'the change to be queued' });
    assert.equal(await page.evaluate(`document.querySelector('.quantity-control[data-variant="${EMBER8}"] b').textContent`), String(before + 1));
    await page.offline(false);
    await page.evaluate(`syncOfflineQueue()`);
    await page.waitFor(`listOfflineMutations().then(items=>items.length===0)`, { message: 'the queue to drain' });
    assert.equal(await owned(EMBER8), before + 1);
    await page.evaluate(`(setEditMode(false),1)`);
    // Requests that fail while offline are logged by the browser itself; that is expected here.
    page.problems.splice(0);
  });

  test('a change queued offline survives a gateway error and is kept, not reported as synced', async () => {
    await page.evaluate(`(setEditMode(true),1)`);
    await page.route('set', 'vcard-test');
    const before = await owned(EMBER8);
    await page.offline(true);
    await page.evaluate(`document.querySelector('.quantity-control[data-variant="${EMBER8}"] button[data-delta="1"]').click()`);
    await page.waitFor(`listOfflineMutations().then(items=>items.length===1)`, { message: 'the change to be queued' });
    // The container is restarting: POST /api/collection answers 502 with a proxy page, not JSON.
    // Installed before reconnecting, so the automatic sync on the 'online' event also hits it.
    await page.evaluate(`(()=>{window.__realFetch=window.fetch;window.fetch=(url,opt)=>String(url).includes('/api/collection')&&(opt?.method==='POST')?Promise.resolve(new Response('<html>502</html>',{status:502,headers:{'Content-Type':'text/html'}})):window.__realFetch(url,opt)})()`);
    await page.offline(false);
    await page.waitFor(`navigator.onLine`, { message: 'the browser to be back online' });
    // Let the automatic reconnect sync settle, then drive one full sync to completion against the 502.
    await page.evaluate(`(async()=>{while(offlineSyncInProgress)await new Promise(resolve=>setTimeout(resolve,20));await syncOfflineQueue()})()`);
    assert.equal(await page.evaluate(`listOfflineMutations().then(items=>items.length)`), 1, 'the gateway error must not discard the queued change');
    await page.evaluate(`(window.fetch=window.__realFetch,syncOfflineQueue())`);
    await page.waitFor(`listOfflineMutations().then(items=>items.length===0)`, { message: 'the queue to drain once the server is back' });
    assert.equal(await owned(EMBER8), before + 1);
    await page.evaluate(`(setEditMode(false),1)`);
    page.problems.splice(0);
  });

  test('saving for offline use makes the collection available without the server', async () => {
    await page.waitFor(`navigator.serviceWorker.controller`, { message: 'the service worker to control the page' });
    await page.route('settings');
    // The offline section is filled in after the view; clicking before that hit nothing now and then.
    await page.waitFor(`document.querySelector('#offline-save-start')`, { message: 'the offline section to render' });
    await page.evaluate(`document.querySelector('#offline-save-start').click()`);
    const info = await page.waitFor(`offlineSaveInfo()`, { message: 'the save to finish' });
    assert.equal(info.cards, 1);
    assert.ok(info.files >= 20, `only ${info.files} files saved`);
    await page.waitFor(`document.querySelector('#offline-save-body')?.innerText.includes('1 Karte gespeichert')`);
    // Without the service worker's own caches, only what was saved on purpose is left.
    await page.evaluate(`caches.keys().then(keys=>Promise.all(keys.filter(key=>!key.startsWith('ophir-cards-offline')).map(key=>caches.delete(key))))`);
    await page.offline(true);
    try {
      await page.route('collection');
      await page.waitFor(`document.querySelectorAll('.card-tile').length===1`, { message: 'the saved collection to render offline' });
      await page.route('watchlist');
      await page.waitFor(`document.querySelectorAll('.card-tile').length===1`, { message: 'the saved watchlist to render offline' });
      await page.evaluate(`openCard('vcard-card-ember8',${JSON.stringify(EMBER8)})`);
      await page.waitFor(`document.querySelector('#card-dialog [data-tab]')`, { message: 'the saved card details to open offline' });
      await page.evaluate(`(closeOverlay('card-modal'),1)`);
    } finally { await page.offline(false); }
    await page.evaluate(`api('/api/bootstrap')`);   // back online: lets the app notice the server again
    page.problems.splice(0);
  });

  test('saved data of another account is dropped', async () => {
    await page.evaluate(`caches.open(OFFLINE_SAVE_CACHE).then(cache=>cache.put(OFFLINE_SAVE_MARKER,new Response(JSON.stringify({userId:-1,cards:5,savedAt:new Date().toISOString()}))))`);
    assert.equal((await page.evaluate(`offlineSaveInfo()`)).userId, -1);
    await page.evaluate(`dropForeignOfflineSave()`);
    assert.equal(await page.evaluate(`offlineSaveInfo()`), null);
    assert.equal(await page.evaluate(`caches.open(OFFLINE_SAVE_CACHE).then(cache=>cache.keys()).then(keys=>keys.length)`), 0);
    noProblems();
  });

  test('the outbox and the offline save under the old name (DeckLedger) are taken over once', async () => {
    // What an older version left in the browser: one unsent change and a saved file.
    await page.evaluate(`new Promise((resolve,reject)=>{const req=indexedDB.open('deckledger-offline',1);req.onupgradeneeded=()=>req.result.createObjectStore('outbox',{keyPath:'id',autoIncrement:true});req.onsuccess=()=>{const db=req.result,tx=db.transaction('outbox','readwrite');tx.objectStore('outbox').add({payload:{legacy:true},createdAt:1,userId:-7});tx.oncomplete=()=>{db.close();resolve(1)};tx.onerror=()=>reject(tx.error)};req.onerror=()=>reject(req.error)})`);
    await page.evaluate(`caches.open('deckledger-offline-v1').then(cache=>cache.put(OFFLINE_SAVE_MARKER,new Response(JSON.stringify({userId:-7,cards:2}))))`);
    await page.evaluate(`(legacyOutboxAdopted=null,legacySaveAdopted=null,1)`);
    const queued = await page.evaluate(`listOfflineMutations().then(items=>items.filter(item=>item.userId===-7).map(item=>item.payload))`);
    assert.deepEqual(queued, [{ legacy: true }]);
    assert.equal((await page.evaluate(`offlineSaveInfo()`)).cards, 2);
    assert.equal(await page.evaluate(`caches.has('deckledger-offline-v1')`), false);
    assert.equal(await page.evaluate(`indexedDB.databases().then(list=>list.some(db=>db.name==='deckledger-offline'))`), false);
    // A second pass copies nothing twice.
    await page.evaluate(`(legacyOutboxAdopted=null,1)`);
    assert.equal(await page.evaluate(`listOfflineMutations().then(items=>items.filter(item=>item.userId===-7).length)`), 1);
    // Tidy up: the change belongs to no account here and must not be sent.
    await page.evaluate(`listOfflineMutations().then(items=>Promise.all(items.filter(item=>item.userId===-7).map(item=>removeOfflineMutation(item.id))))`);
    await page.evaluate(`clearOfflineSave()`);
    noProblems();
  });

  test('the phone layout renders its tab bar and views', async () => {
    const phone = await startBrowser({ width: 400, height: 860, mobile: true });
    try {
      await phone.login(server.base, 'demo', 'demo-pass');
      assert.ok(await phone.evaluate(`getComputedStyle(document.querySelector('#mobile-tabbar')).display!=='none'`));
      for (const route of ['collection', 'watchlist', 'decks', 'sheets', 'dashboard']) await phone.route(route);
      assert.deepEqual(phone.problems, []);
      // Regression: on the phone the foil quantity control had the dark background of the regular
      // one under its dark numbers.
      await phone.evaluate(`(setEditMode(true),1)`);
      await phone.route('set', 'vcard-test');
      await phone.waitFor(`document.querySelector('.quantity-control.foil')`);
      const colours = await phone.evaluate(`(()=>{const control=document.querySelector('.quantity-control.foil');return {background:getComputedStyle(control).backgroundImage,text:getComputedStyle(control.querySelector('b')).color}})()`);
      assert.match(colours.background, /linear-gradient/);
      assert.equal(colours.text, 'rgb(58, 38, 4)');
      await phone.evaluate(`(setEditMode(false),1)`);
      await phone.route('dashboard');
      // Regression: on a touch screen :hover stays on the last thing tapped, so opening a card
      // from the highlights reel left the reel paused after the card was closed again.
      await phone.waitFor(`document.querySelector('#home-banner-track .banner-card')`, { message: 'the reel to show cards' });
      const spot = await phone.evaluate(`(()=>{const box=document.querySelector('#home-banner-track .banner-card').getBoundingClientRect();return {x:box.left+20,y:box.top+40}})()`);
      await phone.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [spot] });
      await phone.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      await phone.waitFor(`!document.querySelector('#card-modal').classList.contains('hidden')&&document.querySelector('#card-dialog [data-tab]')`, { message: 'the tapped card to open' });
      await phone.evaluate(`(closeOverlay('card-modal'),1)`);
      const at = () => phone.evaluate(`new DOMMatrix(getComputedStyle(document.querySelector('#home-banner-track')).transform).m41`);
      const before = await at();
      await sleep(700);
      assert.ok(await at() < before - 0.5, 'the reel stays paused after a tap');
    } finally { await phone.close(); }
  });

  test('an admin manages accounts', async () => {
    const admin = await startBrowser();
    try {
      await admin.login(server.base, 'admin', 'admin');
      await admin.route('admin');
      await admin.waitFor(`document.querySelectorAll('[data-user-row]').length===2`);
      await admin.evaluate(`(()=>{document.querySelector('#admin-new-user-name').value='mia';document.querySelector('#admin-new-user-password').value='geheim-1234';document.querySelector('#admin-create-user').click()})()`);
      await admin.waitFor(`document.querySelectorAll('[data-user-row]').length===3`, { message: 'the new account to be listed' });
      assert.deepEqual(admin.problems, []);
    } finally { await admin.close(); }
  });

  test('the eBay drafts open in a dialog from the tiles of the sales tab', async () => {
    await page.evaluate(`post('/api/ebay/drafts',{variant_ids:[${JSON.stringify(EMBER8)}]})`);
    await page.evaluate(`(setActiveGame('vcard'),sheetView.tab='sales',state.sheetId=null,1)`);
    await page.route('sheets');
    await page.waitFor(`document.querySelector('[data-sales-open="drafts"]')`, { message: 'the sales tab to render' });
    assert.equal(await page.evaluate(`document.querySelectorAll('#content .ebay-draft').length`), 0, 'no drafts on the page itself');
    assert.equal(await page.evaluate(`document.querySelector('[data-sales-open="drafts"] strong').textContent`), '1', 'the drafts tile counts the open drafts');
    await page.evaluate(`document.querySelector('[data-sales-open="drafts"]').click()`);
    await page.waitFor(`document.querySelectorAll('#ebay-drafts-modal .ebay-draft').length===1`, { message: 'the drafts dialog to list the draft' });
    await page.evaluate(`(openSettingsModal({id:'stacked-test',eyebrow:'T',title:'T',stack:true}),1)`);
    assert.equal(await page.evaluate(`document.querySelectorAll('.dl-modal-overlay').length`), 2, 'a dialog opens over the drafts');
    await page.evaluate(`(closeSettingsModal(),1)`);
    assert.ok(await page.evaluate(`!!document.querySelector('#ebay-drafts-modal')`), 'closing it returns to the drafts');
    await page.evaluate(`(closeSettingsModal(),1)`);
    noProblems();
  });

  test('a shared collection opens for a visitor without signing in', async () => {
    await page.route('settings');
    await page.waitFor(`document.querySelector('#public-save')`, { message: 'the public profile settings to render' });
    await page.evaluate(`(()=>{document.querySelector('#public-enabled').checked=true;document.querySelector('#public-slug').value='alex';document.querySelector('[data-public-game="vcard"]').checked=true;document.querySelector('#public-save').click()})()`);
    await page.waitFor(`document.querySelector('#public-profile-body a')?.href.endsWith('/u/alex')`, { message: 'the profile link to show' });
    const visitor = await startBrowser({ width: 390, height: 844, mobile: true });
    try {
      await visitor.goto(`${server.base}/u/alex`);
      await visitor.waitFor(`document.querySelector('.set-card')`, { message: 'the shared sets to render' });
      await visitor.evaluate(`document.querySelector('.set-card').click()`);
      await visitor.waitFor(`document.querySelectorAll('.card-tile').length>0`, { message: 'the cards of the set to render' });
      assert.ok(await visitor.evaluate(`document.querySelectorAll('.card-tile.missing').length>0`), 'cards not owned are shown greyed out');
      assert.equal(await visitor.evaluate(`/€/.test(document.querySelector('#content').innerText)`), false, 'no prices');
      assert.equal(await visitor.evaluate(`document.documentElement.scrollWidth<=innerWidth`), true, 'no sideways scrolling on a phone');
      assert.deepEqual(visitor.problems, []);
    } finally { await visitor.close(); }
    noProblems();
  });

  test('a normal account has no admin view', async () => {
    assert.equal(await page.evaluate(`fetch('/api/admin/users').then(response=>response.status)`), 403);
    await sleep(50);
    page.problems.splice(0);
  });
});

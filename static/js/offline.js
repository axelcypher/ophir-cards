// Changes made without a connection: the outbox and sending it later.

// ---- Offline outbox -------------------------------------------------------
// Only delta-based collection mutations are safe to queue offline: two
// devices independently collecting +1/-1 while disconnected can always be
// replayed in any order without clobbering each other. Absolute-value writes
// (price overrides, "set to X") don't have that property, so those are
// blocked outright while offline instead of silently risking a stomped value
// once reconnected -- see changeCollectionEntry below.
const OFFLINE_DB_NAME='ophir-cards-offline', OFFLINE_DB_VERSION=1, OFFLINE_STORE='outbox';
// Until December 2026 the outbox had the app's old name (DeckLedger). adoptLegacyOutbox() moves
// what is left in it over once, so no unsent change is lost by the rename.
const LEGACY_OFFLINE_DB_NAME='deckledger-offline';
let legacyOutboxAdopted=null;
function openOutboxDb(){
  return new Promise((resolve,reject)=>{
    const req=indexedDB.open(OFFLINE_DB_NAME,OFFLINE_DB_VERSION);
    req.onupgradeneeded=()=>{req.result.createObjectStore(OFFLINE_STORE,{keyPath:'id',autoIncrement:true})};
    req.onsuccess=()=>resolve(req.result);
    req.onerror=()=>reject(req.error);
  });
}
const idbDone=tx=>new Promise((resolve,reject)=>{tx.oncomplete=()=>resolve();tx.onerror=()=>reject(tx.error);tx.onabort=()=>reject(tx.error)});
const idbResult=req=>new Promise((resolve,reject)=>{req.onsuccess=()=>resolve(req.result);req.onerror=()=>reject(req.error)});
// Entries copied over carry the id they had in the old outbox (legacyId), so a copy that was
// interrupted before the old outbox was deleted is not copied -- and later sent -- twice.
async function adoptLegacyOutbox(){
  // Where the browser can list its databases, a missing old outbox is not created just to look.
  if(indexedDB.databases&&!(await indexedDB.databases()).some(db=>db.name===LEGACY_OFFLINE_DB_NAME))return;
  const legacy=await new Promise((resolve,reject)=>{
    let created=false;
    const req=indexedDB.open(LEGACY_OFFLINE_DB_NAME);
    req.onupgradeneeded=()=>{created=true};
    req.onsuccess=()=>resolve({db:req.result,created});
    req.onerror=()=>reject(req.error);
  });
  try{
    const hasStore=!legacy.created&&legacy.db.objectStoreNames.contains(OFFLINE_STORE);
    const items=hasStore?await idbResult(legacy.db.transaction(OFFLINE_STORE,'readonly').objectStore(OFFLINE_STORE).getAll()):[];
    if(items.length){
      const db=await openOutboxDb();
      const tx=db.transaction(OFFLINE_STORE,'readwrite'),store=tx.objectStore(OFFLINE_STORE);
      const copied=new Set((await idbResult(store.getAll())).map(item=>item.legacyId).filter(id=>id!=null));
      for(const {id,payload,createdAt,userId} of items)if(!copied.has(id))store.add({payload,createdAt,userId,legacyId:id});
      await idbDone(tx);
      // Emptied right away, not left to deleteDatabase: a tab of the old version still open keeps
      // that waiting, and a later load would copy the same entries again. A change that does get
      // sent twice anyway (an old tab flushing its own copy) carries the same request_id, which
      // the server applies only once.
      const clear=legacy.db.transaction(OFFLINE_STORE,'readwrite');
      clear.objectStore(OFFLINE_STORE).clear();
      await idbDone(clear);
    }
  }finally{legacy.db.close()}
  indexedDB.deleteDatabase(LEGACY_OFFLINE_DB_NAME);
}
async function openOfflineDb(){
  // A failed move leaves the old outbox in place for the next attempt; the new one works anyway.
  await (legacyOutboxAdopted??=adoptLegacyOutbox().catch(()=>{legacyOutboxAdopted=null}));
  return openOutboxDb();
}
async function queueOfflineMutation(payload){
  const db=await openOfflineDb();
  return new Promise((resolve,reject)=>{
    const tx=db.transaction(OFFLINE_STORE,'readwrite');
    // userId: the outbox lives in the browser, not in an account -- a change queued by one
    // user must never be sent under whoever signs in on this device next.
    tx.objectStore(OFFLINE_STORE).add({payload,createdAt:Date.now(),userId:state.boot?.user?.id??null});
    tx.oncomplete=()=>resolve(); tx.onerror=()=>reject(tx.error);
  });
}
async function listOfflineMutations(){
  const db=await openOfflineDb();
  return new Promise((resolve,reject)=>{
    const req=db.transaction(OFFLINE_STORE,'readonly').objectStore(OFFLINE_STORE).getAll();
    req.onsuccess=()=>resolve(req.result); req.onerror=()=>reject(req.error);
  });
}
async function removeOfflineMutation(id){
  const db=await openOfflineDb();
  return new Promise((resolve,reject)=>{
    const tx=db.transaction(OFFLINE_STORE,'readwrite');
    tx.objectStore(OFFLINE_STORE).delete(id);
    tx.oncomplete=()=>resolve(); tx.onerror=()=>reject(tx.error);
  });
}
async function updateOfflineIndicator(){
  const el=$('#offline-indicator'); if(!el)return;
  let count=0; try{count=(await listOfflineMutations()).filter(item=>item.userId==null||item.userId===state.boot?.user?.id).length}catch{}
  if(!navigator.onLine){
    el.classList.remove('hidden');
    el.textContent=count>0?`Offline · ${count} ausstehende Änderung${count===1?'':'en'}`:'Offline';
  }else if(serverUnreachable){
    el.classList.remove('hidden');
    el.textContent=`Server nicht erreichbar · gespeicherter Stand${count>0?` · ${count} ausstehende Änderung${count===1?'':'en'}`:''}`;
  }else if(count>0){
    el.classList.remove('hidden');
    el.textContent=`Wird synchronisiert … (${count})`;
  }else{
    el.classList.add('hidden');
  }
}
let offlineSyncInProgress=false;
async function syncOfflineQueue(){
  if(offlineSyncInProgress||!navigator.onLine)return;
  offlineSyncInProgress=true;
  let hadItems=false,signedOut=false;
  try{
    const items=await listOfflineMutations();
    // Runs on every page load. With nothing queued there is nothing to announce and nothing to
    // reload -- refreshing the view here fetched everything on the page a second time.
    hadItems=items.length>0;
    for(const item of items){
      if(item.userId!=null&&item.userId!==state.boot?.user?.id)continue; // someone else's, kept for them
      try{
        await post('/api/collection',item.payload);
        await removeOfflineMutation(item.id);
      }catch(error){
        // Keep this and the rest queued for anything that is not the app's own rejection: no
        // connection, an expired session, a gateway error (502/503/504), an unparsed error page
        // or a transient 408/429. They go out after the next try or sign-in instead of being lost.
        signedOut=Boolean(error.isAuthError);
        if(!error.isClientError)break;
        // a 4xx the app answered (e.g. the variant no longer exists) -- this one can never succeed
        // as-is, so drop it and tell the user rather than blocking every queued change behind it
        await removeOfflineMutation(item.id);
        toast(`Offline-Änderung verworfen: ${error.message||'unbekannter Fehler'}`);
      }
    }
  }finally{
    offlineSyncInProgress=false;
    await updateOfflineIndicator();
    if(hadItems&&!signedOut){ // signed out: the page is already on its way to the login form
      if(!(await listOfflineMutations()).some(item=>item.userId==null||item.userId===state.boot?.user?.id))toast('Offline-Änderungen synchronisiert');
      await refreshCurrentView();
      if(state.modalCard)await openCard(state.modalCard.id,state.modalVariant?.id,true);
    }
  }
}
window.addEventListener('online',()=>{updateOfflineIndicator();syncOfflineQueue()});
window.addEventListener('offline',updateOfflineIndicator);

// ---- Saved for offline use ------------------------------------------------------------------
// The service worker keeps what was looked at, within limits, and drops the oldest entries. That
// is no promise that a whole collection is there when the connection is not. Saving for offline
// use fetches it deliberately -- the views' data, every owned and watched card's details and
// image -- into a cache of its own that is never trimmed. The service worker falls back to it.
const OFFLINE_SAVE_CACHE='ophir-cards-offline-v1', OFFLINE_SAVE_MARKER='/offline-save/info', OFFLINE_SAVE_PARALLEL=6;
// The save under the app's old name (DeckLedger, until December 2026): moved over once, entry by
// entry, then deleted. The service worker reads it until then.
const LEGACY_OFFLINE_SAVE_CACHE='deckledger-offline-v1';
let offlineSave=null;   // {done,total,controller} while a save is running
let legacySaveAdopted=null;
async function adoptLegacySave(){
  if(!(await caches.has(LEGACY_OFFLINE_SAVE_CACHE)))return;
  const from=await caches.open(LEGACY_OFFLINE_SAVE_CACHE),to=await caches.open(OFFLINE_SAVE_CACHE);
  for(const request of await from.keys()){
    if(await to.match(request))continue;
    const response=await from.match(request);
    if(response)await to.put(request,response);
  }
  await caches.delete(LEGACY_OFFLINE_SAVE_CACHE);
}
function legacySaveReady(){
  if(!('caches' in window))return Promise.resolve();
  return legacySaveAdopted??=adoptLegacySave().catch(()=>{legacySaveAdopted=null});
}

async function offlineSaveInfo(){
  if(!('caches' in window))return null;
  await legacySaveReady();
  try{const marker=await (await caches.open(OFFLINE_SAVE_CACHE)).match(OFFLINE_SAVE_MARKER);return marker?await marker.json():null}catch{return null}
}
async function clearOfflineSave(){if('caches' in window){await legacySaveReady();await caches.delete(OFFLINE_SAVE_CACHE);await caches.delete(LEGACY_OFFLINE_SAVE_CACHE)}}
// The cache belongs to whoever saved it. Another account signing in on this browser must not be
// shown the previous one's collection when the server cannot be reached.
async function dropForeignOfflineSave(){
  const info=await offlineSaveInfo();
  if(info&&info.userId!==state.boot.user.id)await clearOfflineSave();
}

// Everything the offline views ask for, as lists of URLs: the data first (it names the cards),
// then one details request and the images per card.
async function saveForOffline({fullImages=false,onProgress=()=>{}}={}){
  if(offlineSave)return null;
  await legacySaveReady();
  const controller=new AbortController(),cache=await caches.open(OFFLINE_SAVE_CACHE),saved=new Set();
  const progress=offlineSave={done:0,total:0,controller};
  const report=()=>onProgress(progress.done,progress.total);
  const keep=async(url,image=false)=>{
    const response=await fetch(url,{signal:controller.signal,headers:image?{}:{'Content-Type':'application/json'}});
    // An answer the service worker took from its own cache because the server did not respond
    // is not a fresh copy, and the stand-in for an image that could not be fetched is no image.
    if(!response.ok||response.headers.get('X-Ophir-Stale')==='1')throw new Error(`${url} (${response.status})`);
    if(image&&response.headers.get('X-Image-Source')==='placeholder')throw new Error(`${url} (no image)`);
    await cache.put(url,response.clone());
    saved.add(new URL(url,location.origin).href);
    return image?null:response.json();
  };
  const data=async url=>{progress.total++;report();const result=await keep(appUrl(url));progress.done++;report();return result};
  let skipped=0;
  try{
    const boot=await data('/api/bootstrap');
    const identities=new Set(),variants=new Set();
    const collect=cards=>cards.forEach(card=>{identities.add(card.identity_id);variants.add(card.variant_id)});
    for(const game of boot.games){
      const id=encodeURIComponent(game.id);
      await Promise.all([`/api/games/${id}/sets`,`/api/games/${id}/formats`,`/api/decks?game_id=${id}`,`/api/trade-sheets?game_id=${id}`,`/api/home-recent?game_id=${id}`,homeBannerUrl(game.id)].map(data));
      collect((await data(collectionUrl(game.id,defaultCollectionFilters(game.id)))).cards);
      for(const list of await data(`/api/watchlists?game_id=${game.id}`))collect((await data(watchlistCardsUrl(list.id,defaultWatchFilters(game.id)))).cards);
    }
    const queue=[...[...identities].map(identity=>[appUrl(`/api/cards/${identity}`),false]),...[...variants].flatMap(variant=>[[artUrl(variant),true],...(fullImages?[[artUrl(variant,'full'),true]]:[])])];
    progress.total+=queue.length;report();
    // A card whose image or details cannot be fetched right now is skipped, not a reason to stop.
    const worker=async()=>{
      for(let item;(item=queue.shift());){
        try{await keep(item[0],item[1])}catch(error){if(controller.signal.aborted)throw error;skipped++}
        progress.done++;report();
      }
    };
    await Promise.all(Array.from({length:OFFLINE_SAVE_PARALLEL},worker));
    // What an earlier save stored and this one no longer needs (cards that left the collection).
    for(const request of await cache.keys())if(!saved.has(request.url))await cache.delete(request);
    const info={userId:boot.user.id,savedAt:new Date().toISOString(),cards:variants.size,files:saved.size,skipped,fullImages};
    await cache.put(OFFLINE_SAVE_MARKER,new Response(JSON.stringify(info),{headers:{'Content-Type':'application/json'}}));
    return info;
  }finally{offlineSave=null}
}
function cancelOfflineSave(){offlineSave?.controller.abort()}

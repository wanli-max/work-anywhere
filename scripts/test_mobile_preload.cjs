const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Session preload: switching back and reloading request content without waiting on each other,
// sessions are kept in IndexedDB, and running, unread and recent sessions are prefetched.
const html=fs.readFileSync('apps/mobile/index.html','utf8'),markdownJs=fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8');
const tid=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function until(check,what,ms=4000){const end=Date.now()+ms;while(!check()){if(Date.now()>end)throw new Error('timed out waiting for '+what);await sleep(20)}}
const thread=(n,extra={})=>({id:tid(n),title:'Session '+n,status:{type:'idle'},updated_at:1000+n,...extra});

// A browser context with its own mocked backend and an empty IndexedDB.
// machines: {machines:[{id,label}], <id>: listing} for one login with several machines, routed by ?machine=.
async function start(browser,threads,machines=null){
 const server={listing:{projects:[{id:'p',name:'Project',threads}]},machines,log:[],holds:[],active:0,peak:0,delay:0,
  reply:id=>({messages:[{id:'m-'+id,role:'assistant',text:'Reply of '+id}],next_cursor:null}),
  hold(match){let release;const promise=new Promise(resolve=>release=resolve),entry={match,promise};server.holds.push(entry);return()=>{server.holds.splice(server.holds.indexOf(entry),1);release()}},
  threadRequests(id,from=0){return server.log.slice(from).filter(e=>e.path==='/api/codex/threads/'+id)},
  mark(name){server.log.push({mark:name})}};
 const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});
 await context.addInitScript(()=>{
  window.__streams=[];
  window.EventSource=class extends EventTarget{constructor(url){super();this.url=url;window.__streams.push(this)}close(){this.closed=true}open(){this.onopen?.(new Event('open'));this.dispatchEvent(new Event('ready'))}};
 });
 await context.route('**/*',async route=>{
  const url=new URL(route.request().url()),path=url.pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:html});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:markdownJs});
  if(path==='/login')return route.fulfill({contentType:'text/html',body:'<!doctype html><title>login</title>'});
  const entry={path,query:url.search,machine:url.searchParams.get('machine')};server.log.push(entry);
  for(const h of [...server.holds])if(h.match(entry))await h.promise;
  if(path==='/api/codex/projects'){
   if(!server.machines)return route.fulfill({json:server.listing});
   const name=entry.machine||server.machines.machines[0].id;
   return route.fulfill({json:{...server.machines[name],machines:server.machines.machines,machine:name}}).catch(()=>{});
  }
  if(path.startsWith('/api/codex/threads/')){
   server.active++;server.peak=Math.max(server.peak,server.active);
   // A read the page aborted (a machine switch) can no longer be answered.
   try{if(server.delay)await sleep(server.delay);return await route.fulfill({json:server.reply(path.split('/').pop(),entry.machine,url.searchParams)}).catch(()=>{})}finally{server.active--}
  }
  if(path==='/api/auth/session')return route.fulfill({json:{remembered:true}});
  return route.fulfill({json:{}});
 });
 const page=await context.newPage();page.setDefaultTimeout(5000);
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 return {context,page,server,errors};
}
const openSession=(page,id)=>page.evaluate(id=>{const found=findThread(id);return openThread(found.project,found.thread)},id);
const openStream=page=>page.evaluate(()=>window.__streams.at(-1).open());
const setHidden=(page,hidden)=>page.evaluate(hidden=>{
 Object.defineProperty(document,'hidden',{configurable:true,get:()=>hidden});
 Object.defineProperty(document,'visibilityState',{configurable:true,get:()=>hidden?'hidden':'visible'});
 document.dispatchEvent(new Event('visibilitychange'));
},hidden);

async function switchingBack(browser){
 const {context,page,server,errors}=await start(browser,[thread(1)]);
 try{
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  await openStream(page);await sleep(300);
  await setHidden(page,true);
  const from=server.log.length,streams=await page.evaluate(()=>window.__streams.length);
  await setHidden(page,false);
  await until(()=>server.threadRequests(tid(1),from).length>0,'the session request before the stream connects');
  assert(server.log.slice(from).some(e=>e.path==='/api/codex/projects'),'the list is synced right away too');
  assert.equal(await page.evaluate(()=>window.__streams.length),streams+1,'the stream reconnects in parallel');
  server.mark('open');await openStream(page);
  const opened=server.log.findIndex(e=>e.mark==='open');
  await until(()=>server.threadRequests(tid(1),opened).length>0,'one more session request after the stream connects');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

// Simulate a reply arriving while the tab was away. Release history first so a
// visible cached message and the subsequent update are both independent of the list.
async function reloadWithSlowList(page,server,id,machine=null){
 const from=server.log.length,path='/api/codex/threads/'+id;
 const originalReply=server.reply,freshId='new-'+id;
 server.reply=(thread,m,...args)=>{
  const data=originalReply(thread,m,...args);
  if(thread===id&&m===machine)data.messages.push({id:freshId,role:'assistant',text:'Reply received while away'});
  return data;
 };
 const releaseList=server.hold(e=>e.path==='/api/codex/projects');
 try{
  const releaseHistory=server.hold(e=>e.path===path);
  try{
   await page.reload();
   await page.waitForSelector(`#shell.chat-open [data-message-id="m-${id}"]`);
   assert.equal(await page.locator(`[data-message-id="${freshId}"]`).count(),0);
   await until(()=>server.threadRequests(id,from).length>0,'the session request while the list is still loading');
   assert.equal(server.threadRequests(id,from)[0].machine,machine);
   assert(server.log.slice(from).some(e=>e.path==='/api/codex/projects'&&e.machine===machine),'the list was requested too');
  }finally{releaseHistory()}
  await page.waitForSelector(`#shell.chat-open [data-message-id="${freshId}"]`);
  assert.deepEqual(await page.locator('#messages [data-message-id]').evaluateAll(nodes=>nodes.map(n=>n.dataset.messageId)),['m-'+id,freshId]);
 }finally{releaseList();server.reply=originalReply}
 return from;
}

async function reopening(browser){
 const {context,page,server,errors}=await start(browser,[thread(1),thread(2)]);
 try{
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  const from=await reloadWithSlowList(page,server,tid(1));
  await page.waitForFunction(()=>!projectBusy&&projects.length===1&&!historyBusy);await sleep(500);
  assert.equal(server.threadRequests(tid(1),from).length,1,'the session is not requested again once the list arrives');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

async function reopeningWithLargeList(browser){
 const {context,page,server,errors}=await start(browser,[thread(1),thread(2,{title:'x'.repeat(140000)})]);
 try{
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  assert.equal(await page.evaluate(()=>localStorage.getItem(machineKey('workanywhere-swr-projects'))),null);
  await reloadWithSlowList(page,server,tid(1));
  await page.waitForFunction(()=>!projectBusy&&projects[0]?.threads.length===2);
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

// Many long replies can exceed the last-session storage budget. Keep the newest
// ones visible offline and take pagination from the server when it responds.
async function reopeningLongHistory(browser){
 const id=tid(1),{context,page,server,errors}=await start(browser,[thread(1)]);
 const messages=Array.from({length:25},(_,i)=>({id:'long-'+i,role:'assistant',text:'Reply '+i+' '+('abcd"\\').repeat(1400)}));
 server.reply=(_id,_machine,query)=>{
  const end=query.has('cursor')?Number(query.get('cursor')):messages.length;
  const start=Math.max(0,end-4*Number(query.get('limit')));
  return {messages:messages.slice(start,end),next_cursor:start?String(start):null};
 };
 const shown=()=>page.locator('#messages [data-message-id]').evaluateAll(nodes=>nodes.map(n=>n.dataset.messageId));
 try{
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await openSession(page,id);await page.waitForSelector('[data-message-id="long-24"]');
  const release=server.hold(e=>e.path==='/api/codex/threads/'+id);
  try{
   await page.reload();await page.waitForSelector('#shell.chat-open [data-message-id="long-24"]');
   const ids=await shown();
   assert.deepEqual(ids,messages.slice(-ids.length).map(m=>m.id),'the offline preview is the latest consecutive stretch');
   assert(await page.locator('#older').isHidden(),'a shortened preview cannot use the cursor of a different page');
   assert(await page.evaluate(()=>localStorage.getItem(machineKey('workanywhere-swr-thread')).length<=65536));
  }finally{release()}
  await page.waitForFunction(()=>!historyBusy&&historyCursor==='5'&&document.querySelector('[data-message-id="long-5"]'));
  assert.deepEqual(await shown(),messages.slice(5).map(m=>m.id),'the server restores the whole first page');
  assert.equal(await page.locator('[data-message-id="long-24"]').evaluate(n=>n._rawText),messages[24].text);
  await page.click('#older');await page.waitForSelector('[data-message-id="long-0"]');
  assert.deepEqual(await shown(),messages.map(m=>m.id),'older messages join without a gap or duplicates');

  // The previous app stored a cropped tail with its original cursor and no
  // indication that anything was missing.
  await page.evaluate(({id,tail})=>localStorage.setItem(machineKey('workanywhere-swr-thread'),JSON.stringify({id,messages:tail,nextCursor:null})),
   {id,tail:messages.slice(-12).map(m=>({...m,text:m.text.slice(0,60)}))});
  await page.reload();await page.waitForSelector('[data-message-id="long-5"]');
  assert.deepEqual(await shown(),messages.slice(5).map(m=>m.id),'old snapshots get a complete, pageable history too');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

// The page's IndexedDB records, without creating the database when the page has not.
const readDb=page=>page.evaluate(async()=>{
 if(!(await indexedDB.databases()).some(db=>db.name==='workanywhere'))return null;
 const db=await new Promise((resolve,reject)=>{const request=indexedDB.open('workanywhere');request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error)});
 try{return await new Promise((resolve,reject)=>{const request=db.transaction('threads').objectStore('threads').getAll();request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error)})}
 finally{db.close()}
});
async function dbUntil(page,check,what){
 const end=Date.now()+4000;
 for(;;){const rows=await readDb(page);if(rows&&check(rows))return rows;if(Date.now()>end)throw new Error('timed out waiting for '+what+': '+JSON.stringify(rows&&rows.map(r=>r.id)));await sleep(50)}
}
const byId=(rows,id)=>rows.find(row=>row.id===id);
const prefetchAll=(page,ids)=>page.evaluate(async ids=>{for(const id of ids){prefetchThread(id);await prefetchCache.get(id)}},ids);

async function localCache(browser){
 const {context,page,server,errors}=await start(browser,[thread(1),thread(2),thread(3)]);
 try{
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await openSession(page,tid(2));await page.waitForSelector(`[data-message-id="m-${tid(2)}"]`);
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  let rows=await dbUntil(page,rows=>byId(rows,tid(1))&&byId(rows,tid(2)),'both opened sessions');
  const first=byId(rows,tid(1));
  assert.deepEqual(Object.keys(first).sort(),['id','messages','nextCursor','rev','updatedAt','usedAt']);
  assert.equal(first.rev,0,'a session listed without history_rev is saved with format 0');
  assert.deepEqual(first.messages,[{id:'m-'+tid(1),role:'assistant',text:'Reply of '+tid(1)}]);
  assert.equal(first.updatedAt,1001000,"the list's activity time when the content was read");

  // A reply the computer has not confirmed yet stays out of the stored copy.
  await page.evaluate(id=>rememberSent(id,'draft not yet confirmed','job1'),tid(1));
  await page.evaluate(()=>queueSync({history:true}));
  rows=await dbUntil(page,rows=>byId(rows,tid(1)).usedAt>first.usedAt,'the synced session to be stored again');
  assert.deepEqual(byId(rows,tid(1)).messages.map(m=>m.id),['m-'+tid(1)]);
  assert(await page.evaluate(id=>threadCache.get(id).messages.some(m=>m.pending),tid(1)),'the page itself still shows it');

  // After a reload, a stored session that was not the last one opens from the cache, without a placeholder.
  const release=server.hold(e=>e.path==='/api/codex/threads/'+tid(2));
  try{
   await page.reload();
   await page.waitForFunction(id=>threadCache.has(id),tid(2));
   await page.evaluate(id=>{const found=findThread(id);void openThread(found.project,found.thread)},tid(2));
   await page.waitForSelector(`[data-message-id="m-${tid(2)}"]`);
   assert.equal(await page.locator('.skeleton-list').count(),0,'no placeholder for a stored session');
  }finally{release()}
  await page.waitForFunction(()=>!historyBusy&&!projectBusy);await sleep(200);

  // Twenty sessions at most: the least recently used go first, in memory and in IndexedDB.
  const many=Array.from({length:22},(_,i)=>tid(100+i));
  await prefetchAll(page,many);
  rows=await dbUntil(page,rows=>rows.length===20&&byId(rows,many[21]),'twenty stored sessions');
  assert.deepEqual(rows.map(r=>r.id).sort(),many.slice(2).sort());
  assert.equal(await page.evaluate(()=>threadCache.size),20);

  // A session over 1 MB is not stored.
  server.reply=id=>({messages:[{id:'big-'+id,role:'assistant',text:'x'.repeat(1100000)}],next_cursor:null});
  await prefetchAll(page,[tid(200)]);
  server.reply=id=>({messages:[{id:'m-'+id,role:'assistant',text:'Reply of '+id}],next_cursor:null});
  await prefetchAll(page,[tid(201)]);
  rows=await dbUntil(page,rows=>byId(rows,tid(201)),'the session stored after the large one');
  assert.equal(byId(rows,tid(200)),undefined);
  assert(await page.evaluate(id=>threadCache.has(id),tid(200)),'the large session is still kept in memory');

  // Signing out deletes the database along with the other stored data.
  await page.evaluate(()=>$('signOut').click());
  await page.waitForURL('**/login');
  assert.equal(await readDb(page),null,'the workanywhere database is deleted');
  assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-swr-thread')),null);
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

async function backgroundPrefetch(browser){
 // Running 1 and 2, unread 3 and 4, and ten idle sessions where 20 is the most recent.
 const threads=[thread(1,{status:{type:'active'}}),thread(2,{status:{type:'active'}}),thread(3,{desktop_unread:true}),thread(4,{desktop_unread:true}),
  ...Array.from({length:10},(_,i)=>thread(11+i))];
 const {context,page,server,errors}=await start(browser,threads);
 const fetched=from=>server.log.slice(from).filter(e=>e.path?.startsWith('/api/codex/threads/')&&e.query==='?limit=5').map(e=>Number(e.path.slice(-12)));
 const settled=()=>page.waitForFunction(()=>!projectBusy&&!historyBusy&&!prefetchActive&&!prefetchQueue.length);
 const listed=n=>server.listing.projects[0].threads.find(t=>t.id===tid(n));
 try{
  server.delay=150;
  await page.goto('http://workanywhere.test/');
  await until(()=>fetched(0).length===8,'eight prefetches');await settled();await sleep(300);
  const first=fetched(0);
  assert.equal(first.length,8,'eight sessions per round');
  assert.deepEqual([0,2,4,6].map(i=>first.slice(i,i+2).sort((a,b)=>a-b)),[[1,2],[3,4],[19,20],[17,18]],'running, then unread, then recent: '+first);
  assert.equal(server.peak,2,'two requests at a time');

  // Fresh copies are not fetched again; the ninth candidate comes next.
  let from=server.log.length;
  await page.evaluate(()=>queueSync({projects:true}));await until(()=>server.log.slice(from).some(e=>e.path==='/api/codex/projects'),'a list refresh');await settled();await sleep(300);
  assert.deepEqual(fetched(from),[16]);

  // A session with newer activity is fetched again, keeping the reply the computer has not confirmed yet.
  await page.evaluate(id=>rememberSent(id,'queued reply','job7',false),tid(17));
  listed(17).updated_at=5000;server.reply=id=>({messages:[{id:'m-'+id,role:'assistant',text:'Newer reply of '+id}],next_cursor:null});
  from=server.log.length;
  await page.evaluate(()=>queueSync({projects:true}));await until(()=>fetched(from).length===1,'the changed session');await settled();await sleep(300);
  assert.deepEqual(fetched(from),[17]);
  assert.deepEqual(await page.evaluate(id=>threadCache.get(id).messages.map(m=>m.text),tid(17)),['Newer reply of '+tid(17),'queued reply']);

  // A prefetched unread session already holds the finished turn: opening it clears the mark without waiting for a sync.
  const releaseUnread=server.hold(e=>e.path==='/api/codex/threads/'+tid(3));
  try{
   await openSession(page,tid(3));
   assert.equal(await page.evaluate(id=>Boolean(completionUnread[id]),tid(3)),false,'read as soon as it is shown');
   assert.equal(await page.locator('.skeleton-list').count(),0);
  }finally{releaseUnread()}

  // The open session has its own sync and is never prefetched.
  await openSession(page,tid(18));await settled();
  listed(18).updated_at=6000;from=server.log.length;
  await page.evaluate(()=>queueSync({projects:true}));await until(()=>server.log.slice(from).some(e=>e.path==='/api/codex/projects'),'a list refresh');await settled();await sleep(300);
  assert.deepEqual(fetched(from),[]);

  // Once the page is hidden no new prefetch starts; the rest follow when it is shown again.
  for(const n of [1,2,3,4])listed(n).updated_at=7000+n;
  server.delay=400;from=server.log.length;
  await page.evaluate(()=>queueSync({projects:true}));
  await until(()=>server.active===2,'two prefetches in flight');
  await setHidden(page,true);
  await until(()=>server.active===0,'the started prefetches to finish');await sleep(500);
  assert.equal(fetched(from).length,2,'nothing new while hidden');
  await setHidden(page,false);
  await until(()=>fetched(from).length===4,'the other two after the page is shown');
  assert.deepEqual(fetched(from).sort((a,b)=>a-b),[1,2,3,4]);
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

async function twoMachines(browser){
 const list=numbers=>({provider:'multi',device:'x',providers:[{id:'claude',name:'Claude Code',ready:true}],
  projects:[{id:'c'+numbers[0],name:'project '+numbers[0],provider:'claude',root:'/home/u/p'+numbers[0],threads:numbers.map(n=>thread(n,{provider:'claude'}))}]});
 const {context,page,server,errors}=await start(browser,null,{machines:[{id:'217',label:'217'},{id:'218',label:'218'}],'217':list([1,2,3]),'218':list([11,12,13])});
 server.reply=(id,machine)=>({messages:[{id:'m-'+id,role:'assistant',text:'Reply of '+id+' on '+machine}],next_cursor:null});
 const prefetches=from=>server.log.slice(from).filter(e=>e.path?.startsWith('/api/codex/threads/')&&e.query.startsWith('?limit=5'));
 const idle=()=>page.waitForFunction(()=>!projectBusy&&!historyBusy&&!prefetchActive&&!prefetchQueue.length);
 try{
  // 217's session reads are held, so its first prefetch round is still running when the user switches to 218.
  const release217=server.hold(e=>e.machine==='217'&&e.path.startsWith('/api/codex/threads/'));
  await page.goto('http://workanywhere.test/');
  await until(()=>prefetches(0).length===2,'two prefetches on 217');
  assert.deepEqual(prefetches(0).map(e=>e.machine),['217','217'],'prefetches name the machine on screen');
  const from=server.log.length;
  await page.click('#machineSwitch [data-machine="218"]');
  await until(()=>prefetches(from).length>=3,'the prefetch round of 218');
  release217();await idle();await sleep(400);
  const after=prefetches(from);
  assert.deepEqual(after.map(e=>[e.machine,Number(e.path.slice(-12))]).sort((a,b)=>a[1]-b[1]),[['218',11],['218',12],['218',13]],
   'the rest of the old round is not requested after the switch: '+JSON.stringify(after));
  assert(await page.evaluate(ids=>ids.every(id=>!threadCache.has(id)),[tid(1),tid(2),tid(3)]),"the old machine's late answers are dropped");

  // A reload asks the saved machine for the reopened session, alongside the list.
  await openSession(page,tid(11));await page.waitForSelector(`[data-message-id="m-${tid(11)}"]`);
  await reloadWithSlowList(page,server,tid(11),'218');
  await idle();

  // Switching machine before that request returns: its answer never shows on the other machine.
  server.reply=(id,machine)=>({messages:[{id:'m-'+id,role:'assistant',text:'Late reply on '+machine}],next_cursor:null});
  let mark=server.log.length;const releaseSession=server.hold(e=>e.path==='/api/codex/threads/'+tid(11));
  await page.reload();
  await until(()=>server.threadRequests(tid(11),mark).length>0,'the early request after a reload');
  await page.evaluate(()=>switchMachine('217'));
  releaseSession();
  await page.waitForFunction(id=>projects[0]?.threads[0]?.id===id,tid(1));await idle();await sleep(300);
  assert.equal(await page.locator(`[data-message-id="m-${tid(11)}"]`).count(),0);
  assert.equal(await page.getByText('Late reply on 218').count(),0);
  assert(prefetches(mark).filter(e=>e.machine==='217').length>0,'the new machine gets its own prefetch round');

  // Coming back to the page syncs the machine on screen right away.
  await setHidden(page,true);mark=server.log.length;await setHidden(page,false);
  await until(()=>server.log.slice(mark).some(e=>e.path==='/api/codex/projects'&&e.machine==='217'),'the immediate sync of 217');
  assert(server.log.slice(mark).every(e=>!e.path?.startsWith('/api/codex/threads/')||e.machine==='217'),'no session read goes to 218 (only its list is polled for the switch)');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

// A session that moved on while its cached copy aged: the page must never show the copy and the latest page with turns missing between.
// codex: the Windows bridge, limit=N is the last N turns. multi: the CLI bridge, limit=N is the last N*10 messages.
async function staleCacheGap(browser,backend){
 const recent=Array.from({length:7},(_,i)=>thread(i+2,{updated_at:5000+i,...(backend==='multi'?{provider:'claude'}:{})}));
 const quiet=thread(1,{updated_at:1001,...(backend==='multi'?{provider:'claude'}:{})});// never running, unread or among the five most recent
 const {context,page,server,errors}=await start(browser,[quiet,...recent]);
 if(backend==='multi')server.listing={provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true}],
  projects:[{id:'c',name:'project',provider:'claude',root:'/home/u/project',threads:server.listing.projects[0].threads}]};
 const per=backend==='multi'?10:1,cursorAt=start=>start?(backend==='multi'?String(start):'c'+start):null;
 let total=5*per;
 const all=()=>Array.from({length:total},(_,i)=>({id:backend==='multi'?'m'+(i+1):'turn'+(i+1)+':item',role:i%2?'assistant':'user',text:'Message '+(i+1)}));
 server.reply=(id,machine,query)=>{
  if(id!==tid(1))return {messages:[{id:'x-'+id,role:'assistant',text:'x'}],next_cursor:null};
  const messages=all(),end=query.has('cursor')?Number(String(query.get('cursor')).replace('c','')):messages.length,start=Math.max(0,end-Number(query.get('limit'))*per);
  return {messages:messages.slice(start,end),next_cursor:cursorAt(start)};
 };
 const advance=(count,time)=>{total+=count*per;server.listing.projects[0].threads[0].updated_at=time};
 const settled=()=>page.waitForFunction(()=>!projectBusy&&!historyBusy&&!prefetchActive&&!prefetchQueue.length).then(()=>sleep(400));
 const check=async label=>{
  const shown=await page.evaluate(()=>[...document.querySelectorAll('#messages [data-message-id]')].map(node=>node.dataset.messageId));
  const cached=await page.evaluate(id=>{const entry=threadCache.get(id);return {ids:entry.messages.map(m=>m.id),cursor:entry.nextCursor}},tid(1));
  const ids=all().map(m=>m.id),first=ids.length-shown.length;
  assert.deepEqual(shown,ids.slice(first),label+': the page shows the newest messages without a gap: '+shown.join(','));
  assert.deepEqual(cached,{ids:ids.slice(first),cursor:cursorAt(first)},label+': the cache matches, with the cursor of its first message');
 };
 try{
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="${all().at(-1).id}"]`);await settled();

  // The session advances on the computer; the page comes back with no session open and opens the old copy.
  advance(5,2000);
  await page.evaluate(()=>sessionStorage.clear());await page.reload();
  await page.waitForFunction(id=>projects.length===1&&threadCache.has(id),tid(1));await settled();
  await openSession(page,tid(1));await settled();
  await check('opening an out-of-date copy');

  // It advances again and the page reloads into it: the remembered tail and the early request meet the same way.
  advance(15,3000);
  await page.reload();await page.waitForFunction(()=>projects.length===1);await settled();
  await check('reloading into an out-of-date session');

  // A latest page that overlaps the copy is merged into it.
  advance(1,4000);
  await page.evaluate(()=>queueSync({history:true}));await page.waitForSelector(`[data-message-id="${all().at(-1).id}"]`);await settled();
  await check('a sync that overlaps');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

// An IndexedDB open that never answers (seen on iOS WebKit) counts as no IndexedDB: prefetching and sign-out go on.
async function hangingIndexedDb(browser){
 const {context,page,server,errors}=await start(browser,[thread(1),thread(2)]);
 try{
  await context.addInitScript(()=>{IDBFactory.prototype.open=function(){return {}}});
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  await until(()=>server.threadRequests(tid(1)).length&&server.threadRequests(tid(2)).length,'prefetching once the open gives up',6000);
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  await page.evaluate(()=>$('signOut').click());await page.waitForURL('**/login');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

async function withoutIndexedDb(browser){
 const {context,page,errors}=await start(browser,[thread(1)]);
 try{
  await context.addInitScript(()=>{Object.defineProperty(window,'indexedDB',{configurable:true,get(){throw new DOMException('blocked','SecurityError')}})});
  await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length===1);
  assert.equal(await page.evaluate(()=>{try{void indexedDB;return 'available'}catch{return 'blocked'}}),'blocked');
  await openSession(page,tid(1));await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  await page.reload();await page.waitForSelector(`[data-message-id="m-${tid(1)}"]`);
  await page.evaluate(()=>$('signOut').click());await page.waitForURL('**/login');
  assert.deepEqual(errors,[]);
 }finally{await context.close()}
}

(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
  // Every scenario runs, so a failing one does not hide the others.
  const failures=[];
  for(const [name,run] of [['switching back',switchingBack],['reopening',reopening],['reopening with a large list',reopeningWithLargeList],
   ['reopening a long history',reopeningLongHistory],['local cache',localCache],['without IndexedDB',withoutIndexedDb],
   ['hanging IndexedDB',hangingIndexedDb],['background prefetch',backgroundPrefetch],['two machines',twoMachines],
   ['stale cache gap (codex)',b=>staleCacheGap(b,'codex')],['stale cache gap (multi)',b=>staleCacheGap(b,'multi')]]){
   try{await run(browser)}catch(error){failures.push(name+': '+(error.stack||error));console.error('FAIL '+name+': '+error.message)}
  }
  if(failures.length)throw new Error(failures.length+' scenario(s) failed:\n'+failures.join('\n'));
  console.log('PASS: switching back syncs before the stream reconnects and again after; a reload shows the cached chat and syncs new replies before the list arrives, on the selected machine; sessions are kept in IndexedDB (20 at most, under 1 MB, no unconfirmed replies) and deleted on sign-out; running, unread and recent sessions are prefetched 8 per round, 2 at a time, only while visible; with two machines prefetches follow the machine on screen and stop at a switch; an out-of-date copy never shows with turns missing');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});

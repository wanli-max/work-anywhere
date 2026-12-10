const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const tid = '11111111-1111-4111-a111-111111111111';
const job = 'a'.repeat(32);
const syntheticImage=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAIAAABqhmJGAAACJ0lEQVR4nO3TQQ0AIBDAsPOEJ9QiCg98yJImFbDPZu0DRM33AuCZgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEGZgCDMwhBkYwgwMYQaGMANDmIEhzMAQZmAIMzCEGRjCDAxhBoYwA0OYgSHMwBBmYAgzMIQZGMIMDGEGhjADQ5iBIczAEHYBsd3XWIj4MQYAAAAASUVORK5CYII=','base64');

async function openCodex(browser, width=1280, desktop=false, touch=false) {
  const page = await browser.newPage({ viewport: { width, height: 844 }, hasTouch:touch });
  page.setDefaultTimeout(3000);
  const text = '继续分析';
  const messages = [{ id: 'earlier', role: 'user', text }, { id: 'answer', role: 'assistant', text: '上一轮完成' }];
  const state = { status: 'idle', posts: 0, reads: 0 };
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(() => {
    localStorage.setItem('workanywhere-provider', 'codex');
    window.EventSource = class extends EventTarget { readyState = 1; close() {} };
    const interval = window.setInterval.bind(window);
    window.setInterval = (fn, ms, ...args) => {
      if (ms === 2500) { window.tickSync = fn; return 0; }
      return interval(fn, ms, ...args);
    };
  });
  await page.route('**/*', async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: fs.readFileSync('apps/mobile/index.html') });
    if (path === '/assets/markdown-it.min.js') return route.fulfill({ contentType: 'application/javascript', body: fs.readFileSync('apps/mobile/vendor/markdown-it.min.js') });
    if(path==='/api/inbox/users')return route.fulfill({json:{users:[{id:'wanli',label:'Wanli'},{id:'other',label:'Other'}],forward_capabilities:{version:1,prepare:true}}});
    if(path==='/api/inbox/prepare'){
      const body=req.postDataJSON(),selected=[...(state.olderMessages||[]),...messages].filter(item=>body.message_ids.includes(item.id));
      const packet={id:'b'.repeat(32),expires_at:Date.now()/1000+3600,package:{version:1,messages:selected.map(item=>({...item,attachments:[]})),assets:[],issues:[]}};
      state.prepared=packet;return route.fulfill({json:packet});
    }
    if(path==='/api/inbox/send'){state.sent ||= [];state.sent.push(req.postDataJSON());if(state.failSend)return route.fulfill({status:503,json:{error:'test unavailable'}});return route.fulfill({json:{ok:true,id:'test'}})}
    if (path === '/api/codex/projects' && state.projectsHold) await state.projectsHold;
    if(path==='/api/codex/projects'&&state.withMirror){
      const machine=new URL(req.url()).searchParams.get('machine')||'win';
      return route.fulfill({json:{provider:'multi',desktop_ui:true,machine,machines:[{id:'win',label:'Windows'},{id:'mirror',label:'Mirror'}],providers:[{id:'codex',ready:true}],projects:[{id:'p',name:'Project',provider:'codex',threads:[{id:tid,title:machine==='mirror'?'Mirror source':'Windows source',provider:'codex',status:{type:'idle'},updated_at:100}]}]}});
    }
    if (path === '/api/codex/projects') return route.fulfill({ json: { provider: 'multi', desktop_ui:desktop, ...(desktop?{machine:'win',machines:[{id:'win',label:'Windows'}]}:{}), providers: [{ id: 'codex', ready: true }], projects: [
      { id: 'p', name: 'Project', provider: 'codex', threads: [{ id: tid, title: 'Codex sync', provider: 'codex', status: { type: 'idle' }, updated_at: 100 }] }
    ] } });
    if (path.endsWith('/turns')) {
      assert.equal(req.postDataJSON().text, text); state.posts++; state.status = 'waiting';
      return route.fulfill({ json: { job_id: job, thread_id: tid, status: 'waiting' } });
    }
    if (path.includes('/jobs/')) return route.fulfill({ json: { id: job, thread_id: tid, status: state.status } });
    if(path.includes('/attachments/')){if(state.imageHold)await state.imageHold;return route.fulfill({contentType:'image/png',body:syntheticImage})}
    if (path.includes('/threads/')) {
      state.reads++;
      if(state.historyHold)await state.historyHold;
      const older=new URL(req.url()).searchParams.get('cursor');
      if(older){state.oldReads=(state.oldReads||0)+1;if(state.olderError)return route.fulfill({status:503,json:{error:'synthetic offline'}});if(state.olderHold)await state.olderHold;return route.fulfill({json:{messages:state.olderMessages||[],next_cursor:null,queued_instructions:[]}})}
      const queue = state.status === 'waiting' ? [{ id: job, preview: text }] : [];
      return route.fulfill({ json: { messages, next_cursor: state.nextCursor||null, queued_instructions: queue } });
    }
    return route.fulfill({ json: {} });
  });
  await page.goto('http://workanywhere.test/');
  await page.waitForFunction(() => projects.length);
  await page.evaluate(id => {const found = findThread(id); return openThread(found.project, found.thread);}, tid);
  await page.locator('[data-message-id="answer"]').waitFor();
  return { page, state, messages, text, errors };
}

async function checkSelection(browser,width,desktop=false){
 const {page,state,errors}=await openCodex(browser,width,desktop);
 try{
  await page.locator('[data-message-id="answer"] .forward-message').click();
  await page.locator('#forwardSelectionBar').waitFor();
  assert.equal(await page.locator('.forward-select').count(),2);
  assert.equal(await page.locator('.forward-select:checked').count(),1);
  await page.locator('[data-message-id="earlier"] .forward-select').check();
  assert.match(await page.locator('#forwardSelectionCount').innerText(),/2/);
  fs.mkdirSync('artifacts/forward-selection',{recursive:true});
  await page.screenshot({path:'artifacts/forward-selection/selection-'+width+'.png',animations:'disabled'});
  await page.locator('#forwardSelectionNext').click();
  assert.equal(await page.locator('#forwardPreview').inputValue(),'[消息 1 · 用户]\n继续分析\n\n[消息 2 · 助手]\n上一轮完成');
  await page.locator('#forwardTo').selectOption('wanli');
  await page.locator('#forwardCancel').click();
  assert.equal((state.sent||[]).length,0);
  await page.locator('#forwardSelectionNext').click();
  assert.equal(await page.locator('#forwardTo').inputValue(),'wanli','recipient remains selected when returning to choose more messages');
  state.failSend=true;
  await page.locator('#forwardSend').click();
  await page.locator('#forwardError').filter({hasText:'test unavailable'}).waitFor();
  assert.equal(await page.locator('.forward-select:checked').count(),2);
  fs.mkdirSync('artifacts/forward-selection',{recursive:true});
  await page.screenshot({path:'artifacts/forward-selection/dialog-'+width+'.png',animations:'disabled'});
  state.failSend=false;await page.locator('#forwardSend').click();
  await page.waitForFunction(()=>!document.getElementById('forwardDialog').open);
  assert.equal(state.sent.length,2);assert.equal(state.sent[1].to,'wanli');assert.equal(state.sent[0].request_id,state.sent[1].request_id,'an uncertain retry retains its operation ID');
  assert.equal(state.sent[1].draft_id,state.prepared.id);assert(!Object.hasOwn(state.sent[1],'text'));
  assert.deepEqual(state.prepared.package.messages.map(item=>item.id),['earlier','answer']);
  assert.equal(await page.locator('.forward-select').count(),0);
  await page.locator('[data-message-id="answer"] .forward-message').click();
  await page.locator('[data-message-id="answer"] .forward-select').uncheck();
  assert(await page.locator('#forwardSelectionNext').isDisabled());
  await page.locator('#forwardSelectionCancel').click();
  assert.equal(await page.locator('.forward-select').count(),0);
  assert.deepEqual(errors,[]);
 }finally{await page.close()}
}
async function checkCachedStartup(browser,width,notification=false){
 const {page,state}=await openCodex(browser,width,true);let releaseProjects,releaseHistory;
 try{
  state.projectsHold=new Promise(resolve=>releaseProjects=resolve);
  state.historyHold=new Promise(resolve=>releaseHistory=resolve);
  if(notification)await page.goto('http://workanywhere.test/?thread='+tid,{waitUntil:'domcontentloaded'});
  else await page.reload({waitUntil:'domcontentloaded'});
  await page.locator('[data-message-id="answer"] .forward-message').waitFor();
  await page.locator('[data-message-id="answer"] .forward-message').click();
  assert.equal(await page.locator('.forward-select:checked').count(),1,'cached message can enter selection');
  await page.locator('#reply').fill('Keep this draft');
  releaseHistory();releaseProjects();
  await page.waitForFunction(()=>!projectBusy&&!historyBusy);
  assert(await page.locator('#forwardSelectionBar').isVisible(),'startup refresh must retain active selection');
  assert.equal(await page.locator('.forward-select:checked').count(),1,'fresh history must retain selected stable ID');
  assert.match(await page.locator('#forwardSelectionCount').innerText(),/1/);
  assert.equal(await page.locator('#reply').inputValue(),'Keep this draft','same-target recovery preserves the draft');
 }finally{releaseHistory?.();releaseProjects?.();await page.close()}
}
async function checkNotificationMachine(browser,width){
 const {page,state}=await openCodex(browser,width,true);
 try{
  state.withMirror=true;await page.evaluate(()=>loadProjects(true));
  await page.locator('[data-message-id="answer"] .forward-message').click();
  await page.locator('#reply').fill('Windows draft must not travel');
  await page.evaluate(id=>openFromNotification(id,'mirror'),tid);
  assert.equal(await page.locator('#threadTitle').innerText(),'Mirror source','same UUID notification opens the requested machine');
  assert.equal(await page.locator('.forward-select:checked').count(),0,'different source clears the old selection');
  assert.equal(await page.locator('#forwardSelectionBar').isVisible(),false);
  assert.equal(await page.locator('#reply').inputValue(),'','different source does not inherit the old draft');
 }finally{await page.close()}
}
async function checkPointerRefresh(browser,width){
 const {page,messages}=await openCodex(browser,width,true);
 try{
  const button=page.locator('[data-message-id="earlier"] .forward-message');
  const box=await button.boundingBox();assert(box);
  await page.mouse.move(box.x+box.width/2,box.y+box.height/2);await page.mouse.down();
  messages.push({id:'new-answer',role:'assistant',text:'Background update'});
  await page.evaluate(()=>loadHistory(false,true));
  await page.evaluate(()=>refreshCopyGroups());
  await page.mouse.up();
  assert.equal(await page.locator('.forward-select:checked').count(),1,'history regrouping between pointer down/up must not swallow the click');
  assert(await page.locator('#forwardSelectionBar').isVisible());
 }finally{await page.close()}
}
async function checkImagePointer(browser,width){
 const {page,state,messages}=await openCodex(browser,width,true);let releaseImage;
 try{
  await page.locator('.chat').evaluate(node=>Promise.all(node.getAnimations().map(animation=>animation.finished)));
  state.imageHold=new Promise(resolve=>releaseImage=resolve);
  messages[0].attachments=[{id:'c'.repeat(32),kind:'image',name:'synthetic.png',mime_type:'image/png',size:syntheticImage.length,sha256:'0'.repeat(64)}];
  await page.evaluate(()=>loadHistory(false,true));
  await page.locator('[data-message-id="earlier"] .message-asset img').waitFor({state:'attached'});
  const button=page.locator('[data-message-id="earlier"] .forward-message'),box=await button.boundingBox();assert(box);
  await page.mouse.move(box.x+box.width/2,box.y+box.height/2);await page.mouse.down();releaseImage();
  await page.waitForFunction(()=>document.querySelector('[data-message-id="earlier"] .message-asset img')?.naturalWidth===320);
  const after=await button.boundingBox();
  assert(after&&Math.abs(after.x+after.width/2-box.x-box.width/2)<=1&&Math.abs(after.y+after.height/2-box.y-box.height/2)<=1,'attachment load keeps the action target center in place: '+JSON.stringify({width,before:box,after}));
  await page.mouse.up();
  assert.equal(await page.locator('.forward-select:checked').count(),1,'image completion between press and release must not swallow forwarding: '+JSON.stringify({width,before:box,after}));
  fs.mkdirSync('artifacts/forward-image-actions',{recursive:true});await page.screenshot({path:'artifacts/forward-image-actions/actions-'+width+'.png'});
 }finally{releaseImage?.();await page.close()}
}
async function checkPrecedingImage(browser,width){
 const {page,state,messages}=await openCodex(browser,width,true);let release;
 try{
  state.imageHold=new Promise(resolve=>release=resolve);
  messages[0].text='Previous image';messages[0].attachments=[{id:'d'.repeat(32),kind:'image',name:'previous.png',mime_type:'image/png',size:syntheticImage.length,sha256:'0'.repeat(64)}];
  messages.splice(1,0,...Array.from({length:18},(_,i)=>({id:'filler-'+i,role:'user',text:'Earlier long message '+i+'\n'+('Context line\n'.repeat(4))})));
  await page.evaluate(()=>loadHistory(false,true));
  await page.locator('[data-message-id="earlier"] img').evaluate(img=>{img.loading='eager'});
  const button=page.locator('[data-message-id="answer"] .forward-message');await button.scrollIntoViewIfNeeded();
  const box=await button.boundingBox();await page.mouse.move(box.x+box.width/2,box.y+box.height/2);await page.mouse.down();release();
  await page.waitForFunction(()=>document.querySelector('[data-message-id="earlier"] img')?.naturalWidth===320);
  const after=await button.boundingBox();await page.mouse.up();
  assert(after&&Math.abs(after.y-box.y)>50,'fixture must move the action during the press');
  assert.equal(await page.locator('.forward-select:checked').count(),1,'preceding image completion must not swallow selection');
 }finally{release?.();await page.close()}
}
async function checkActionInputs(browser,width){
 const {page}=await openCodex(browser,width,true);
 try{
  const button=page.locator('[data-message-id="answer"] .forward-message');
  await button.evaluate(node=>Promise.all(node.closest('.chat').getAnimations().map(a=>a.finished)));
  const box=await button.boundingBox(),x=box.x+box.width/2,y=box.y+box.height/2;
  await page.mouse.move(x,y);await page.mouse.down();await page.mouse.move(x-40,y);await page.mouse.move(x,y);await page.mouse.up();
  assert.equal(await page.locator('.forward-select:checked').count(),0,'dragging away then returning must not activate');
  for(const key of ['Enter','Space']){
   await button.press(key);assert.equal(await page.locator('.forward-select:checked').count(),1,'keyboard '+key+' still activates');
   await page.locator('#forwardSelectionCancel').click();
  }
  await page.mouse.move(x,y);await page.mouse.down();
  await button.dispatchEvent('pointercancel',{pointerId:1,isPrimary:true,pointerType:'mouse'});
  await page.mouse.up();
  assert.equal(await page.locator('.forward-select:checked').count(),0,'cancelled pointer must not activate');
  await button.click();assert.equal(await page.locator('.forward-select:checked').count(),1,'next normal click recovers after cancel');
 }finally{await page.close()}
}
async function checkTouchInputs(browser){
 const {page,messages}=await openCodex(browser,390,true,true);
 try{
  messages.splice(1,0,...Array.from({length:20},(_,i)=>({id:'touch-'+i,role:'user',text:'Touch scroll '+i+'\n'+('Context line\n'.repeat(4))})));
  await page.evaluate(()=>loadHistory(false,true));
  const button=page.locator('[data-message-id="answer"] .forward-message');
  await button.tap();assert.equal(await page.locator('.forward-select:checked').count(),1,'touch tap activates selection');
  await page.locator('#forwardSelectionCancel').click();
  await button.scrollIntoViewIfNeeded();const box=await button.boundingBox(),x=box.x+box.width/2,y=box.y+box.height/2;
  const beforeScroll=await page.locator('#history').evaluate(node=>node.scrollTop);
  const cdp=await page.context().newCDPSession(page);
  await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
  for(let i=1;i<=5;i++)await cdp.send('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[{x,y:y+20*i}]});
  await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
  await page.waitForFunction(top=>Math.abs(document.getElementById('history').scrollTop-top)>10,beforeScroll);
  assert.equal(await page.locator('.forward-select:checked').count(),0,'touch scroll from action button must not activate');
 }finally{await page.close()}
}
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});try{for(const width of [1280,390]){await checkSelection(browser,width);await checkSelection(browser,width,true);await checkCachedStartup(browser,width);await checkCachedStartup(browser,width,true);await checkNotificationMachine(browser,width);await checkPointerRefresh(browser,width);await checkImagePointer(browser,width);await checkPrecedingImage(browser,width);await checkActionInputs(browser,width)}await checkTouchInputs(browser);console.log('PASS desktop/CLI at 1280/390: selection, ordered bundle, cancel/retry, cached startup, late same-target notification, same-UUID routing and pointer clicks during regroup/own and preceding image completion, drag/cancel, keyboard and touch')}finally{await browser.close()}})().catch(e=>{console.error(e);process.exitCode=1});

const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// One login, several machines: the cloud lists them on every project answer and routes ?machine=<id>.
// The page shows one machine at a time, keeps each machine's caches and unread marks apart, and tells
// on the switch what the other machine is doing.
const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
const thread=(n,title,provider,updated,extra={})=>({id:id(n),title,provider,model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:updated,...extra});
const providers=[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}];
const both=[{id:'217',label:'217'},{id:'218',label:'218'}];
const lists={
 '217':{provider:'multi',device:'217',providers,projects:[{id:'c-wa',name:'work-anywhere',provider:'claude',root:'/home/u/work-anywhere',threads:[thread(1,'Fix sync on 217','claude',300)]}]},
 '218':{provider:'multi',device:'218',providers,projects:[{id:'c-jev',name:'jev-rivals',provider:'claude',root:'/home/u/jev-rivals',threads:[thread(2,'Train on 218','claude',400)]}]},
};
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 let machines=both;const offline=new Set(),held=new Map(),errors=[];let requests=[],postHold=null,withForm=false;
 const openPage=async(storage={})=>{
  const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(storage=>{
   window.eventUrls=[];window.EventSource=class extends EventTarget{constructor(url){super();window.eventUrls.push(url)}close(){}};
   if(!sessionStorage.getItem('test-seeded')){sessionStorage.setItem('test-seeded','1');for(const [key,value] of Object.entries(storage))localStorage.setItem(key,value)}
  },storage);
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url()),path=url.pathname,machine=url.searchParams.get('machine');
   if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
   if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
   requests.push({path,machine,method:route.request().method()});
   const name=machine||machines[0].id;
   if(!machines.some(m=>m.id===name))return route.fulfill({status:404,json:{error:'没有这台机器',machines}});
   if(path==='/api/codex/machine-name'){
    const {label}=route.request().postDataJSON();
    machines=machines.map(m=>m.id!==name?m:label?{id:m.id,label,default_label:m.default_label||m.label}:{id:m.id,label:m.default_label||m.label});
    return route.fulfill({json:{machines}});
   }
   if(path==='/api/codex/projects'){
    if(held.has(name))await held.get(name);
    if(offline.has(name))return route.fulfill({status:503,json:{error:'本机 Codex 未连接',online:false,machines,machine:name}}).catch(()=>{});
    return route.fulfill({json:{...lists[name==='default'?'217':name],machines,machine:name}}).catch(()=>{});
   }
   if(path==='/api/codex/models')return route.fulfill({json:{models:[{id:'default',name:'默认',provider:'claude'}]}});
   if(path.startsWith('/api/codex/jobs/'))return route.fulfill({json:{status:'waiting',thread_id:id(2)}});
   if(path.endsWith('/turns')&&route.request().method()==='POST'){if(postHold)await postHold;return route.fulfill({json:{job_id:'c'.repeat(32),thread_id:id(1)}}).catch(()=>{})}
   // A form to answer puts its session under 未读消息, so only the last part, about forms, has one.
   if(path==='/api/codex/threads/'+id(1)&&withForm)return route.fulfill({json:{messages:[{id:'q1',role:'assistant',text:'Pick one',questions:[{title:'Which?',options:['A','B']}]}],next_cursor:null}});
   if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
   return route.fulfill({json:{}});
  });
  return page;
 };
 const names=page=>page.locator('#projects details.project > summary .project-name').allTextContents();
 const switchText=(page,name)=>page.locator('#machineSwitch button[data-machine="'+name+'"]').innerText();
 const pressed=page=>page.locator('#machineSwitch button[aria-pressed="true"]').getAttribute('data-machine');
 // The dot before a machine's name tells whether it is connected; with several machines the status line is hidden.
 const dot=(page,name)=>page.locator('#machineSwitch button[data-machine="'+name+'"] .machine-dot').getAttribute('data-state');
 const label=(page,name)=>page.locator('#machineSwitch button[data-machine="'+name+'"]').getAttribute('aria-label');
 const codexRequests=()=>requests.filter(r=>r.path.startsWith('/api/codex/'));
 // Requests for the machine on screen, leaving out the background poll of the other machine's list.
 const screenRequests=other=>codexRequests().filter(r=>!(r.path==='/api/codex/projects'&&r.machine===other));

 // A single machine (the admin, or this account before the second machine is added): the device bar (the admin's e042f1d
 // shows it for one machine too, beside his Team share button) holds that machine alone, in place of the status line.
 machines=[{id:'default',label:'default'}];
 let page=await openPage();await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.deepEqual(await page.locator('#machineSwitch button').evaluateAll(list=>list.map(b=>[b.dataset.machine,b.getAttribute('aria-pressed'),b.getAttribute('aria-label')])),
  [['default','true','217 · 已连接']],'one machine, one button');
 assert.equal(await page.locator('#connection').isVisible(),false,'the device bar replaces the status line');
 assert.ok(codexRequests().length&&codexRequests().every(r=>r.machine===null),'one machine: requests carry no machine');
 assert.ok((await page.evaluate(()=>window.eventUrls)).every(u=>!u.includes('machine=')));
 await page.close();

 // Two machines, first visit: the cloud's first machine answers, and the page remembers the list.
 machines=both;requests=[];
 page=await openPage();await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.equal(await page.locator('#machineSwitch').isVisible(),true);
 assert.equal(await pressed(page),'217');
 assert.deepEqual(await names(page),['work-anywhere']);
 assert.equal(await page.locator('#connection').innerText(),'217 已连接');
 assert.equal(await page.locator('#connection').isVisible(),false,'several machines hide the status line');
 assert.equal(await dot(page,'217'),'online');
 assert.equal(await switchText(page,'217'),'217');
 assert.equal(await label(page,'217'),'217 · 已连接');
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-machine')),'217');

 // Switching shows 218's sessions; every later request and the live events name 218.
 requests=[];
 let hold218;held.set('218',new Promise(resolve=>hold218=resolve));
 await page.locator('#machineSwitch button[data-machine="218"]').click();
 await page.waitForFunction(()=>document.querySelector('#machineSwitch button[data-machine="218"] .machine-dot')?.dataset.state==='pending');
 assert.equal(await label(page,'218'),'218 · 正在连接');
 hold218();held.delete('218');
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='218 已连接');
 assert.equal(await dot(page,'218'),'online');
 assert.equal(await pressed(page),'218');
 assert.deepEqual(await names(page),['jev-rivals']);
 assert.ok(screenRequests('217').length&&screenRequests('217').every(r=>r.machine==='218'),JSON.stringify(codexRequests()));
 assert.ok((await page.evaluate(()=>window.eventUrls.at(-1))).includes('machine=218'));
 await page.locator('#newButton').click();
 assert.equal(await page.locator('#newDialog h2').innerText(),'新建会话 · 218');
 await page.locator('#newCancel').click();
 // Each machine keeps its own snapshot; the first machine keeps the old key names.
 const keys=await page.evaluate(()=>Object.keys(localStorage));
 assert.ok(keys.includes('workanywhere-swr-projects')&&keys.includes('workanywhere-swr-projects:218'),keys.join());

 // Change a display name, then open the same machine's task dialog and reload with the stable ID.
 await page.locator('#settingsButton').click();
 assert.equal(await page.inputValue('#machineNameTarget'),'218');
 await page.fill('#machineNameInput','训练服务器');
 await page.click('#machineNameSave');
 await page.waitForFunction(()=>document.getElementById('machineNameStatus').textContent==='名称已保存。');
 await page.click('#settingsClose');
 assert.equal(await switchText(page,'218'),'训练服务器');
 assert.equal(await pressed(page),'218');
 await page.click('#newButton');assert.equal(await page.innerText('#newDialog h2'),'新建会话 · 训练服务器');await page.click('#newCancel');
 await page.reload();await page.waitForSelector('.project summary');
 assert.equal(await switchText(page,'218'),'训练服务器');
 await page.click('#settingsButton');await page.click('#machineNameReset');
 await page.waitForFunction(()=>document.getElementById('machineNameStatus').textContent==='已恢复默认名称。');
 await page.click('#settingsClose');assert.equal(await switchText(page,'218'),'218');
 // The choice survives a reload.
 requests=[];await page.reload();await page.waitForSelector('.project summary');
 assert.equal(await pressed(page),'218');
 assert.ok(screenRequests('217').length&&screenRequests('217').every(r=>r.machine==='218'),'after reload requests still go to 218');
 assert.deepEqual(await names(page),['jev-rivals']);

 // A slow answer from the machine just left never lands on the new machine's screen.
 let release;held.set('218',new Promise(resolve=>release=resolve));
 await page.evaluate(()=>queueSync({projects:true}));await page.waitForTimeout(200);
 await page.locator('#machineSwitch button[data-machine="217"]').click();
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='217 已连接');
 release();held.delete('218');await page.waitForTimeout(300);
 assert.deepEqual(await names(page),['work-anywhere'],'218 answer arriving late is dropped');
 assert.equal(await page.locator('#connection').innerText(),'217 已连接');

 // A job sent on 218 is still polled on 218 after switching to 217, so it is not reported as lost.
 await page.locator('#machineSwitch button[data-machine="218"]').click();
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='218 已连接');
 await page.evaluate(()=>{jobId='b'.repeat(32);jobThreadId=null;jobIsNew=false;jobProjectId=null;return pollJob()});
 assert.equal(await page.evaluate(()=>trackedJobs['b'.repeat(32)].machine),'218');
 await page.locator('#machineSwitch button[data-machine="217"]').click();
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='217 已连接');
 requests=[];await page.evaluate(()=>pollTrackedJobs());
 const jobPolls=requests.filter(r=>r.path==='/api/codex/jobs/'+'b'.repeat(32));
 assert.ok(jobPolls.length&&jobPolls.every(r=>r.machine==='218'),JSON.stringify(jobPolls));
 // The other machine's activity shows on its button, without redrawing the sidebar on screen.
 await page.evaluate(()=>{document.querySelector('#projects details.project').dataset.mark='kept'});
 lists['218'].projects[0].threads[0]={...lists['218'].projects[0].threads[0],status:{type:'active'},runtime_phase:'running'};
 await page.evaluate(()=>pollOtherMachines());
 assert.equal(await switchText(page,'218'),'218 · 运行 1');
 assert.equal(await dot(page,'218'),'online');
 lists['218'].projects[0].threads[0]={...lists['218'].projects[0].threads[0],status:{type:'idle'},runtime_phase:'idle',updated_at:500};
 await page.evaluate(()=>pollOtherMachines());
 assert.equal(await switchText(page,'218'),'218 · 1 新');
 assert.equal(await page.locator('#projects details.project').first().getAttribute('data-mark'),'kept','background polling does not redraw the sidebar');
 // Unread marks of 218 survive while 217 is on screen and its list refreshes.
 await page.evaluate(()=>queueSync({projects:true}));await page.waitForTimeout(300);
 assert.ok(JSON.parse(await page.evaluate(()=>localStorage.getItem('working996-unread:218')))[id(2)]);
 offline.add('218');await page.evaluate(()=>pollOtherMachines());
 assert.equal(await switchText(page,'218'),'218 · 离线');
 assert.equal(await dot(page,'218'),'offline');
 offline.delete('218');

 // Switching to 218 puts that finished session in 未读消息.
 await page.locator('#machineSwitch button[data-machine="218"]').click();
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='218 已连接');
 assert.deepEqual(await page.locator('#runningTasks .thread-title').allTextContents(),['Train on 218']);
 await page.close();

 // A remembered machine that no longer exists falls back to the first one without an error.
 requests=[];
 page=await openPage({'workanywhere-machines':JSON.stringify([...both,{id:'219',label:'219'}]),'workanywhere-machine':'219'});
 await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='217 已连接');
 assert.equal(await pressed(page),'217');
 assert.deepEqual(await names(page),['work-anywhere']);
 assert.equal(await page.locator('#machineSwitch button').count(),2);
 await page.close();

 // The first machine offline on a first visit: its 503 still lists the machines, so the user can reach the other one.
 machines=both;offline.add('217');requests=[];
 page=await openPage();await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='217 未连接');
 assert.equal(await page.locator('#machineSwitch').isVisible(),true,'switch drawn from the 503');
 assert.equal(await page.locator('#machineSwitch button').count(),2);
 assert.equal(await switchText(page,'217'),'217 · 离线');
 assert.equal(await dot(page,'217'),'offline');
 assert.equal(await label(page,'217'),'217 · 离线，点按重试');
 // Pressing the offline machine on screen reads its list again; once it answers, it shows as connected.
 offline.delete('217');
 const before=requests.filter(r=>r.path==='/api/codex/projects'&&r.machine==='217').length;
 await page.locator('#machineSwitch button[data-machine="217"]').click();
 await page.waitForFunction(()=>document.querySelector('#machineSwitch button[data-machine="217"] .machine-dot')?.dataset.state==='online');
 assert.ok(requests.filter(r=>r.path==='/api/codex/projects'&&r.machine==='217').length>before,'retry reads the list again');
 assert.equal(await switchText(page,'217'),'217');
 await page.locator('#machineSwitch button[data-machine="218"]').click();
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='218 已连接');
 assert.deepEqual(await names(page),['jev-rivals']);
 offline.delete('217');await page.close();

 // The removed-machine fallback reopens the live events for the machine it lands on.
 page=await openPage({'workanywhere-machines':JSON.stringify([...both,{id:'219',label:'219'}]),'workanywhere-machine':'219'});
 await page.goto('http://workanywhere.test/');
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='217 已连接');
 assert.equal(await page.evaluate(()=>eventStream!==null),true,'event stream open after fallback');
 assert.ok((await page.evaluate(()=>window.eventUrls.at(-1)||'')).includes('machine=217'));
 await page.close();

 // A question form posted on 217 is recorded on 217 even when the user switches to 218 during the POST.
 // Once the list's prefetch has read it, the session waiting for an answer sits under 未读消息 as 待回答.
 withForm=true;
 page=await openPage();await page.goto('http://workanywhere.test/');
 await page.evaluate(()=>{for(const key of Object.keys(localStorage))if(key.startsWith('workanywhere-answered'))localStorage.removeItem(key)});
 const waiting=page.locator('#runningTasks .thread[data-thread-id="'+id(1)+'"]');
 assert.match(await waiting.innerText(),/待回答/);
 await waiting.click();
 await page.waitForSelector('.question-form');
 await page.locator('.question-form input[type=radio]').first().check();
 let releasePost;postHold=new Promise(resolve=>releasePost=resolve);
 await page.locator('.question-form button[type=submit]').click();await page.waitForTimeout(200);
 await page.locator('#machineSwitch button[data-machine="218"]').click();
 await page.waitForFunction(()=>document.querySelector('#connection').textContent==='218 已连接');
 releasePost();postHold=null;await page.waitForTimeout(300);
 assert.equal(await page.evaluate(()=>trackedJobs['c'.repeat(32)]?.machine),'217');
 assert.equal(await page.evaluate(()=>localStorage.getItem('workanywhere-swr-thread:218')?.includes('Which')??false),false,'no sent text on 218 cache');
 await page.close();

 assert.deepEqual(errors,[]);
 console.log('ok');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});

const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace, relayed device "217/130"): removing the device on screen switches to its host at once
// instead of reading the removed device ~8 times a second, and a device on screen that keeps answering 404 while the
// cloud still lists it is retried with a pause.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[],log=[];
 const tid=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
 const thread=(n,title)=>({id:tid(n),title,provider:'claude',model:'default',status:{type:'idle'},runtime_phase:'idle',queued_count:0,updated_at:300});
 const providers=[{id:'claude',name:'Claude Code',ready:true}];
 const full=[{id:'217',label:'217'},{id:'218',label:'218'},{id:'217/130',label:'130'}];
 const lists={'217':[{id:'p217',name:'proj-on-217',provider:'claude',root:'/a',threads:[thread(1,'217 的会话')]}],
  '218':[{id:'p218',name:'proj-on-218',provider:'claude',root:'/b',threads:[thread(2,'218 的会话')]}],
  '217/130':[{id:'p130',name:'proj-on-130',provider:'claude',root:'/c',threads:[thread(3,'130 的会话')]}]};
 const owner={[tid(1)]:'217',[tid(2)]:'218',[tid(3)]:'217/130'};
 let listed=full,removed=false,keepListing=false;
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>void d.accept());
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.route('**/*',async route=>{
  const request=route.request(),url=new URL(request.url()),path=url.pathname,machine=url.searchParams.get('machine')||'217';
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path.startsWith('/api/'))log.push({path,machine,method:request.method()});
  if(path==='/api/codex/projects'){
   // After the removal 217's bridge answers 404 for the device; the cloud lists it until it reads 217's list again.
   if(machine==='217/130'&&removed)return route.fulfill({status:404,json:{error:'没有这台内网设备',machines:listed,machine}});
   if(machine==='217'&&removed&&!keepListing)listed=full.slice(0,2);
   return route.fulfill({json:{provider:'multi',device:machine,providers,projects:lists[machine],machines:listed,machine}});
  }
  if(path==='/api/codex/relays'&&request.method()==='GET')return route.fulfill({json:{relays:machine==='217'&&!removed?[{id:'130',label:'130',online:true,address:'u@10.0.0.130'}]:[]}});
  if(path.endsWith('/remove')){removed=true;return route.fulfill({json:{relays:[]}})}
  if(path.startsWith('/api/codex/threads/')){const id=path.split('/')[4];if(owner[id]!==machine)return route.fulfill({status:404,json:{error:'Not found'}});return route.fulfill({json:{messages:[{id:'m'+id.slice(-1),role:'assistant',text:'来自 '+machine}],next_cursor:null}})}
  return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 const sleep=ms=>new Promise(r=>setTimeout(r,ms));
 const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
 const snap=()=>page.evaluate(()=>({current:currentMachine,pressed:document.querySelector('#machineSwitch [aria-pressed="true"]')?.dataset.machine,projects:projects.map(p=>p.name),
  sidebar:[...document.querySelectorAll('#projects .thread')].map(b=>b.dataset.threadId.slice(-1)),saved217:JSON.parse(localStorage.getItem('workanywhere-swr-projects')||'null')?.projects?.map(p=>p.name)}));
 await page.evaluate(()=>switchMachine('217/130'));await page.waitForFunction(()=>projects[0]?.name==='proj-on-130');await frames();
 assert.deepEqual(await snap(),{current:'217/130',pressed:'217/130',projects:['proj-on-130'],sidebar:['3'],saved217:['proj-on-217']});

 // Removing the device on screen: switch to its host at once, no burst of 404s.
 await page.click('#settingsButton');await page.waitForSelector('#relayList li button');
 log.length=0;
 await page.click('#relayList li button');
 await page.waitForFunction(()=>currentMachine==='217'&&projects[0]?.name==='proj-on-217');await sleep(2500);
 const deviceReads=log.filter(r=>r.path==='/api/codex/projects'&&r.machine==='217/130').length;
 assert.ok(deviceReads<=1,'at most one read of the removed device, got '+deviceReads);
 assert.deepEqual(await page.locator('#machineSwitch button').evaluateAll(b=>b.map(x=>x.dataset.machine)),['217','218'],'the removed device leaves the switch');
 await page.click('#settingsClose');

 // A device on screen that answers 404 while the cloud still lists it (here: it keeps listing it) is retried with a pause.
 listed=full;keepListing=true;await page.evaluate(()=>loadProjects(true));
 await page.waitForFunction(()=>machines.some(m=>m.id==='217/130'));
 await page.evaluate(()=>switchMachine('217/130'));
 log.length=0;await sleep(3000);
 const loopReads=log.filter(r=>r.path==='/api/codex/projects'&&r.machine==='217/130').length;
 assert.ok(loopReads<=3,'a 404 is retried with a pause, got '+loopReads+' reads in 3 s');
 assert.equal(await page.evaluate(()=>currentMachine),'217/130');

 assert.deepEqual(errors,[]);
 console.log('PASS: removing the relayed device on screen switches to its host at once; repeated 404s are retried with a pause');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});

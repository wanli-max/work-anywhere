const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// Regression (CLI workspace, relayed device "217/130"):
// 1. The cloud's machine list can lack 217/130 for a moment (right after it restarts) while 217/130 still answers: the
//    page stays on 130 instead of switching to 217 with 130's list (which stored 130's data as 217's).
// 2. If the machine on screen does change while a list is read, that answer is dropped and the new machine is read.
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
 let listed=full,omitMachine=false;
 const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','claude')});
 await page.route('**/*',async route=>{
  const request=route.request(),url=new URL(request.url()),path=url.pathname,machine=url.searchParams.get('machine')||'217';
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path.startsWith('/api/'))log.push({path,machine,method:request.method()});
  if(path==='/api/codex/projects'){
   return route.fulfill({json:{provider:'multi',device:machine,providers,projects:lists[machine],machines:listed,...(omitMachine?{}:{machine})}});
  }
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

 // 1. The list lacks 217/130 for a moment while 217/130 answers: stay on 130, and 217's saved list is untouched.
 listed=full.slice(0,2);
 await page.evaluate(()=>loadProjects(true));await sleep(300);await frames();
 assert.deepEqual(await snap(),{current:'217/130',pressed:'217/130',projects:['proj-on-130'],sidebar:['3'],saved217:['proj-on-217']},'the machine that answered stays on screen');
 listed=full;

 // 2. An answer that moves the page to another machine (here: an older cloud that does not say which machine answered)
 //    is dropped, and the new machine's list is read.
 listed=full.slice(0,2);omitMachine=true;
 await page.evaluate(()=>loadProjects(true));
 await page.waitForFunction(()=>currentMachine==='217'&&projects[0]?.name==='proj-on-217');await sleep(200);await frames();
 assert.deepEqual(await snap(),{current:'217',pressed:'217',projects:['proj-on-217'],sidebar:['1'],saved217:['proj-on-217']},'217 shows its own list, and its saved list is not overwritten');
 await page.locator('#projects .thread').first().click();await page.waitForSelector('[data-message-id="m1"]');
 assert.equal(await page.locator('[data-message-id="m1"]').innerText().then(t=>t.includes('来自 217')),true,'the listed session opens');
 listed=full;omitMachine=false;

 assert.deepEqual(errors,[]);
 console.log('PASS: a relayed device that answers stays on screen though the list lacks it; a machine change mid-read drops the answer and reads the new machine');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});

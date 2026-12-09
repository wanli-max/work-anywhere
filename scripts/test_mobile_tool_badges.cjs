const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
// The tool switch shows, per tool on this machine, how many sessions have a reply not yet seen and whether a task
// runs, so a new reply in another tool is visible without switching to it.
(async()=>{
 const browser=await chromium.launch({...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{}),headless:true});
 try{
 const errors=[];
 const id=n=>'00000000-0000-4000-8000-'+String(n).padStart(12,'0');
 const thread=(n,provider,running=false)=>({id:id(n),title:'Task '+n,provider,model:'default',status:{type:running?'active':'idle'},runtime_phase:running?'running':'idle',queued_count:0,updated_at:300+n});
 const project=(provider,threads)=>({id:'p-'+provider,name:provider+'-proj',provider,root:'/home/u/'+provider,threads});
 const listing={provider:'multi',device:'217',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini',ready:true}],
  projects:[project('codex',[thread(1,'codex'),thread(2,'codex'),thread(3,'codex')]),project('claude',[thread(4,'claude',true),thread(5,'claude')]),project('gemini',[thread(6,'gemini')])]};
 const unread={[id(1)]:301,[id(2)]:302,[id(5)]:305};
 const page=await browser.newPage({viewport:{width:390,height:800}});page.setDefaultTimeout(5000);
 page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(marks=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','gemini');
  if(!sessionStorage.getItem('seeded')){sessionStorage.setItem('seeded','1');localStorage.setItem('working996-unread',JSON.stringify(marks));localStorage.setItem('working996-seen','{}')}},unread);
 await page.route('**/*',async route=>{
  const path=new URL(route.request().url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path==='/api/codex/projects')return route.fulfill({json:listing});
  if(path.startsWith('/api/codex/threads/'))return route.fulfill({json:{messages:[{id:'a1',role:'assistant',text:'done'}],next_cursor:null}});
  return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForFunction(()=>projects.length>0);
 const tool=name=>page.locator('#providerSwitch button[data-provider="'+name+'"]');
 // Read the badges whether or not the sidebar is on screen (on a phone it hides while a session is open).
 const shown=node=>node.evaluate(n=>!n.classList.contains('hidden'));
 const badge=async name=>{const node=tool(name).locator('.tool-unread');return await node.count()&&await shown(node)?await node.textContent():''};
 const running=async name=>{const node=tool(name).locator('.tool-running');return Boolean(await node.count()&&await shown(node))};
 await page.waitForFunction(()=>document.querySelector('#providerSwitch [data-provider="codex"] .tool-unread'));

 // Gemini is on screen, but Codex and Claude say they have new replies; Claude also has a task running.
 assert.deepEqual([await badge('codex'),await badge('claude'),await badge('gemini')],['2','1','']);
 assert.deepEqual([await running('codex'),await running('claude'),await running('gemini')],[false,true,false]);
 assert.equal(await tool('codex').getAttribute('aria-label'),'Codex · 2 条新回复');
 assert.equal(await tool('claude').getAttribute('aria-label'),'Claude Code · 1 条新回复 · 1 个运行中');
 assert.equal(await tool('gemini').getAttribute('aria-label'),'Gemini');

 // On Codex the count matches the 未读消息 section; opening one of them counts it as seen.
 await tool('codex').click();
 await page.waitForFunction(()=>document.querySelector('#runningTasks'));
 assert.equal(await page.locator('#runningTasks .activity-heading').innerText(),'运行与未读 · 2');
 await page.evaluate(n=>{const f=findThread(n);return openThread(f.project,f.thread)},id(1));
 await page.waitForFunction(()=>document.querySelector('#providerSwitch [data-provider="codex"] .tool-unread')?.textContent==='1');
 assert.equal(await badge('claude'),'1','other tools keep their counts');

 // A task that finishes turns the running dot off; the badge follows the list.
 listing.projects[1].threads[0]={...listing.projects[1].threads[0],status:{type:'idle'},runtime_phase:'idle',updated_at:900};
 await page.evaluate(()=>queueSync({projects:true}));
 await page.waitForFunction(()=>!document.querySelector('#providerSwitch [data-provider="claude"] .tool-running:not(.hidden)'));
 assert.equal(await badge('claude'),'2','the finished task is a new reply too');

 assert.deepEqual(errors,[]);
 console.log('ok');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exit(1)});

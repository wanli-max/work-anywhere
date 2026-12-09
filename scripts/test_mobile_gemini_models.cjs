const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// The Gemini model menu is exactly what agy lists (its Claude models included), after agy's default; a Claude model
// picked there is sent as agy's id, unchanged.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true});const posts=[],errors=[];page.on('pageerror',e=>errors.push(e.message));
 const gemini=[['default','Gemini 默认 · Gemini 4 Neon (High)'],['gemini-4-neon-high','Gemini 4 Neon (High)'],['gemini-pro-orchestrator','Orchestrator (Carbon)'],['claude-opus-5-5-high','Claude Opus 5.5 (High)'],['claude-sonnet-5-5-low','Claude Sonnet 5.5 (Low)']];
 const models=[{id:'default',name:'默认 · Claude Opus',provider:'claude'},{id:'opus',name:'Claude Opus',provider:'claude'},...gemini.map(([id,name])=>({id,name,provider:'gemini'}))];
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}};localStorage.setItem('workanywhere-provider','gemini')});
 await page.route('**/*',async route=>{
  const path=new URL(route.request().url()).pathname;
  if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
  if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
  if(path.endsWith('/models'))return route.fulfill({json:{models}});
  if(route.request().method()==='POST'){posts.push(route.request().postDataJSON());return route.fulfill({json:{job_id:'11111111111111111111111111111111',status:'waiting'}})}
  if(path==='/api/codex/projects')return route.fulfill({json:{provider:'multi',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:false},{id:'gemini',name:'Gemini',ready:true}],
   projects:[{id:'g',name:'Project',provider:'gemini',root:'/g',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:'default',provider:'gemini',status:{type:'idle'},updated_at:1}]}]}});
  if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
  return route.fulfill({json:{status:'waiting'}});
 });
 await page.goto('http://workanywhere.test/');await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'First',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('#modelButtonLabel')?.textContent.startsWith('Gemini 默认'));
 assert.equal(await page.locator('#modelButtonLabel').textContent(),'Gemini 默认 · Gemini 4 Neon (High)','the pill names the model the default really is');
 await page.click('#modelButton');
 assert.deepEqual(await page.locator('#modelOptions [role="menuitemradio"]').evaluateAll(items=>items.map(i=>[i.dataset.value,i.textContent])),gemini,"agy's list in agy's order, its default first, no other tool's models");
 await page.click('#modelOptions [data-value="claude-opus-5-5-high"]');
 await page.fill('#reply','hello');await page.click('#send');
 if(await page.locator('#confirmDialog').evaluate(d=>d.open))await page.click('#confirmSend');
 await page.waitForFunction(()=>!document.querySelector('#confirmDialog').open);
 assert.equal(posts.length,1);assert.equal(posts[0].model,'claude-opus-5-5-high','the Claude model goes to the bridge as agy\'s id');
 await page.setViewportSize({width:320,height:700});await page.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
 assert.deepEqual(await page.evaluate(()=>{const b=document.querySelector('#modelButton').getBoundingClientRect();return [document.documentElement.scrollWidth,b.right<=320]}),[320,true],'a long default name fits at 320px');
 assert.deepEqual(errors,[]);console.log("PASS: the Gemini menu is agy's list with its default first and named; a Claude model is sent as agy's id; 320px");
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});

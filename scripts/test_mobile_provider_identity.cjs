// Real page and temporary HTTP host; provider catalog/history/send boundary are synthetic.
// POST turns are rejected locally after recording their real browser URL/body; no model runs.
const {spawn}=require('node:child_process'),readline=require('node:readline'),fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_goal_control.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let browser,stderr='';child.stderr.on('data',d=>stderr+=d);
 try{
  const fixture=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture startup')),15000);readline.createInterface({input:child.stdout}).once('line',line=>{clearTimeout(timer);resolve(JSON.parse(line))})});
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});fs.mkdirSync('artifacts/provider-identity',{recursive:true});
  for(const width of [1280,390]){
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(7000);
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const providers=['codex','claude','gemini'],ids=Object.fromEntries(providers.map((p,i)=>[p,`${i+1}1111111-1111-4111-a111-111111111111`])),posts=[],goals=[],errors=[];let unknown=false;
   page.on('pageerror',e=>errors.push(e.message));
   await page.addInitScript(()=>{localStorage.setItem('workanywhere-provider','codex');window.EventSource=class extends EventTarget{close(){}}});
   await page.route(/\/api\/codex\/projects(?:\?|$)/,async route=>{
    const response=await route.fetch(),data=await response.json(),template=data.projects[0],thread=template.threads[0];
    await route.fulfill({json:{...data,provider:'multi',desktop_ui:true,providers:providers.map(id=>({id,ready:true})),projects:providers.map(provider=>({...template,id:'project-'+provider,name:'Project '+provider,provider:unknown&&provider==='codex'?undefined:provider,threads:[{...thread,id:ids[provider],title:'Identity '+provider,provider:unknown&&provider==='codex'?undefined:provider,model:provider+'-test',goal:provider==='codex'?{objective:'Codex only',status:'paused'}:null}]}))}});
   });
   await page.route(/\/api\/codex\/models(?:\?|$)/,route=>route.fulfill({json:{models:providers.map(provider=>({id:provider+'-test',name:provider+' model',provider}))}}));
   await page.route(/\/api\/codex\/threads\/[^/?]+(?:\?|$)/,route=>route.fulfill({json:{messages:[{id:'synthetic-assistant',role:'assistant',text:'Synthetic provider history'}],next_cursor:null}}));
   await page.route('**/api/codex/threads/*/goal*',route=>{goals.push(route.request().url());return route.fulfill({json:{goal:{objective:'Codex only',status:'paused'},runtime:{running:false}}})});
   await page.route(/\/api\/codex\/threads\/[^/]+\/turns(?:\?|$)/,route=>{posts.push({url:route.request().url(),body:route.request().postDataJSON()});return route.fulfill({status:400,json:{error:'合成路由验收拒绝；没有启动模型'}})});
   try{
    await page.goto('http://127.0.0.1:'+fixture.port);const provenance=await page.evaluate(()=>{
      const thread=data=>tagMachineProjects('host',data)[0].threads[0].provider;
      return {unknown:thread({provider:'multi',projects:[{threads:[{id:'unknown'}]}]})??null,
       inherited:thread({provider:'multi',projects:[{provider:'claude',threads:[{id:'known'}]}]}),
       single:thread({provider:'codex',projects:[{threads:[{id:'single'}]}]})};
    });assert.deepEqual(provenance,{unknown:null,inherited:'claude',single:'codex'},'provider inheritance requires an explicit single backend');await page.locator('.thread').filter({hasText:'Identity codex'}).first().click();await page.locator('#goalCard').waitFor();
    await page.locator('#reply').fill('Codex 未提交草稿');
    // Desktop filters are multi-select. Removing the selected backend closes its
    // session instead of silently leaving an invisible target behind.
    if(width===390)await page.locator('#back').click();
    await page.locator('#providerSwitch [data-provider="codex"]').click();
    assert.equal(await page.evaluate(()=>selectedThread),null,'removed provider cannot remain the send target');
    assert.equal(await page.locator('#goalCard').isVisible(),false);
    for(const provider of ['claude','gemini']){
     await page.locator('.thread').filter({hasText:'Identity '+provider}).first().click();
     assert.equal(await page.locator('#goalCard').isVisible(),false);
     assert.match(await page.locator('#reply').getAttribute('aria-label'),provider==='claude'?/Claude/:/Gemini/);
     assert.equal(await page.locator('#modelSelect').inputValue(),provider+'-test');await page.locator('.bubble.assistant > .role').filter({hasText:provider==='claude'?'Claude Code':'Gemini'}).waitFor();
     const before=goals.length;await page.locator('#reply').fill('Synthetic '+provider);await page.locator('#send').click();
     if(await page.locator('#confirmDialog').isVisible())await page.locator('#confirmSend').click();
     await page.waitForFunction(()=>document.querySelector('#composeError').textContent.includes('合成路由')||document.querySelector('#rewriteError').textContent.includes('合成路由'));
     assert.match(posts.at(-1).url,new RegExp('/threads/'+ids[provider]+'/turns'));
     assert.equal(posts.at(-1).body.model,provider+'-test');assert.equal(goals.length,before,'non-Codex send never reads Goal');
     if(await page.locator('#confirmDialog').isVisible())await page.locator('#confirmBack').click();
     await page.screenshot({path:'artifacts/provider-identity/'+provider+'-'+width+'.png'});
     if(width===390)await page.locator('#back').click();
    }
    await page.locator('#providerSwitch [data-provider="codex"]').click();await page.locator('.thread').filter({hasText:'Identity codex'}).first().click();
    assert.equal(await page.locator('#reply').inputValue(),'Codex 未提交草稿','filtering preserves the unsent draft');await page.locator('#goalCard').waitFor();
    unknown=true;await page.reload();await page.waitForFunction(()=>projects.some(p=>p.threads.some(t=>t.title==='Identity codex'&&!t.provider)));if(!await page.locator('#composerWrap').isVisible())await page.locator('.thread').filter({hasText:'Identity codex'}).first().click();await page.waitForFunction(()=>selectedThread&&!selectedThread.provider);
    assert.equal(await page.locator('#goalCard').isVisible(),false);assert(!await page.locator('#threadActivity').innerText().then(t=>t.includes('目标')));assert.equal(await page.locator('#modelButtonLabel').innerText(),'后端身份待确认');
    assert.match(await page.locator('#reply').getAttribute('aria-label'),/后端身份待确认/);
    assert.equal(await page.locator('#modelSelect option').count(),1);assert.equal(await page.locator('#modelSelect').inputValue(),'');
    await page.locator('.bubble.assistant > .role').filter({hasText:'后端身份待确认'}).waitFor();const beforeUnknown=posts.length;await page.locator('#reply').fill('Unknown identity draft');await page.locator('#send').click();
    if(await page.locator('#confirmDialog').isVisible())await page.locator('#confirmSend').click();
    await page.waitForFunction(()=>document.querySelector('#composeError').textContent.includes('身份尚未确认')||document.querySelector('#rewriteError').textContent.includes('身份尚未确认'));
    assert.equal(posts.length,beforeUnknown,'unknown identity never dispatches');assert.equal(await page.locator('#reply').inputValue(),'Unknown identity draft');
    if(await page.locator('#confirmDialog').isVisible())await page.locator('#confirmBack').click();
    await page.screenshot({path:'artifacts/provider-identity/unknown-'+width+'.png'});
    unknown=false;if(width===390)await page.locator('#back').click();await page.locator('#refresh').click();
    await page.waitForFunction(()=>projects.some(p=>p.threads.some(t=>t.title==='Identity codex'&&t.provider==='codex')));
    if(!await page.locator('#composerWrap').isVisible())await page.locator('.thread').filter({hasText:'Identity codex'}).first().click();
    await page.locator('#goalCard').waitFor();assert.match(await page.locator('#reply').getAttribute('aria-label'),/Codex/);
    assert.deepEqual(errors,[]);
   }catch(error){console.error(JSON.stringify({width,posts,goals,ui:await page.locator('#composeError,#rewriteError,#confirmDialog').allTextContents()}));throw error}finally{await context.close()}
  }
  console.log('PASS visible desktop provider filters, retained drafts, Claude/Gemini displayed models and captured send URLs, Codex return at 1280/390; send rejected synthetically, no native/model calls');
 }finally{if(browser)await browser.close();child.stdin.write('{"op":"stop"}\n');child.stdin.end();await new Promise(resolve=>child.once('exit',resolve))}
})().catch(e=>{console.error(e);process.exitCode=1});

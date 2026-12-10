// Real temporary HTTP/relay; native Goal state and execution are synthetic.
const {spawn}=require('node:child_process'),readline=require('node:readline'),fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn(process.env.PYTHON||'python',['-u','scripts/test_goal_control.py','--browser-fixture'],{stdio:['pipe','pipe','pipe']});
 let stderr='',browser;const queue=[],buffer=[];child.stderr.on('data',data=>stderr+=data);
 readline.createInterface({input:child.stdout}).on('line',line=>{const data=JSON.parse(line);queue.length?queue.shift()(data):buffer.push(data)});
 const next=()=>buffer.length?Promise.resolve(buffer.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error(stderr||'fixture timeout')),15000);queue.push(data=>{clearTimeout(timer);resolve(data)})});
 const command=data=>{const response=next();child.stdin.write(JSON.stringify(data)+'\n');return response};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;
  browser=await chromium.launch({executablePath:process.env.CHROME_PATH||undefined});
  const long='仅在合成项目内验证目标，保留路径 C:\\temp\\file.md\n'+('长目标内容 '.repeat(70));
  fs.mkdirSync('artifacts/goal-compact',{recursive:true});
  for(const width of [1280,390,320])for(const theme of ['gemini-light','gemini-dark']){
   await command({op:'state',status:'paused',objective:long,tokens_used:8270000,created_at:10,running:false});
   const context=await browser.newContext({viewport:{width,height:900}}),page=await context.newPage();page.setDefaultTimeout(7000);
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);
   const errors=[];page.on('pageerror',e=>errors.push(e.message));
   try{
    await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','codex'));
    await page.goto(base);await page.waitForFunction(()=>accountPreferencesUser&&!preferenceBusy);
    await page.locator('#settingsButton').click();await page.locator('input[name="theme"][value="'+theme+'"]').check();await page.locator('#settingsClose').click();
    await page.locator('.thread').filter({hasText:'hello'}).first().click();await page.locator('#goalCard').waitFor();
    await page.locator('.chat').evaluate(node=>Promise.all(node.getAnimations().map(a=>a.finished)));
    const before=await command({op:'peek'});
    assert(await page.locator('#goalCard').evaluate(n=>!!n.closest('#composerWrap')),'Goal belongs immediately above the input');
    async function compact(){
     const geometry=await page.evaluate(()=>{const c=document.getElementById('goalCard').getBoundingClientRect(),input=document.querySelector('#composerWrap .composer').getBoundingClientRect();return {height:c.height,gap:input.top-c.bottom,left:c.left,right:c.right,overflow:document.documentElement.scrollWidth>innerWidth}});
     assert(geometry.height<=54&&geometry.gap>=0&&geometry.gap<=12&&!geometry.overflow&&geometry.left>=0&&geometry.right<=width+1,JSON.stringify({width,theme,...geometry}));
     assert.equal(await page.locator('#goalStats').isVisible(),false,'usage does not consume the default row');
     const boxes=await page.locator('.goal-actions button:visible').evaluateAll(nodes=>nodes.map(n=>({w:n.getBoundingClientRect().width,h:n.getBoundingClientRect().height,label:n.getAttribute('aria-label'),text:n.textContent.trim()})));
     assert(boxes.every(b=>b.w>=43.99&&b.h>=43.99&&b.label&&!b.text),'icon controls retain accessible names and touch areas: '+JSON.stringify({width,theme,boxes}));
    }
    await compact();await page.screenshot({path:'artifacts/goal-compact/long-row-'+width+'-'+theme+'.png'});await page.locator('#goalObjectiveText').press('Enter');
    assert.equal(await page.locator('#goalFullObjective').innerText(),long);
    assert.match(await page.locator('#goalStats').innerText(),/8\.27M tokens/);
    const usageVisible=await page.evaluate(()=>{const usage=document.getElementById('goalStats').getBoundingClientRect(),details=document.getElementById('goalDetails').getBoundingClientRect();return usage.top>=details.top&&usage.bottom<=details.bottom&&usage.left>=details.left&&usage.right<=details.right});assert(usageVisible,'usage remains fully visible on initial expansion of a long Goal');await page.screenshot({path:'artifacts/goal-compact/long-details-'+width+'-'+theme+'.png'});
    for(const [tokens,expected] of [[0,'0 tokens'],[42,'42 tokens'],[1234,'1.2K tokens'],[1000000000,'1.00B tokens'],[null,'未提供']]){
     await command({op:'state',tokens_used:tokens});await page.locator('#goalRefreshBtn').click();
     await page.waitForFunction(expected=>document.getElementById('goalStats').textContent.includes(expected),expected);
    }
    await page.locator('#goalObjectiveText').click();await compact();
    for(const status of ['active','blocked','complete','usageLimited','budgetLimited','paused']){
     await command({op:'state',status});await page.locator('#goalObjectiveText').click();await page.locator('#goalRefreshBtn').click();
     await page.waitForFunction(status=>document.getElementById('goalStatusPill').dataset.status===status,status);
     await page.locator('#goalObjectiveText').click();await compact();
    }
    await page.locator('#goalObjectiveText').click();
    await command({op:'state',objective:'A different Goal',tokens_used:42,created_at:11});await page.locator('#goalRefreshBtn').click();
    await page.waitForFunction(()=>document.getElementById('goalSummaryText').textContent==='A different Goal'&&!document.getElementById('goalCard').classList.contains('expanded'));
    await page.locator('#goalObjectiveText').click();assert.match(await page.locator('#goalStats').innerText(),/42 tokens/);
    const after=await command({op:'peek'});assert.equal(after.writes,before.writes);assert.equal(after.starts,before.starts,'viewing statistics never starts execution');
    await page.screenshot({path:'artifacts/goal-compact/details-'+width+'-'+theme+'.png'});
    await page.locator('#goalObjectiveText').click();await page.screenshot({path:'artifacts/goal-compact/row-'+width+'-'+theme+'.png'});
    let accept=false;page.on('dialog',dialog=>accept?dialog.accept():dialog.dismiss());
    await page.locator('#goalClearBtn').click();assert((await command({op:'peek'})).goal,'cancelled clear preserves Goal');
    accept=true;await page.locator('#goalClearBtn').click();await page.locator('#goalCard').waitFor({state:'hidden'});
    assert.equal((await command({op:'peek'})).goal,null);await page.reload();await page.waitForFunction(()=>selectedThread&&!projectBusy&&!historyBusy);assert.equal(await page.locator('#goalCard').isVisible(),false);
    assert.deepEqual(errors,[]);
   }finally{await context.close()}
  }
  console.log('PASS compact Goal row 320/390/1280 light/dark: states, full details, real supplied usage/unknown/zero/update, new Goal isolation and confirmed/cancelled clear; native RPC synthetic');
 }finally{if(browser)await browser.close();if(child.exitCode===null){const stopped=new Promise(resolve=>child.once('exit',resolve));child.stdin.end('{"op":"stop"}\n');await stopped}}
})().catch(error=>{console.error(error);process.exitCode=1});

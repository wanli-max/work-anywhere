// Actual desktop Codex source -> API/relay/owned inbox copy; synthetic IPC, users and image only.
const {spawn}=require('node:child_process'),readline=require('node:readline'),assert=require('node:assert/strict'),fs=require('node:fs');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
(async()=>{
 const child=spawn('python',['-u','scripts/test_desktop_structured_attachments.py','--browser-fixture'],{stdio:['pipe','pipe','pipe'],env:{...process.env,FORWARD_UI_TEST:'1'}});
 let stderr='',browser;child.stderr.on('data',data=>stderr+=data);const values=[],waiters=[];
 readline.createInterface({input:child.stdout}).on('line',line=>{const data=JSON.parse(line);if(waiters.length)waiters.shift()(data);else values.push(data)});
 const next=()=>values.length?Promise.resolve(values.shift()):new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(stderr.slice(-1500))),15000);waiters.push(value=>{clearTimeout(timer);resolve(value)})});
 const command=async op=>{const response=next();child.stdin.write(JSON.stringify({op})+'\n');return response};
 try{
  const fixture=await next(),base='http://127.0.0.1:'+fixture.port;browser=await chromium.launch({executablePath:process.env.CHROME_PATH});
  for(const width of [1280,390]){
   await command('online');const context=await browser.newContext({viewport:{width,height:900}}),recipient=await browser.newContext({viewport:{width,height:900}});
   await context.addCookies([{name:'lab-session',value:fixture.session,domain:'127.0.0.1',path:'/'}]);await recipient.addCookies([{name:'lab-session',value:fixture.bob_session,domain:'127.0.0.1',path:'/'}]);
   const page=await context.newPage(),bob=await recipient.newPage(),errors=[];for(const tab of [page,bob]){tab.setDefaultTimeout(10000);tab.on('pageerror',error=>errors.push(error.message))}
   try{
    await page.addInitScript(()=>localStorage.setItem('workanywhere-provider','codex'));await page.goto(base+'?codex=1');await page.locator('.thread').filter({hasText:'hello'}).first().click();
    const row=page.locator('.bubble').filter({has:page.locator('[data-attachment-id="'+fixture.asset+'"]')}).first();
    await row.locator('img').waitFor();await row.scrollIntoViewIfNeeded();await page.waitForFunction(id=>document.querySelector('[data-attachment-id="'+id+'"] img')?.naturalWidth===320,fixture.asset);
    assert(!(await row.innerText()).includes('文件工具'));await page.locator('#reply').fill('retain sender draft');
    await row.locator('.forward-message').click();await page.locator('#forwardSelectionNext').click();await page.waitForFunction(()=>!document.getElementById('forwardSend').disabled);
    await page.locator('#forwardPackage img').scrollIntoViewIfNeeded();await page.waitForFunction(()=>document.querySelector('#forwardPackage img')?.naturalWidth===320);
    assert(!(await page.locator('#forwardPackage').innerText()).includes('文件工具'));
    const prepared=await page.evaluate(()=>forwardPrepared);assert.equal(prepared.package.assets.length,1);assert.deepEqual(prepared.package.issues,[]);
    const original=await context.request.get(base+'/api/inbox/drafts/'+prepared.id+'/attachments/'+prepared.package.assets[0].id);assert.equal(original.status(),200);assert.deepEqual(await original.body(),Buffer.from(fixture.png,'base64'));
    await page.selectOption('#forwardTo','bob');await page.locator('#forwardNote').fill('Codex copy '+width);fs.mkdirSync('artifacts/codex-forward-images',{recursive:true});await page.screenshot({path:'artifacts/codex-forward-images/preview-'+width+'.png'});
    await command('offline');await page.locator('#forwardSend').click();await page.waitForFunction(()=>!document.getElementById('forwardDialog').open);assert.equal(await page.locator('#reply').inputValue(),'retain sender draft');
    const sourceReads=[];bob.on('request',request=>{if(new URL(request.url()).pathname.startsWith('/api/codex/threads/'))sourceReads.push(request.url())});
    await bob.goto(base);await bob.getByRole('link',{name:'查看站内消息'}).click();await bob.locator('.inbox-item').filter({hasText:'Codex copy '+width}).click();await bob.waitForFunction(()=>document.querySelector('#inboxDetailBody img')?.naturalWidth===320);
    assert(!(await bob.locator('#inboxDetailBody').innerText()).includes('文件工具'));const src=await bob.locator('#inboxDetailBody img').getAttribute('src');assert(src.startsWith('/api/inbox/'));assert.deepEqual(await (await recipient.request.get(base+src)).body(),Buffer.from(fixture.png,'base64'));
    const cdp=await recipient.newCDPSession(bob);await cdp.send('Network.enable');await cdp.send('Network.clearBrowserCache');await cdp.send('Network.setCacheDisabled',{cacheDisabled:true});await bob.reload();await bob.getByRole('link',{name:'查看站内消息'}).click().catch(()=>{});
    if(!await bob.locator('#inboxDialog').evaluate(node=>node.open))await bob.locator('#inboxButton').click();await bob.locator('.inbox-item').filter({hasText:'Codex copy '+width}).click();await bob.waitForFunction(()=>document.querySelector('#inboxDetailBody img')?.naturalWidth===320);
    assert.deepEqual(sourceReads,[]);await bob.screenshot({path:'artifacts/codex-forward-images/received-'+width+'.png'});assert.deepEqual(errors,[]);console.log('PASS desktop Codex image preview/owned recipient/offline cache-clear reload/no delivery explanation',width);
   }finally{await context.close();await recipient.close()}
  }
 }finally{await browser?.close();if(child.exitCode===null){const stopped=new Promise(resolve=>child.once('exit',resolve));child.stdin.end('{"op":"stop"}\n');await stopped}}
})().catch(error=>{console.error(error);process.exitCode=1});

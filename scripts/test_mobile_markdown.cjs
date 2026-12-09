const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try {
 const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true});
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 let source='# Summary\n\n| Name | First | Second | Third | Fourth |\n| --- | --- | --- | --- | --- |\n| **Bold** | A | B | C | D |\n\n- One\n- Two\n\n```js\nconst test = "<b>literal</b>";\n```\n\n<script>window.xss=1</script>\n\n[x](javascript:alert(1)) [safe](https://example.com)';
 const messages=()=>[{id:'u',role:'user',text:'**literal input**'},{id:'a',role:'assistant',text:source}];
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path==='/api/codex/projects')return route.fulfill({json:{projects:[{id:'p',name:'Test project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'Markdown test',status:{type:'idle'}}]}]}});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:messages(),next_cursor:null}});
 return route.fulfill({json:{}});
 });
 await page.goto('http://workanywhere.test/');
 await page.locator('.project summary').click();await page.locator('.project').getByRole('button',{name:'Markdown test',exact:true}).click();
 await page.waitForSelector('.markdown table');
 assert.equal(await page.locator('.markdown th').count(),5);assert.equal(await page.locator('.markdown strong').innerText(),'Bold');
 assert.equal(await page.locator('.markdown li').count(),2);assert.equal(await page.locator('.markdown h1').innerText(),'Summary');
 assert.equal(await page.locator('.markdown pre code').innerText(),'const test = "<b>literal</b>";\n');
 assert.equal(await page.locator('.bubble.user .message-body').innerText(),'**literal input**');
 assert.equal(await page.locator('.markdown script').count(),0);assert.equal(await page.locator('.markdown a').count(),1);
 assert.equal(await page.locator('.markdown a').getAttribute('rel'),'noopener noreferrer');
 assert(await page.evaluate(()=>!window.xss&&document.documentElement.scrollWidth===390));
 assert(await page.locator('.table-scroll').evaluate(e=>e.scrollWidth>e.clientWidth));
 await page.evaluate(()=>{window.savedMessage=document.querySelector('[data-message-id="a"]');document.querySelector('.table-scroll').scrollLeft=90});
 await page.evaluate(()=>loadHistory(false,true));
 assert(await page.evaluate(()=>window.savedMessage===document.querySelector('[data-message-id="a"]')&&document.querySelector('.table-scroll').scrollLeft===90));
 source+='\n\nUpdated reply';await page.evaluate(()=>loadHistory(false,true));
 assert(await page.locator('#messages .markdown').innerText().then(t=>t.includes('Updated reply')));
 await page.evaluate(()=>Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async text=>{window.copiedText=text}}}));
 const copyBounds=await page.locator('.copy-message').boundingBox(),replyBounds=await page.locator('.bubble.assistant').boundingBox();assert(Math.abs(copyBounds.x+copyBounds.width-replyBounds.x-replyBounds.width)<2);assert(Math.abs(copyBounds.y-replyBounds.y)<2);
 await page.locator('.copy-message').click();assert.equal(await page.evaluate(()=>window.copiedText),source);assert.equal(await page.locator('.copy-message').getAttribute('aria-label'),'已复制');
 assert.equal(await page.locator('#speechToggle').count(),0);assert.equal(await page.locator('.play-message').count(),0);
 await page.setViewportSize({width:320,height:700});assert(await page.evaluate(()=>document.documentElement.scrollWidth===320));
 assert.deepEqual(errors,[]);
 await page.screenshot({path:require('path').join(require('os').tmpdir(),'workanywhere-markdown.png')});
 console.log('PASS: mobile table scroll, Markdown blocks, literal input, XSS escaping, safe links, unchanged DOM preserved, incremental updates');
 } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});

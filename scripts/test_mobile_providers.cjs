const fs=require('fs'),assert=require('assert');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0/app/resources/cua_node/bin/node_modules/playwright');
// Both workspaces keep the tool bar on top. On the CLI workspace ('multi') it picks whose projects are listed;
// a new task still picks its tool in the dialog.
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true});const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
 await page.route('**/*',async route=>{
 const path=new URL(route.request().url()).pathname;
 if(path==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync('apps/mobile/index.html','utf8')});
 if(path==='/assets/markdown-it.min.js')return route.fulfill({contentType:'application/javascript',body:fs.readFileSync('apps/mobile/vendor/markdown-it.min.js','utf8')});
 if(path.endsWith('/models'))return route.fulfill({json:{models:[{id:'model-a',name:'Model A'},{id:'model-b',name:'Model B'}]}});
 if(path==='/api/codex/projects')return route.fulfill({json:{projects:[{id:'p',name:'Project',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'First',model:'model-a',status:{type:'idle'}}]}]}});
 if(path.includes('/threads/'))return route.fulfill({json:{messages:[],next_cursor:null}});
 return route.fulfill({json:{status:'waiting'}});
 });
 await page.goto('http://workanywhere.test/');await page.waitForSelector('.project summary');
 assert.equal(await page.locator('#providerSwitch svg').count(),3);assert(await page.locator('#providerSwitch [data-provider="codex"]').isEnabled());
 assert(await page.locator('#refresh').isVisible(),'the Codex Desktop page keeps its refresh button');
 await page.evaluate(()=>{
  projects=[{id:'claude-project',name:'mat_llm',provider:'claude',root:'/home/u/mat_llm',threads:[{id:'11111111-1111-1111-1111-111111111111',title:'Claude history',provider:'claude',model:'default',status:{type:'idle'},updated_at:100}]}, {id:'codex-project',name:'robot_rl',provider:'codex',root:'/home/u/robot_rl',threads:[{id:'22222222-2222-2222-2222-222222222222',title:'Codex history',provider:'codex',model:'gpt-test',status:{type:'idle'},updated_at:200}]}];
  modelList=[{id:'default',name:'Claude default',provider:'claude'},{id:'sonnet',name:'Sonnet',provider:'claude'},{id:'default',name:'Codex default',provider:'codex'},{id:'gpt-test',name:'GPT test',provider:'codex'}];
  configureWorkspace({provider:'multi',providers:[{id:'claude',name:'Claude Code',ready:true},{id:'codex',name:'Codex',ready:true},{id:'gemini',name:'Gemini · 待登录',ready:false}]});renderSidebar();refreshNewProjects();
 });
 assert(await page.locator('#providerSwitch').isVisible(),'the CLI workspace keeps its tool bar');
 assert(await page.locator('#providerSwitch [data-provider="gemini"]').isDisabled(),'a tool that is not ready cannot be picked');
 await page.locator('#providerSwitch [data-provider="claude"]').click();
 assert.deepEqual(await page.locator('.project summary .project-name').allTextContents(),['mat_llm'],'only the picked tool\'s projects are listed');
 await page.locator('#providerSwitch [data-provider="codex"]').click();
 assert.deepEqual(await page.locator('.project summary .project-name').allTextContents(),['robot_rl']);
 await page.locator('.project summary').first().click();await page.locator('.project').getByRole('button',{name:'Codex history',exact:true}).click();
 assert.equal(await page.locator('#threadTitle').innerText(),'Codex history');
 assert.equal(await page.locator('#modelSelect option[value="sonnet"]').count(),0);
 await page.click('#back');assert.equal(await page.locator('#newButton').getAttribute('aria-label'),'新建会话');await page.click('#newButton');
 assert.equal(await page.locator('#newDialog h2').innerText(),'新建会话');
 assert.deepEqual(await page.locator('#newTool button').evaluateAll(list=>list.map(b=>b.dataset.provider)),['codex','claude'],'tools that are not ready are not offered');
 assert.equal(await page.locator('#newTool [aria-pressed="true"]').getAttribute('data-provider'),'codex','the last tool used is the default');
 assert.equal(await page.locator('#newProject').inputValue(),'codex-project');
 await page.click('#newCancel');await page.setViewportSize({width:320,height:700});assert(await page.evaluate(()=>document.documentElement.scrollWidth===320));
 assert.deepEqual(errors,[]);console.log('PASS: both workspaces keep the tool bar; CLI lists the picked tool\'s projects, filters models by the open session, offers only ready tools for new tasks, 320px');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});

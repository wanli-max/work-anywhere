const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'apps/mobile/index.html'), 'utf8');
const markdown = fs.readFileSync(path.join(root, 'apps/mobile/vendor/markdown-it.min.js'), 'utf8');
const projectId = '11111111-1111-4111-8111-111111111111';
const threadId = '22222222-2222-4222-8222-222222222222';
const project = (name, provider, threads) => ({id:projectId, name, root:'/synthetic/'+name, provider, threads});
const session = (id,title,provider) => ({id,title,provider,updated_at:100,status:{type:'idle'}});
const machines = [{id:'mac',label:'MacBook Air'},{id:'pc',label:'Other device'}];
const catalogs = {
  mac: [
    project('ChatGPT alias','codex',[]),
    project('Actual root','codex',[session(threadId,'Native history','codex')]),
    project('Other tool root','claude',[session('22222222-2222-4222-8222-222222222223','Claude sibling','claude')]),
    {...project('Same name','codex',[]),id:'33333333-3333-4333-8333-333333333333'},
  ],
  pc: [project('Other device root','codex',[session('22222222-2222-4222-8222-222222222224','Other device sibling','codex')])],
};
async function run() {
  const browser = await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  try {
    const page = await browser.newPage({viewport:{width:1250,height:900}});
    page.setDefaultTimeout(6000);
    const errors = [];
    let pins = [], projectPins = [], archived = [];
    page.on('pageerror',error=>errors.push(error.message));
    await page.addInitScript(()=>{window.EventSource=class extends EventTarget{close(){}}});
    await page.route('**/*',route=>{
      const url = new URL(route.request().url());
      const machine = url.searchParams.get('machine') || 'mac';
      if (url.pathname === '/') return route.fulfill({contentType:'text/html',body:html});
      if (url.pathname === '/assets/markdown-it.min.js') return route.fulfill({contentType:'application/javascript',body:markdown});
      if (url.pathname === '/api/preferences') return route.fulfill({json:{user:'alice',revision:1,settings:{theme:'gemini-light',sendMode:'fast',runningSend:'queued',fastDelivery:'queue'}}});
      if (url.pathname === '/api/codex/projects') return route.fulfill({json:{machine,machines,device:machine,provider:'multi',desktop_ui:true,can_manage_projects:true,providers:[{id:'codex',ready:true},{id:'claude',ready:true}],projects:catalogs[machine],pinned_threads:pins,pinned_projects:projectPins,archived_projects:archived}});
      if (url.pathname === '/api/codex/threads/'+threadId) return route.fulfill({json:{messages:[{id:'history-row',role:'assistant',text:machine+' history'}],next_cursor:null}});
      return route.fulfill({json:{}});
    });
    await page.goto('http://workanywhere.test/');
    await page.waitForFunction(()=>accountPreferencesUser==='alice');
    const group = page.locator('details.project').filter({has:page.locator('.project-name',{hasText:'ChatGPT alias'})});
    const actual = page.locator('details.project').filter({has:page.locator('.project-name',{hasText:'Actual root'})});
    await actual.waitFor({state:'visible'});
    const count = page.locator('#projects .session-list-toggle');
    await count.waitFor({state:'visible'});
    assert.match(await count.innerText(), /[23]$/);
    assert.equal(await page.locator('#pinnedTasks').count(), 0);
    await count.click();
    await page.locator('#allSessions').getByRole('button',{name:'Native history',exact:true}).waitFor();
    await count.click();
    await group.locator('summary').click();
    assert.equal(await group.getByRole('button',{name:'Native history',exact:true}).count(),0);
    const matching = actual.getByRole('button',{name:'Native history',exact:true});
    if (!await matching.isVisible()) await actual.locator('summary').click();
    await matching.waitFor({state:'visible'});
    assert.equal(await group.getByRole('button',{name:/sibling/}).count(),0);
    assert.equal(await matching.getAttribute('data-tool'),'codex');
    assert.equal(await matching.getAttribute('data-source-machine'),'mac');
    await matching.click();
    await page.locator('#messages').getByText('mac history',{exact:true}).waitFor();
    pins = [threadId];
    await page.reload();
    await page.locator('#messages').getByText('mac history',{exact:true}).waitFor();
    const pinnedCount = page.locator('#pinnedTasks .session-list-header .session-list-toggle');
    await pinnedCount.waitFor();
    assert.match(await pinnedCount.innerText(), /[23]$/);
    const positions = await pinnedCount.evaluate(button => {
      const counter = button.getBoundingClientRect();
      const heading = button.previousElementSibling.getBoundingClientRect();
      return {sameRow: heading.top < counter.bottom && counter.top < heading.bottom, toRight: counter.left >= heading.right};
    });
    assert.deepEqual(positions,{sameRow:true,toRight:true});
    const registered = 'native-project';
    const primaryRoot = catalogs.mac.find(project=>project.name==='Actual root');
    primaryRoot.native_project_id=registered;
    primaryRoot.threads.push(session('22222222-2222-4222-8222-222222222225','Secondary root history','codex'));
    catalogs.mac.push({
      ...project('Registered secondary root','codex',[session(threadId,'Native history','codex'),
        session('22222222-2222-4222-8222-222222222225','Secondary root history','codex')]),
      id:'44444444-4444-4444-8444-444444444444',native_project_id:registered,
    });
    await page.reload();
    const secondary = page.getByRole('button',{name:'Secondary root history',exact:true});
    await actual.waitFor();
    if (!await secondary.isVisible()) await actual.locator('summary').click();
    await actual.getByRole('button',{name:'Secondary root history',exact:true}).waitFor();
    assert.equal((await actual.locator('.thread-title').allTextContents()).filter(title=>title==='Secondary root history').length,1);
    assert.equal(await page.locator('details.project').filter({has:page.locator('.project-name',{hasText:'Registered secondary root'})}).count(),0);
    const secondaryKey = 'folder:/synthetic/Registered secondary root';
    projectPins = [secondaryKey];
    await page.reload();
    await page.locator('#projects > details.project').filter({has:page.locator('.project-name',{hasText:'Actual root'})}).waitFor();
    assert.equal(await actual.locator('summary button').getAttribute('data-menu-key').then(key=>JSON.parse(key).at(-1)[1]),true);
    archived = [secondaryKey];
    await page.reload();
    const archive = page.locator('#archivedProjects');
    await archive.waitFor();
    assert.equal(await archive.locator('.project-name').getByText('Actual root',{exact:true}).count(),1);
    assert.deepEqual(errors,[]);
    console.log('PASS distinct Mac roots with a shared ID keep separate histories across reload');
  } finally {
    await browser.close();
  }
}
run().catch(error=>{console.error(error);process.exitCode=1});

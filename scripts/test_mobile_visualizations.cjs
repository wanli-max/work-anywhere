// Verify Mermaid SVG rendering, sandboxed Codex visualize widgets (e.g. surface-tilt.html),
// and DocumentFragment local PNG hydration without stuck loading labels.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const tid = '6ed77364-f5ee-40b4-9104-4b6f51c174d7';
const tinyPng = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC',
  'base64'
);
const sampleVizHtml = fs.existsSync('/data1/jghuang/mataria/agents_llm/reports/mataria-scientific-audit-20261225/surface-tilt.html')
  ? fs.readFileSync('/data1/jghuang/mataria/agents_llm/reports/mataria-scientific-audit-20261225/surface-tilt.html', 'utf8')
  : '<div id="mataria-surface-tilt"><h3>第 070 题 · 晶面与投影</h3><svg width="300" height="160"><rect width="200" height="80"/></svg><input type="range" value="60"><output>60°</output></div><script>document.querySelector("input").addEventListener("input",e=>{document.querySelector("output").textContent=e.target.value+"°"})</script>';

const msgMermaidAndViz = [
  '测试 Mermaid 与 Codex 可视化渲染：',
  '',
  '\ue200visualize\ue202{"path":"/data1/jghuang/mataria/agents_llm/reports/mataria-scientific-audit-20261225/surface-tilt.html"}\ue201',
  '',
  '```mermaid',
  'flowchart TD',
  '    A[材料科研任务] --> B[DeepSeek Thinking 生成执行轨迹]',
  '    B --> C[Materials Gym]',
  '    subgraph V[多保真科学验证系统]',
  '        C --> D[低成本物理规则验证]',
  '        D --> E[多软件独立计算]',
  '        E --> F{结果是否一致}',
  '        F -->|存在分歧| G[更高保真计算]',
  '        F -->|基本一致| H[随机高保真抽查]',
  '        G --> I[科学分歧诊断]',
  '        H --> I',
  '    end',
  '    I --> J{数据分流}',
  '    J -->|可靠轨迹| K[Agentic SFT]',
  '    K --> A',
  '```',
  '',
  '```mermaid',
  'flowchart LR',
  '    A[理解科研需求] --> B[制定计算方案] --> C[执行工具]',
  '    C --> F{结果是否可信}',
  '    F -->|否| G[诊断并修改]',
  '    G --> C',
  '    F -->|是| H[提交科研结果]',
  '```',
  '',
  '```mermaid',
  'sequenceDiagram',
  '    participant U as 用户',
  '    participant A as Agent',
  '    U->>A: 计算体模量',
  '    A-->>U: 返回验证结果',
  '```',
  '',
  '```mermaid',
  'gantt',
  '    title Unsupported fallback',
  '    section A',
  '    Task :a1, 2026-01-01, 5d',
  '```',
  '',
  '![MATARIA Agent 整体技术框架](/home/jghuang/mat_llm/reports/MATARIA-Agent-framework/MATARIA-Agent-flywheel-v2.png)',
].join('\n');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH || undefined, headless: true});
  const errors = [];
  let fileRequests = 0, imageRequests = 0;
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 900}});
    page.setDefaultTimeout(10000);
    page.on('pageerror', e => errors.push(e.message));
    await page.addInitScript(() => {
      window.EventSource = class extends EventTarget { close() {} };
      try { localStorage.setItem('workanywhere-provider', 'codex'); } catch {}
    });
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      if (path === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync('apps/mobile/index.html', 'utf8')});
      if (path === '/assets/markdown-it.min.js') return route.fulfill({contentType: 'application/javascript', body: fs.readFileSync('apps/mobile/vendor/markdown-it.min.js', 'utf8')});
      if (path === '/api/preferences') return route.fulfill({json: {user: 'alice', revision: 1, settings: {theme: 'gemini-light', sendMode: 'fast', runningSend: 'queued', fastDelivery: 'queue'}}});
      if (path === '/api/codex/projects') return route.fulfill({json: {
        provider: 'multi', device: '217', machine: '217', machines: [{id: '217', label: '217'}],
        providers: [{id: 'codex', name: 'Codex', ready: true}],
        projects: [{id: 'p1', name: 'mat_llm', provider: 'codex', root: '/home/jghuang/mat_llm', threads: [
          {id: tid, title: 'Idea 讨论', provider: 'codex', model: 'gpt-6.3-astra', status: {type: 'idle'}, runtime_phase: 'idle', updated_at: Date.now() / 1000},
        ]}],
      }});
      if (path === `/api/codex/threads/${tid}`) return route.fulfill({json: {
        messages: [
          {id: 'u1', role: 'user', text: '看看架构图和流程图'},
          {id: 'a1', role: 'assistant', phase: 'final_answer', text: msgMermaidAndViz},
        ],
        next_cursor: null,
      }});
      if (path === `/api/codex/threads/${tid}/file`) {
        fileRequests++;
        return route.fulfill({json: {name: 'surface-tilt.html', text: sampleVizHtml, markdown: false}});
      }
      if (path === `/api/codex/threads/${tid}/image`) {
        imageRequests++;
        return route.fulfill({contentType: 'image/png', body: tinyPng});
      }
      return route.fulfill({json: {}});
    });

    await page.goto('http://workanywhere.test/');
    const group = page.locator('#projects details.project').first();
    await group.waitFor();
    if (!await group.evaluate(el => el.open)) await group.locator('summary .project-name').click();
    await group.locator(`.thread[data-thread-id="${tid}"]`).click();
    await page.waitForSelector('[data-message-id="a1"]');

    // 1. Verify all 3 supported Mermaid diagrams rendered into SVGs and unsupported gantt fell back cleanly.
    const mermaidCards = page.locator('[data-message-id="a1"] .mermaid-document');
    assert.equal(await mermaidCards.count(), 3, 'all 3 supported Mermaid diagrams rendered');
    for (let i = 0; i < 3; i++) {
      const box = await mermaidCards.nth(i).locator('svg').boundingBox();
      assert(box && box.width > 120 && box.height > 80, `mermaid #${i} SVG has real size`);
    }
    assert.match(await mermaidCards.nth(0).locator('svg').textContent(), /多保真科学验证系统/);
    assert.match(await mermaidCards.nth(0).locator('svg').textContent(), /材料科研任务/);
    assert.match(await mermaidCards.nth(1).locator('svg').textContent(), /理解科研需求/);
    assert.match(await mermaidCards.nth(2).locator('svg').textContent(), /计算体模量/);
    // Unsupported gantt stays as plain code block.
    assert.equal(await page.locator('[data-message-id="a1"] pre > code.language-mermaid').count(), 1, 'unsupported gantt falls back to code block');

    // Toggle source view and back on Mermaid card #0, plus lightbox zoom.
    const toggleBtn = mermaidCards.nth(0).locator('.md-toolbar button', {hasText: '查看源码'});
    await toggleBtn.click();
    assert.equal(await mermaidCards.nth(0).locator('pre > code.language-mermaid').count(), 1);
    await mermaidCards.nth(0).locator('.md-toolbar button', {hasText: '查看图表'}).click();
    assert.equal(await mermaidCards.nth(0).locator('svg').count(), 1);
    await mermaidCards.nth(0).locator('.md-toolbar button', {hasText: '放大查看'}).click();
    await page.waitForFunction(() => {
      const img = document.querySelector('#filePreviewBody .file-image-stage img');
      return img && img.complete && img.naturalWidth > 0;
    });
    await page.click('#filePreviewClose');

    // 2. Verify Codex visualize directive rendered in strictly sandboxed opaque-origin iframe (no raw \ue200 text!).
    assert(!(await page.locator('[data-message-id="a1"]').innerText()).includes('\ue200'), 'no raw visualize control char visible');
    const vizFrame = page.locator('[data-message-id="a1"] .wa-viz-card iframe.wa-viz-frame');
    await vizFrame.waitFor();
    assert.equal(await vizFrame.getAttribute('sandbox'), 'allow-scripts', 'iframe must be opaque-origin sandbox without allow-same-origin');
    const frameHandle = await vizFrame.elementHandle();
    const childFrame = await frameHandle.contentFrame();
    assert.equal(await childFrame.evaluate(() => { try { localStorage.getItem('x'); return 'LEAK'; } catch { return 'BLOCKED'; } }), 'BLOCKED', 'sandboxed viz iframe cannot access localStorage');
    await childFrame.waitForSelector('h3');
    assert.match(await childFrame.locator('h3').textContent(), /第 070 题/);
    // Verify SVG drew inside the widget and interactive slider updates output.
    await childFrame.waitForFunction(() => {
      const svg = document.querySelector('svg');
      return svg && svg.getBoundingClientRect().width > 50;
    });
    await childFrame.locator('input[type="range"]').fill('30');
    await childFrame.locator('input[type="range"]').dispatchEvent('input');
    assert.match(await childFrame.locator('output').textContent(), /30°/);
    // Auto-height postMessage resized iframe cleanly.
    await page.waitForFunction(() => {
      const f = document.querySelector('.wa-viz-frame');
      return f && parseInt(f.style.height || '0', 10) >= 140;
    });
    assert.equal(fileRequests, 1, 'fetched visualization file once');

    // Toggle visualization source view and back.
    const vizCard = page.locator('[data-message-id="a1"] .wa-viz-card');
    await vizCard.locator('.wa-viz-toggle').click();
    assert.match(await vizCard.locator('.wa-viz-source-pre code').textContent(), /mataria-surface-tilt/);
    await vizCard.locator('.wa-viz-toggle').click();
    await vizCard.locator('iframe.wa-viz-frame').waitFor();

    // 3. Verify local PNG loaded cleanly without stuck "图片加载中…" status text.
    const img = page.locator('[data-message-id="a1"] img[data-local-image-path]');
    await img.scrollIntoViewIfNeeded();
    await page.waitForFunction(() => {
      const el = document.querySelector('[data-message-id="a1"] img[data-local-image-path]');
      return el && el.complete && el.naturalWidth === 4 && el._imageState?.firstChild?.textContent === '';
    });
    assert.equal(imageRequests, 1);

    assert.deepEqual(errors, []);
    console.log('PASS: Mermaid SVG flowcharts/sequence + lightbox, sandboxed Codex visualize widget (surface-tilt.html), and local PNG hydration');
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });

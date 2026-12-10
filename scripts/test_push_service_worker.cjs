// The service worker shows a notification for every push (Safari withdraws the permission otherwise),
// quietly when the page is on screen, tagged by notice id so a repeated notice replaces itself.
const assert = require('assert');
const vm = require('vm');
const path = require('path');
const { execFileSync } = require('child_process');

const api = path.join(__dirname, '..', 'services', 'api');
const source = execFileSync(process.env.PYTHON || '/home/jghuang/anaconda3/bin/python3',
  ['-I', '-X', 'utf8', '-c', 'import sys;sys.path.insert(0,sys.argv[1]);import push;print(push.SERVICE_WORKER)', api], { encoding: 'utf8' });

async function push({ visible, notices }) {
  const handlers = {}, shown = [];
  const self = {
    location: { origin: 'https://996.oridock.com' },
    addEventListener: (type, handler) => { handlers[type] = handler; },
    skipWaiting: async () => {},
    registration: {
      pushManager: { getSubscription: async () => ({ endpoint: 'https://web.push.apple.com/abc' }) },
      showNotification: async (title, options) => { shown.push({ title, ...options }); },
    },
    clients: { matchAll: async () => (visible ? [{ visibilityState: 'visible' }] : []), claim: async () => {} },
  };
  const fetch = async () => (notices ? { ok: true, json: async () => ({ notices }) } : { ok: false });
  const context = { self, fetch, caches: {}, URL, URLSearchParams, encodeURIComponent, Response: class {} };
  vm.createContext(context);
  vm.runInContext(source, context);
  let done;
  handlers.push({ waitUntil: (promise) => { done = promise; } });
  await done;
  return shown;
}

(async () => {
  const notice = { id: 'a1', title: '需要你批准', body: '217 · Claude · x', thread: 't1', machine: '217' };
  let shown = await push({ visible: true, notices: [notice] });
  assert.deepStrictEqual(shown.map((n) => [n.title, n.tag, n.silent, n.renotify]), [['需要你批准', 'a1', true, false]],
    'a visible page still gets a (quiet) notification');
  shown = await push({ visible: false, notices: [notice] });
  assert.deepStrictEqual(shown.map((n) => [n.tag, n.silent, n.renotify, n.data.thread]), [['a1', false, true, 't1']]);
  shown = await push({ visible: false, notices: null });
  assert.strictEqual(shown.length, 1, 'even without notices something is shown');
  console.log('push service worker: ok');
})().catch((error) => { console.error(error); process.exit(1); });

import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))
import push


def unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


SUB = {'endpoint': 'https://fcm.googleapis.com/fcm/send/abc', 'keys': {'p256dh': 'BPk', 'auth': 'xyz'}}


class VapidTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / 'push' / 'vapid.json'

    def tearDown(self):
        self.dir.cleanup()

    def test_the_signature_verifies_with_a_standard_library(self):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        vapid = push.Vapid(self.path)
        header = vapid.header('https://web.push.apple.com/QGuQ/abc', now=1_000_000)
        self.assertTrue(header.startswith('vapid t=') and header.endswith(', k=' + vapid.public))
        token = header[len('vapid t='):header.index(',')]
        head, claims, signature = token.split('.')
        self.assertEqual(json.loads(unb64(head)), {'typ': 'JWT', 'alg': 'ES256'})
        self.assertEqual(json.loads(unb64(claims)), {'aud': 'https://web.push.apple.com', 'exp': 1_000_000 + 12 * 3600, 'sub': push.CONTACT})
        raw = unb64(signature)
        self.assertEqual(len(raw), 64)
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(vapid.public))
        der = encode_dss_signature(int.from_bytes(raw[:32], 'big'), int.from_bytes(raw[32:], 'big'))
        key.verify(der, (head + '.' + claims).encode(), ec.ECDSA(hashes.SHA256()))  # raises if wrong
        with self.assertRaises(InvalidSignature):
            key.verify(der, (head + '.x' + claims).encode(), ec.ECDSA(hashes.SHA256()))
        # The public key is the private key's: the same point a standard library derives.
        private = ec.derive_private_key(vapid.private, ec.SECP256R1())
        from cryptography.hazmat.primitives import serialization
        self.assertEqual(private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint),
                         unb64(vapid.public))

    def test_the_key_is_made_once_and_kept_private(self):
        first = push.Vapid(self.path).public
        self.assertEqual(push.Vapid(self.path).public, first)
        self.assertEqual(oct(self.path.stat().st_mode & 0o777), '0o600')
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ['vapid.json'], 'no temporary file is left')

    def test_a_token_is_reused_per_push_service_for_under_an_hour(self):
        vapid = push.Vapid(self.path)
        first = vapid.header('https://web.push.apple.com/a', now=1_000_000)
        self.assertEqual(vapid.header('https://web.push.apple.com/b', now=1_000_000 + 600), first, 'same service, same token')
        self.assertNotEqual(vapid.header('https://fcm.googleapis.com/fcm/send/x', now=1_000_000 + 600), first)
        self.assertNotEqual(vapid.header('https://web.push.apple.com/a', now=1_000_000 + push.TOKEN_SECONDS), first)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = push.PushStore(Path(self.dir.name) / 'push')

    def tearDown(self):
        self.dir.cleanup()

    def test_subscriptions_per_login(self):
        self.assertEqual(self.store.logins(), [])
        self.store.add('jonty', SUB)
        self.store.add('jonty', SUB)  # the same device again replaces itself
        self.store.add('jonty', {**SUB, 'endpoint': 'https://updates.push.services.mozilla.com/wpush/v2/x'})
        self.assertEqual([s['endpoint'] for s in self.store.subscriptions('jonty')],
                         [SUB['endpoint'], 'https://updates.push.services.mozilla.com/wpush/v2/x'])
        self.assertEqual(self.store.logins(), ['jonty'])
        self.assertEqual(self.store.subscriptions('admin'), [])
        for n in range(push.MAX_SUBSCRIPTIONS + 3):
            self.store.add('many', {**SUB, 'endpoint': f'https://fcm.googleapis.com/fcm/send/{n}'})
        self.assertEqual(len(self.store.subscriptions('many')), push.MAX_SUBSCRIPTIONS)
        self.store.remove('jonty', SUB['endpoint'])
        self.assertEqual(len(self.store.subscriptions('jonty')), 1)

    def test_notices_wait_for_their_device_and_a_late_push_repeats_the_last(self):
        self.store.queue('jonty', SUB['endpoint'], {'id': 1})
        self.store.queue('jonty', SUB['endpoint'], {'id': 2})
        self.assertEqual(self.store.take('jonty', 'https://other'), [])
        self.assertEqual(self.store.take('admin', SUB['endpoint']), [], 'another login never sees them')
        self.assertEqual(self.store.take('jonty', SUB['endpoint']), [{'id': 1}, {'id': 2}])
        # A late second push finds nothing new: the last notice again (same id, so it replaces, not adds).
        self.assertEqual(self.store.take('jonty', SUB['endpoint']), [{'id': 2}])
        self.store.queue('jonty', SUB['endpoint'], {'id': 3})
        self.assertEqual(self.store.take('jonty', SUB['endpoint']), [{'id': 3}])
        self.store.remove('jonty', SUB['endpoint'])
        self.assertEqual(self.store.take('jonty', SUB['endpoint']), [], 'a removed device forgets it')

    def test_only_https_subscriptions_with_keys(self):
        self.assertEqual(push.valid_subscription({**SUB, 'extra': 1}), SUB)
        for bad in [None, {}, {**SUB, 'endpoint': 'http://x'}, {**SUB, 'keys': {}}, {**SUB, 'keys': {'p256dh': 1, 'auth': 'a'}}]:
            self.assertIsNone(push.valid_subscription(bad))

    def test_only_known_push_services(self):
        for good in ('https://fcm.googleapis.com/fcm/send/a', 'https://web.push.apple.com/QGu', 'https://api.push.apple.com/x',
                     'https://updates.push.services.mozilla.com/wpush/v2/x', 'https://wns2-sg2p.notify.windows.com/w/?token=x'):
            self.assertTrue(push.valid_subscription({**SUB, 'endpoint': good}), good)
        for bad in ('https://127.0.0.1:18998/projects', 'https://localhost/x', 'https://evil.example/fcm.googleapis.com',
                    'https://fcm.googleapis.com.evil.example/x', 'https://fcm.googleapis.com:8443/x', 'https://u@fcm.googleapis.com/x',
                    'https://notify.windows.com.evil/x', 'https://[::1/x'):
            self.assertIsNone(push.valid_subscription({**SUB, 'endpoint': bad}), bad)

    def test_a_send_is_never_made_to_an_unknown_host_and_has_a_deadline(self):
        vapid, calls = push.Vapid(Path(tempfile.mkdtemp()) / 'vapid.json'), []
        def urlopen(request, timeout):
            calls.append(request.full_url)
            raise AssertionError('must not post')
        self.assertEqual(push.send(vapid, {**SUB, 'endpoint': 'https://10.0.0.1/x'}, urlopen), 410, 'treated as gone')
        self.assertEqual(calls, [])
        import threading
        release = threading.Event()
        def stalls(request, timeout):
            release.wait(5)
            raise OSError('late')
        started = __import__('time').monotonic()
        self.assertEqual(push.send(vapid, SUB, stalls, deadline=0.2), 0)
        self.assertLess(__import__('time').monotonic() - started, 2)
        release.set()


def thread(tid, phase='idle', approvals=0, title='修复登录', provider='claude'):
    return {'id': tid, 'title': title, 'provider': provider, 'runtime_phase': phase, 'status': {'type': 'active' if phase != 'idle' else 'idle'},
            **({'approvals_pending': approvals} if approvals else {})}


class NotifierTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = push.PushStore(Path(self.dir.name) / 'push')
        self.vapid = push.Vapid(Path(self.dir.name) / 'push' / 'vapid.json')
        self.listings = {'217': {'projects': [{'provider': 'claude', 'threads': [thread('t1', 'running'), thread('t2')]}],
                                 'relays': [{'id': '130', 'label': '130'}]},
                         '217/130': {'projects': [{'provider': 'codex', 'threads': [thread('t3', 'running', provider='codex', title='训练')]}]}}
        self.sent, self.status = [], 201
        def fetch(machine, path):
            listing = self.listings.get(machine['id'])
            return (200, json.loads(json.dumps(listing))) if listing else (503, {})
        def urlopen(request, timeout):
            self.sent.append(request)
            if self.status >= 400:
                raise urllib.error.HTTPError(request.full_url, self.status, 'gone', {}, None)
            class Response:
                status = self.status
                def __enter__(self): return self
                def __exit__(self, *a): pass
            return Response()
        self.machines = [{'id': '217', 'label': '217', 'base': 'http://127.0.0.1:18998', 'token_file': Path('/x')}]
        machines = lambda login: self.machines if login == 'jonty' else []
        self.notifier = push.Notifier(self.store, self.vapid, machines, fetch, urlopen=urlopen)

    def tearDown(self):
        self.dir.cleanup()

    def test_notices_use_account_machine_names_and_keep_routing_ids(self):
        self.notifier.names_for = lambda login: {'217': '主机', '217/130': '实验室'}
        state = self.notifier.look('jonty')
        self.assertEqual(state['217']['217|t1']['machine_label'], '主机')
        relayed = state['217/130']['217/130|t3']
        self.assertEqual((relayed['machine_label'], relayed['machine']), ('实验室', '217/130'))

    def test_nothing_is_watched_without_a_subscription(self):
        self.notifier.poll()
        self.assertEqual(self.notifier.seen, {})

    def test_waiting_for_approval_and_finishing_ping_every_device(self):
        self.store.add('jonty', SUB)
        self.store.add('jonty', {**SUB, 'endpoint': 'https://web.push.apple.com/abc'})
        self.notifier.poll()
        self.assertEqual(self.sent, [], 'the first look is the baseline')
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'running', approvals=1)
        self.listings['217/130']['projects'][0]['threads'][0] = thread('t3', 'idle', provider='codex', title='训练')
        self.notifier.poll()
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(all(r.get_method() == 'POST' and r.data == b'' and r.headers['Authorization'].startswith('vapid t=') for r in self.sent))
        self.assertEqual(self.sent[0].headers['Ttl'], '3600')
        notices = self.store.take('jonty', SUB['endpoint'])
        self.assertEqual([(n['kind'], n['title'], n['body'], n['thread'], n['machine']) for n in notices],
                         [('approval', '需要你批准', '217 · Claude · 修复登录', 't1', '217'), ('finished', '任务已结束', '130 · Codex · 训练', 't3', '217/130')])
        self.assertEqual(len(self.store.take('jonty', 'https://web.push.apple.com/abc')), 2, 'each device gets its own copy')
        self.notifier.poll()
        self.assertEqual(len(self.sent), 2, 'nothing new, no ping')

    def test_one_login_failing_does_not_hold_up_the_others(self):
        self.store.add('admin', SUB)
        self.store.add('jonty', SUB)
        machines_for = self.notifier.machines_for
        def broken(login):
            if login == 'admin':
                raise RuntimeError('bad listing')
            return machines_for(login)
        self.notifier.machines_for = broken
        self.notifier.poll()
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'running', approvals=1)
        self.notifier.poll()
        self.assertEqual([n['thread'] for n in self.store.take('jonty', SUB['endpoint'])], ['t1'])

    def test_a_gone_device_is_dropped_and_an_unanswered_look_waits(self):
        self.store.add('jonty', SUB)
        self.notifier.poll()
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'idle')
        self.status = 410
        self.notifier.poll()
        self.assertEqual(self.store.subscriptions('jonty'), [])
        # A machine that does not answer keeps the old baseline instead of reporting everything as new later.
        self.store.add('jonty', SUB)
        self.status = 201
        saved = self.listings.pop('217')
        self.notifier.poll()
        self.listings['217'] = saved
        self.notifier.poll()
        self.assertEqual(len(self.sent), 1)

    def test_an_offline_machine_does_not_silence_the_others(self):
        self.machines.append({'id': '218', 'label': '218', 'base': 'http://127.0.0.1:18999', 'token_file': Path('/y')})
        self.store.add('jonty', SUB)
        self.notifier.poll()  # 218 is off: 217 and the device it relays still get their baseline
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'running', approvals=1)
        self.notifier.poll()
        self.assertEqual([(n['kind'], n['thread']) for n in self.store.take('jonty', SUB['endpoint'])], [('approval', 't1')])
        # 218 comes on: its first answer is only its baseline, its next change is told.
        self.listings['218'] = {'projects': [{'provider': 'claude', 'threads': [thread('t5', 'running')]}]}
        pings = len(self.sent)
        self.notifier.poll()
        self.assertEqual(len(self.sent), pings, 'no ping for a first answer')
        self.listings['218']['projects'][0]['threads'][0] = thread('t5', 'idle')
        self.notifier.poll()
        self.assertEqual([(n['kind'], n['thread'], n['machine']) for n in self.store.take('jonty', SUB['endpoint'])], [('finished', 't5', '218')])

    def test_a_device_that_misses_a_look_keeps_its_baseline(self):
        self.store.add('jonty', SUB)
        self.notifier.poll()
        # The relayed device misses one look while its task finishes: the finish is told once it answers again.
        saved = self.listings.pop('217/130')
        self.notifier.poll()
        saved['projects'][0]['threads'][0] = thread('t3', 'idle', provider='codex', title='训练')
        self.listings['217/130'] = saved
        self.notifier.poll()
        self.assertEqual([(n['kind'], n['machine']) for n in self.store.take('jonty', SUB['endpoint'])], [('finished', '217/130')])
        # Its machine misses a look (so the device cannot be asked either): both keep their baselines.
        self.listings['217/130']['projects'][0]['threads'][0] = thread('t3', 'running', provider='codex', title='训练')
        self.notifier.poll()
        saved = self.listings.pop('217')
        self.notifier.poll()
        self.listings['217/130']['projects'][0]['threads'][0] = thread('t3', 'idle', provider='codex', title='训练')
        self.listings['217'] = saved
        self.notifier.poll()
        self.assertEqual([(n['kind'], n['machine']) for n in self.store.take('jonty', SUB['endpoint'])], [('finished', '217/130')])


    def test_a_login_without_devices_starts_afresh_when_one_comes_back(self):
        self.store.add('jonty', SUB)
        self.notifier.poll()
        self.store.remove('jonty', SUB['endpoint'])  # notifications turned off
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'idle')  # finishes meanwhile
        self.notifier.poll()
        self.assertNotIn('jonty', self.notifier.seen)
        self.store.add('jonty', SUB)  # and on again, much later
        self.notifier.poll()
        self.assertEqual((self.sent, self.store.take('jonty', SUB['endpoint'])), ([], []), 'nothing from while they were off')
        # The last device dropped by its push service (410) drops the baseline too.
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'running')
        self.notifier.poll()
        self.listings['217']['projects'][0]['threads'][0] = thread('t1', 'idle')
        self.status = 410
        self.notifier.poll()
        self.assertEqual((len(self.sent), self.store.subscriptions('jonty')), (1, []))
        self.assertNotIn('jonty', self.notifier.seen)


    def test_a_new_approval_is_told_when_the_pending_count_stays_the_same(self):
        self.store.add('jonty', SUB)
        first = self.listings['217']['projects'][0]['threads']
        first[0] = {**thread('t1', 'running', approvals=1), 'approval_at': 1000.25}
        self.notifier.poll()
        first[0] = {**thread('t1', 'running', approvals=1), 'approval_at': 1030.5}  # A allowed, then B asked, within one look
        self.notifier.poll()
        self.assertEqual([(n['kind'], n['thread']) for n in self.store.take('jonty', SUB['endpoint'])], [('approval', 't1')])
        self.notifier.poll()
        self.assertEqual(len(self.sent), 1, 'the same pending approval is told once')
        first[0] = {**thread('t1', 'running'), 'approval_at': None}  # B allowed: nothing to tell
        self.notifier.poll()
        self.assertEqual(len(self.sent), 1)
        # A bridge without the field (or with a bad one) is still told by the count.
        first[0] = {**thread('t1', 'running', approvals=1), 'approval_at': 'soon'}
        self.notifier.poll()
        self.assertEqual(len(self.sent), 2)


if __name__ == '__main__':
    unittest.main()

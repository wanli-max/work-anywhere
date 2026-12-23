"""Phone notifications (Web Push) for sessions that need the user: a step to approve, or a task that finished.

The cloud keeps each login's push subscriptions, looks at that login's machines every POLL_SECONDS, and pings the
browser's push service when something new needs the user. The ping carries no payload (so nothing has to be
encrypted and no text leaves this server); the service worker then reads the notices from /api/push/notices.
The push service only learns a VAPID signature, made here with P-256 in plain Python (no third-party packages on
the cloud).
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RELAY_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects blocked", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_STDLIB_URLOPEN = urllib.request.urlopen

POLL_SECONDS = 20
MAX_SUBSCRIPTIONS = 10
MAX_NOTICES = 10
CONTACT = "mailto:admin@oridock.com"
TOKEN_SECONDS = 50 * 60  # reuse a signed token this long (Apple asks not to renew it more than once an hour)
SEND_SECONDS = 20  # one slow push service must not hold up everyone else's notices
# The push services browsers subscribe with: FCM (Chrome, Android, Opera, Samsung), Mozilla (Firefox), Apple (Safari)
# and WNS (Edge). A subscription may only point at one of them, so the cloud never posts to an address a page made up.
PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com")
PUSH_DOMAINS = (".push.apple.com", ".notify.windows.com", ".push.services.mozilla.com")

# NIST P-256
P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
A = P - 3
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        slope = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (slope * slope - x1 - x2) % P
    return x3, (slope * (x1 - x3) - y1) % P


def _mul(k, point=G):
    result = None
    while k:
        if k & 1:
            result = _add(result, point)
        point = _add(point, point)
        k >>= 1
    return result


def public_bytes(private):
    x, y = _mul(private)
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def sign(private, message):
    """ECDSA P-256 / SHA-256, as JWS ES256 wants it: r || s, 32 bytes each."""
    digest = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(N - 1) + 1
        r = _mul(k)[0] % N
        if not r:
            continue
        s = pow(k, -1, N) * (digest + r * private) % N
        if s:
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


class Vapid:
    """This server's VAPID key pair, made once and kept with the subscriptions."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            self.private = int(json.loads(self.path.read_text())["private"], 16)
        except FileNotFoundError:
            self.private = secrets.randbelow(N - 1) + 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Written whole or not at all: a torn file would mean a new key, and every phone's subscription is tied to
            # the old one.
            temporary = self.path.with_suffix(".tmp")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump({"private": format(self.private, "x")}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        self.public = b64url(public_bytes(self.private))
        self.tokens = {}  # audience -> (made at, header)
        self._tokens_lock = threading.Lock()

    def header(self, endpoint, now=None):
        parts = urllib.parse.urlsplit(endpoint)
        audience, now = f"{parts.scheme}://{parts.netloc}", now or time.time()
        with self._tokens_lock:
            made, header = self.tokens.get(audience, (None, None))
            if made is not None and 0 <= now - made < TOKEN_SECONDS:
                return header
        claims = {"aud": audience, "exp": int(now + 12 * 3600), "sub": CONTACT}
        signing_input = (b64url(json.dumps({"typ": "JWT", "alg": "ES256"}).encode()) + "." +
                         b64url(json.dumps(claims).encode())).encode("ascii")
        token = signing_input.decode("ascii") + "." + b64url(sign(self.private, signing_input))
        value = f"vapid t={token}, k={self.public}"
        with self._tokens_lock:
            if len(self.tokens) >= 128:
                self.tokens = {k: v for k, v in self.tokens.items() if 0 <= now - v[0] < TOKEN_SECONDS}
                if len(self.tokens) >= 128:
                    self.tokens.clear()
            self.tokens[audience] = (now, value)
        return value


def endpoint_key(endpoint):
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]


def push_service(endpoint):
    """Whether an endpoint is on a known push service, over plain https."""
    try:
        parts = urllib.parse.urlsplit(endpoint)
        host, port = (parts.hostname or "").lower(), parts.port
    except (ValueError, AttributeError):
        return False
    return (parts.scheme == "https" and port in (None, 443) and not parts.username and not parts.password
            and (host in PUSH_HOSTS or host.endswith(PUSH_DOMAINS)))


def valid_subscription(value):
    if not isinstance(value, dict):
        return None
    endpoint, keys = value.get("endpoint"), value.get("keys")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://") or len(endpoint) > 1000 or not push_service(endpoint):
        return None
    if not isinstance(keys, dict) or not all(isinstance(keys.get(k), str) and 0 < len(keys[k]) < 200 for k in ("p256dh", "auth")):
        return None
    return {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}}


class PushStore:
    """Subscriptions per login (a JSON file each, like the archive), and the notices waiting for each device."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.lock = threading.Lock()
        self.notices = {}  # (login, endpoint key) -> [notice, ...]
        self.delivered = {}  # (login, endpoint key) -> the last notice taken

    def path(self, login):
        return self.directory / (hashlib.sha256(login.encode("utf-8")).hexdigest()[:32] + ".json")

    def read(self, login, for_update=False):
        try:
            data = json.loads(self.path(login).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and isinstance(data.get("subscriptions"), list) else {"login": login, "subscriptions": []}
        except FileNotFoundError:
            return {"login": login, "subscriptions": []}
        except (OSError, ValueError):
            if for_update:
                raise
            return {"login": login, "subscriptions": []}

    def write(self, login, data):
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.path(login).with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path(login))
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def subscriptions(self, login):
        with self.lock:
            return list(self.read(login)["subscriptions"])

    def logins(self):
        with self.lock:
            found = []
            for path in self.directory.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and isinstance(data.get("login"), str) and data.get("subscriptions"):
                    found.append(data["login"])
            return found

    def add(self, login, subscription):
        with self.lock:
            data = self.read(login, for_update=True)
            kept = [s for s in data["subscriptions"] if s.get("endpoint") != subscription["endpoint"]]
            combined = kept + [{**subscription, "added_at": time.time()}]
            evicted = combined[:-MAX_SUBSCRIPTIONS] if len(combined) > MAX_SUBSCRIPTIONS else []
            data["subscriptions"] = combined[-MAX_SUBSCRIPTIONS:]
            data["login"] = login
            self.write(login, data)
            for old in evicted:
                ep = old.get("endpoint")
                if isinstance(ep, str):
                    self.notices.pop((login, endpoint_key(ep)), None)
                    self.delivered.pop((login, endpoint_key(ep)), None)

    def remove(self, login, endpoint):
        with self.lock:
            data = self.read(login, for_update=True)
            kept = [s for s in data["subscriptions"] if s.get("endpoint") != endpoint]
            if len(kept) != len(data["subscriptions"]):
                data["subscriptions"] = kept
                self.write(login, data)
            self.notices.pop((login, endpoint_key(endpoint)), None)
            self.delivered.pop((login, endpoint_key(endpoint)), None)

    def queue(self, login, endpoint, notice):
        with self.lock:
            waiting = self.notices.setdefault((login, endpoint_key(endpoint)), [])
            waiting.append(notice)
            del waiting[:-MAX_NOTICES]

    def take(self, login, endpoint):
        """The notices not yet shown; if a late push finds none (an earlier one took them all), the last one again:
        it has the same id, so the phone replaces that notification instead of adding a vague one."""
        key = (login, endpoint_key(endpoint))
        with self.lock:
            waiting = self.notices.pop(key, [])
            if waiting:
                self.delivered[key] = waiting[-1]
                return waiting
            return [self.delivered[key]] if key in self.delivered else []


def send(vapid, subscription, urlopen=urllib.request.urlopen, deadline=SEND_SECONDS):
    """Ping one device. Returns the push service's status; 404/410 mean the subscription is gone (an endpoint that is
    not a known push service is never posted to and counts as gone). 0 when it failed or took longer than deadline."""
    if not push_service(subscription.get("endpoint")):
        return 410
    request = urllib.request.Request(subscription["endpoint"], data=b"", method="POST", headers={
        "TTL": "3600", "Urgency": "high", "Content-Length": "0", "Authorization": vapid.header(subscription["endpoint"])})
    status = [0]

    def attempt():
        opener = (_NO_REDIRECT_OPENER.open if urlopen is _STDLIB_URLOPEN and urllib.request.urlopen is _STDLIB_URLOPEN
                  else urlopen)
        try:
            with opener(request, timeout=10) as response:
                status[0] = response.status
        except urllib.error.HTTPError as error:
            status[0] = error.code
        except (OSError, ValueError, http.client.HTTPException):
            pass

    worker = threading.Thread(target=attempt, daemon=True)  # the socket timeout is per read; this bounds the whole send
    worker.start()
    worker.join(deadline)
    return status[0]


TOOL_NAMES = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini"}


def changes(before, after):
    """Notices for what changed between two looks at one login's sessions ({key: thread info}).

    A turn that starts waiting for approval (or waits for more) asks for the user; a running turn that stopped
    running has finished. The first look only sets the baseline."""
    found = []
    for key, now in after.items():
        then = before.get(key)
        if then is None:
            continue
        name = " · ".join(part for part in (now["machine_label"], TOOL_NAMES.get(now["provider"], ""), now["title"]) if part)
        newer = now["approval_at"] is not None and then["approval_at"] is not None and now["approval_at"] > then["approval_at"]
        if now["approvals"] > then["approvals"] or (now["approvals"] and newer):  # newer: one answered, the next asked
            found.append({"kind": "approval", "title": "需要你批准", "body": name})
        elif then["phase"] in ("running", "waiting") and now["phase"] == "idle" and not now["approvals"]:
            found.append({"kind": "finished", "title": "任务已结束", "body": name})
        else:
            continue
        found[-1].update(id=secrets.token_hex(6), thread=now["thread"], machine=now["machine"], at=time.time())
    return found


def sessions(listing, machine_id, machine_label):
    """What a machine's /projects says about each session, keyed by machine and session."""
    found = {}
    for project in listing.get("projects") or []:
        for thread in project.get("threads") or [] if isinstance(project, dict) else []:
            if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
                continue
            found[machine_id + "|" + thread["id"]] = {
                "thread": thread["id"], "machine": machine_id, "machine_label": machine_label,
                "title": str(thread.get("title") or "")[:80], "provider": thread.get("provider") or project.get("provider") or "",
                "phase": thread.get("runtime_phase") or ("running" if (thread.get("status") or {}).get("type") == "active" else "idle"),
                "approvals": int(thread.get("approvals_pending") or 0), "approval_at": approval_at(thread)}
    return found


def approval_at(thread):
    """When the newest pending approval was asked (bridges since 2026-12-09 list it), or None."""
    value = thread.get("approval_at")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class Notifier:
    """Every POLL_SECONDS, for each login with a subscription: read its machines (and the devices they relay), turn
    changes into notices, queue them for each device and ping it."""

    def __init__(self, store, vapid, machines_for, fetch, urlopen=urllib.request.urlopen, sleep=time.sleep, *, names_for=None):
        self.store, self.vapid, self.machines_for, self.fetch = store, vapid, machines_for, fetch
        self.urlopen, self.sleep = urlopen, sleep
        self.names_for = names_for
        self.seen = {}  # login -> {machine or relayed device id: {session key: info}}

    def look(self, login):
        """{machine or "<machine>/<device>" id: its sessions}, None for one that did not answer."""
        found = {}
        names = self.names_for(login) if self.names_for else {}
        def marker(machine):
            code, signal = self.fetch(machine, '/e2ee/notice')
            if (code == 200 and isinstance(signal, dict)
                    and all(isinstance(signal.get(k), str) and len(signal[k]) == 32
                            for k in ('session', 'change'))):
                return signal['session'], signal['change']
            return None

        machines = list(self.machines_for(login))
        for machine in machines:
            via_217 = (login == machine.get('_owner') == 'jontyhuang' and machine['id'] == '217'
                       and not any(m['id'] == '130' for m in machines))
            code, listing = self.fetch(machine, "/projects")
            if code == 423 and machine.get('_owner') == login and machine['id'] in ('217', '218', '130'):
                # Enrolled agents refuse the ordinary catalog. This optional signal
                # carries no workspace data, even for a previously subscribed browser.
                found[machine['id']] = marker(machine)
                if via_217:
                    # An encrypted host no longer returns its relay catalog.
                    found['217/130'] = marker(dict(machine, id='217/130', base=machine['base']+'/relay/130'))
                continue
            if code != 200 or not isinstance(listing, dict):
                found[machine["id"]] = None
                continue
            found[machine["id"]] = sessions(listing, machine["id"], names.get(machine["id"], machine["label"]))
            for relay in listing.get("relays") or []:
                if isinstance(relay, dict) and isinstance(relay.get("id"), str) and RELAY_ID.fullmatch(relay["id"]):
                    relayed = {**machine, "id": machine["id"] + "/" + relay["id"], "label": str(relay.get("label") or relay["id"]),
                               "base": machine["base"] + "/relay/" + relay["id"]}
                    code, inner = self.fetch(relayed, "/projects")
                    if code == 423 and via_217 and relay['id'] == '130':
                        found['217/130'] = marker(relayed)
                        continue
                    found[relayed["id"]] = (sessions(inner, relayed["id"], names.get(relayed["id"], relayed["label"]))
                                            if code == 200 and isinstance(inner, dict) else None)
        return found

    def poll(self):
        logins = self.store.logins()
        for login in set(self.seen) - set(logins):
            del self.seen[login]  # nobody to tell: a device subscribing later starts from a fresh baseline
        for login in logins:
            try:
                self.poll_login(login)
            except Exception:  # one login's bad answer must not hold up the others
                continue

    def poll_login(self, login):
        looked = self.look(login)
        before = self.seen.get(login)
        after, notices = {}, []
        # Each machine and device is compared with its own last answer: one that is off or misses a look keeps its
        # baseline (and so do the devices of a machine that did not answer) without holding up the others.
        for source, now in looked.items():
            then = (before or {}).get(source)
            if now is None:
                if then is not None:
                    after[source] = then
                continue
            if isinstance(now, tuple):
                if isinstance(then, tuple) and then[0] == now[0] and then[1] != now[1]:
                    notices.append(dict(kind='secure', title='Work Anywhere', body='加密工作台有新动态',
                                        id=secrets.token_hex(6), at=time.time()))
            elif isinstance(then, dict):
                notices += changes(then, now)
            after[source] = now
        for source, then in (before or {}).items():
            host = source.partition("/")[0]
            if source not in looked and host != source and host in looked and looked[host] is None:
                after[source] = then
        self.seen[login] = after
        for subscription in self.store.subscriptions(login) if notices else []:
            for notice in notices:
                self.store.queue(login, subscription["endpoint"], notice)
            if send(self.vapid, subscription, self.urlopen) in (404, 410):
                self.store.remove(login, subscription["endpoint"])
        if notices and not self.store.subscriptions(login):
            self.seen.pop(login, None)  # its last device is gone

    def run(self):
        while True:
            try:
                self.poll()
            except Exception:  # a bad answer from one machine must not stop the notifications
                pass
            self.sleep(POLL_SECONDS)


SERVICE_WORKER = r"""// Work Anywhere: cache static assets, never an authenticated application document.
// An old shell can retain obsolete login/reconnection code indefinitely on a slow link.
const SHELL_CACHE='wa-assets-v3';
self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));
self.addEventListener('activate',event=>{
  event.waitUntil((async()=>{
    try{
      const keys=await caches.keys();
      await Promise.all(keys.filter(k=>(k.startsWith('wa-shell-')||k.startsWith('wa-assets-'))&&k!==SHELL_CACHE).map(k=>caches.delete(k)));
    }catch(_){}
    await self.clients.claim();
  })());
});
self.addEventListener('fetch',event=>{
  const req=event.request;
  if(req.method!=='GET')return;
  const url=new URL(req.url);
  if(url.origin!==self.location.origin)return;
  // Navigation stays browser-owned: stream HTML immediately and preserve native
  // redirect/login behavior. Never buffer or deadline the whole application page.
  if(req.mode==='navigate'||!url.pathname.startsWith('/assets/'))return;
  event.respondWith((async()=>{
    let cache;
    try{cache=await caches.open(SHELL_CACHE);const cached=await cache.match(req);if(cached)return cached}catch(_){}
    const response=await fetch(req,{cache:'no-cache'});
    if(response.ok&&response.type==='basic'&&!response.redirected&&cache){
      event.waitUntil(cache.put(req,response.clone()).catch(()=>{}));
    }
    return response;
  })());
});
self.addEventListener('push',event=>event.waitUntil((async()=>{
  const subscription=await self.registration.pushManager.getSubscription();
  let notices=[];
  try{const response=await fetch('/api/push/notices?endpoint='+encodeURIComponent(subscription?subscription.endpoint:''),{credentials:'include',cache:'no-store'});if(response.ok)notices=(await response.json()).notices||[]}catch(error){}
  // Every push must show a notification (Safari withdraws the permission otherwise); with the page on screen it is quiet.
  const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true});
  const quiet=windows.some(client=>client.visibilityState==='visible');
  if(!notices.length)notices=[{id:'update',title:'Work Anywhere',body:'会话有新动态'}];
  for(const notice of notices.slice(-3))await self.registration.showNotification(notice.title,{body:notice.body,tag:String(notice.id),renotify:!quiet,silent:quiet,data:{thread:notice.thread||'',machine:notice.machine||'',secure:notice.kind==='secure'}});
})()));
self.addEventListener('notificationclick',event=>{
  event.notification.close();
  const data=event.notification.data||{},query=data.thread?'?'+new URLSearchParams({thread:data.thread,machine:data.machine||''}):'';
  event.waitUntil((async()=>{
    if(data.secure){await self.clients.openWindow('/secure');return}
    const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true});
    for(const client of windows){if('focus' in client){await client.focus();client.postMessage({type:'open-thread',thread:data.thread||'',machine:data.machine||''});return}}
    await self.clients.openWindow('/'+query);
  })());
});
"""

MANIFEST = {"name": "Work Anywhere", "short_name": "Work Anywhere", "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#f0f4f9", "theme_color": "#f0f4f9", "lang": "zh-CN"}


class PushMixin:
    """The routes: the service worker and manifest, the server key, (un)subscribing a device, and its notices."""
    push_store = None  # set by the app: a PushStore
    push_key_path = None  # where the VAPID key lives
    _push_vapid = None
    _push_vapid_lock = threading.Lock()

    @classmethod
    def push_vapid(cls):
        if cls._push_vapid is None:
            with cls._push_vapid_lock:
                if cls._push_vapid is None:
                    cls._push_vapid = Vapid(cls.push_key_path)
        return cls._push_vapid

    def push_get(self, path):
        if path == "/sw.js":
            self._write_body(200, "application/javascript; charset=utf-8", SERVICE_WORKER.encode("utf-8"), "no-cache",
                             [("Service-Worker-Allowed", "/")])
        elif path == "/manifest.webmanifest":
            self._write_body(200, "application/manifest+json; charset=utf-8", json.dumps(MANIFEST, ensure_ascii=False).encode("utf-8"), "no-cache")
        elif path == "/api/push/key":
            self.send_json(200, {"publicKey": self.push_vapid().public})
        elif path == "/api/push/notices":
            endpoint = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("endpoint", [""])[0]
            self.send_json(200, {"notices": self.push_store.take(self.workspace()[0], endpoint) if endpoint else []})
        else:
            return False
        return True

    def push_post(self, path):
        if path not in ("/api/push/subscribe", "/api/push/unsubscribe"):
            return False
        if self.headers.get("Origin") not in (None, self.allowed_origin):
            self.send_json(403, {"error": "Invalid origin"})
            return True
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.send_json(415, {"error": "JSON required"})
            return True
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 4000:
                raise ValueError("Invalid length")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Invalid body")
        except (ValueError, TypeError):
            self.send_json(400, {"error": "Invalid request"})
            return True
        login = self.workspace()[0]
        try:
            if path == "/api/push/subscribe":
                subscription = valid_subscription(body.get("subscription"))
                if subscription is None:
                    self.send_json(400, {"error": "无效的通知订阅"})
                    return True
                self.push_store.add(login, subscription)
            elif isinstance(body.get("endpoint"), str):
                self.push_store.remove(login, body["endpoint"])
        except (OSError, ValueError):
            self.send_json(503, {"error": "通知订阅暂时无法保存，请稍后重试"})
            return True
        self.send_json(200, {"ok": True})
        return True

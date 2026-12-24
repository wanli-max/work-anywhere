"""Recoverable inbound package hosting, without retaining an HTTP request context."""
import sqlite3
import sys
import threading
import time
from forward_dispatch import package_dispatcher
from forward_store import ForwardError

_RETRY_LOCK = threading.Lock()
_RETRY_STATE: dict[tuple[str, str], tuple[int, float]] = {}  # (user, msg_id) -> (attempts, next_retry_mono)
_MAX_RECOVERY_ATTEMPTS = 8


def spawn(handler_type, user, message):
    from inbox import _forward_store
    import super_agent
    store, lease = _forward_store(), None
    package = message.get('forward_package', {}).get('version') == 1
    if package:
        claimed = store.claim_inbox_route(user, message['id'])
        if claimed is None: return False
        message, lease = claimed
    def work():
        succeeded = False
        try:
            if not handler_type.super_agent_store.get_config(user).get('enabled', True):
                if package: store.finish_inbox_route(user, message['id'])
                succeeded = True
                return
            super_agent.route_inbox_message(user, message, store=handler_type.super_agent_store,
                lookup_workspace=handler_type.lookup_workspace,
                workspace_machines_fn=handler_type.super_agent_workspace_machines,
                bridge_request_fn=handler_type.super_agent_bridge_request,
                team_store=handler_type.team_store, machine_names=handler_type.machine_names,
                archive_store=handler_type.archive_store, package_dispatch_fn=package_dispatcher(handler_type))
            succeeded = True
        finally:
            if succeeded:
                with _RETRY_LOCK:
                    _RETRY_STATE.pop((user, message['id']), None)
            if lease: store.release_inbox_route(user, message['id'], lease)
    def guarded():
        try: work()
        except Exception as exc:
            print(f'inbox-route error for {user}/{message.get("id")}: {exc}', file=sys.stderr)
            with _RETRY_LOCK:
                if len(_RETRY_STATE) > 500:
                    now_m = time.monotonic()
                    for k, (_, until) in list(_RETRY_STATE.items()):
                        if until < now_m - 3600:
                            _RETRY_STATE.pop(k, None)
                attempts, _ = _RETRY_STATE.get((user, message['id']), (0, 0.0))
                attempts += 1
                delay = min(1800, 30 * (2 ** min(attempts - 1, 6)))
                _RETRY_STATE[(user, message['id'])] = (attempts, time.monotonic() + delay)
            if package and attempts >= _MAX_RECOVERY_ATTEMPTS:
                try:
                    store.finish_inbox_route(user, message['id'])
                except (OSError, sqlite3.Error, ForwardError):
                    pass
    worker = threading.Thread(target=guarded, name='inbox-route', daemon=True)
    try: worker.start()
    except BaseException:
        if lease: store.release_inbox_route(user, message['id'], lease)
        raise
    return worker


def receive(handler_type, user, message):
    from inbox import _forward_store, _known_users
    package = message.get('forward_package', {}).get('version') == 1
    agent = handler_type.super_agent_store
    if (user not in _known_users() or message.get('human_notice')
            or message.get('collab_id') and agent.is_collab_stopped(message['collab_id'])
            or not agent.get_config(user).get('enabled', True)
            or package and not getattr(handler_type, 'package_dispatch_supported', False)):
        if package: _forward_store().finish_inbox_route(user, message['id'])
        return False
    return spawn(handler_type, user, message)


def recover_once(handler_type):
    from inbox import _forward_store
    if not getattr(handler_type, 'package_dispatch_supported', False): return 0
    started = 0
    now_m = time.monotonic()
    for user, message in _forward_store().pending_inbox_routes(limit=12):
        with _RETRY_LOCK:
            attempts, next_try = _RETRY_STATE.get((user, message['id']), (0, 0.0))
        if attempts >= _MAX_RECOVERY_ATTEMPTS or now_m < next_try:
            continue
        if receive(handler_type, user, message):
            started += 1
            if started >= 3:
                break
    return started


def start_recovery(handler_type, *, stop=None, interval=30):
    stop = stop if stop is not None else threading.Event()
    def run():
        while not stop.is_set():
            try: recover_once(handler_type)
            except (OSError, sqlite3.Error, ForwardError): pass
            stop.wait(interval)
    worker = threading.Thread(target=run, name='inbox-route-recovery', daemon=True)
    worker.start()
    return stop, worker

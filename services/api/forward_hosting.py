"""Recoverable inbound package hosting, without retaining an HTTP request context."""
import sqlite3
import threading
from forward_dispatch import package_dispatcher
from forward_store import ForwardError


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
        try:
            if not handler_type.super_agent_store.get_config(user).get('enabled', True):
                if package: store.finish_inbox_route(user, message['id'])
                return
            super_agent.route_inbox_message(user, message, store=handler_type.super_agent_store,
                lookup_workspace=handler_type.lookup_workspace,
                workspace_machines_fn=handler_type.super_agent_workspace_machines,
                bridge_request_fn=handler_type.super_agent_bridge_request,
                team_store=handler_type.team_store, machine_names=handler_type.machine_names,
                archive_store=handler_type.archive_store, package_dispatch_fn=package_dispatcher(handler_type))
        finally:
            if lease: store.release_inbox_route(user, message['id'], lease)
    def guarded():
        try: work()
        except Exception: pass  # Durable pending row survives for the recovery worker.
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
    for user, message in _forward_store().pending_inbox_routes():
        started += bool(receive(handler_type, user, message))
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

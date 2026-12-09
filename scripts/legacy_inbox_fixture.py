"""Actual isolated inbox/API/two bridges for old text handoff; no model workers."""
import json
import sys
import uuid
from unittest.mock import patch
from test_forward_dispatch_http import ForwardDispatchHTTPTests


def main():
    case = ForwardDispatchHTTPTests()
    try:
        case.setUp()
        for active in (
            patch.object(case.target, 'model_catalog', return_value=[{'id':'default','provider':'claude'}, {'id':'synthetic-extra','provider':'claude'}]),
            patch.object(case.target.native_sessions, 'HOME', case.target.STATE_FILE.parent),
            patch.object(case.target.native_sessions, 'discover', return_value=[]),
            patch.object(case.target, 'managed_project_paths', return_value=[]),
            patch.object(case.target.codex_native, 'probe_capabilities', return_value={}),
            patch.object(case.target.codex_native, 'get_goal', return_value={'goal': None}),
        ):
            active.start(); case.addCleanup(active.stop)
        users = json.loads(case.workspaces.read_text())
        users['bob']['machines'].append({**users['bob']['machines'][0], 'id': 'mirror'})
        case.workspaces.write_text(json.dumps(users))

        def reset():
            for job in case.target.STATE['jobs'].values(): job['status'] = 'completed'
            with case.target.LOCK: case.target.save({})
            mid = case.store.send_text('alice', 'bob', uuid.uuid4().hex, {'text': 'Legacy synthetic inbox text'})[0]['id']
            return mid

        print(json.dumps({'port': case.fx.case.api.server_port, 'mid': reset(), 'thread': case.target_tid,
                          'session': case.fx.case.api_module.Handler.session_store.create('bob', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'reset': print(json.dumps({'mid': reset()}), flush=True)
    finally:
        case.doCleanups()


if __name__ == '__main__': main()

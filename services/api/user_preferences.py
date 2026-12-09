"""Account-scoped UI preferences. Only explicit preference fields are accepted."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

CHOICES = {
    'theme': ('gemini-light', 'gemini-dark', 'classic', 'orange'),
    'sendMode': ('fast', 'confirm'),
    'runningSend': ('queued', 'steer'),
    'fastDelivery': ('queue', 'immediate'),
}
DEFAULTS = {name: values[0] for name, values in CHOICES.items()}


class PreferenceStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.lock = threading.Lock()

    def path(self, user):
        return self.directory / (hashlib.sha256(user.encode()).hexdigest() + '.json')

    def get(self, user):
        try:
            value = json.loads(self.path(user).read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'revision': 0, 'settings': dict(DEFAULTS)}
        except (ValueError, UnicodeError) as error:
            raise ValueError('Invalid saved preferences') from error
        if (not isinstance(value, dict) or type(value.get('revision')) is not int
                or value['revision'] < 1 or not isinstance(value.get('settings'), dict)
                or set(value['settings']) != set(CHOICES)
                or any(value['settings'][key] not in choices for key, choices in CHOICES.items())):
            raise ValueError('Invalid saved preferences')
        return value

    def update(self, user, patch, initialize=False):
        if (not isinstance(patch, dict) or not patch or set(patch) - set(CHOICES)
                or any(not isinstance(value, str) or value not in CHOICES[key] for key, value in patch.items())):
            raise ValueError('Invalid preference values')
        with self.lock:
            current = self.get(user)
            if initialize and current['revision']:
                return current
            settings = {**current['settings'], **patch}
            if settings == current['settings'] and current['revision']:
                return current
            result = {'revision': current['revision'] + 1, 'settings': settings}
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temporary = tempfile.mkstemp(dir=self.directory, suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(result, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path(user))
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
            return result


class PreferenceMixin:
    def preferences_request(self, path, post=False):
        if path != '/api/preferences':
            return False
        user = self.workspace()[0]  # allow_request has already authenticated the proxy identity.
        try:
            if post:
                if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    self.send_json(415, {'error': 'JSON required'})
                    return True
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 2048:
                    raise ValueError('Invalid request length')
                payload = json.loads(self.rfile.read(length))
                if (not isinstance(payload, dict) or set(payload) - {'settings', 'initialize'}
                        or type(payload.get('initialize', False)) is not bool):
                    raise ValueError('Invalid preference request')
                try:
                    result = self.preference_store.update(user, payload.get('settings'), payload.get('initialize', False))
                except ValueError as error:
                    # Invalid on-disk state must not be silently overwritten with defaults.
                    if str(error) == 'Invalid saved preferences':
                        raise OSError('Saved preference data unavailable') from error
                    raise
            else:
                try:
                    result = self.preference_store.get(user)
                except ValueError as error:
                    raise OSError('Saved preference data unavailable') from error
            self.send_json(200, {'user': user, **result})
        except (ValueError, TypeError):
            self.send_json(400, {'error': '设置内容无效'})
        except OSError:
            self.send_json(503, {'error': '账号设置暂时无法读取或保存，请稍后重试'})
        return True

"""Account-scoped UI preferences. Only explicit preference fields are accepted."""
import base64
import hashlib
import json
import os
import re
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


# Optional, independently patchable keys keep existing preference files valid.
MODEL_KEY = re.compile(r'model:(codex|claude|gemini):[a-zA-Z0-9._~%!*()\x27-]{0,192}')
THINKING_KEY = re.compile(r'thinking:(codex|claude|gemini):[a-zA-Z0-9._~%!*()\x27/:@-]{1,160}')
THINKING_VALUES = frozenset(('', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'))
MACHINE_ID_RE = re.compile(r'^[a-zA-Z0-9._~%!*()\x27:/@-]{1,128}$')
OPTIONAL_CHOICES = {
    'providerMode': ('', 'single', 'multi'),
    'uiLanguage': ('', 'zh-CN', 'en', 'ja'),
    'defaultPermission': ('', 'full', 'auto', 'edits', 'ask'),
}
AGENT_IDS = ('codex', 'gemini', 'claude')


def valid_visible_agents(value):
    if value == '':
        return True
    parts = value.split(',')
    return bool(parts) and len(parts) == len(set(parts)) and all(part in AGENT_IDS for part in parts)


def valid_machine_list(value):
    if value == '':
        return True
    if len(value) > 1024:
        return False
    parts = value.split(',')
    return (1 <= len(parts) <= 50 and len(parts) == len(set(parts))
            and all(bool(MACHINE_ID_RE.fullmatch(part)) for part in parts))


def valid_preference(key, value):
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    if key in CHOICES:
        return value in CHOICES[key]
    if key in OPTIONAL_CHOICES:
        return value in OPTIONAL_CHOICES[key]
    if key in ('visibleAgents', 'selectedAgents'):
        return valid_visible_agents(value)
    if key == 'selectedMachines':
        return valid_machine_list(value)
    if THINKING_KEY.fullmatch(key):
        return value in THINKING_VALUES
    return bool(MODEL_KEY.fullmatch(key) and len(value) <= 160
                and value.isprintable() and value == value.strip())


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
                or not CHOICES.keys() <= value['settings'].keys()
                or any(not valid_preference(k, v) for k, v in value['settings'].items())):
            raise ValueError('Invalid saved preferences')
        return value

    def update(self, user, patch, initialize=False):
        if (not isinstance(patch, dict) or not patch
                or any(not valid_preference(key, value) for key, value in patch.items())):
            raise ValueError('Invalid preference values')
        with self.lock:
            current = self.get(user)
            if initialize and current['revision']:
                return current
            settings = {**current['settings'], **patch}
            settings = {k: v for k, v in settings.items() if v}
            if len(settings) > len(CHOICES) + 500:
                raise ValueError('Too many model preferences')
            if settings == current['settings'] and current['revision']:
                return current
            result = {'revision': current['revision'] + 1, 'settings': settings}
            self._save(self.path(user), result)
            return result

    def _save(self, path, result):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(dir=self.directory, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(result, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def avatar_response(self, user, raw=None, known=None):
        """The authenticated account owns the thumbnail. No task or device ID is accepted."""
        path = self.path(user).with_suffix('.avatar.json')
        invalid = (400, {'error': '头像格式无效'})
        try:
            if raw is not None:
                if not 1 <= len(raw) <= MAX_AVATAR_BODY:
                    return invalid
                payload = json.loads(raw)
                if (not isinstance(payload, dict) or set(payload) != {'expected_user', 'revision', 'choice'}
                        or type(payload['revision']) is not int or payload['revision'] < 0
                        or not valid_avatar(payload['choice'])):
                    return invalid
                if payload['expected_user'] != user:
                    return 409, {'error': '登录账号已更改'}
        except (ValueError, RecursionError):
            return invalid
        try:
            with self.lock:
                try:
                    state = json.loads(path.read_text(encoding='utf-8'))
                except FileNotFoundError:
                    state = {'revision': 0, 'choice': None}
                else:
                    if (not isinstance(state, dict) or type(state.get('revision')) is not int
                            or state['revision'] < 1 or not valid_avatar(state.get('choice'))):
                        raise ValueError('Invalid saved avatar')
                if raw is not None:
                    # A reset is an explicit choice. An older offline browser may not undo it.
                    if state['choice'] != payload['choice']:
                        if state['revision'] != payload['revision']:
                            return 409, {'error': '头像已在其他设备更新', 'user': user, **state}
                        state = {'revision': state['revision'] + 1, 'choice': payload['choice']}
                        self._save(path, state)
                elif known == str(state['revision']):
                    return 200, {'user': user, 'revision': state['revision'], 'unchanged': True}
                return 200, {'user': user, **state}
        except (OSError, ValueError, RecursionError):
            return 503, {'error': '账号头像暂时无法读取或保存，请稍后重试'}


MAX_AVATAR_BODY = 96 * 1024
AVATAR_PRESETS = frozenset(('coder', 'sun', 'mint', 'orbit', 'tabby', 'panda', 'capybara', 'shiba'))
JPEG_PREFIX = 'data:image/jpeg;base64,'


def valid_avatar(value):
    if not isinstance(value, str) or len(value) > 90000:
        return False
    if value in AVATAR_PRESETS:
        return True
    if not value.startswith(JPEG_PREFIX):
        return False
    try:
        image = base64.b64decode(value[len(JPEG_PREFIX):], validate=True)
    except ValueError:
        return False
    # Accept the browser's square canvas JPEG only. Inspect dimensions without decoding pixels.
    if not image.startswith(b'\xff\xd8') or not image.endswith(b'\xff\xd9'):
        return False
    pos, frame = 2, False
    while pos + 4 < len(image) and image[pos] == 0xff:
        marker = image[pos + 1]
        size = int.from_bytes(image[pos + 2:pos + 4], 'big')
        end = pos + 2 + size
        if size < 2 or end > len(image) - 2:
            return False
        if marker in (0xc0, 0xc1, 0xc2):
            if frame or size < 11 or image[pos+4:pos+9] != b'\x08\x00\xa0\x00\xa0':
                return False
            frame = True
        elif marker == 0xda:
            return frame and size >= 8 and end < len(image) - 2
        pos = end
    return False


class PreferenceMixin:
    def _reject_origin(self):
        origin = self.headers.get('Origin')
        allowed = getattr(self, 'allowed_origin', None)
        if origin is not None and origin != allowed:
            self.send_json(403, {'error': 'Origin rejected'})
            return True
        return False

    def preferences_request(self, path, post=False):
        if path == '/api/preferences/avatar':
            user = self.workspace()[0]
            raw = None
            if post:
                if self._reject_origin():
                    return True
                if self.headers.get_content_type() != 'application/json':
                    self.send_json(415, {'error': 'JSON required'})
                    return True
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    length = 0
                if not 1 <= length <= MAX_AVATAR_BODY:
                    self.send_json(400, {'error': '头像大小无效'})
                    return True
                raw = self.rfile.read(length)
            self.send_json(*self.preference_store.avatar_response(user, raw, self.headers.get('X-Avatar-Revision')))
            return True
        if path != '/api/preferences':
            return False
        user = self.workspace()[0]  # allow_request has already authenticated the proxy identity.
        try:
            if post:
                if self._reject_origin():
                    return True
                if self.headers.get_content_type() != 'application/json':
                    self.send_json(415, {'error': 'JSON required'})
                    return True
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 4096:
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
        except (ValueError, TypeError, RecursionError):
            self.send_json(400, {'error': '设置内容无效'})
        except OSError:
            self.send_json(503, {'error': '账号设置暂时无法读取或保存，请稍后重试'})
        return True

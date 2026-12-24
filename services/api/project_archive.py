"""Archived project groups, one JSON file per login. Keys are opaque strings from the page."""

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path

MAX_ARCHIVED = 1000


class ArchiveFull(Exception):
    pass


class ArchiveStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        # The API is one process with many threads, so a process lock serialises read-modify-write.
        self.lock = threading.Lock()

    def path(self, user):
        return self.directory / (hashlib.sha256(user.encode("utf-8")).hexdigest()[:32] + ".json")

    def get(self, user, for_update=False):
        try:
            keys = json.loads(self.path(user).read_text(encoding="utf-8"))["archived_projects"]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            if for_update:
                raise
            return []
        if isinstance(keys, list) and all(isinstance(key, str) for key in keys):
            return keys
        if for_update:
            raise ValueError("Invalid archived projects list")
        return []

    def set(self, user, key, archived):
        with self.lock:
            keys = self.get(user, for_update=True)
            if archived == (key in keys):
                return keys
            if archived and len(keys) >= MAX_ARCHIVED:
                raise ArchiveFull()
            keys = keys + [key] if archived else [k for k in keys if k != key]
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temp = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump({"archived_projects": keys}, handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, self.path(user))
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise
            return keys

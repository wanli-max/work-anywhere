"""Account-specific display names, keyed by stable machine IDs including relays."""
import sqlite3
from contextlib import closing
from pathlib import Path


class MachineNames:
    def __init__(self, directory):
        self.path = Path(directory) / 'machine-names.sqlite3'

    def get(self, login):
        if not self.path.exists():
            return {}
        with closing(sqlite3.connect(self.path)) as db:
            # A first writer may have opened the file but not committed its table yet.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='names'").fetchone():
                return {}
            return dict(db.execute('SELECT machine, name FROM names WHERE login = ?', (login,)))

    def set(self, login, machine, name):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS names (login TEXT, machine TEXT, name TEXT NOT NULL, '
                       'PRIMARY KEY (login, machine))')
            if name:
                db.execute('INSERT OR REPLACE INTO names VALUES (?, ?, ?)', (login, machine, name))
            else:
                db.execute('DELETE FROM names WHERE login = ? AND machine = ?', (login, machine))

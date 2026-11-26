"""Count the statements every SQLite connection a test opens runs (#744)."""
import sqlite3


class Statements:
    """Every statement run since the last :meth:`reset`, upper-cased."""

    def __init__(self):
        self.seen = []

    def reset(self):
        self.seen.clear()

    @property
    def write_transactions(self):
        return sum(1 for text in self.seen if text.startswith("BEGIN IMMEDIATE"))

    @property
    def schema_statements(self):
        return sum(1 for text in self.seen if text.startswith(("CREATE ", "ALTER ")))

    def record(self, statement):
        self.seen.append(statement.strip().upper())


def counting(monkeypatch):
    """Route ``sqlite3.connect`` through a tracer for the rest of the test."""
    statements = Statements()
    original = sqlite3.connect

    def connect(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.record)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return statements

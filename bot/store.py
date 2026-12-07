import datetime
import sqlite3
import threading

_SCHEMA = """
CREATE TABLE IF NOT EXISTS archived(
  uid        TEXT PRIMARY KEY,
  target     TEXT NOT NULL,
  key        TEXT,
  chat_id    INTEGER,
  message_id INTEGER,
  created_at TEXT NOT NULL
);
"""


class Store:
    """用 SQLite 记录已归档对象的唯一 ID，实现去重。"""

    def __init__(self, path: str = "archive.db"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.executescript(_SCHEMA)
        self.conn.commit()
        self._lock = threading.Lock()

    def seen(self, uid: str) -> bool:
        with self._lock:
            cur = self.conn.execute("SELECT 1 FROM archived WHERE uid = ? LIMIT 1", (uid,))
            return cur.fetchone() is not None

    def mark(self, uid: str, target: str, key: str | None = None,
             chat_id: int | None = None, message_id: int | None = None):
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO archived(uid, target, key, chat_id, message_id, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (uid, target, key, chat_id, message_id, datetime.datetime.now().isoformat()),
            )
            self.conn.commit()

    def close(self):
        self.conn.close()

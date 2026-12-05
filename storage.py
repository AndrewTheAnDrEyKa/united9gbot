import sqlite3
from contextlib import closing


SANTA_ID = "secret-santa-2026"
DIARY_CHECK_ID = "diary-homework-check"


class Storage:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL
                )
            """)
            connection.execute("INSERT OR IGNORE INTO events VALUES (?, ?, ?)", (
                SANTA_ID, "Тайный Санта 2026",
                "Готовим друг другу подарки и держим в секрете, кому дарим.\n\n"
                "В анкете можно написать, чем ты увлекаешься, что было бы приятно получить "
                "и чего лучше не дарить.",
            ))
            connection.execute("""
                INSERT INTO events VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET title = excluded.title, description = excluded.description
                WHERE events.title = ?
            """, (
                DIARY_CHECK_ID, "Проверка дневников",
                "Хочешь стать проверяющим дневников? "
                "Оставь заявку, и команда узнает, кто готов помочь.",
                "Проверка дневников и домашних работ",
            ))
            connection.execute("""
                CREATE TABLE IF NOT EXISTS announcements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL
                )
            """)
            columns = {column[1] for column in connection.execute("PRAGMA table_info(participants)")}
            legacy = columns and "event_id" not in columns
            if legacy:
                connection.execute("ALTER TABLE participants RENAME TO participants_legacy")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS participants (
                    user_id INTEGER NOT NULL,
                    event_id TEXT NOT NULL REFERENCES events(id),
                    wishes TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    name TEXT,
                    username TEXT,
                    PRIMARY KEY (user_id, event_id)
                )
            """)
            if legacy:
                active = "active" if "active" in columns else "1"
                name = "name" if "name" in columns else "NULL"
                username = "username" if "username" in columns else "NULL"
                connection.execute(f"""
                    INSERT INTO participants (user_id, event_id, wishes, active, name, username)
                    SELECT user_id, ?, wishes, {active}, {name}, {username} FROM participants_legacy
                """, (SANTA_ID,))
                connection.execute("DROP TABLE participants_legacy")
            connection.execute("CREATE INDEX IF NOT EXISTS participants_by_event ON participants(event_id)")

    def connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def query(self, sql, *parameters):
        with closing(self.connect()) as connection, connection:
            return connection.execute(sql, parameters).fetchone()

    def event(self, event_id):
        return self.query("SELECT title, description FROM events WHERE id = ?", event_id)

    def participant(self, user_id, event_id=SANTA_ID):
        return self.query("SELECT wishes FROM participants WHERE user_id = ? AND event_id = ? AND active = 1",
                          user_id, event_id)

    def participants(self, event_id=SANTA_ID):
        with closing(self.connect()) as connection:
            return connection.execute("""
                SELECT user_id, wishes, active, name, username
                FROM participants WHERE event_id = ?
                ORDER BY active DESC, name COLLATE NOCASE, user_id
            """, (event_id,)).fetchall()

    def remember_profile(self, user_id, name, username):
        self.query("""
            UPDATE participants SET name = ?, username = ?
            WHERE user_id = ? AND (name IS NOT ? OR username IS NOT ?)
        """, name, username, user_id, name, username)

    def apply_participation(self, action, user_id, wishes, name, username, event_id=SANTA_ID):
        if action == "join":
            self.query("""
                INSERT INTO participants (user_id, wishes, name, username, event_id) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, event_id) DO UPDATE SET
                    wishes = excluded.wishes, active = 1, name = excluded.name, username = excluded.username
                WHERE participants.active = 0
            """, user_id, wishes, name, username, event_id)
        elif action == "edit":
            self.query("UPDATE participants SET wishes = ?, name = ?, username = ? WHERE user_id = ? AND event_id = ?",
                       wishes, name, username, user_id, event_id)
        elif action == "cancel":
            self.query("UPDATE participants SET active = 0, name = ?, username = ? WHERE user_id = ? AND event_id = ?",
                       name, username, user_id, event_id)

    def announcement(self, announcement_id=None):
        if announcement_id is None:
            return self.query("SELECT * FROM announcements ORDER BY id DESC LIMIT 1")
        return self.query("SELECT * FROM announcements WHERE id = ?", announcement_id)


    def adjacent(self, announcement_id, older):
        if older:
            return self.query("SELECT id FROM announcements WHERE id < ? ORDER BY id DESC LIMIT 1",
                              announcement_id)
        return self.query("SELECT id FROM announcements WHERE id > ? ORDER BY id LIMIT 1",
                          announcement_id)

    def apply_announcement(self, action, announcement_id, body):
        if action == "publish":
            self.query("INSERT INTO announcements (body) VALUES (?)", body)
        elif action == "rewrite":
            self.query("UPDATE announcements SET body = ? WHERE id = ?", body, announcement_id)
        elif action == "delete":
            self.query("DELETE FROM announcements WHERE id = ?", announcement_id)

import json

from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey


class SQLiteStorage(BaseStorage):
    def __init__(self, db):
        self.db = db

    @staticmethod
    def key(key: StorageKey):
        return json.dumps(
            [key.bot_id, key.chat_id, key.user_id, key.thread_id, key.business_connection_id, key.destiny]
        )

    async def set_state(self, key, state: StateType = None):
        value = state.state if hasattr(state, "state") else state
        await self.db.execute(
            "INSERT INTO fsm(key,state) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET state=?",
            (self.key(key), value, value),
        )

    async def get_state(self, key):
        rows = await self.db.rows("SELECT state FROM fsm WHERE key=?", (self.key(key),))
        return rows[0]["state"] if rows else None

    async def set_data(self, key, data):
        value = json.dumps(data)
        await self.db.execute(
            "INSERT INTO fsm(key,data) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET data=?",
            (self.key(key), value, value),
        )

    async def get_data(self, key):
        rows = await self.db.rows("SELECT data FROM fsm WHERE key=?", (self.key(key),))
        return json.loads(rows[0]["data"]) if rows else {}

    async def close(self):
        pass  # Connection belongs to the application.

import pytest_asyncio

from database.repository import Database


@pytest_asyncio.fixture
async def db(tmp_path):
    db = Database(tmp_path / "test.sqlite3")
    await db.open()
    yield db
    await db.close()

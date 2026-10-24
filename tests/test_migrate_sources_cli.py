import asyncio
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest

from database.repository import Database
from scripts import migrate_sources as cli
from services import source_migration as sm

TOKEN = "987654:SECRET-token-value"
ROOT = Path(__file__).resolve().parents[1]


class FakeBot:
    sent = 0
    fail_with = None
    instances: ClassVar[list] = []

    def __init__(self, token):
        self.id = int(token.split(":")[0])
        self.session = SimpleNamespace(close=AsyncMock())
        self.files = {}
        self.deleted = []
        FakeBot.instances.append(self)

    async def send_document(self, chat_id, document, **kwargs):
        if FakeBot.fail_with:
            raise RuntimeError(FakeBot.fail_with)
        FakeBot.sent += 1
        key = f"AgACAgIAAxkBAAI{FakeBot.sent}-private-file-id"
        self.files[key] = document.data
        return SimpleNamespace(message_id=7, document=SimpleNamespace(file_id=key, file_unique_id="uniq"))

    async def download(self, file, destination, **kwargs):
        destination.write(self.files[file])

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


@pytest.fixture
def world(tmp_path, monkeypatch):
    FakeBot.sent, FakeBot.fail_with, FakeBot.instances = 0, None, []
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("aiogram.Bot", FakeBot)
    return tmp_path


def make_source(tmp_path, data=b"private image bytes " * 50):
    folder = tmp_path / "images"
    folder.mkdir(exist_ok=True)
    path = folder / (hashlib.sha256(data).hexdigest() + ".source")
    path.write_bytes(data)
    return path, data


async def seed(tmp_path, source, count=2, uid=5):
    db = Database(tmp_path / "bot.sqlite3")
    await db.open()
    ids = [await db.add_emoji(uid, str(source), f"/r/{i}.png", {}, media=(987654, f"res-{i}", f"ures-{i}"))
           for i in range(count)]
    await db.close()
    return ids


async def rows(tmp_path, sql="SELECT * FROM emoji_source_media"):
    db = Database(tmp_path / "bot.sqlite3")
    await db.open()
    try:
        return await db.rows(sql)
    finally:
        await db.close()


def test_dry_run_is_default_and_execute_needs_explicit_arguments(capsys):
    parser = cli.build_parser()
    assert parser.parse_args([]).execute is False
    for argv in (
        ["--execute"],
        ["--execute", "--chat-id", "1"],
        ["--execute", "--source", "/x"],
        ["--chat-id", "1", "--delete-service-message"],
        ["--rollback"],
        ["--execute", "--rollback", "--source", "/x", "--chat-id", "1"],
    ):
        with pytest.raises(SystemExit) as stop:
            cli.validate(parser, parser.parse_args(argv))
        assert stop.value.code == 2, argv
    cli.validate(parser, parser.parse_args(["--execute", "--chat-id", "-100", "--source", "/x"]))
    cli.validate(parser, parser.parse_args(["--source", "/x"]))  # dry-run of one file


def test_script_never_starts_polling():
    text = (ROOT / "scripts" / "migrate_sources.py").read_text(encoding="utf-8")
    code = re.sub(r'""".*?"""', "", text, flags=re.DOTALL)
    code = re.sub(r"#.*", "", code)
    for forbidden in ("start_polling", "Dispatcher", "get_updates", "getUpdates", "run_polling", "aiogram.dispatcher"):
        assert forbidden not in code, forbidden
    docker = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert 'CMD ["python", "-m", "bot"]' in docker
    copied = re.findall(r"COPY --chown=bot:bot (scripts/\S+)", docker)
    assert sorted(copied) == ["scripts/__init__.py", "scripts/migrate_sources.py"]


async def test_default_run_is_dry_run_and_writes_nothing(world, capsys):
    path, _ = make_source(world)
    await seed(world, path)
    assert await cli.main(["--source", str(path)]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["status"] == "upload_required"
    assert FakeBot.sent == 0 and await rows(world) == []
    assert FakeBot.instances[0].session.close.await_count == 1


async def test_listing_without_source_is_dry_run(world, capsys):
    path, _ = make_source(world)
    await seed(world, path)
    assert await cli.main([]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "upload_required"
    assert FakeBot.sent == 0


async def test_execute_uploads_once_links_both_records_and_masks_output(world, capsys):
    path, data = make_source(world)
    first, second = await seed(world, path)
    argv = ["--execute", "--chat-id", "-1001", "--source", str(path), "--emoji-id", str(first),
            "--emoji-id", str(second), "--delete-service-message"]
    assert await cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "private-file-id" not in out and TOKEN not in out and "private image" not in out
    assert str(world) not in out  # only the file name is shown
    assert json.loads(out)["status"] == "uploaded"
    stored = await rows(world)
    assert [r["emoji_id"] for r in stored] == [first, second] and len({r["file_id"] for r in stored}) == 1
    assert all(r["verified_at"] and r["sha256"] == hashlib.sha256(data).hexdigest() for r in stored)
    assert FakeBot.sent == 1 and FakeBot.instances[0].deleted == [7]
    # Re-run: nothing is uploaded again.
    assert await cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_migrated"
    assert FakeBot.sent == 1
    assert path.read_bytes() == data  # the file is never removed


async def test_errors_hide_token_and_create_no_rows(world, capsys):
    path, _ = make_source(world)
    await seed(world, path)
    FakeBot.fail_with = f"request to https://api.telegram.org/bot{TOKEN}/sendDocument failed"
    code = await cli.main(["--execute", "--chat-id", "-1001", "--source", str(path)])
    captured = capsys.readouterr()
    assert code == 1 and TOKEN not in captured.err + captured.out and "***" in captured.err
    assert await rows(world) == []


async def test_rollback_removes_only_links(world, capsys):
    path, data = make_source(world)
    await seed(world, path)
    assert await cli.main(["--execute", "--chat-id", "-1", "--source", str(path)]) == 0
    capsys.readouterr()
    assert await cli.main(["--rollback", "--source", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 2
    assert await rows(world) == []
    assert len(await rows(world, "SELECT * FROM emojis")) == 2 and path.read_bytes() == data


async def test_ownership_failure_exits_cleanly_without_upload(world, capsys):
    path, _ = make_source(world)
    (_first, _second) = await seed(world, path)
    code = await cli.main(["--execute", "--chat-id", "-1", "--source", str(path), "--emoji-id", "999"])
    assert code == 1 and "do not use this file" in capsys.readouterr().err
    assert FakeBot.sent == 0 and await rows(world) == []


def test_only_one_migration_process_can_hold_the_lock(tmp_path):
    with (cli.single_run_lock(tmp_path), pytest.raises(SystemExit, match="already running"), cli.single_run_lock(tmp_path)):
        pass
    with cli.single_run_lock(tmp_path):  # released afterwards
        pass


def test_helpers_mask_and_scrub():
    assert cli.mask("AgACAgIAAxkBAAI123") == "AgACAg..."
    assert cli.scrub(f"url/bot{TOKEN}/x", TOKEN) == "url/bot***/x"
    assert sm.legacy_suffix("/a/b.source") == "" and sm.legacy_suffix("/a/b.MP4") == ".mp4"


def test_module_runs_with_help_without_credentials():
    result = subprocess.run([sys.executable, "-m", "scripts.migrate_sources", "--help"], cwd=ROOT,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0 and "--execute" in result.stdout
    assert asyncio.iscoroutinefunction(cli.main)
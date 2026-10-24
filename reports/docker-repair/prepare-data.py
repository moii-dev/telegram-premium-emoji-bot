"""Create a separate Linux-ready data snapshot; never edit the source database."""
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from config.settings import Settings


def linux_paths(value):
    if isinstance(value, str):
        normalized = value.replace("\\", "/")
        if normalized.startswith("data/"):
            return "/app/" + normalized
        prefix = str(source).replace("\\", "/") + "/"
        if normalized.lower().startswith(prefix.lower()):
            return "/app/data/" + normalized[len(prefix):]
        return value
    if isinstance(value, list):
        return [linux_paths(item) for item in value]
    if isinstance(value, dict):
        return {key: linux_paths(item) for key, item in value.items()}
    return value


source = Settings().data_dir.resolve()
target = Path("reports/docker-backup") / ("linux-data-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
shutil.copytree(source, target, ignore=shutil.ignore_patterns("bot.sqlite3", "bot.sqlite3-wal", "bot.sqlite3-shm"))
with sqlite3.connect((source / "bot.sqlite3").as_uri() + "?mode=ro", uri=True) as original:
    with sqlite3.connect(target / "bot.sqlite3") as db:
        original.backup(db)
        changed = 0
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            columns = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
            for row in db.execute(f'SELECT rowid, * FROM "{table}"').fetchall():
                for column, value in zip(columns, row[1:]):
                    if not isinstance(value, str):
                        continue
                    replacement = linux_paths(value)
                    try:
                        parsed = json.loads(value)
                    except (ValueError, TypeError):
                        pass
                    else:
                        updated = linux_paths(parsed)
                        if updated != parsed:
                            replacement = json.dumps(updated, ensure_ascii=False)
                    if replacement != value:
                        db.execute(f'UPDATE "{table}" SET "{column}"=? WHERE rowid=?', (replacement, row[0]))
                        changed += 1
        db.commit()
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError("Snapshot integrity check failed")
        missing = 0
        for row in db.execute("SELECT source, result FROM emojis"):
            for filename in row:
                if not filename.startswith("/app/data/"):
                    raise RuntimeError("Unmapped emoji path in snapshot")
                if not (target / filename.removeprefix("/app/data/")).is_file():
                    missing += 1
        summary = {"snapshot": str(target.resolve()), "integrity": integrity, "changed_fields": changed,
                   "missing_referenced_files": missing,
                   "counts": {t: db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}}
        print(json.dumps(summary, ensure_ascii=False))
        Path("reports/docker-repair/snapshot-result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        if missing:
            raise RuntimeError("Snapshot contains missing image references; review before starting bot")

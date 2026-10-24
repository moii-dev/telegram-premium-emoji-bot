"""Read-only aggregate inventory. Never print IDs, tokens, filenames or media bytes."""
import argparse
import base64
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path


def encoded_media(value):
    if not isinstance(value, str):
        return False
    if value.startswith(("data:image/", "data:video/")):
        return True
    if len(value) >= 32 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", value):
        try:
            raw = base64.b64decode(value[:128], validate=True)
            return raw.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"RIFF", b"\x1aE\xdf\xa3")) or raw[4:8] == b"ftyp"
        except ValueError:
            return False
    try:
        obj = json.loads(value)
    except (ValueError, TypeError):
        return False
    if isinstance(obj, dict):
        return any(encoded_media(v) for v in obj.values())
    if isinstance(obj, list):
        return any(encoded_media(v) for v in obj)
    return False


def inventory(root):
    root = Path(root)
    result = {"root": str(root.resolve()), "directories": {}, "databases": {}}
    for directory in [root, *sorted(p for p in root.iterdir() if p.is_dir())]:
        files = [p for p in directory.rglob("*") if p.is_file()] if directory != root else [p for p in root.iterdir() if p.is_file()]
        result["directories"][str(directory.relative_to(root))] = {
            "files": len(files), "bytes": sum(p.stat().st_size for p in files),
            "extensions": dict(Counter(p.suffix for p in files)),
        }
    for path in sorted(p for p in root.rglob("*") if p.suffix in {".sqlite3", ".db"}):
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
            tables = {}
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                quoted = '"' + table.replace('"', '""') + '"'
                rows = conn.execute(f"SELECT * FROM {quoted}").fetchall()
                tables[table] = {"rows": len(rows),
                                 "blob_cells": sum(isinstance(v, bytes) for row in rows for v in row),
                                 "encoded_media_cells": sum(encoded_media(v) for row in rows for v in row)}
            result["databases"][str(path.relative_to(root))] = tables
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root")
    print(json.dumps(inventory(parser.parse_args().root), ensure_ascii=True, indent=2))

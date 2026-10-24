"""Aggregate-only media marker scan; never echo potentially private log content."""
import json
import re
import sys
from pathlib import Path


def scan(text):
    return {
        "data_media_uris": len(re.findall(r"data:(?:image|video)/", text)),
        "base64_media_signatures": len(re.findall(r"iVBORw0KGgo|/9j/4|R0lGOD[lh]|GkXf", text)),
        "long_base64_runs": len(re.findall(r"[A-Za-z0-9+/]{512,}={0,2}", text)),
    }


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(scan(sys.stdin.read())))
    else:
        paths = [p for p in Path(sys.argv[1]).rglob("*") if p.suffix in {".log", ".json", ".txt"}]
        counts = [scan(p.read_text(encoding="utf-8", errors="replace")) for p in paths]
        print(json.dumps({"files_scanned": len(paths),
                          "counts": {k: sum(c[k] for c in counts) for k in scan("")}}))

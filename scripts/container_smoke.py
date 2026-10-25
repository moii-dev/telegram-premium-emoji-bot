"""Offline smoke: real SQLite/WAL, FFmpeg, non-root and persistent volume; no Telegram token."""
import os
import subprocess
import uuid
from pathlib import Path


def run(*args):
    result = subprocess.run(args, check=False, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'Test command failed ({result.returncode}): {result.stderr[-4000:]}')
    return result.stdout


def main():
    image = os.environ.get('SMOKE_IMAGE', 'premium-ci:test')
    volume = 'premium-ci-' + uuid.uuid4().hex
    run('docker', 'volume', 'create', volume)
    try:
        code = '''
import asyncio, os, pathlib, subprocess
from database.repository import Database
assert os.getuid() == 10001
assert not pathlib.Path('/app/.env').exists()
assert not list(pathlib.Path('/app').glob('**/*.sqlite3'))
subprocess.run(['ffmpeg', '-version'], check=True, stdout=subprocess.DEVNULL)
async def test():
    db = Database(pathlib.Path('/app/data/bot.sqlite3'))
    await db.open()
    await db.execute("INSERT OR IGNORE INTO users(id,created) VALUES(123,0)")
    assert (await db.rows('PRAGMA integrity_check'))[0]['integrity_check'] == 'ok'
    assert (await db.rows('PRAGMA journal_mode'))[0]['journal_mode'] == 'wal'
    assert not await db.rows('PRAGMA foreign_key_check')
    await db.close()
asyncio.run(test())
pathlib.Path('/app/data/preserved.txt').write_text('test media')
'''
        media = Path(__file__).with_name('media_smoke.py').read_text(encoding='utf-8')
        policy = Path(__file__).with_name('image_policy.py').read_text(encoding='utf-8')
        output = run('docker', 'run', '--rm', '--network', 'none', '--read-only',
                     '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                     '--tmpfs', '/tmp:size=256m,mode=1777', '-v', volume + ':/app/data',
                     image, 'python', '-c', code + '\n' + policy + '\n' + media)
        print(output.strip())
        run('docker', 'run', '--rm', '--network', 'none', '-v', volume + ':/app/data',
            image, 'python', '-c',
            "import pathlib,sqlite3; assert pathlib.Path('/app/data/preserved.txt').read_text() == 'test media'; "
            "assert sqlite3.connect('/app/data/bot.sqlite3').execute('SELECT id FROM users').fetchone()==(123,)")
    finally:
        # Only this script's uniquely named disposable test volume is removed.
        run('docker', 'volume', 'rm', volume)


if __name__ == '__main__':
    main()

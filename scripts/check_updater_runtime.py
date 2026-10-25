"""Stdlib-only deployment rehearsal on the host's supported Python versions."""
import importlib.util
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock


def main():
    path = Path(__file__).resolve().parents[1] / 'deploy' / 'updater.py'
    spec = importlib.util.spec_from_file_location('host_updater', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory(prefix='premium-updater-compat-') as directory:
        root = Path(directory)
        (root / 'data').mkdir()
        (root / 'backups').mkdir()
        with closing(sqlite3.connect(root / 'data' / 'bot.sqlite3')) as connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('CREATE TABLE history(id INTEGER)')
            connection.execute('INSERT INTO history VALUES(42)')
            connection.commit()
        media = root / 'data' / 'preserved.txt'
        media.write_text('preserved')
        approval = {'image': 'ghcr.io/moii-dev/premium-bot@sha256:' + 'a' * 64,
                    'schema_policy': 'backward-compatible'}
        deployer = module.Deployer(root, 'moii-dev/premium-bot')
        deployer.verify = Mock()
        deployer.healthy = Mock()
        deployer.apply(approval)
        assert json.loads((root / 'current.json').read_text()) == approval
        assert media.read_text() == 'preserved'
        saved = next((root / 'backups').glob('*/bot.sqlite3'))
        with closing(sqlite3.connect(saved)) as connection:
            assert connection.execute('SELECT * FROM history').fetchall() == [(42,)]
    print('Host updater deployment rehearsal: OK')


if __name__ == '__main__':
    main()

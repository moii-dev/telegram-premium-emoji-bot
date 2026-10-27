import json
import sqlite3
import subprocess
from unittest.mock import Mock

import pytest

from deploy.updater import Deployer, backup, validate
from services.runtime_health import check

OLD = 'ghcr.io/moii-dev/premium-bot@sha256:' + 'a' * 64
NEW = 'ghcr.io/moii-dev/premium-bot@sha256:' + 'b' * 64


def test_validate():
    validate(NEW, 'moii-dev/premium-bot')
    for image in ['ghcr.io/evil/bot@sha256:' + 'b' * 64, 'ghcr.io/moii-dev/premium-bot:latest']:
        with pytest.raises(ValueError):
            validate(image, 'moii-dev/premium-bot')


def test_backup_includes_wal_and_media(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    with sqlite3.connect(data / 'bot.sqlite3') as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE history(id INTEGER)')
        conn.execute('INSERT INTO history VALUES(42)')
        conn.commit()
        (data / 'user.txt').write_text('preserved')
        backup(data, tmp_path / 'backup')
    with sqlite3.connect(tmp_path / 'backup/bot.sqlite3') as saved:
        assert saved.execute('SELECT * FROM history').fetchall() == [(42,)]
    assert (data / 'user.txt').read_text() == 'preserved'
    assert (tmp_path / 'backup/data.tar').is_file()


@pytest.mark.parametrize('failure', [False, True])
def test_update_and_rollback(tmp_path, failure):
    (tmp_path / 'backups').mkdir()
    (tmp_path / 'data').mkdir()
    media = tmp_path / 'data/user.txt'
    media.write_text('preserved')
    old = {'image': OLD, 'schema_policy': 'backward-compatible'}
    new = {'image': NEW, 'schema_policy': 'backward-compatible'}
    (tmp_path / 'current.json').write_text(json.dumps(old))
    (tmp_path / 'approved.json').write_text(json.dumps(new))
    deploy = Deployer(tmp_path, 'moii-dev/premium-bot')
    deploy.verify = Mock()
    deploy.compose = Mock(return_value='diagnostic')
    deploy.healthy = Mock(side_effect=[RuntimeError('unhealthy'), None] if failure else [None])
    if failure:
        with pytest.raises(RuntimeError):
            deploy.apply(new)
        assert deploy.healthy.call_args.args == (OLD,)
    else:
        deploy.apply(new)
    assert json.loads((tmp_path / 'current.json').read_text())['image'] == (OLD if failure else NEW)
    assert media.read_text() == 'preserved'
    assert not (tmp_path / 'pending.json').exists()


def test_incompatible_migration_rejected(tmp_path):
    deploy = Deployer(tmp_path, 'moii-dev/premium-bot')
    deploy.verify = Mock()
    with pytest.raises(ValueError):
        deploy.apply({'image': NEW, 'schema_policy': 'breaking'})
    deploy.verify.assert_not_called()


def test_rejected_signature_never_stops_bot_or_changes_state(tmp_path, monkeypatch):
    old = {'image': OLD, 'schema_policy': 'backward-compatible'}
    (tmp_path / 'current.json').write_text(json.dumps(old))
    deploy = Deployer(tmp_path, 'moii-dev/premium-bot')
    deploy.compose = Mock()
    # Exercise the real verify path: cryptographic verifier rejects provenance.
    monkeypatch.setattr('deploy.updater.run', Mock(side_effect=subprocess.CalledProcessError(1, 'cosign')))
    with pytest.raises(subprocess.CalledProcessError):
        deploy.apply({'image': NEW, 'schema_policy': 'backward-compatible'})
    deploy.compose.assert_not_called()
    assert json.loads((tmp_path / 'current.json').read_text()) == old
    assert not (tmp_path / 'pending.json').exists()


def test_failed_rollback_keeps_intervention_marker(tmp_path):
    (tmp_path / 'backups').mkdir()
    (tmp_path / 'data').mkdir()
    old = {'image': OLD, 'schema_policy': 'backward-compatible'}
    new = {'image': NEW, 'schema_policy': 'backward-compatible'}
    (tmp_path / 'current.json').write_text(json.dumps(old))
    (tmp_path / 'approved.json').write_text(json.dumps(new))
    deploy = Deployer(tmp_path, 'moii-dev/premium-bot')
    deploy.verify = Mock()
    deploy.compose = Mock(return_value='diagnostic')
    deploy.healthy = Mock(side_effect=RuntimeError('unhealthy'))
    with pytest.raises(RuntimeError):
        deploy.apply(new)
    assert (tmp_path / 'pending.json').exists()
    assert json.loads((tmp_path / 'current.json').read_text()) == old


def test_backup_low_space_fails_before_copy(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    data.mkdir()
    monkeypatch.setattr('deploy.updater.shutil.disk_usage', lambda _: type('Disk', (), {'free': 0})())
    with pytest.raises(RuntimeError, match='space'):
        backup(data, tmp_path / 'backup')
    assert not (tmp_path / 'backup').exists()


def test_health_rejects_expired(tmp_path):
    path = tmp_path / 'health.json'
    path.write_text(json.dumps({'pid': __import__('os').getpid(), 'time': 0}))
    with pytest.raises(RuntimeError):
        check(path)


def test_windows_health_probe_never_signals_process(tmp_path, monkeypatch):
    import time

    import services.runtime_health as health

    monkeypatch.setattr(health.os, 'name', 'nt')
    probe = Mock(return_value=True)
    kill = Mock(side_effect=AssertionError('Windows health probe must not call os.kill'))
    monkeypatch.setattr(health.psutil, 'pid_exists', probe)
    monkeypatch.setattr(health.os, 'kill', kill)
    path = tmp_path / 'health.json'
    path.write_text(json.dumps({'pid': 123, 'time': time.time()}))
    check(path)
    probe.assert_called_once_with(123)
    probe.return_value = False
    with pytest.raises(ProcessLookupError):
        check(path)


@pytest.mark.skipif(__import__('sys').platform == 'win32', reason='Linux flock contract')
def test_parallel_updater_and_interrupted_deployment(tmp_path, monkeypatch):
    import fcntl
    import sys

    from deploy.updater import main

    monkeypatch.setattr(sys, 'argv', ['updater', '--root', str(tmp_path), '--repository', 'moii-dev/premium-bot'])
    with (tmp_path / 'deploy.lock').open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Invalid approval would fail if a competing updater entered apply().
        (tmp_path / 'approved.json').write_text('invalid')
        main()
    (tmp_path / 'pending.json').write_text('{}')
    with pytest.raises(RuntimeError, match='Interrupted deployment'):
        main()

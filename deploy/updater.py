#!/usr/bin/env python3
"""Pull approved immutable images. Configuration and approval must be root-owned."""
import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import urllib.parse
import urllib.request
from pathlib import Path


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout.strip()


def validate(image, repository):
    if not re.fullmatch(re.escape('ghcr.io/' + repository.lower()) + r'@sha256:[a-f0-9]{64}', image):
        raise ValueError('Expected repository image with immutable digest')


def backup(data, destination):
    data, destination = Path(data).resolve(), Path(destination)
    size = sum(p.stat().st_size for p in data.rglob('*') if p.is_file())
    if shutil.disk_usage(destination.parent).free < size * 2 + 1024**3:
        raise RuntimeError('Insufficient backup space')
    destination.mkdir(mode=0o700)
    db = data / 'bot.sqlite3'
    if db.exists():
        with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as source:  # noqa: SIM117
            with contextlib.closing(sqlite3.connect(destination / 'bot.sqlite3')) as target:
                source.backup(target)
                if target.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise RuntimeError('SQLite integrity check failed')
                if target.execute('PRAGMA foreign_key_check').fetchall():
                    raise RuntimeError('SQLite foreign key check failed')
    # Caller stops the sole writer first. Preserve media, pending inputs, models and WAL.
    with tarfile.open(destination / 'data.tar', 'x') as archive:
        archive.add(data, arcname='data')


def notify(message):
    token, chat = os.getenv('DEPLOY_NOTIFY_TOKEN'), os.getenv('DEPLOY_NOTIFY_CHAT')
    if token and chat:
        try:
            body = urllib.parse.urlencode({'chat_id': chat, 'text': message}).encode()
            urllib.request.urlopen('https://api.telegram.org/bot' + token + '/sendMessage',
                                   data=body, timeout=10).close()
        except Exception:  # noqa: BLE001 - notifications must never break deployment
            print('Optional notification failed')


class Deployer:
    def __init__(self, root, repository):
        self.root, self.repository = Path(root), repository
        self.env = dict(os.environ, DEPLOY_ENV=self.root.name, APP_ENV=str(self.root / 'app.env'),
                        DATA_PATH=str(self.root / 'data'))

    def compose(self, image, *args):
        return run('docker', 'compose', '-f', str(self.root / 'compose.yml'), *args,
                   env=dict(self.env, BOT_IMAGE=image))

    def verify(self, image):
        validate(image, self.repository)
        identity = (r'^https://github\.com/' + re.escape(self.repository) +
                    r'/\.github/workflows/pipeline\.yml@refs/(heads/main|tags/v[0-9][^ ]*)$')
        run('cosign', 'verify', '--certificate-oidc-issuer', 'https://token.actions.githubusercontent.com',
            '--certificate-identity-regexp', identity, image,
            env=dict(self.env, TUF_ROOT=str(self.root / 'cache' / 'tuf')))
        run('docker', 'pull', image)

    def healthy(self, image):
        self.compose(image, 'up', '-d', '--wait', '--wait-timeout', '240', '--pull', 'never')

    def apply(self, approval):
        image = approval['image']
        validate(image, self.repository)
        if approval.get('schema_policy') != 'backward-compatible':
            raise ValueError('Unknown/incompatible migrations require manual maintenance')
        current = self.root / 'current.json'
        previous = json.loads(current.read_text()) if current.exists() else None
        if previous and previous['image'] == image:
            return
        self.verify(image)
        if previous:
            self.verify(previous['image'])
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        record = self.root / 'backups' / stamp
        # Journal intent before stopping; a crash at any later point blocks unattended retries.
        pending = self.root / 'pending.json'
        event = {'image': image, 'previous': previous, 'backup': str(record), 'time': stamp}
        pending.write_text(json.dumps(event))
        if previous:
            self.compose(previous['image'], 'stop', '-t', '90')
        try:
            backup(self.root / 'data', record)
        except Exception:
            if previous:
                self.healthy(previous['image'])
            pending.unlink()
            raise
        try:
            self.healthy(image)
        except Exception:
            try:
                (record / 'container.log').write_text(self.compose(image, 'logs', '--no-color', '--tail', '200'))
            finally:
                self.compose(image, 'stop', '-t', '90')
            if previous:
                self.healthy(previous['image'])
                event['status'] = 'rolled-back'
            else:
                event['status'] = 'failed-first-install'
            (record / 'result.json').write_text(json.dumps(event))
            (self.root / 'approved.json').rename(record / 'failed-approval.json')
            pending.unlink()
            notify('CreatePremiumEmojiBot: update failed; ' + event['status'])
            raise
        temp = self.root / 'current.tmp'
        temp.write_text(json.dumps(approval))
        temp.replace(current)
        event['status'] = 'installed'
        (record / 'result.json').write_text(json.dumps(event))
        pending.unlink()
        notify('CreatePremiumEmojiBot: update installed; healthcheck passed')


def main():
    import fcntl
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default='/opt/premium/production')
    parser.add_argument('--repository', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(args.root)
    with (root / 'deploy.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if (root / 'pending.json').exists():
            raise RuntimeError('Interrupted deployment: inspect pending.json; manual recovery required')
        approval = root / 'approved.json'
        if approval.exists():
            Deployer(root, args.repository).apply(json.loads(approval.read_text()))


if __name__ == '__main__':
    try:
        main()
    except Exception:  # noqa: BLE001 - never expose subprocess output or credentials
        notify('CreatePremiumEmojiBot: deployment stopped; inspect protected server diagnostics')
        raise SystemExit('Deployment failed; inspect protected diagnostics on server')

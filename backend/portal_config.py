"""Persistent database initialization and independent signing keys."""
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile

BASE = Path(__file__).resolve().parent
DATA_DIR = str(Path(os.getenv('PTU_DATA_DIR') or BASE).expanduser().resolve())
data = Path(DATA_DIR)
data.mkdir(parents=True, exist_ok=True)
(data / 'batches').mkdir(exist_ok=True)
# Seed only once. Never restore a deleted batch on a later deployment.
marker = data / '.seed-initialized'
if data != BASE and not marker.exists():
    for source in [BASE / 'system.db', BASE / 'subjects.db', *(BASE / 'batches').glob('*.db')]:
        dest = data / source.relative_to(BASE)
        if not source.exists() or dest.exists():
            continue
        fd, temp = tempfile.mkstemp(dir=dest.parent)
        os.close(fd)
        try:
            with sqlite3.connect(source) as src, sqlite3.connect(temp) as dst:
                src.backup(dst)
            os.replace(temp, dest)
        finally:
            if os.path.exists(temp): os.unlink(temp)
    marker.touch()

names = ('SECRET_KEY', 'REFRESH_SECRET_KEY', 'REPORT_CARD_TOKEN_SECRET', 'STAFF_OTP_TOKEN_SECRET')
values = {n: os.getenv(n, '').strip() for n in names}
if not all(values.values()):
    keyfile = data / '.signing-keys.json'
    if not keyfile.exists():
        # Atomic publication; a single worker is the supported deployment.
        fd, temp = tempfile.mkstemp(dir=data)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump({n: secrets.token_urlsafe(48) for n in names}, stream)
            try: os.link(temp, keyfile)
            except FileExistsError: pass
        finally:
            os.unlink(temp)
    local = json.loads(keyfile.read_text())
    values = {n: values[n] or local[n] for n in names}
if any(len(v) < 32 for v in values.values()) or len(set(values.values())) != len(names):
    raise RuntimeError('Configure four distinct signing keys, each at least 32 characters long.')
SECRET_KEY, REFRESH_SECRET_KEY, REPORT_CARD_TOKEN_SECRET, STAFF_OTP_TOKEN_SECRET = (values[n] for n in names)

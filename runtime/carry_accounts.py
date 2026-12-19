#!/usr/bin/env python3
"""Carry a canvas's terminal accounts onto its replacement guest disk.

Usage: carry_accounts.py OLD_ROOT NEW_ROOT (mounted guest disks; NEW_ROOT is a fresh base image).

Accounts belong to one person in one canvas and live on that canvas's disk: the registry
(/var/lib/agora-accounts), the OS account and its password hash. Homes are copied by the caller.
A VM admin controls every byte of OLD_ROOT, so nothing here follows its links, and a record that
is not a plain terminal account is dropped instead of stopping the upgrade of every other canvas."""
import json
import os
import re
import stat
import sys
from pathlib import Path

REGISTRY = 'var/lib/agora-accounts/users.json'
USERNAME = re.compile(r'[a-z][a-z0-9_-]{1,31}')
HOME = re.compile(r'/home/[a-z][a-z0-9_-]{1,31}')
HASH = re.compile(r'[!-9;-~]{1,512}')
IDS = range(2000, 60000)
MAX_FILE = 4 * 1024 * 1024


def read_untrusted(root, name):
    """Text of a regular file below root, or None. No path component may be a link."""
    *folders, leaf = name.split('/')
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in folders:
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner
        # O_NONBLOCK: opening a planted FIFO must not hang the upgrade.
        with open(os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder), 'rb') as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            data = file.read(MAX_FILE + 1)
        return None if len(data) > MAX_FILE else data.decode('utf-8', 'replace')
    except OSError:
        return None
    finally:
        os.close(folder)


def registry_accounts(root):
    try:
        accounts = json.loads(read_untrusted(root, REGISTRY) or '{}').get('accounts')
    except (ValueError, AttributeError, RecursionError):
        accounts = None
    return accounts if isinstance(accounts, dict) else {}


def clean(owner, record):
    """The record as accounts.py writes it, or None."""
    if not re.fullmatch(r'[1-9][0-9]{0,18}', owner) or not isinstance(record, dict):
        return None
    username, uid, gid = record.get('username'), record.get('uid'), record.get('gid')
    if not isinstance(username, str) or not USERNAME.fullmatch(username):
        return None
    if type(uid) is not int or type(gid) is not int or uid not in IDS or gid not in IDS:
        return None
    home, display = record.get('homeDir'), record.get('displayName')
    display = display if isinstance(display, str) else ''
    return {
        'owner': int(owner), 'uid': uid, 'gid': gid, 'username': username,
        'homeDir': home if isinstance(home, str) and HOME.fullmatch(home) else f'/home/{username}',
        'displayName': ''.join(ch for ch in display if ch.isprintable() and ch not in ':,')[:64],
        'shell': '/bin/sh' if record.get('shell') == '/bin/sh' else '/bin/bash',
        'startDir': 'home' if record.get('startDir') == 'home' else 'workspace',
        'promptMode': 'displayName' if record.get('promptMode') == 'displayName' else 'username',
    }


def rows(text):
    return [line.split(':') for line in (text or '').splitlines() if line]


def free_name(name, taken):
    """A newer base image may have claimed the name for a system user or group."""
    candidate, suffix = name, 2
    while candidate in taken:
        candidate = f'{name[:32 - len(str(suffix))]}{suffix}'
        suffix += 1
    return candidate


def append(path, lines):
    text = path.read_text(encoding='utf-8')
    with path.open('a', encoding='utf-8') as file:
        file.write(('' if not text or text.endswith('\n') else '\n') + ''.join(line + '\n' for line in lines))


def carry(old, new):
    """Returns (carried, dropped) account counts."""
    old, etc = Path(old), Path(new) / 'etc'
    source = registry_accounts(old)
    passwords = {row[0]: row for row in rows(read_untrusted(old, 'etc/shadow')) if len(row) >= 3}
    users, groups = rows((etc / 'passwd').read_text(encoding='utf-8')), rows((etc / 'group').read_text(encoding='utf-8'))
    names = {row[0] for row in users + groups}
    uids, gids = {row[2] for row in users}, {row[2] for row in groups}
    accounts, passwd, group, shadow, gshadow = {}, [], [], [], []
    for owner, raw in source.items():
        record = clean(owner, raw)
        if record is None or str(record['uid']) in uids or str(record['gid']) in gids:
            continue
        secret = passwords.get(record['username'], ['', '!', ''])
        # An empty hash would be an account without a password.
        hashed = secret[1] if HASH.fullmatch(secret[1]) else '!'
        changed = secret[2] if re.fullmatch(r'[0-9]{1,6}', secret[2]) else ''
        name = record['username'] = free_name(record['username'], names)
        record['passwordSet'] = hashed[0] not in '!*'
        uid, gid = str(record['uid']), str(record['gid'])
        names.add(name)
        uids.add(uid)
        gids.add(gid)
        passwd.append(f"{name}:x:{uid}:{gid}:{record['displayName']}:{record['homeDir']}:{record['shell']}")
        group.append(f'{name}:x:{gid}:')
        shadow.append(f'{name}:{hashed}:{changed}:0:99999:7:::')
        gshadow.append(f'{name}:!::')
        accounts[owner] = record
    if accounts:
        # sudo membership is not carried: opening a terminal grants it again to a current canvas admin.
        for name, lines in (('group', group), ('gshadow', gshadow), ('passwd', passwd), ('shadow', shadow)):
            append(etc / name, lines)
        target = Path(new) / REGISTRY
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.parent.chmod(0o700)
        target.touch(mode=0o600)
        target.chmod(0o600)
        target.write_text(json.dumps({'accounts': accounts}, ensure_ascii=True, indent=2) + '\n')
    return len(accounts), len(source) - len(accounts)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    carried, dropped = carry(*sys.argv[1:])
    print(f'Terminal accounts carried: {carried}' + (f'; invalid records dropped: {dropped}' if dropped else ''))

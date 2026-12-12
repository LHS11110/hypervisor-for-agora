"""Guest-side per-user Linux OS accounts, shadow passwords, and admin sudo control."""
import grp
import json
import os
import pwd
import re
import subprocess
import threading
from pathlib import Path

REGISTRY_DIR = Path('/var/lib/agora-accounts')
REGISTRY_PATH = REGISTRY_DIR / 'users.json'
UID_START = 2000
UID_MAX = 59999
WORKSPACE_GID = 1000
WORKSPACE_GROUP = 'agora-workspace'
SUDO_GROUP = 'sudo'
SUDOERS_FILE = Path('/etc/sudoers.d/agora-admins')
ALLOWED_SHELLS = ('/bin/bash', '/bin/sh')
ALLOWED_START_DIRS = ('workspace', 'home')
ALLOWED_PROMPT_MODES = ('username', 'displayName')
USERNAME_RE = re.compile(r'^[a-z][a-z0-9_-]{1,31}$')
RESERVED_USERNAMES = {
    'root', 'daemon', 'bin', 'sys', 'sync', 'games', 'man', 'lp', 'mail',
    'news', 'uucp', 'proxy', 'www-data', 'backup', 'list', 'irc', 'gnats',
    'nobody', '_apt', 'systemd-network', 'systemd-resolve', 'messagebus',
    'agora', 'workspace', 'sudo', 'admin', 'administrator', 'wheel',
    'operator', 'guest', 'runner',
}
ACCOUNT_KEYS = {'username', 'password', 'displayName', 'shell', 'startDir', 'promptMode'}

_INITIALS = (
    'g', 'kk', 'n', 'd', 'tt', 'r', 'm', 'b', 'pp', 's',
    'ss', '', 'j', 'jj', 'ch', 'k', 't', 'p', 'h',
)
_MEDIALS = (
    'a', 'ae', 'ya', 'yae', 'eo', 'e', 'yeo', 'ye', 'o', 'wa',
    'wae', 'oe', 'yo', 'u', 'wo', 'we', 'wi', 'yu', 'eu', 'ui', 'i',
)
_FINALS = (
    '', 'k', 'k', 'k', 'n', 'n', 'n', 't', 'l', 'k',
    'm', 'p', 'l', 'l', 'p', 'l', 'm', 'p', 'p', 't',
    't', 'ng', 't', 't', 'k', 't', 'p', 't',
)

_LOCK = threading.RLock()


def _romanize_korean(text):
    out = []
    for ch in text:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            offset = code - 0xAC00
            initial = offset // 588
            medial = (offset % 588) // 28
            final = offset % 28
            out.append(_INITIALS[initial] + _MEDIALS[medial] + _FINALS[final])
        else:
            out.append(ch)
    return ''.join(out)


def sanitize_display_name(nickname):
    if not isinstance(nickname, str):
        return ''
    cleaned = ''.join(ch for ch in nickname if ord(ch) >= 32 and ch not in ':,')
    return cleaned.strip()[:64]


def suggest_username(nickname, owner_id, taken=()):
    taken_set = set(taken or ())
    roman = _romanize_korean(nickname or '').lower()
    slug = re.sub(r'[^a-z0-9_-]+', '-', roman).strip('-_')
    slug = re.sub(r'^[^a-z]+', '', slug)[:32]
    if len(slug) < 2 or slug in RESERVED_USERNAMES:
        slug = f'user{owner_id}'
    if not USERNAME_RE.fullmatch(slug) or slug in RESERVED_USERNAMES:
        slug = f'user{owner_id}'
    candidate = slug[:32]
    if candidate not in taken_set and candidate not in RESERVED_USERNAMES:
        return candidate
    suffix = 2
    while True:
        tail = str(suffix)
        trimmed = (slug[:32 - len(tail)] + tail)
        if USERNAME_RE.fullmatch(trimmed) and trimmed not in taken_set and trimmed not in RESERVED_USERNAMES:
            return trimmed
        suffix += 1


# The guest's init execs the runner without PATH, and Python then searches only
# /bin:/usr/bin: groupadd, useradd, usermod and chpasswd live in /usr/sbin.
TOOL_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'}


def _run(*args, input_bytes=None):
    return subprocess.run(args, input=input_bytes, check=True, capture_output=True, env=TOOL_ENV)


def _load_registry():
    if not REGISTRY_PATH.is_file():
        return {'accounts': {}}
    try:
        data = json.loads(REGISTRY_PATH.read_text())
        if isinstance(data, dict) and isinstance(data.get('accounts'), dict):
            return data
    except (OSError, ValueError):
        pass
    return {'accounts': {}}


def _save_registry(data):
    REGISTRY_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(REGISTRY_DIR, 0o700)
    tmp = REGISTRY_PATH.with_name('users.json.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=True, indent=2) + '\n')
    os.chmod(tmp, 0o600)
    with tmp.open('r+b') as handle:
        os.fsync(handle.fileno())
    os.replace(tmp, REGISTRY_PATH)
    fd = os.open(REGISTRY_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _all_system_usernames():
    return {entry.pw_name for entry in pwd.getpwall()}


def _next_available_uid(registry):
    used_uids = {entry.pw_uid for entry in pwd.getpwall()}
    used_gids = {entry.gr_gid for entry in grp.getgrall()}
    for rec in registry.get('accounts', {}).values():
        if isinstance(rec, dict) and isinstance(rec.get('uid'), int):
            used_uids.add(rec['uid'])
            used_gids.add(rec.get('gid', rec['uid']))
    for candidate in range(UID_START, UID_MAX + 1):
        if candidate not in used_uids and candidate not in used_gids:
            return candidate
    raise ValueError('더 이상 터미널 계정을 생성할 수 없습니다.')


def ensure_system_groups():
    _run('groupadd', '-f', '-g', str(WORKSPACE_GID), WORKSPACE_GROUP)
    _run('groupadd', '-f', SUDO_GROUP)
    SUDOERS_FILE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    sudoers_body = '%sudo ALL=(ALL:ALL) ALL\nDefaults env_reset,timestamp_timeout=5\n'
    if not SUDOERS_FILE.exists() or SUDOERS_FILE.read_text() != sudoers_body:
        tmp = SUDOERS_FILE.with_name('.agora-admins.tmp')
        tmp.write_text(sudoers_body)
        os.chmod(tmp, 0o440)
        os.chown(tmp, 0, 0)
        os.replace(tmp, SUDOERS_FILE)
    workspace = Path('/workspace')
    if workspace.is_dir() and not workspace.is_symlink():
        st = workspace.stat()
        if st.st_gid != WORKSPACE_GID:
            os.chown(workspace, 1000, WORKSPACE_GID)
        if (st.st_mode & 0o7777) != 0o2775:
            os.chmod(workspace, 0o2775)


def validate_account_input(data, require_password=False):
    if data is None:
        if require_password:
            raise ValueError('계정 비밀번호를 입력하세요.')
        return {}
    if not isinstance(data, dict):
        raise ValueError('계정 설정 형식이 올바르지 않습니다.')
    unknown = set(data) - ACCOUNT_KEYS
    if unknown:
        raise ValueError('지원하지 않는 계정 설정 항목입니다.')
    cleaned = {}
    if 'username' in data and data['username'] is not None:
        raw_user = data['username']
        if not isinstance(raw_user, str):
            raise ValueError('계정명이 올바르지 않습니다.')
        username = raw_user.strip().lower()
        if not USERNAME_RE.fullmatch(username) or username in RESERVED_USERNAMES:
            raise ValueError('계정명은 영문 소문자로 시작하는 2~32자의 영문·숫자·밑줄·하이픈이어야 합니다.')
        cleaned['username'] = username
    password = data.get('password')
    if password is not None and password != '':
        if not isinstance(password, str) or len(password) < 4 or len(password) > 128 or any(ch in password for ch in ('\x00', '\r', '\n')):
            raise ValueError('비밀번호는 4~128자이며 줄바꿈이나 제어 문자를 포함할 수 없습니다.')
        cleaned['password'] = password
    elif require_password:
        raise ValueError('새 계정 생성 시 4자 이상의 비밀번호를 설정해야 합니다.')
    if 'displayName' in data and data['displayName'] is not None:
        if not isinstance(data['displayName'], str):
            raise ValueError('표시 이름이 올바르지 않습니다.')
        cleaned['displayName'] = sanitize_display_name(data['displayName'])
    if 'shell' in data and data['shell'] is not None:
        if data['shell'] not in ALLOWED_SHELLS:
            raise ValueError('지원하지 않는 셸입니다.')
        cleaned['shell'] = data['shell']
    if 'startDir' in data and data['startDir'] is not None:
        if data['startDir'] not in ALLOWED_START_DIRS:
            raise ValueError('지원하지 않는 시작 디렉터리입니다.')
        cleaned['startDir'] = data['startDir']
    if 'promptMode' in data and data['promptMode'] is not None:
        if data['promptMode'] not in ALLOWED_PROMPT_MODES:
            raise ValueError('지원하지 않는 프롬프트 표시 방식입니다.')
        cleaned['promptMode'] = data['promptMode']
    return cleaned


def _seed_home(home_dir, uid, gid):
    home = Path(home_dir)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(home, uid, gid)
    os.chmod(home, 0o700)
    bashrc = home / '.bashrc'
    if not bashrc.exists():
        bashrc.write_text('umask 0002\nexport PS1="\\u@canvas:\\w\\$ "\n')
        os.chown(bashrc, uid, gid)
        os.chmod(bashrc, 0o644)


def _apply_password(username, password):
    _run('/usr/sbin/chpasswd', input_bytes=f'{username}:{password}\n'.encode('utf-8'))


def _public_record(owner_id, rec, is_admin):
    return {
        'exists': True,
        'owner': int(owner_id),
        'uid': rec['uid'],
        'gid': rec['gid'],
        'username': rec['username'],
        'displayName': rec.get('displayName', ''),
        'homeDir': rec['homeDir'],
        'shell': rec.get('shell', '/bin/bash'),
        'startDir': rec.get('startDir', 'workspace'),
        'promptMode': rec.get('promptMode', 'username'),
        'isAdmin': bool(is_admin),
        'passwordSet': bool(rec.get('passwordSet', False)),
        'suggestedUsername': rec['username'],
    }


def get_account(owner_id, is_admin=False, nickname=''):
    if type(owner_id) is not int or owner_id <= 0:
        raise ValueError('Invalid owner id')
    with _LOCK:
        registry = _load_registry()
        rec = registry['accounts'].get(str(owner_id))
        if isinstance(rec, dict) and rec.get('username'):
            return _public_record(owner_id, rec, is_admin)
        taken = {
            entry.get('username')
            for entry in registry['accounts'].values()
            if isinstance(entry, dict) and entry.get('username')
        }
        try:
            taken |= _all_system_usernames()
        except OSError:
            pass
        return {
            'exists': False,
            'owner': int(owner_id),
            'isAdmin': bool(is_admin),
            'displayName': sanitize_display_name(nickname),
            'shell': '/bin/bash',
            'startDir': 'workspace',
            'promptMode': 'username',
            'passwordSet': False,
            'suggestedUsername': suggest_username(nickname, owner_id, taken=taken),
        }


def _os_user_exists(username):
    try:
        pwd.getpwnam(username)
        return True
    except KeyError:
        return False


def _sync_groups(username, is_admin):
    if is_admin:
        _run('usermod', '-G', f'{WORKSPACE_GROUP},{SUDO_GROUP}', username)
    else:
        _run('usermod', '-G', WORKSPACE_GROUP, username)


def _create_os_account(uid, gid, username, home_dir, shell, display_name, is_admin, password):
    _run('groupadd', '-f', '-g', str(gid), username)
    extra_groups = f'{WORKSPACE_GROUP},{SUDO_GROUP}' if is_admin else WORKSPACE_GROUP
    _run(
        'useradd', '-M',
        '-u', str(uid),
        '-g', str(gid),
        '-G', extra_groups,
        '-d', home_dir,
        '-s', shell,
        '-c', display_name,
        username,
    )
    _seed_home(home_dir, uid, gid)
    if password:
        _apply_password(username, password)
    else:
        _run('passwd', '-l', username)


def upsert_account(owner_id, is_admin=False, nickname='', config=None, active_owner_sessions=False):
    if type(owner_id) is not int or owner_id <= 0:
        raise ValueError('Invalid owner id')
    with _LOCK:
        ensure_system_groups()
        registry = _load_registry()
        accounts_map = registry['accounts']
        key = str(owner_id)
        existing = accounts_map.get(key)
        is_new = not (isinstance(existing, dict) and existing.get('username'))
        # Auto-provisioning during legacy open without explicit config does not require a password,
        # whereas explicit account creation via UI/API requires a 4..128 char password.
        require_password = bool(is_new and config is not None)
        cleaned = validate_account_input(config, require_password=require_password)

        other_usernames = {
            entry.get('username')
            for other_key, entry in accounts_map.items()
            if other_key != key and isinstance(entry, dict) and entry.get('username')
        }
        system_names = _all_system_usernames()

        if is_new:
            username = cleaned.get('username') or suggest_username(
                nickname, owner_id, taken=other_usernames | system_names
            )
            if username in other_usernames or username in system_names or username in RESERVED_USERNAMES:
                raise ValueError('이미 다른 사용자가 사용 중인 계정명입니다.')
            uid = _next_available_uid(registry)
            gid = uid
            home_dir = f'/home/{username}'
            shell = cleaned.get('shell', '/bin/bash')
            start_dir = cleaned.get('startDir', 'workspace')
            prompt_mode = cleaned.get('promptMode', 'username')
            display_name = cleaned.get('displayName', sanitize_display_name(nickname))
            password = cleaned.get('password')
            _create_os_account(uid, gid, username, home_dir, shell, display_name, is_admin, password)
            record = {
                'owner': int(owner_id),
                'uid': uid,
                'gid': gid,
                'username': username,
                'homeDir': home_dir,
                'displayName': display_name,
                'shell': shell,
                'startDir': start_dir,
                'promptMode': prompt_mode,
                'passwordSet': bool(password),
            }
            accounts_map[key] = record
            _save_registry(registry)
            os.sync()
            return _public_record(owner_id, record, is_admin)

        record = dict(existing)
        old_username = record['username']
        new_username = cleaned.get('username', old_username)
        uid = int(record['uid'])
        gid = int(record.get('gid', uid))
        home_dir = record.get('homeDir', f'/home/{old_username}')
        shell = cleaned.get('shell', record.get('shell', '/bin/bash'))
        start_dir = cleaned.get('startDir', record.get('startDir', 'workspace'))
        prompt_mode = cleaned.get('promptMode', record.get('promptMode', 'username'))
        display_name = cleaned.get('displayName', record.get('displayName', sanitize_display_name(nickname)))
        password = cleaned.get('password')

        if not _os_user_exists(old_username):
            if new_username != old_username and (
                new_username in other_usernames or new_username in system_names or new_username in RESERVED_USERNAMES
            ):
                raise ValueError('이미 다른 사용자가 사용 중인 계정명입니다.')
            home_dir = f'/home/{new_username}'
            _create_os_account(uid, gid, new_username, home_dir, shell, display_name, is_admin, password)
            if password:
                record['passwordSet'] = True
        else:
            if new_username != old_username:
                if active_owner_sessions:
                    raise ValueError('활성 터미널을 종료한 뒤 계정명을 변경하세요.')
                if new_username in other_usernames or new_username in system_names or new_username in RESERVED_USERNAMES:
                    raise ValueError('이미 다른 사용자가 사용 중인 계정명입니다.')
                new_home = f'/home/{new_username}'
                _run('usermod', '-l', new_username, old_username)
                try:
                    _run('groupmod', '-n', new_username, old_username)
                except subprocess.CalledProcessError:
                    pass
                if Path(home_dir).exists() and not Path(new_home).exists():
                    _run('usermod', '-d', new_home, '-m', new_username)
                else:
                    _run('usermod', '-d', new_home, new_username)
                    _seed_home(new_home, uid, gid)
                home_dir = new_home
            _run('usermod', '-s', shell, '-c', display_name, new_username)
            _sync_groups(new_username, is_admin)
            _seed_home(home_dir, uid, gid)
            if password:
                _apply_password(new_username, password)
                record['passwordSet'] = True

        record.update({
            'owner': int(owner_id),
            'uid': uid,
            'gid': gid,
            'username': new_username,
            'homeDir': home_dir,
            'displayName': display_name,
            'shell': shell,
            'startDir': start_dir,
            'promptMode': prompt_mode,
        })
        accounts_map[key] = record
        _save_registry(registry)
        os.sync()
        return _public_record(owner_id, record, is_admin)


def is_admin_uid(uid):
    if uid == 0:
        return True
    try:
        user_name = pwd.getpwuid(uid).pw_name
        sudo_members = grp.getgrnam(SUDO_GROUP).gr_mem
        return user_name in sudo_members
    except KeyError:
        return False

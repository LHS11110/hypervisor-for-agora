"""Host-only VSOCK remote desktop service (lightweight Openbox + xterm via Xtigervnc).

VNC binds strictly to 127.0.0.1 inside the canvas VM and is reachable only
through the host VSOCK relay (port 5006) after ticket verification.
Supports:
- Per-user independent sessions (`mode: "private"`, `user:<uid>`) on :10..:49
- Shared collaborative sessions (`mode: "shared"`, `shared:<id>`) on :50..:69
- Optional Chromium install/launch (kept out of the base 6 GiB image by default)
"""
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

os.environ.setdefault('PATH', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')

PORT = 5006
IDLE_SECONDS = 300
MIN_BROWSER_FREE_BYTES = 800 * 1024 * 1024
MAX_SESSIONS = 12
PRIVATE_DISPLAYS = range(10, 50)
SHARED_DISPLAYS = range(50, 70)
SESSION_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')
CGROUP_ROOT = Path('/sys/fs/cgroup/agora-desktop')
STATE_ROOT = Path('/var/lib/agora-desktop')
WORKSPACE = Path('/workspace')
ALLOWED_APPS = {'xterm', 'chromium'}


def _load_accounts():
    spec = importlib.util.spec_from_file_location('agora_accounts', Path(__file__).with_name('accounts.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


accounts = _load_accounts()


def gpu_accelerated():
    return Path('/dev/dri/renderD128').exists()


def browser_binary():
    for candidate in ('chromium', 'chromium-browser'):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def vnc_binary():
    return shutil.which('Xtigervnc')


def clamp_geometry(width, height):
    w = int(width) if isinstance(width, (int, float)) else 1280
    h = int(height) if isinstance(height, (int, float)) else 720
    w = max(640, min(1920, (w // 2) * 2))
    h = max(480, min(1080, (h // 2) * 2))
    return w, h


def session_key_and_range(mode, owner, session_id):
    if mode == 'shared':
        sid = str(session_id or 'main')
        if not SESSION_ID_RE.fullmatch(sid):
            raise ValueError('Invalid shared desktop session id')
        return f'shared:{sid}', SHARED_DISPLAYS
    if type(owner) is not int or owner <= 0:
        raise ValueError('Invalid desktop owner')
    return f'user:{owner}', PRIVATE_DISPLAYS


def _free_bytes():
    try:
        st = os.statvfs('/')
        return st.f_bavail * st.f_frsize
    except OSError:
        return 0


class DesktopSession:
    def __init__(self, key, mode, display, width, height, account):
        self.key = key
        self.mode = mode
        self.display = display
        self.port = 5900 + display
        self.width = width
        self.height = height
        self.account = account
        self.uid = int(account['uid'])
        self.gid = int(account['gid'])
        self.username = str(account['username'])
        self.home_dir = str(account['homeDir'])
        self.runtime_dir = STATE_ROOT / re.sub(r'[^a-zA-Z0-9_-]', '_', key)
        self.group = None
        self.vnc_proc = None
        self.wm_proc = None
        self.clients = 0
        self.last_active = time.monotonic()
        self.lock = threading.Lock()
        self._start()

    def _demote(self):
        def apply():
            os.setsid()
            os.setgid(self.gid)
            os.setuid(self.uid)
        return apply

    def _env(self):
        xdg = self.runtime_dir / 'xdg'
        xdg.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(xdg, self.uid, self.gid)
            os.chmod(xdg, 0o700)
        except OSError:
            pass
        return {
            'HOME': self.home_dir,
            'USER': self.username,
            'LOGNAME': self.username,
            'DISPLAY': f':{self.display}',
            'XDG_RUNTIME_DIR': str(xdg),
            'LANG': 'C.UTF-8',
            'PATH': f'{self.home_dir}/.local/bin:/opt/node/22/bin:/opt/agora/python-tools:/workspace/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
        }

    def _start(self):
        binary = vnc_binary()
        if not binary:
            raise RuntimeError('DESKTOP_NOT_INSTALLED')
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(self.runtime_dir, self.uid, self.gid)
            os.chmod(self.runtime_dir, 0o700)
        except OSError:
            pass
        # Bounded cgroup per desktop session so runaway GUI apps cannot exhaust the VM.
        try:
            CGROUP_ROOT.mkdir(parents=True, exist_ok=True)
            (CGROUP_ROOT / 'cgroup.subtree_control').write_text('+memory +pids')
            grp = CGROUP_ROOT / re.sub(r'[^a-zA-Z0-9_-]', '_', self.key)
            grp.mkdir(exist_ok=True)
            (grp / 'pids.max').write_text('256')
            self.group = grp
        except OSError:
            self.group = None

        env = self._env()
        Path('/tmp/.X11-unix').mkdir(parents=True, exist_ok=True)
        lock_file = Path(f'/tmp/.X{self.display}-lock')
        sock_file = Path(f'/tmp/.X11-unix/X{self.display}')
        lock_file.unlink(missing_ok=True)
        sock_file.unlink(missing_ok=True)

        self.vnc_proc = subprocess.Popen(
            [
                binary, f':{self.display}',
                '-localhost', 'yes',
                '-rfbport', str(self.port),
                '-SecurityTypes', 'None',
                '-geometry', f'{self.width}x{self.height}',
                '-depth', '24',
                '-AlwaysShared',
                '-AcceptSetDesktopSize=1',
                '-nolisten', 'tcp',
                '-desktop', f'Agora {self.mode}',
            ],
            env=env,
            cwd=self.home_dir if Path(self.home_dir).is_dir() else str(WORKSPACE),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=self._demote(),
        )
        # Wait briefly for loopback RFB port.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.vnc_proc.poll() is not None:
                raise RuntimeError('DESKTOP_START_FAILED')
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=0.25):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            self.stop()
            raise RuntimeError('DESKTOP_START_TIMEOUT')

        if self.group:
            try:
                (self.group / 'cgroup.procs').write_text(str(self.vnc_proc.pid))
            except OSError:
                pass

        wm_bin = shutil.which('openbox-session') or shutil.which('openbox')
        if wm_bin:
            self.wm_proc = subprocess.Popen(
                [wm_bin],
                env=env,
                cwd=str(WORKSPACE) if WORKSPACE.is_dir() else self.home_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=self._demote(),
            )
            if self.group:
                try:
                    (self.group / 'cgroup.procs').write_text(str(self.wm_proc.pid))
                except OSError:
                    pass
        # Open one lightweight xterm by default so the desktop is immediately useful.
        self.launch_app('xterm')

    def alive(self):
        return self.vnc_proc is not None and self.vnc_proc.poll() is None

    def launch_app(self, app):
        if app not in ALLOWED_APPS:
            raise ValueError('Unsupported desktop application')
        if app == 'chromium':
            exe = browser_binary()
            if not exe:
                return {'ok': False, 'error': 'BROWSER_NOT_INSTALLED', 'message': 'Chromium이 아직 설치되어 있지 않습니다.'}
            if gpu_accelerated():
                cmd = [exe, '--no-sandbox', '--disable-dev-shm-usage', '--ignore-gpu-blocklist', '--enable-webgl', '--use-gl=angle', '--use-angle=gl-egl']
            else:
                cmd = [exe, '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu']
        else:
            exe = shutil.which('xterm')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': 'xterm을 찾을 수 없습니다.'}
            cmd = [exe, '-fa', 'Monospace', '-fs', '11']
        proc = subprocess.Popen(
            cmd,
            env=self._env(),
            cwd=str(WORKSPACE) if WORKSPACE.is_dir() else self.home_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=self._demote(),
        )
        if self.group:
            try:
                (self.group / 'cgroup.procs').write_text(str(proc.pid))
            except OSError:
                pass
        self.last_active = time.monotonic()
        return {'ok': True, 'app': app, 'pid': proc.pid}

    def info(self):
        return {
            'session': self.key,
            'mode': self.mode,
            'display': self.display,
            'width': self.width,
            'height': self.height,
            'clients': self.clients,
            'alive': self.alive(),
            'browserInstalled': bool(browser_binary()),
            'gpuAccelerated': gpu_accelerated(),
        }

    def stop(self):
        for proc in (self.wm_proc, self.vnc_proc):
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
        if self.group:
            try:
                (self.group / 'cgroup.kill').write_text('1')
            except OSError:
                pass
        for proc in (self.wm_proc, self.vnc_proc):
            if proc:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
        if self.group:
            try:
                self.group.rmdir()
            except OSError:
                pass
        Path(f'/tmp/.X{self.display}-lock').unlink(missing_ok=True)
        Path(f'/tmp/.X11-unix/X{self.display}').unlink(missing_ok=True)


class DesktopService:
    def __init__(self):
        self.sessions = {}
        self.lock = threading.RLock()
        self.browser_job = None
        self.browser_error = ''

    def _reap(self):
        now = time.monotonic()
        dead = []
        for key, session in self.sessions.items():
            if not session.alive() or (session.clients <= 0 and now - session.last_active > IDLE_SECONDS):
                dead.append(key)
        for key in dead:
            sess = self.sessions.pop(key, None)
            if sess:
                try:
                    sess.stop()
                except OSError:
                    pass

    def _pick_display(self, display_range):
        used = {s.display for s in self.sessions.values()}
        for candidate in display_range:
            if candidate not in used:
                return candidate
        raise RuntimeError('DESKTOP_CAPACITY_FULL')

    def ensure_session(self, mode, owner, session_id, width, height, is_admin=False, nickname=''):
        if not vnc_binary():
            return None, {'error': 'DESKTOP_NOT_INSTALLED', 'message': '원격 데스크톱 패키지가 포함된 VM 이미지로 업그레이드하세요.'}
        key, display_range = session_key_and_range(mode, owner, session_id)
        w, h = clamp_geometry(width, height)
        with self.lock:
            self._reap()
            existing = self.sessions.get(key)
            if existing and existing.alive():
                existing.last_active = time.monotonic()
                return existing, None
            if len(self.sessions) >= MAX_SESSIONS:
                return None, {'error': 'DESKTOP_CAPACITY_FULL', 'message': '실행 중인 원격 데스크톱 세션 한도에 도달했습니다.'}
            # Shared desktop runs under the shared workspace account (owner=1 or initiator account).
            account = accounts.get_account(owner if mode == 'private' else max(1, int(owner)), is_admin=bool(is_admin), nickname=str(nickname or ''))
            display = self._pick_display(display_range)
            try:
                sess = DesktopSession(key, mode, display, w, h, account)
            except RuntimeError as err:
                code = str(err)
                return None, {'error': code, 'message': '원격 데스크톱을 시작하지 못했습니다.'}
            self.sessions[key] = sess
            return sess, None

    def _start_browser_install(self):
        if browser_binary():
            return {'ok': True, 'browserInstalled': True, 'installing': False}
        free = _free_bytes()
        if free < MIN_BROWSER_FREE_BYTES:
            return {'ok': False, 'error': 'DISK_LOW', 'message': 'Chromium 설치에는 최소 800MB의 디스크 여유 공간이 필요합니다.'}
        with self.lock:
            if self.browser_job and self.browser_job.is_alive():
                return {'ok': True, 'browserInstalled': False, 'installing': True}
            self.browser_error = ''

            def run_install():
                env = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'}
                try:
                    subprocess.run(['apt-get', 'update'], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                    subprocess.run(['apt-get', 'install', '-y', '--no-install-recommends', 'chromium'], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
                except subprocess.SubprocessError as err:
                    self.browser_error = str(err)[:240]

            t = threading.Thread(target=run_install, daemon=True)
            self.browser_job = t
            t.start()
            return {'ok': True, 'browserInstalled': False, 'installing': True}

    def handle(self, request):
        if not isinstance(request, dict):
            return {'error': 'INVALID_REQUEST', 'message': 'Invalid desktop request'}
        op = request.get('operation')
        if op == 'activity':
            with self.lock:
                self._reap()
                active_clients = sum(max(0, s.clients) for s in self.sessions.values())
                return {'sessions': len(self.sessions), 'clients': active_clients}
        if op == 'status':
            with self.lock:
                self._reap()
                installing = bool(self.browser_job and self.browser_job.is_alive())
                return {
                    'installed': bool(vnc_binary()),
                    'browserInstalled': bool(browser_binary()),
                    'browserInstalling': installing,
                    'browserError': self.browser_error,
                    'gpuAccelerated': gpu_accelerated(),
                    'sessions': [s.info() for s in self.sessions.values()],
                    'freeBytes': _free_bytes(),
                }
        if op == 'install_browser':
            return self._start_browser_install()
        mode = request.get('mode', 'private')
        if mode not in ('private', 'shared'):
            return {'error': 'INVALID_MODE', 'message': 'Invalid desktop mode'}
        owner = request.get('owner')
        session_id = request.get('sessionId', 'main')
        if op == 'start':
            sess, err = self.ensure_session(mode, owner, session_id, request.get('width', 1280), request.get('height', 720), request.get('isAdmin', False), request.get('nickname', ''))
            return err if err else {'ok': True, **sess.info()}
        if op == 'stop':
            key, _ = session_key_and_range(mode, owner, session_id)
            with self.lock:
                sess = self.sessions.pop(key, None)
            if sess:
                sess.stop()
            return {'ok': True, 'stopped': bool(sess)}
        if op == 'launch_app':
            sess, err = self.ensure_session(mode, owner, session_id, request.get('width', 1280), request.get('height', 720), request.get('isAdmin', False), request.get('nickname', ''))
            if err:
                return err
            return sess.launch_app(request.get('app'))
        return {'error': 'INVALID_OPERATION', 'message': 'Unsupported desktop operation'}

    def _pipe_connect(self, conn, request, initial_bytes=b''):
        mode = request.get('mode', 'private')
        if mode not in ('private', 'shared'):
            conn.sendall((json.dumps({'ok': False, 'error': 'INVALID_MODE', 'message': 'Invalid desktop mode'}) + '\n').encode())
            return
        sess, err = self.ensure_session(
            mode,
            request.get('owner'),
            request.get('sessionId', 'main'),
            request.get('width', 1280),
            request.get('height', 720),
            request.get('isAdmin', False),
            request.get('nickname', ''),
        )
        if err:
            conn.sendall((json.dumps({'ok': False, **err}) + '\n').encode())
            return
        try:
            vnc = socket.create_connection(('127.0.0.1', sess.port), timeout=5)
            vnc.setblocking(True)
        except OSError:
            conn.sendall((json.dumps({'ok': False, 'error': 'DESKTOP_UNREACHABLE', 'message': 'VNC 서버에 연결할 수 없습니다.'}) + '\n').encode())
            return
        with self.lock:
            sess.clients += 1
            sess.last_active = time.monotonic()
        try:
            conn.sendall((json.dumps({'ok': True, **sess.info()}) + '\n').encode())
            if initial_bytes:
                vnc.sendall(initial_bytes)
            while True:
                readable, _, _ = select.select([conn, vnc], [], [], 30)
                if not readable:
                    with self.lock:
                        sess.last_active = time.monotonic()
                    continue
                for src in readable:
                    chunk = src.recv(32768)
                    if not chunk:
                        return
                    (vnc if src is conn else conn).sendall(chunk)
                    with self.lock:
                        sess.last_active = time.monotonic()
        finally:
            try:
                vnc.close()
            except OSError:
                pass
            with self.lock:
                sess.clients = max(0, sess.clients - 1)
                sess.last_active = time.monotonic()

    def _client(self, conn):
        try:
            conn.settimeout(30)
            buf = bytearray()
            while b'\n' not in buf:
                if len(buf) > 65536:
                    return
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            line, _, extra = bytes(buf).partition(b'\n')
            request = json.loads(line)
            if request.get('operation') == 'connect':
                self._pipe_connect(conn, request, extra)
                return
            response = self.handle(request)
            conn.sendall((json.dumps(response) + '\n').encode())
        except Exception as err:
            try:
                conn.sendall((json.dumps({'error': 'DESKTOP_ERROR', 'message': str(err)[:240]}) + '\n').encode())
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def serve(self):
        listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        listener.bind((socket.VMADDR_CID_ANY, PORT))
        listener.listen(16)
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

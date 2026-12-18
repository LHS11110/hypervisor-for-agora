"""Host-only VSOCK service for canvas container, image and network objects.

Podman runs inside this canvas VM and never on the host. Builds and containers
use an automatic user namespace, so root inside a container is an unprivileged
UID range of the VM. They share the VM's NAT network and run in one bounded
cgroup. Images and container layers stay on the VM disk; the engine's runtime
state is reset on every boot because the VM stops when it is idle.
"""
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import selectors
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path


# The guest's init execs the runner without PATH, and Python then searches only /bin and
# /usr/bin: insmod, ip and nft are in /usr/sbin, and Podman looks for its helpers here too.
os.environ.setdefault('PATH', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')


def _sibling(name, module):
    spec = importlib.util.spec_from_file_location(module, Path(__file__).with_name(name))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


paas = _sibling('paas.py', 'agora_paas')
fabric = _sibling('fabric.py', 'agora_fabric')

PORT = 5004
NAME_PREFIX = 'agora-'
OBJECT_LABEL = 'agora.object'
CONFIG_LABEL = 'agora.config'
IMAGE_LABEL = 'agora.image'
NETWORK_LABEL = 'agora.network'
# The canvas object an image was built for: its next build replaces the image.
OWNER_LABEL = 'agora.owner'
CGROUP = Path('/sys/fs/cgroup/agora-containers')
ENGINE_GROUP = CGROUP / 'engine'
# Build steps run in this leaf: a cgroup with enabled controllers cannot hold processes.
BUILD_GROUP = CGROUP / 'build'
WORK = Path('/var/lib/agora-containers')
MODULE = Path('/runtime-modules/overlay.ko')
USERNS = 'auto:size=65536'
MAX_LINE = 700000
MAX_OUTPUT = 65536
MAX_JOB_LOG = 4096
MAX_DOCKERFILE = 65536
# Files a Dockerfile copies: code objects of the canvas and what runs them in order.
MAX_FILES = 80
MAX_FILE_BYTES = 384 * 1024
MAX_STAGES = 4
MAX_ERROR = 1600
MAX_COMMAND = 4096
MAX_ENV = 32
MAX_ENV_VALUE = 1024
MAX_IDS = 200
MAX_TAIL = 500
PULL_TIMEOUT = 900
BUILD_TIMEOUT = 1800
EXEC_TIMEOUT = 15
JOB_RETENTION = 600
CONCURRENT_JOBS = 2
# Pulls and builds stop while this much is free: on a full disk the engine cannot even save
# that a container was stopped, and everything else in the VM fails with it.
DISK_RESERVE = 32 * 1024 * 1024
SHELL_WORDS = {'cd', 'exec', 'export', 'set', 'source', '.', 'eval', 'if', 'for', 'while', 'until', 'case', 'trap', 'ulimit', 'umask', 'unset', 'wait', 'exit'}
DISK_FULL = 'VM 디스크 공간이 부족합니다. 실행 환경 설정에서 디스크 용량을 늘리거나, 쓰지 않는 이미지와 컨테이너를 삭제한 뒤 다시 시도하세요.'
# How long a request waits for a cancelled job of the same object to let go.
SETTLE_TIMEOUT = 20
# States in which a container is in use: it keeps its VM on.
LIVE_STATES = {'running', 'paused', 'restarting', 'stopping'}
OPERATIONS = paas.OPS | {'status', 'image_prepare', 'image_remove', 'start', 'stop', 'remove', 'logs', 'exec', 'network_apply', 'network_status', 'activity', 'prune'}
OBJECT_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
ENV_KEY = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')
DOCKERFILE_REPOSITORY = 'localhost/agora-dockerfile'

_COMPONENT = r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*'
_LABEL = r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?'
_DOMAIN = rf'(?:localhost(?::[0-9]{{1,5}})?|{_LABEL}(?:\.{_LABEL})+(?::[0-9]{{1,5}})?|{_LABEL}:[0-9]{{1,5}})'
REFERENCE = re.compile(
    rf'(?:(?P<domain>{_DOMAIN})/)?(?P<path>{_COMPONENT}(?:/{_COMPONENT})*)'
    r'(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?(?:@(?P<digest>sha256:[a-f0-9]{64}))?')


class EngineMissing(Exception):
    pass


class JobFailed(Exception):
    pass


def normalize_reference(value):
    """Canonical `domain/path:tag` form, as Docker resolves short names."""
    if not isinstance(value, str):
        raise ValueError('이미지 이름을 입력하세요.')
    text = value.strip()
    if not text or len(text) > 255:
        raise ValueError('이미지 이름은 1~255자여야 합니다.')
    match = REFERENCE.fullmatch(text)
    if not match:
        raise ValueError('이미지 이름 형식이 올바르지 않습니다. 예: python:3.12-slim')
    domain = match['domain'] or 'docker.io'
    if domain in ('index.docker.io', 'registry-1.docker.io'):
        domain = 'docker.io'
    path = match['path']
    if domain == 'docker.io' and '/' not in path:
        path = 'library/' + path
    reference = f'{domain}/{path}'
    if match['tag'] or not match['digest']:
        reference += ':' + (match['tag'] or 'latest')
    if match['digest']:
        reference += '@' + match['digest']
    return reference


def dockerfile_reference(dockerfile, files=None):
    """Built images are content addressed: an edited Dockerfile or file is a new image."""
    text = dockerfile
    if files:
        # The browser computes the same (dockerBuild.js buildDigestText).
        def part(value):
            return f'{len(value.encode())}:{value}'
        text = '\n'.join(['files', part(dockerfile), *(part(value) for path in sorted(files) for value in (path, files[path]))])
    return f'{DOCKERFILE_REPOSITORY}:{hashlib.sha256(text.encode()).hexdigest()[:40]}'


def build_files(raw):
    """Relative paths and texts a Dockerfile can copy."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_FILES:
        raise ValueError(f'빌드 파일은 {MAX_FILES}개까지 넣을 수 있습니다.')
    size = 0
    for path, text in raw.items():
        parts = path.split('/')
        if (len(path) > 200 or len(parts) > 8 or path == 'Dockerfile' or path.startswith('.dockerignore')
                or any(not part or part in ('.', '..') or len(part.encode()) > 255 for part in parts)
                or any(ord(char) < 32 or ord(char) > 0xffff or char in '\\\x7f' for char in path)):
            raise ValueError(f'빌드 파일 이름을 확인하세요: {path[:80]}')
        if not isinstance(text, str) or '\0' in text:
            raise ValueError(f'빌드 파일은 텍스트여야 합니다: {path[:80]}')
        size += len(text.encode())
    if size > MAX_FILE_BYTES:
        raise ValueError('빌드 파일은 모두 합쳐 384KB 이하여야 합니다.')
    for path in raw:
        if any(other.startswith(path + '/') for other in raw):
            raise ValueError(f'빌드 파일 이름을 확인하세요: {path[:80]}')
    return dict(raw)


def build_stages(raw):
    """Images a Dockerfile starts from that are themselves built here (compilers, packages)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_STAGES or any(not isinstance(stage, dict) or set(stage) - {'dockerfile', 'files'} for stage in raw):
        raise ValueError('이미지 설정을 확인하세요.')
    return [image_spec({**stage, 'source': 'dockerfile'}) for stage in raw]


def image_spec(raw):
    if not isinstance(raw, dict) or set(raw) - {'source', 'reference', 'dockerfile', 'files', 'requires', 'owner'}:
        raise ValueError('이미지 설정을 확인하세요.')
    source = raw.get('source')
    if source == 'registry':
        if set(raw) - {'source', 'reference'}:
            raise ValueError('이미지 설정을 확인하세요.')
        reference = normalize_reference(raw.get('reference'))
        if reference.startswith(DOCKERFILE_REPOSITORY + ':'):
            raise ValueError('Dockerfile 이미지는 Dockerfile 방식으로 지정하세요.')
        return {'source': source, 'reference': reference}
    if source == 'dockerfile':
        dockerfile = raw.get('dockerfile')
        if not isinstance(dockerfile, str) or not dockerfile.strip() or len(dockerfile.encode()) > MAX_DOCKERFILE or '\0' in dockerfile:
            raise ValueError('Dockerfile은 64KB 이하로 입력하세요.')
        if not re.search(r'^\s*FROM\s+\S', dockerfile, re.IGNORECASE | re.MULTILINE):
            raise ValueError('Dockerfile에는 FROM 명령이 필요합니다.')
        files = build_files(raw.get('files'))
        spec = {'source': source, 'reference': dockerfile_reference(dockerfile, files), 'dockerfile': dockerfile, 'files': files, 'requires': build_stages(raw.get('requires'))}
        if raw.get('owner') is not None:
            spec['owner'] = object_id(raw['owner'])
        return spec
    raise ValueError('이미지 방식은 registry 또는 dockerfile이어야 합니다.')


def object_id(value):
    if not isinstance(value, str) or not OBJECT_ID.fullmatch(value):
        raise ValueError('컨테이너 객체를 확인하세요.')
    return value


def container_command(value):
    if value is None:
        return ''
    if not isinstance(value, str) or len(value) > MAX_COMMAND or '\0' in value:
        raise ValueError('명령은 4096자 이하로 입력하세요.')
    return value.strip()


def environment(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ENV:
        raise ValueError('환경 변수는 32개까지 지정할 수 있습니다.')
    cleaned, keys = [], set()
    for entry in value:
        if not isinstance(entry, str) or '=' not in entry:
            raise ValueError('환경 변수는 KEY=VALUE 형식이어야 합니다.')
        key, text = entry.split('=', 1)
        if not ENV_KEY.fullmatch(key) or key in keys or len(text) > MAX_ENV_VALUE or '\0' in text or '\n' in text:
            raise ValueError(f'환경 변수를 확인하세요: {key[:64]}')
        keys.add(key)
        cleaned.append(f'{key}={text}')
    return cleaned


def image_entrypoint(image):
    value = (image.get('Config') or {}).get('Entrypoint') or []
    return [value] if isinstance(value, str) else list(value)


def runs_arguments(entrypoint):
    """Whether an entrypoint runs the command it is given (docker-entrypoint.sh, tini), rather
    than being a program that would take it for its own arguments (git, python)."""
    names = [str(part).rsplit('/', 1)[-1].lower() for part in entrypoint]
    return any(name.endswith('.sh') or 'entrypoint' in name or name in ('tini', 'tini-static', 'dumb-init', 'catatonit', 'init', 'env') for name in names)


def plain_words(command):
    """The words of a command that needs no shell, else None.

    An image's own script looks at the first word ("postgres", "redis-server") to prepare the
    data and change the user; behind `sh -c` it would not recognise the command."""
    if re.search(r'[$`|&;<>(){}\[\]*?~#!\n\\]', command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words or '=' in words[0] or words[0] in SHELL_WORDS:
        return None
    return words


def container_name(identifier):
    return NAME_PREFIX + identifier


def fingerprint(reference, image_id, command, env, network='host'):
    values = {'version': 1, 'image': reference, 'imageId': image_id, 'command': command, 'env': env}
    if network != 'host':
        # Joining switches needs a namespace of its own, decided when the container is created.
        values['network'] = network
    payload = json.dumps(values, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def _tail(text, limit=MAX_OUTPUT):
    data = text.encode('utf-8', errors='replace')
    if len(data) <= limit:
        return text, False
    return data[-limit:].decode('utf-8', errors='ignore'), True


def _reason(text, fallback=''):
    """What went wrong in an engine's output: its error, not the log lines around it."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if any('no space left on device' in line or 'disk is full' in line for line in lines):
        return DISK_FULL
    errors = [line for line in lines if line.lower().startswith('error:')]
    return ((errors or lines or [fallback])[-1])[:600]


def _failure(result, fallback):
    return _reason(result.stderr or result.stdout or '', fallback)


def _build_reason(log):
    """Why a build failed: what its last step printed (a compiler's messages), not only that it did."""
    lines = [line.rstrip() for line in log.splitlines() if line.strip()]
    if _reason(log) == DISK_FULL:
        return DISK_FULL
    steps = [index for index, line in enumerate(lines) if re.match(r'(?:\[\d+/\d+\] )?STEP \d+/\d+: ', line)]
    printed = [line for line in lines[steps[-1] + 1 if steps else 0:] if not line.lower().startswith('error:')]
    return '\n'.join(printed)[-(MAX_ERROR - 100):].strip() if printed else _reason(log)


def _explain(message, result, fallback):
    reason = _failure(result, fallback)
    return reason if reason == DISK_FULL else f'{message} {reason}'.strip()


def disk_low():
    try:
        disk = os.statvfs(WORK if WORK.is_dir() else '/')
    except OSError:
        return False
    return disk.f_bfree * disk.f_frsize < DISK_RESERVE


def _timestamp(value):
    # Podman reports a never-set time as year 1; callers expect nothing instead.
    return value if isinstance(value, int) and value > 0 else None


def _resource_limits():
    path = Path(__file__).with_name('runtime_options.py')
    profile = 'small'
    try:
        spec = importlib.util.spec_from_file_location('runtime_options', path)
        options = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(options)
        profile = options.DEFAULT_RESOURCE_TEMPLATE
        for argument in Path('/proc/cmdline').read_text().split():
            if argument.startswith('agora.resources='):
                profile = argument.split('=', 1)[1]
        return options.resource_template(profile)
    except (OSError, ValueError, ImportError, AttributeError):
        return {'vcpus': 1, 'workerMemoryMiB': 768, 'pids': 64}


class Job:
    def __init__(self, kind, key):
        self.kind, self.key = kind, key
        self.status, self.error, self.log = 'queued', None, ''
        self.process, self.cancelled = None, False
        self.updated = time.time()
        self.finished = None
        self.done = threading.Event()
        # The image it is obtaining, for the objects that show that image.
        self.fetching = None

    @property
    def active(self):
        return self.finished is None

    def set(self, status):
        self.status, self.updated = status, time.time()

    def append(self, text):
        self.log = (self.log + text)[-MAX_JOB_LOG:]
        self.updated = time.time()

    def view(self):
        view = {'status': self.status, 'updatedAt': int(self.updated * 1000)}
        if self.error:
            view['error'] = self.error
        if self.log:
            view['log'] = self.log
        return view


class ContainerService:
    def __init__(self, engine='podman', limits=None, network=None):
        self.paas = paas.Platform(normalize_reference)
        self.engine = engine
        self.fabric = network or fabric.Fabric()
        self.limits = limits or _resource_limits()
        self.lock = threading.RLock()
        self.jobs = {}
        self.image_locks = {}
        self.slots = threading.BoundedSemaphore(CONCURRENT_JOBS)
        # Why containers cannot run in this VM, found while setting it up.
        self.broken = None
        # Containers last ended by a request: their exit code says only how they were ended.
        self.ended = set()

    # --- engine -----------------------------------------------------------
    def _command(self, args):
        command = [self.engine, *args]
        if (ENGINE_GROUP / 'cgroup.procs').exists():
            # Engine processes (pulls, builds) count against the container budget.
            return ['/bin/sh', '-c', 'echo $$ > "$0/cgroup.procs" && exec "$@"', str(ENGINE_GROUP), *command]
        return command

    def run(self, *args, timeout=30):
        if shutil.which(self.engine) is None:
            raise EngineMissing()
        return subprocess.run(self._command(args), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, errors='replace')

    def stream(self, job, args, timeout):
        """Run an engine command, keeping a short tail of its output for the job."""
        if shutil.which(self.engine) is None:
            raise EngineMissing()
        if disk_low():
            raise JobFailed(DISK_FULL)
        # Downloads in progress are kept here, so that one cut short leaves nothing behind.
        scratch = tempfile.mkdtemp(prefix='tmp-', dir=WORK if WORK.is_dir() else None)
        process = subprocess.Popen(self._command(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, env={**os.environ, 'TMPDIR': scratch})
        job.process = process
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                full = disk_low()
                if job.cancelled or full or time.monotonic() > deadline:
                    process.kill()
                    process.wait()
                    if job.cancelled:
                        raise JobFailed('취소되었습니다.')
                    raise JobFailed(DISK_FULL if full else '시간 제한을 초과했습니다.')
                if selector.select(.5):
                    data = os.read(process.stdout.fileno(), 8192)
                    if not data:
                        break
                    job.append(data.decode('utf-8', errors='replace'))
            return process.wait(timeout=10)
        finally:
            selector.close()
            process.stdout.close()
            job.process = None
            shutil.rmtree(scratch, ignore_errors=True)

    # --- inspection -------------------------------------------------------
    def images(self):
        result = self.run('images', '--format', 'json', timeout=30)
        if result.returncode:
            raise OSError(_failure(result, 'image list failed'))
        found = {}
        for image in json.loads(result.stdout or '[]'):
            for name in image.get('Names') or []:
                found[name] = {'id': image.get('Id', ''), 'size': image.get('Size', 0), 'created': image.get('Created', 0)}
        return found

    def image(self, reference):
        result = self.run('image', 'inspect', '--format', 'json', reference, timeout=30)
        if result.returncode:
            return None
        data = json.loads(result.stdout or '[]')
        return data[0] if data else None

    def _digest(self, reference):
        """An image pulled by digest has no name to be listed under."""
        image = self.image(reference)
        return {'id': image.get('Id', ''), 'size': image.get('Size', 0), 'created': 0} if image else None

    def containers(self):
        result = self.run('ps', '-a', '--format', 'json', '--filter', f'label={OBJECT_LABEL}', timeout=30)
        if result.returncode:
            raise OSError(_failure(result, 'container list failed'))
        found = {}
        for entry in json.loads(result.stdout or '[]'):
            labels = entry.get('Labels') or {}
            identifier = labels.get(OBJECT_LABEL)
            if not identifier:
                continue
            found[identifier] = {
                'status': str(entry.get('State', 'unknown')).lower(),
                'exitCode': entry.get('ExitCode'),
                'startedAt': _timestamp(entry.get('StartedAt')),
                'exitedAt': _timestamp(entry.get('ExitedAt')),
                'image': labels.get(IMAGE_LABEL) or entry.get('Image', ''),
                'imageId': entry.get('ImageID', ''),
                'config': labels.get(CONFIG_LABEL, ''),
                'network': labels.get(NETWORK_LABEL, 'host'),
            }
        return found

    # --- jobs -------------------------------------------------------------
    def _job(self, kind, key):
        with self.lock:
            now = time.time()
            for old_key, job in list(self.jobs.items()):
                if job.finished and now - job.finished > JOB_RETENTION:
                    del self.jobs[old_key]
            return self.jobs.get((kind, key))

    def _launch(self, kind, key, work):
        with self.lock:
            current = self._job(kind, key)
            if current and current.active:
                return current
            job = self.jobs[(kind, key)] = Job(kind, key)

        def body():
            try:
                if not job.cancelled:
                    work(job)
                job.set('cancelled' if job.cancelled else 'done')
            except JobFailed as error:
                job.error = str(error)[:MAX_ERROR]
                job.set('cancelled' if job.cancelled else 'error')
            except EngineMissing:
                job.error = '이 VM에는 컨테이너 엔진이 없습니다. 운영자가 게스트 이미지를 업그레이드해야 합니다.'
                job.set('error')
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                job.error = f'{type(error).__name__}: {error}'[:600]
                job.set('error')
            finally:
                job.finished = time.time()
                job.done.set()
        threading.Thread(target=body, daemon=True).start()
        return job

    def _cancel(self, kind, key):
        job = self._job(kind, key)
        if job and job.active:
            job.cancelled = True
            process = job.process
            if process and process.poll() is None:
                process.kill()
        return job

    def _settle(self, kind, key):
        """Wait for a cancelled job to end: it must neither undo what comes next nor swallow it."""
        job = self._job(kind, key)
        if job and job.active and job.cancelled and not job.done.wait(SETTLE_TIMEOUT):
            raise ValueError('이전 작업을 정리하는 중입니다. 잠시 후 다시 시도하세요.')

    def _forget(self, kind, key):
        """An old failure says nothing about an object that was acted on since."""
        with self.lock:
            job = self.jobs.get((kind, key))
            if job and not job.active:
                del self.jobs[(kind, key)]

    @contextlib.contextmanager
    def _hold(self, job, lock):
        """Holds a lock or a slot, unless the job is cancelled while it waits."""
        while not lock.acquire(timeout=.25):
            if job.cancelled:
                raise JobFailed('취소되었습니다.')
        try:
            yield
        finally:
            lock.release()

    def _image_lock(self, reference):
        with self.lock:
            return self.image_locks.setdefault(reference, threading.Lock())

    def ensure_image(self, job, spec):
        reference, lock = spec['reference'], self._image_lock(spec['reference'])
        if lock.locked():
            # Another object already fetches this image: that is what this one waits for.
            job.set('building' if spec['source'] == 'dockerfile' else 'pulling')
        with self._hold(job, lock):
            if self.image(reference):
                return
            # Its stages are part of obtaining it.
            job.fetching = job.fetching or reference
            for stage in spec.get('requires', ()):
                self.ensure_image(job, {**stage, 'owner': spec.get('owner')})
            self._fetch(job, spec)

    @staticmethod
    def _failed(job, message):
        if job.cancelled:
            return JobFailed('취소되었습니다.')
        reason = _reason(job.log)
        return JobFailed(reason if reason == DISK_FULL else f'{message} {reason}'.strip())

    def _fetch(self, job, spec):
        reference = spec['reference']
        with self._hold(job, self.slots):
            if spec['source'] == 'dockerfile':
                job.set('building')
                # Layers committed inside a user namespace cannot be stacked under another
                # namespace at run time; one squashed layer can, and RUN never is VM root.
                context = Path(tempfile.mkdtemp(prefix='build-', dir=WORK if WORK.is_dir() else None))
                # Outside the files' folder, so that `COPY .` takes only what was given.
                files = context / 'files'
                labels = ['--label', f"{OWNER_LABEL}={spec['owner']}"] if spec.get('owner') else []
                try:
                    (context / 'Dockerfile').write_text(spec['dockerfile'])
                    files.mkdir()
                    for path, text in spec.get('files', {}).items():
                        (files / path).parent.mkdir(parents=True, exist_ok=True)
                        (files / path).write_text(text)
                    memory = int(self.limits['workerMemoryMiB'])
                    code = self.stream(job, ['build', '--network=host', f'--userns={USERNS}', '--cgroup-parent=/agora-containers/build',
                                             f'--memory={memory}m', '--squash-all', '--pull=missing', '--force-rm', *labels,
                                             '-t', reference, '-f', str(context / 'Dockerfile'), str(files)], BUILD_TIMEOUT)
                finally:
                    shutil.rmtree(context, ignore_errors=True)
                if code:
                    if job.cancelled:
                        raise JobFailed('취소되었습니다.')
                    reason = _build_reason(job.log)
                    raise JobFailed(reason if reason == DISK_FULL else f'이미지 빌드에 실패했습니다.\n{reason}'.strip())
            else:
                if reference.startswith('localhost/'):
                    raise JobFailed('이 VM에 없는 로컬 이미지입니다.')
                job.set('pulling')
                code = self.stream(job, ['pull', reference], PULL_TIMEOUT)
                if code:
                    raise self._failed(job, '이미지를 내려받지 못했습니다.')

    def _replace(self, spec):
        """Removes what was built for the same object before, unless a container still uses it."""
        if not spec.get('owner'):
            return
        wanted = {spec['reference'], *(stage['reference'] for stage in spec['requires'])}
        listed = self.run('images', '--format', '{{.Repository}}:{{.Tag}}', '--filter', f"label={OWNER_LABEL}={spec['owner']}", timeout=30)
        for name in set(listed.stdout.split()) - wanted if not listed.returncode else ():
            if name.startswith(DOCKERFILE_REPOSITORY + ':'):
                self.run('rmi', name, timeout=120)

    def create_args(self, identifier, reference, config, command, env, network='host', entrypoint=()):
        memory = max(128, int(self.limits['workerMemoryMiB']) // 2)
        if network == 'isolated':
            # The namespace belongs to the VM: the container cannot change its addresses, routes or ACLs.
            networking = [f'--network=ns:{self.fabric.netns_path(identifier)}', '-v', f'{self.fabric.hosts_path(identifier)}:/etc/hosts:ro']
        else:
            networking = ['--network=host']
        args = ['create', '-it', '--name', container_name(identifier),
                '--label', f'{OBJECT_LABEL}={identifier}', '--label', f'{CONFIG_LABEL}={config}', '--label', f'{IMAGE_LABEL}={reference}',
                '--label', f'{NETWORK_LABEL}={network}',
                f'--userns={USERNS}', *networking, '--cgroup-parent=/agora-containers',
                f'--memory={memory}m', f'--memory-swap={memory}m', '--pids-limit=256', f'--cpus={int(self.limits["vcpus"])}',
                '--security-opt=no-new-privileges', '--log-driver=k8s-file', '--log-opt=max-size=1mb',
                '--hostname', 'c-' + (re.sub(r'[^a-z0-9]', '', identifier.lower())[:20] or 'container')]
        for entry in env:
            args += ['-e', entry]
        # The command replaces what the image runs, but keeps a script that prepares for it.
        if command and entrypoint and not runs_arguments(entrypoint):
            args += ['--entrypoint', '/bin/sh', reference, '-c', command]
        elif command:
            words = plain_words(command) if entrypoint else None
            args += [reference, *(words or ['/bin/sh', '-c', command])]
        else:
            args.append(reference)
        return args

    def start_container(self, job, identifier, spec, command, env, topology=None, basis=None):
        self.ensure_image(job, spec)
        if job.cancelled:
            return
        with self._hold(job, self.slots):
            self._run_container(job, identifier, spec, command, env, topology, basis)

    def _run_container(self, job, identifier, spec, command, env, topology, basis):
        job.set('starting')
        if topology is not None:
            self.fabric.apply(topology, basis)
        network = 'isolated' if self.fabric.attached(identifier) else 'host'
        if network == 'isolated' and not self.fabric.ready(identifier):
            self.fabric.restore()
        reference = spec['reference']
        image = self.image(reference)
        if not image:
            raise JobFailed('이미지를 찾을 수 없습니다.')
        config = fingerprint(reference, image.get('Id', ''), command, env, network)
        name = container_name(identifier)
        current = self.containers().get(identifier)
        if current and current['config'] != config:
            # The connected image or settings changed: build the environment again.
            removed = self.run('rm', '-f', '-t', '0', name, timeout=60)
            if removed.returncode:
                raise JobFailed(_explain('이전 컨테이너를 정리하지 못했습니다.', removed, ''))
            current = None
        if current is None:
            created = self.run(*self.create_args(identifier, reference, config, command, env, network,
                                                image_entrypoint(image)), timeout=120)
            if created.returncode:
                raise JobFailed(_explain('컨테이너를 만들지 못했습니다.', created, ''))
        elif current['status'] == 'running':
            return
        if job.cancelled:
            return
        self.ended.discard(identifier)
        started = self.run('start', name, timeout=120)
        if started.returncode:
            raise JobFailed(_explain('컨테이너를 시작하지 못했습니다.', started, ''))
        # `podman ps` may still list the container as created just after start returns.
        for _ in range(40):
            listed = self.run('ps', '-a', '--format', '{{.State}}', '--filter', f'name=^{name}$', timeout=10)
            if listed.returncode or listed.stdout.strip().lower() != 'created':
                break
            time.sleep(.25)
        # The container that held the previous build was replaced by this one.
        self._replace(spec)

    # --- operations -------------------------------------------------------
    def handle(self, request):
        if not isinstance(request, dict) or request.get('operation') not in OPERATIONS:
            raise ValueError('지원하지 않는 컨테이너 요청입니다.')
        operation = request['operation']
        if operation in paas.OPS:
            object_id(request.get('container'))
            if set(request) - {'operation', 'container', 'spec'} or not isinstance(request.get('spec', {}), dict):
                raise ValueError('앱 요청을 확인하세요.')
            return self.paas.handle(request)
        allowed = {
            'status': {'containers', 'images', 'network'},
            'image_prepare': {'image'},
            'image_remove': {'image'},
            'start': {'container', 'image', 'command', 'env', 'topology', 'basis'},
            'stop': {'container'},
            'remove': {'container'},
            'logs': {'container', 'tail'},
            'exec': {'container', 'command'},
            'network_apply': {'topology', 'basis'},
            'network_status': {'object'},
            'activity': set(),
            'prune': {'containers'},
        }[operation] | {'operation'}
        if set(request) - allowed:
            raise ValueError('컨테이너 요청 항목을 확인하세요.')
        return getattr(self, 'op_' + operation)(request)

    def op_status(self, request):
        identifiers = request.get('containers') or []
        references = request.get('images') or []
        if not isinstance(identifiers, list) or not isinstance(references, list) or len(identifiers) > MAX_IDS or len(references) > MAX_IDS:
            raise ValueError('상태를 확인할 객체가 너무 많습니다.')
        identifiers = [object_id(value) for value in identifiers]
        canonical, invalid = {}, {}
        for value in references:
            # One mistyped name must not hide the state of everything else.
            try:
                canonical[value] = normalize_reference(value)
            except ValueError as error:
                invalid[str(value)[:255]] = {'status': 'missing', 'job': {'status': 'error', 'error': str(error)}}
        known = self.containers() if identifiers else {}
        present = self.images() if canonical else {}
        containers = {}
        for identifier in identifiers:
            state = dict(known.get(identifier) or {'status': 'missing'})
            state.pop('config', None)
            if identifier in self.ended and state.get('exitCode') in (137, 143):
                state['exitCode'] = None
            if state['status'] == 'exited' and not state.get('exitedAt'):
                # It ended with the VM: the engine never saw its exit code and reports 0.
                state['exitCode'] = None
            job = self._job('container', identifier)
            if job:
                state['job'] = job.view()
            containers[identifier] = state
        images = invalid
        with self.lock:
            fetching = [job for job in self.jobs.values() if job.active]
        for original, reference in canonical.items():
            found = present.get(reference) or (self._digest(reference) if '@' in reference else None)
            state = {'status': 'ready', 'reference': reference, **found} if found else {'status': 'missing', 'reference': reference}
            job = self._job('image', reference)
            if not (job and job.active):
                # A container that is starting may be the one that fetches it.
                job = next((other for other in fetching if other.fetching == reference), job)
            if job:
                state['job'] = job.view()
            images[original] = state
        result = {'containers': containers, 'images': images, 'engine': True}
        # Running without having been asked about: perhaps their objects were deleted.
        unlisted = [key for key, state in known.items() if key not in containers and state['status'] in LIVE_STATES]
        unlisted.extend(list(self.paas.owners.values()))
        if unlisted:
            result['unlisted'] = unlisted[:MAX_IDS]
        if request.get('network'):
            result['network'] = self.fabric.summary()
        return result

    def op_activity(self, _request):
        """What keeps this VM in use: asked by the hypervisor before it stops an idle VM."""
        with self.lock:
            jobs = sum(1 for job in self.jobs.values() if job.active)
        try:
            live = sum(1 for state in self.containers().values() if state['status'] in LIVE_STATES)
        except EngineMissing:
            live = 0
        return {'running': live + self.paas.activity(), 'jobs': jobs}

    def op_prune(self, request):
        """Stops containers whose objects were deleted from the canvas; their files stay, so undoing works."""
        identifiers = request.get('containers')
        if not isinstance(identifiers, list) or len(identifiers) > MAX_IDS:
            raise ValueError('컨테이너 목록을 확인하세요.')
        gone = {object_id(value) for value in identifiers}
        self.paas.prune(gone)
        for key in gone:
            self._cancel('container', key)
        for key in gone:
            self._settle('container', key)
        stopped = [key for key, state in self.containers().items() if key in gone and state['status'] in LIVE_STATES]
        # In one command: several containers get their time to end together.
        if stopped:
            self.ended.update(stopped)
            result = self.run('stop', '-t', '5', *map(container_name, stopped), timeout=35)
            if result.returncode:
                raise OSError(_failure(result, 'stop failed'))
        return {'stopped': stopped}

    def op_image_prepare(self, request):
        spec = image_spec(request.get('image'))
        found = self.image(spec['reference'])
        if found:
            return {'status': 'ready', 'reference': spec['reference'], 'id': found.get('Id', ''), 'size': found.get('Size', 0)}
        self._settle('image', spec['reference'])

        def work(job):
            self.ensure_image(job, spec)
            self._replace(spec)
        job = self._launch('image', spec['reference'], work)
        return {'status': 'missing', 'reference': spec['reference'], 'job': job.view()}

    def op_image_remove(self, request):
        spec = image_spec(request.get('image'))
        self._cancel('image', spec['reference'])
        self._settle('image', spec['reference'])
        self._forget('image', spec['reference'])
        if not self.image(spec['reference']):
            return {'removed': True, 'reference': spec['reference']}
        result = self.run('rmi', spec['reference'], timeout=120)
        if result.returncode:
            text = (result.stderr or '') + (result.stdout or '')
            if 'in use' in text or 'used by' in text or 'container' in text.lower():
                raise ValueError('이 이미지를 사용하는 컨테이너가 있습니다. 컨테이너를 먼저 삭제하세요.')
            raise OSError(_failure(result, 'image remove failed'))
        # Compilers and packages it was built with; another build makes them again if it needs them.
        for stage in spec.get('requires', ()):
            self.run('rmi', stage['reference'], timeout=120)
        return {'removed': True, 'reference': spec['reference']}

    def op_start(self, request):
        identifier = object_id(request.get('container'))
        spec = image_spec(request.get('image'))
        command = container_command(request.get('command'))
        env = environment(request.get('env'))
        topology, basis = request.get('topology'), request.get('basis')
        if topology is not None:
            fabric.topology(topology)
        if basis is not None and (type(basis) is not int or basis < 0):
            raise ValueError('네트워크 구성의 기준 버전을 확인하세요.')
        # Started again right after a stop: the cancelled start has to end first.
        self._settle('container', identifier)
        job = self._launch('container', identifier, lambda job: self.start_container(job, identifier, spec, command, env, topology, basis))
        return {'container': identifier, 'reference': spec['reference'], 'job': job.view()}

    def op_stop(self, request):
        identifier = object_id(request.get('container'))
        self._cancel('container', identifier)
        self._settle('container', identifier)
        self._forget('container', identifier)
        if identifier not in self.containers():
            return {'stopped': True}
        self.ended.add(identifier)
        result = self.run('stop', '-t', '5', container_name(identifier), timeout=30)
        if result.returncode:
            raise OSError(_failure(result, 'stop failed'))
        return {'stopped': True}

    def op_remove(self, request):
        identifier = object_id(request.get('container'))
        self._cancel('container', identifier)
        self._settle('container', identifier)
        self._forget('container', identifier)
        result = self.run('rm', '-f', '-t', '0', '--ignore', container_name(identifier), timeout=60)
        if result.returncode:
            raise OSError(_failure(result, 'remove failed'))
        return {'removed': True}

    def op_logs(self, request):
        identifier = object_id(request.get('container'))
        tail = request.get('tail', 200)
        if type(tail) is not int or not 1 <= tail <= MAX_TAIL:
            raise ValueError('로그 줄 수는 1~500이어야 합니다.')
        if identifier not in self.containers():
            return {'output': '', 'truncated': False}
        result = self.run('logs', '--tail', str(tail), container_name(identifier), timeout=20)
        output, truncated = _tail((result.stdout or '') + (result.stderr or ''))
        return {'output': output, 'truncated': truncated}

    def op_exec(self, request):
        identifier = object_id(request.get('container'))
        command = container_command(request.get('command'))
        if not command:
            raise ValueError('실행할 명령을 입력하세요.')
        state = self.containers().get(identifier)
        if not state or state['status'] != 'running':
            raise ValueError('실행 중인 컨테이너에서만 명령을 실행할 수 있습니다.')
        try:
            result = self.run('exec', container_name(identifier), '/bin/sh', '-c', command, timeout=EXEC_TIMEOUT)
        except subprocess.TimeoutExpired as error:
            partial = error.stdout or b''
            text = partial.decode('utf-8', errors='replace') if isinstance(partial, bytes) else partial
            output, truncated = _tail(text)
            return {'exitCode': None, 'output': output, 'timedOut': True, 'truncated': truncated}
        output, truncated = _tail((result.stdout or '') + (result.stderr or ''))
        return {'exitCode': result.returncode, 'output': output, 'timedOut': False, 'truncated': truncated}

    def op_network_apply(self, request):
        return self.fabric.apply(request.get('topology'), request.get('basis'))

    def op_network_status(self, request):
        return self.fabric.details(object_id(request.get('object')))

    # --- setup and transport ---------------------------------------------
    def setup(self):
        try:
            if 'overlay' not in Path('/proc/filesystems').read_text() and MODULE.is_file():
                loaded = subprocess.run(['insmod', str(MODULE)], check=False, capture_output=True, text=True)
                # `File exists`: it was loaded in the meantime.
                if loaded.returncode and 'File exists' not in loaded.stderr:
                    self.broken = f'overlay: {loaded.stderr.strip()[:200]}'
        except OSError as error:
            self.broken = f'overlay: {error}'[:200]
        if self.broken:
            print(f'containers: {self.broken}', flush=True)
        # Container root is an unprivileged user of the VM, whose network it shares: let it listen
        # on 80 and ping, as under Docker. (Drawn networks set the same in their namespaces.)
        for name, value in (('ip_unprivileged_port_start', '0'), ('ping_group_range', '0 2147483647')):
            try:
                (Path('/proc/sys/net/ipv4') / name).write_text(value)
            except OSError:
                pass
        # The VM disk keeps /run across idle stops; stale engine state would
        # report containers of the previous boot as still running.
        for path in ('/run/containers', '/run/libpod', '/run/crun', '/run/docker', '/run/agora-docker', '/run/containerd'):
            shutil.rmtree(path, ignore_errors=True)
        Path('/run/docker.pid').unlink(missing_ok=True)
        WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
        # What a pull or build was writing when the VM stopped.
        for left in [*WORK.glob('tmp-*'), *WORK.glob('build-*'), *Path('/var/tmp').glob('container_images_storage*')]:
            shutil.rmtree(left, ignore_errors=True)
        try:
            CGROUP.mkdir(exist_ok=True)
            (CGROUP / 'memory.max').write_text(str(int(self.limits['workerMemoryMiB']) * 1024 * 1024))
            (CGROUP / 'pids.max').write_text(str(max(512, int(self.limits['pids']) * 4)))
            (CGROUP / 'cpu.max').write_text(f"{int(self.limits['vcpus']) * 100000} 100000")
            ENGINE_GROUP.mkdir(exist_ok=True)
            BUILD_GROUP.mkdir(exist_ok=True)
            (CGROUP / 'cgroup.subtree_control').write_text('+cpu +memory +pids')
        except OSError:
            pass

    def respond(self, request):
        try:
            return self.handle(request)
        except fabric.NetworkMissing:
            return {'error': 'CONTAINER_NETWORK_MISSING', 'message': '이 VM에는 네트워크 기능 도구가 없습니다. 운영자가 게스트 이미지를 업그레이드해야 합니다.'}
        except EngineMissing:
            return {'error': 'CONTAINER_ENGINE_MISSING', 'message': '이 VM에는 컨테이너 엔진이 없습니다. 운영자가 게스트 이미지를 업그레이드해야 합니다.'}
        except ValueError as error:
            return {'error': 'CONTAINER_REQUEST_INVALID', 'message': str(error)[:400]}
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
            if DISK_FULL in str(error):
                return {'error': 'CONTAINER_REQUEST_INVALID', 'message': DISK_FULL}
            return {'error': 'CONTAINER_UNAVAILABLE', 'message': ' · '.join(filter(None, [self.broken, f'{type(error).__name__}: {error}']))[:400]}

    def connection(self, conn, peer, slots):
        try:
            with conn:
                conn.settimeout(30)
                if peer[0] != socket.VMADDR_CID_HOST:
                    return
                with conn.makefile('rb') as reader:
                    wire = reader.readline(MAX_LINE + 1)
                if not wire.endswith(b'\n') or len(wire) > MAX_LINE:
                    result = {'error': 'CONTAINER_REQUEST_INVALID', 'message': 'Invalid frame'}
                else:
                    try:
                        result = self.respond(json.loads(wire))
                    except json.JSONDecodeError:
                        result = {'error': 'CONTAINER_REQUEST_INVALID', 'message': 'Invalid JSON'}
                try:
                    conn.sendall(json.dumps(result, ensure_ascii=True).encode() + b'\n')
                except OSError:
                    pass
        finally:
            slots.release()

    def serve(self):
        self.setup()
        # Namespaces live in /run: after a boot, switches, routers and balancers are built again.
        threading.Thread(target=self.fabric.restore, daemon=True).start()
        listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        listener.bind((socket.VMADDR_CID_ANY, PORT))
        listener.listen(16)
        slots = threading.BoundedSemaphore(16)
        while True:
            conn, peer = listener.accept()
            if not slots.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=self.connection, args=(conn, peer, slots), daemon=True).start()

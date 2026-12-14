"""Host-only VSOCK service for canvas container, image and network objects.

Podman runs inside this canvas VM and never on the host. Builds and containers
use an automatic user namespace, so root inside a container is an unprivileged
UID range of the VM. They share the VM's NAT network and run in one bounded
cgroup. Images and container layers stay on the VM disk; the engine's runtime
state is reset on every boot because the VM stops when it is idle.
"""
import hashlib
import importlib.util
import json
import os
import re
import selectors
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path


def _sibling(name, module):
    spec = importlib.util.spec_from_file_location(module, Path(__file__).with_name(name))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


fabric = _sibling('fabric.py', 'agora_fabric')

PORT = 5004
NAME_PREFIX = 'agora-'
OBJECT_LABEL = 'agora.object'
CONFIG_LABEL = 'agora.config'
IMAGE_LABEL = 'agora.image'
NETWORK_LABEL = 'agora.network'
CGROUP = Path('/sys/fs/cgroup/agora-containers')
ENGINE_GROUP = CGROUP / 'engine'
# Build steps run in this leaf: a cgroup with enabled controllers cannot hold processes.
BUILD_GROUP = CGROUP / 'build'
WORK = Path('/var/lib/agora-containers')
MODULE = Path('/runtime-modules/overlay.ko')
USERNS = 'auto:size=65536'
MAX_LINE = 200000
MAX_OUTPUT = 65536
MAX_JOB_LOG = 4096
MAX_DOCKERFILE = 65536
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
OPERATIONS = {'status', 'image_prepare', 'image_remove', 'start', 'stop', 'remove', 'logs', 'exec', 'network_apply', 'network_status'}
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


def dockerfile_reference(dockerfile):
    """Built images are content addressed: an edited Dockerfile is a new image."""
    return f'{DOCKERFILE_REPOSITORY}:{hashlib.sha256(dockerfile.encode()).hexdigest()[:40]}'


def image_spec(raw):
    if not isinstance(raw, dict) or set(raw) - {'source', 'reference', 'dockerfile'}:
        raise ValueError('이미지 설정을 확인하세요.')
    source = raw.get('source')
    if source == 'registry':
        if 'dockerfile' in raw:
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
        return {'source': source, 'reference': dockerfile_reference(dockerfile), 'dockerfile': dockerfile}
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


def _failure(result, fallback):
    message = (result.stderr or result.stdout or '').strip().splitlines()
    return (message[-1] if message else fallback)[:600]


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
        self.engine = engine
        self.fabric = network or fabric.Fabric()
        self.limits = limits or _resource_limits()
        self.lock = threading.RLock()
        self.jobs = {}
        self.image_locks = {}
        self.slots = threading.BoundedSemaphore(CONCURRENT_JOBS)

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
        process = subprocess.Popen(self._command(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL)
        job.process = process
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                if job.cancelled or time.monotonic() > deadline:
                    process.kill()
                    process.wait()
                    if job.cancelled:
                        raise JobFailed('취소되었습니다.')
                    raise JobFailed('시간 제한을 초과했습니다.')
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
                with self.slots:
                    if not job.cancelled:
                        work(job)
                job.set('cancelled' if job.cancelled else 'done')
            except JobFailed as error:
                job.error = str(error)[:600]
                job.set('cancelled' if job.cancelled else 'error')
            except EngineMissing:
                job.error = '이 VM에는 컨테이너 엔진이 없습니다. 운영자가 게스트 이미지를 업그레이드해야 합니다.'
                job.set('error')
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                job.error = f'{type(error).__name__}: {error}'[:600]
                job.set('error')
            finally:
                job.finished = time.time()
        threading.Thread(target=body, daemon=True).start()
        return job

    def _cancel(self, kind, key):
        job = self._job(kind, key)
        if job and job.active:
            job.cancelled = True
            process = job.process
            if process and process.poll() is None:
                process.kill()

    def _image_lock(self, reference):
        with self.lock:
            return self.image_locks.setdefault(reference, threading.Lock())

    def ensure_image(self, job, spec):
        reference = spec['reference']
        with self._image_lock(reference):
            if self.image(reference):
                return
            if spec['source'] == 'dockerfile':
                job.set('building')
                # Layers committed inside a user namespace cannot be stacked under another
                # namespace at run time; one squashed layer can, and RUN never is VM root.
                context = Path(tempfile.mkdtemp(prefix='build-', dir=WORK if WORK.is_dir() else None))
                try:
                    (context / 'Dockerfile').write_text(spec['dockerfile'])
                    memory = int(self.limits['workerMemoryMiB'])
                    code = self.stream(job, ['build', '--network=host', f'--userns={USERNS}', '--cgroup-parent=/agora-containers/build',
                                             f'--memory={memory}m', '--squash-all', '--pull=missing', '--force-rm',
                                             '-t', reference, '-f', str(context / 'Dockerfile'), str(context)], BUILD_TIMEOUT)
                finally:
                    shutil.rmtree(context, ignore_errors=True)
                if code:
                    raise JobFailed('이미지 빌드에 실패했습니다. ' + job.log.strip().splitlines()[-1][:400] if job.log.strip() else '이미지 빌드에 실패했습니다.')
            else:
                if reference.startswith('localhost/'):
                    raise JobFailed('이 VM에 없는 로컬 이미지입니다.')
                job.set('pulling')
                code = self.stream(job, ['pull', reference], PULL_TIMEOUT)
                if code:
                    raise JobFailed('이미지를 내려받지 못했습니다. ' + job.log.strip().splitlines()[-1][:400] if job.log.strip() else '이미지를 내려받지 못했습니다.')

    def create_args(self, identifier, reference, config, command, env, network='host'):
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
        args.append(reference)
        if command:
            args += ['/bin/sh', '-c', command]
        return args

    def start_container(self, job, identifier, spec, command, env, topology=None, basis=None):
        self.ensure_image(job, spec)
        if job.cancelled:
            return
        job.set('starting')
        if topology is not None:
            self.fabric.apply(topology, basis)
        network = 'isolated' if self.fabric.attached(identifier) else 'host'
        if network == 'isolated' and not Path(self.fabric.netns_path(identifier)).exists():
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
                raise JobFailed('이전 컨테이너를 정리하지 못했습니다. ' + _failure(removed, ''))
            current = None
        if current is None:
            created = self.run(*self.create_args(identifier, reference, config, command, env, network), timeout=120)
            if created.returncode:
                raise JobFailed('컨테이너를 만들지 못했습니다. ' + _failure(created, ''))
        elif current['status'] == 'running':
            return
        if job.cancelled:
            return
        started = self.run('start', name, timeout=120)
        if started.returncode:
            raise JobFailed('컨테이너를 시작하지 못했습니다. ' + _failure(started, ''))
        # `podman ps` may still list the container as created just after start returns.
        for _ in range(40):
            listed = self.run('ps', '-a', '--format', '{{.State}}', '--filter', f'name=^{name}$', timeout=10)
            if listed.returncode or listed.stdout.strip().lower() != 'created':
                break
            time.sleep(.25)

    # --- operations -------------------------------------------------------
    def handle(self, request):
        if not isinstance(request, dict) or request.get('operation') not in OPERATIONS:
            raise ValueError('지원하지 않는 컨테이너 요청입니다.')
        operation = request['operation']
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
        canonical = {value: normalize_reference(value) for value in references}
        known = self.containers() if identifiers else {}
        present = self.images() if canonical else {}
        containers = {}
        for identifier in identifiers:
            state = dict(known.get(identifier) or {'status': 'missing'})
            state.pop('config', None)
            job = self._job('container', identifier)
            if job:
                state['job'] = job.view()
            containers[identifier] = state
        images = {}
        for original, reference in canonical.items():
            found = present.get(reference)
            state = {'status': 'ready', 'reference': reference, **found} if found else {'status': 'missing', 'reference': reference}
            job = self._job('image', reference)
            if job:
                state['job'] = job.view()
            images[original] = state
        result = {'containers': containers, 'images': images, 'engine': True}
        if request.get('network'):
            result['network'] = self.fabric.summary()
        return result

    def op_image_prepare(self, request):
        spec = image_spec(request.get('image'))
        found = self.image(spec['reference'])
        if found:
            return {'status': 'ready', 'reference': spec['reference'], 'id': found.get('Id', ''), 'size': found.get('Size', 0)}
        job = self._launch('image', spec['reference'], lambda job: self.ensure_image(job, spec))
        return {'status': 'missing', 'reference': spec['reference'], 'job': job.view()}

    def op_image_remove(self, request):
        spec = image_spec(request.get('image'))
        self._cancel('image', spec['reference'])
        if not self.image(spec['reference']):
            return {'removed': True, 'reference': spec['reference']}
        result = self.run('rmi', spec['reference'], timeout=120)
        if result.returncode:
            text = (result.stderr or '') + (result.stdout or '')
            if 'in use' in text or 'used by' in text or 'container' in text.lower():
                raise ValueError('이 이미지를 사용하는 컨테이너가 있습니다. 컨테이너를 먼저 삭제하세요.')
            raise OSError(_failure(result, 'image remove failed'))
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
        job = self._launch('container', identifier, lambda job: self.start_container(job, identifier, spec, command, env, topology, basis))
        return {'container': identifier, 'reference': spec['reference'], 'job': job.view()}

    def op_stop(self, request):
        identifier = object_id(request.get('container'))
        self._cancel('container', identifier)
        if identifier not in self.containers():
            return {'stopped': True}
        result = self.run('stop', '-t', '5', container_name(identifier), timeout=30)
        if result.returncode:
            raise OSError(_failure(result, 'stop failed'))
        return {'stopped': True}

    def op_remove(self, request):
        identifier = object_id(request.get('container'))
        self._cancel('container', identifier)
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
                subprocess.run(['insmod', str(MODULE)], check=False, capture_output=True)
        except OSError:
            pass
        # The VM disk keeps /run across idle stops; stale engine state would
        # report containers of the previous boot as still running.
        for path in ('/run/containers', '/run/libpod', '/run/crun'):
            shutil.rmtree(path, ignore_errors=True)
        WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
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
            return {'error': 'CONTAINER_UNAVAILABLE', 'message': f'{type(error).__name__}: {error}'[:400]}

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

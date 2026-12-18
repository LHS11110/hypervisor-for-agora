"""Per-VM Docker PaaS. Only the guest agent can reach the daemon.
Each replica gets a private loopback namespace. A VM-local TCP listener
round-robins connections without forwarding any guest or host network.
"""
import contextlib
import hashlib
import http.client
import itertools
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import socket
import subprocess
import threading
import time

READ = {'paas_status', 'paas_logs', 'paas_get'}
OPS = READ | {'paas_deploy', 'paas_scale', 'paas_restart', 'paas_delete'}
SOCKET = '/run/agora-docker/engine.sock'
WORK = Path('/var/lib/agora-containers/paas')


def docker(*args, timeout=20):
    result = subprocess.run(['docker', '--host=unix://' + SOCKET, *args], capture_output=True,
                            timeout=timeout, text=True, errors='replace')
    if result.returncode:
        raise ValueError(result.stderr.strip()[-500:] or 'Docker 작업 실패')
    return result.stdout


def validate(spec, normalize):
    if not isinstance(spec, dict) or set(spec) != {'image', 'port', 'route', 'instances', 'memory', 'env'}:
        raise ValueError('앱 설정을 확인하세요.')
    normalize(spec['image'])
    for key, low, high in [('port', 1, 65535), ('route', 1024, 65535), ('instances', 0, 12), ('memory', 32, 2048)]:
        if type(spec[key]) is not int or not low <= spec[key] <= high:
            raise ValueError('잘못된 설정: ' + key)
    if not isinstance(spec['env'], str) or len(spec['env']) > 8192:
        raise ValueError('환경 변수 크기를 확인하세요.')
    env = {'PORT': str(spec['port'])}
    for line in spec['env'].splitlines():
        if not line:
            continue
        key, sep, value = line.partition('=')
        if not sep or not re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,63}', key) or key in env or '\0' in value:
            raise ValueError('KEY=value 형식을 사용하세요. PORT와 중복 키는 사용할 수 없습니다.')
        env[key] = value
    return env


def connect(namespace, port):
    # Only this worker changes network namespace. The connected socket keeps it.
    if not re.fullmatch(r'/var/run/docker/netns/[a-zA-Z0-9_-]+|/run/docker/netns/[a-zA-Z0-9_-]+', namespace):
        raise OSError('잘못된 Docker 네트워크')
    with open('/proc/thread-self/ns/net', 'rb') as original, open(namespace, 'rb') as target:
        os.setns(target.fileno(), 0)
        try:
            return socket.create_connection(('127.0.0.1', port), timeout=2)
        finally:
            os.setns(original.fileno(), 0)


class Route:
    def __init__(self, port):
        self.listener = socket.create_server(('127.0.0.1', port))
        self.listener.settimeout(1)
        self.backends = ()
        self.turn = itertools.count()
        self.slots = threading.BoundedSemaphore(32)
        threading.Thread(target=self.accept, daemon=True).start()

    def upstream(self):
        targets = self.backends
        start = next(self.turn)
        for offset in range(len(targets)):
            try:
                return connect(*targets[(start + offset) % len(targets)])
            except OSError:
                continue
        raise OSError('준비된 인스턴스가 없습니다.')

    def accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.slots.acquire(False):
                client.close()
                continue
            threading.Thread(target=self.forward, args=(client,), daemon=True).start()

    def forward(self, client):
        try:
            with client, self.upstream() as server:
                client.settimeout(15)
                server.settimeout(15)
                peers = {client: server, server: client}
                while peers:
                    ready, _, _ = select.select(list(peers), [], [], 60)
                    if not ready:
                        break
                    for source in ready:
                        data = source.recv(65536)
                        if data:
                            peers[source].sendall(data)
                        else:
                            peers.pop(source).shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            self.slots.release()


class Platform:
    def __init__(self, normalize):
        self.normalize = normalize
        self.routes = {}
        self.failure = {}
        self.pending_deletes = set()
        self.owners = {}
        self.busy = None
        self.lock = threading.Lock()
        self.daemon = None

    def engine(self):
        if self.daemon and self.daemon.poll() is None:
            return
        if not shutil.which('dockerd'):
            raise ValueError('Docker Engine이 포함된 VM 이미지로 업그레이드하세요.')
        WORK.mkdir(mode=0o700, exist_ok=True)
        Path(SOCKET).parent.mkdir(mode=0o700, exist_ok=True)
        with open(WORK / 'daemon.log', 'w') as log:
            self.daemon = subprocess.Popen([
                'dockerd', '--host=unix://' + SOCKET, '--group=root', '--bridge=none',
                '--iptables=false', '--ip6tables=false', '--ip-forward=false', '--ip-masq=false',
                '--storage-driver=overlay2', '--userns-remap=agoradocker', '--exec-opt=native.cgroupdriver=cgroupfs',
                '--cgroup-parent=/agora-containers', '--log-level=error',
            ], stdout=log, stderr=subprocess.STDOUT)
        for _ in range(100):
            if self.daemon.poll() is not None:
                break
            if Path(SOCKET).exists():
                try:
                    docker('version', '--format={{.Server.Version}}', timeout=3)
                    return
                except ValueError:
                    pass
            time.sleep(.1)
        raise ValueError('VM Docker 시작 실패: ' + (WORK / 'daemon.log').read_text()[-300:])

    @staticmethod
    def read(key):
        path = WORK / key
        return json.loads(path.read_text()) if path.exists() else None

    def activity(self):
        if self.busy:
            return 1
        if not self.daemon or self.daemon.poll() is not None:
            return 0
        return len(docker('ps', '--filter=label=agora.paas', '-q', timeout=4).splitlines())

    def prune(self, ids):
        # Spring has verified that these objects really left the canvas.
        with self.lock:
            for identifier in ids:
                key = hashlib.sha256(identifier.encode()).hexdigest()[:24]
                if self.busy == key or self.read(key):
                    self.pending_deletes.add(key)
            if not self.busy:
                self.next_delete()

    def next_delete(self):
        if self.pending_deletes:
            self.busy = self.pending_deletes.pop()
            threading.Thread(target=self.apply, args=(self.busy, None, 'paas_delete'), daemon=True).start()

    def handle(self, request):
        op = request['operation']
        key = hashlib.sha256(request['container'].encode()).hexdigest()[:24]
        state = self.read(key)
        if op == 'paas_status':
            if self.busy == key:
                return {'busy': True}
            result = {'busy': False, 'failure': self.failure.get(key, '')}
            if state:
                rows = []
                if self.daemon and self.daemon.poll() is None and state['names']:
                    rows = docker('inspect', '-f', '{{.State.Status}}', *state['names']).splitlines()
                processes = [{'Name': n, 'State': s} for n, s in zip(state['names'], rows)]
                result['app'] = {**state['spec'], 'processes': processes, 'routed': key in self.routes}
            return result
        if op == 'paas_get':
            route = self.routes.get(key)
            if not route:
                raise ValueError('먼저 앱을 시작하세요.')
            # Never request an arbitrary guest URL, follow redirects or render HTML in the editor.
            with route.upstream() as stream:
                stream.sendall(b'GET / HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n')
                try:
                    with http.client.HTTPResponse(stream) as response:
                        response.begin()
                        return {'output': f'HTTP {response.status}\n' + response.read(32768).decode(errors='replace')}
                except http.client.HTTPException as exc:
                    raise ValueError('올바른 HTTP 응답이 아닙니다.') from exc
        if op == 'paas_logs':
            if not state or not self.daemon:
                return {'output': ''}
            lines = []
            for name in state['names']:
                result = subprocess.run(['docker', '--host=unix://' + SOCKET, 'logs', '--tail=60', name],
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=2)
                lines.append(name + '\n' + result.stdout[-4096:].decode(errors='replace'))
            return {'output': '\n'.join(lines)}
        if op == 'paas_deploy':
            spec = request.get('spec', {})
        elif op == 'paas_delete':
            spec = None
        elif state:
            spec = dict(state['spec'])
            if op == 'paas_scale':
                spec['instances'] = request.get('spec', {}).get('instances')
        else:
            raise ValueError('먼저 앱을 배포하세요.')
        if op != 'paas_delete':
            validate(spec, self.normalize)
        with self.lock:
            if self.busy or state != self.read(key):
                raise ValueError('다른 VM 배포 작업이 진행 중입니다.')
            self.busy = key
            self.owners[key] = request['container']
            self.failure.pop(key, None)
        threading.Thread(target=self.apply, args=(key, spec, op), daemon=True).start()
        return {'busy': True}

    def apply(self, key, spec, op):
        new, route = [], None
        previous = self.routes.get(key)
        try:
            self.engine()
            old = self.read(key)
            names = old['names'] if old else []
            keep = []
            if spec is not None:
                if spec['instances'] and not previous and len(self.routes) >= 32:
                    raise ValueError('VM 하나에 앱을 최대 32개까지 실행할 수 있습니다.')
                env = validate(spec, self.normalize)
                image = self.normalize(spec['image'])
                if spec['instances']:
                    route = previous if previous and old['spec']['route'] == spec['route'] else Route(spec['route'])
                    if op == 'paas_scale' and previous:
                        keep = names[:spec['instances']]
                for _ in range(spec['instances'] - len(keep)):
                    name = 'paas-' + key + '-' + secrets.token_hex(4)
                    new.append(name)
                    docker('run', '--detach', '--name', name, '--label=agora.paas=' + key, '--network=none', '--security-opt=no-new-privileges',
                           '--pids-limit=128', '--cpus=1', '--memory=%sm' % spec['memory'],
                           '--log-opt=max-size=1m', '--log-opt=max-file=2',
                           *[arg for k, v in env.items() for arg in ('-e', k + '=' + v)], image, timeout=900)
                active = keep + new
                targets = []
                if active:
                    namespaces = docker('inspect', '-f', '{{.NetworkSettings.SandboxKey}}', *active).splitlines()
                    if len(namespaces) != len(active):
                        raise ValueError('인스턴스 네트워크를 준비하지 못했습니다.')
                    for namespace in namespaces:
                        target = (namespace, spec['port'])
                        for retry in range(40):
                            try:
                                connect(*target).close()
                                break
                            except OSError:
                                if retry == 39:
                                    raise ValueError('앱 포트가 열리지 않아 배포를 취소했습니다.')
                                time.sleep(.25)
                        targets.append(target)
                temp = WORK / (key + '.tmp')
                temp.write_text(json.dumps({'spec': spec, 'names': active}))
                temp.replace(WORK / key)
                if route:
                    route.backends = tuple(targets)
                    self.routes[key] = route
            else:
                if names:
                    docker('rm', '-fv', *names)
                    names = []
                (WORK / key).unlink(missing_ok=True)
            new = []
            if previous and route is not previous:
                previous.listener.close()
            if not route:
                self.routes.pop(key, None)
            stale = [n for n in names if n not in keep]
            if stale:
                docker('rm', '-fv', *stale)
        except Exception as error:
            self.failure[key] = str(error)[:600]
            if route and self.routes.get(key) is not route:
                route.listener.close()
        finally:
            if new:
                with contextlib.suppress(Exception):
                    docker('rm', '-fv', *new)
            with self.lock:
                if not (WORK / key).exists():
                    self.owners.pop(key, None)
                self.busy = None
                self.next_delete()

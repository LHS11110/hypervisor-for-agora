#!/usr/bin/env python3
"""Root-owned local VM manager; only the backend may access its Unix socket."""
import json
import importlib.util
import os
import pwd
import re
import shutil
import socket
import socketserver
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

_spec=importlib.util.spec_from_file_location('runtime_options',Path(__file__).with_name('runtime_options.py'))
options=importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(options)
_h264_path = Path(__file__).with_name('desktop_h264.py')
desktop_h264 = None
if _h264_path.is_file():
    _h264_spec = importlib.util.spec_from_file_location('desktop_h264', _h264_path)
    desktop_h264 = importlib.util.module_from_spec(_h264_spec)
    _h264_spec.loader.exec_module(desktop_h264)

STATE = Path('/var/lib/agora-runtime')
CANVASES = STATE / 'canvases'
SOCKET = Path('/run/agora-runtime/manager.sock')
MAX_REQUEST = 800000
MAX_RESPONSE = 400000
MAX_ACTIVE = 4
MAX_VM_MEMORY_MIB = 8192
MAX_VM_CPUS = 8
MAX_DISKS = 32
DISK_RESERVE = 8 * 1024**3
IDLE_SECONDS = 30 * 60
# How often a VM is asked whether containers run in it, and how many missed answers in a row
# still count as the last one (a busy guest can be slow to answer).
CONTAINER_CHECK_SECONDS = 120
CONTAINER_CHECK_MISSES = 5
GPU_WORKER_SOCKET = Path('/run/agora-gpu/worker.sock')
guard = threading.Lock()
locks = {}
last_used = {}
ide_leases = {}
container_use = {}
qemu_cids = {}
slots = threading.BoundedSemaphore(16)
terminal_slots = threading.BoundedSemaphore(32)
desktop_slots = threading.BoundedSemaphore(24)
request_slot = threading.local()


class Unavailable(Exception):
    pass


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, timeout=30)


def qemu_installed():
    return bool(shutil.which('qemu-system-x86_64'))


def gpu_render_device():
    return '/dev/dri/renderD128' if Path('/dev/dri/renderD128').exists() else ''


def vm_unit(canvas_id, backend=None):
    chosen = backend if backend is not None else settings(canvas_id)['vmBackend']
    return f'agora-qemu-runtime@{canvas_id}.service' if chosen == 'qemu' else f'agora-runtime@{canvas_id}.service'


def any_running_unit(canvas_id):
    for prefix in ('agora-qemu-runtime@', 'agora-runtime@'):
        unit = f'{prefix}{canvas_id}.service'
        if running(unit):
            return unit
    return None


def allocate_qemu_cid(canvas_id):
    existing = qemu_cids.get(canvas_id)
    if existing:
        return existing
    used = set(qemu_cids.values())
    for cid in range(100, 65000):
        if cid not in used:
            qemu_cids[canvas_id] = cid
            return cid
    raise Unavailable('QEMU VSOCK CID capacity reached')


def guest_target(canvas_id):
    if settings(canvas_id)['vmBackend'] == 'qemu':
        env_path = STATE / 'launch' / f'{canvas_id}.env'
        cid = qemu_cids.get(canvas_id)
        if not cid and env_path.exists():
            for line in env_path.read_text().splitlines():
                if line.startswith('AGORA_QEMU_CID='):
                    value = line.split('=', 1)[1].strip()
                    if value.isdecimal():
                        cid = int(value)
                        qemu_cids[canvas_id] = cid
                        break
        return ('vsock', cid or allocate_qemu_cid(canvas_id))
    return CANVASES / str(canvas_id) / 'vsock'


def open_guest_stream(target, port, timeout=12):
    if isinstance(target, tuple) and target[0] == 'vsock':
        guest = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        guest.settimeout(timeout)
        guest.connect((target[1], port))
        return guest
    guest = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    guest.settimeout(timeout)
    try:
        guest.connect(str(target))
        guest.sendall(f'CONNECT {port}\n'.encode())
        buf = bytearray()
        while b'\n' not in buf:
            if len(buf) > 1024:
                raise OSError('Guest handshake too large')
            chunk = guest.recv(256)
            if not chunk:
                raise OSError('Guest not ready')
            buf.extend(chunk)
        ok_line, _, _ = bytes(buf).partition(b'\n')
        if not ok_line.startswith(b'OK '):
            raise OSError('Guest not ready')
        return guest
    except Exception:
        guest.close()
        raise


def active_units():
    units = []
    for pattern in ('agora-runtime@*.service', 'agora-qemu-runtime@*.service'):
        result = command('systemctl', 'list-units', '--type=service', '--state=active',
                         '--plain', '--no-legend', pattern)
        units.extend(line.split()[0] for line in result.stdout.decode().splitlines() if line.split())
    return units


def running(unit):
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit], timeout=5).returncode == 0


def resource_capacity(canvas_id, template):
    used_memory=used_cpus=0
    for unit in active_units():
        other=int(unit.split('@',1)[1].split('.',1)[0])
        if other==canvas_id: continue
        current=options.resource_template(settings(other)['resourceTemplate'])
        used_memory+=current['memoryMiB'];used_cpus+=current['vcpus']
    if used_memory+template['memoryMiB']>MAX_VM_MEMORY_MIB or used_cpus+template['vcpus']>MAX_VM_CPUS:
        raise Unavailable('Runtime resource template capacity reached')
    available=int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:')))//1024
    if available<template['memoryMiB']+512+2048:
        raise Unavailable('Insufficient available host memory')


def configure_launch(canvas_id, key, backend='cloud-hypervisor'):
    template=options.resource_template(key)
    directory=STATE/'launch';directory.mkdir(mode=0o700,exist_ok=True)
    path=directory/f'{canvas_id}.env'
    temporary=directory/f'{canvas_id}.next'
    cid = allocate_qemu_cid(canvas_id) if backend == 'qemu' else 3
    temporary.write_text(
        f"AGORA_VM_CPUS=boot={template['vcpus']}\n"
        f"AGORA_VM_MEMORY=size={template['memoryMiB']}M\n"
        f"AGORA_VM_TEMPLATE={key}\n"
        f"AGORA_QEMU_CPUS={template['vcpus']}\n"
        f"AGORA_QEMU_MEMORY={template['memoryMiB']}\n"
        f"AGORA_QEMU_CID={cid}\n"
    )
    temporary.chmod(0o600);temporary.replace(path)
    unit = vm_unit(canvas_id, backend)
    extra_mem = 1024 if backend == 'qemu' else 512
    command('systemctl','set-property','--runtime',unit,
            f"MemoryMax={template['memoryMiB']+extra_mem}M",f"CPUQuota={template['vcpus']*100}%")


def save_settings(canvas_id,current):
    directory=STATE/'settings';directory.mkdir(mode=0o700,exist_ok=True)
    temporary=directory/f'{canvas_id}.next'
    temporary.write_text(json.dumps({key:current[key] for key in ('revision','languages','resourceTemplate','diskGiB','lifetime','vmBackend')}))
    temporary.chmod(0o600)
    with temporary.open('r+b') as stream: os.fsync(stream.fileno())
    temporary.replace(directory/f'{canvas_id}.json')
    fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def disk_capacity(size):
    # Growth builds a complete replacement; reserve the full target, not just its delta.
    if shutil.disk_usage(CANVASES).free < size + DISK_RESERVE:
        raise ValueError('디스크를 확장할 서버 여유 공간이 부족합니다. 기존 디스크는 유지됩니다.')


def replace_disk(source, target, size):
    temporary=target.with_name('guest.growing')
    temporary.unlink(missing_ok=True)
    disk_capacity(size)
    try:
        command('cp','--reflink=auto','--sparse=always',str(source),str(temporary))
        with temporary.open('r+b') as stream:
            os.posix_fallocate(stream.fileno(),0,size)
        checked=subprocess.run(['e2fsck','-pf',str(temporary)],capture_output=True,timeout=30)
        if checked.returncode not in (0,1): raise Unavailable('Guest filesystem check failed')
        command('resize2fs',str(temporary))
        account=pwd.getpwnam('agora-vmm')
        os.chown(temporary,account.pw_uid,account.pw_gid);temporary.chmod(0o600)
        with temporary.open('r+b') as stream: os.fsync(stream.fileno())
        temporary.replace(target)
        descriptor=os.open(target.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


AGENT_SOURCE = Path('/usr/local/lib/agora-hypervisor/guest')

def agent_version():
    import hashlib
    files=[AGENT_SOURCE/name for name in ('runner.py','terminal.py','desktop.py','accounts.py','notebook.py','notebook_worker.py','proof_notebook.py','package_manager.py','workspace.py','workspace-crdt.cjs','containers.py','paas.py','fabric.py','metrics.py','artifact_worker.py','lean_worker.py','python_worker.py','javascript_worker.cjs','program_worker.py','runtime_options.py')]
    if not all(path.is_file() for path in files):return None
    return hashlib.sha256(b''.join(path.read_bytes() for path in files)).hexdigest()

def refresh_agent(directory):
    version=agent_version();marker=directory/'agent-version'
    if not version or (marker.exists() and marker.read_text()==version):return
    command('systemctl','start',f'agora-runtime-agent@{int(directory.name)}.service')
    if not marker.exists() or marker.read_text()!=version:raise Unavailable('Guest agent update failed')

def prepare(canvas_id):
    directory = CANVASES / str(canvas_id)
    current = settings(canvas_id)
    backend = current['vmBackend']
    if backend == 'qemu' and not qemu_installed():
        raise Unavailable('호스트에 qemu-system-x86_64가 설치되어 있지 않습니다.')
    unit = vm_unit(canvas_id, backend)
    with guard:
        if not (directory/'guest.raw').exists():
            if not directory.exists() and len(list(CANVASES.iterdir())) >= MAX_DISKS:
                raise Unavailable('Runtime storage limit reached')
            (directory/'guest.growing').unlink(missing_ok=True)
            size=current['diskGiB']*1024**3
            disk_capacity(size)
            directory.mkdir(mode=0o700,exist_ok=True)
            try:
                replace_disk(STATE/'base.raw',directory/'guest.raw',size)
                account=pwd.getpwnam('agora-vmm')
                os.chown(directory,account.pw_uid,account.pw_gid)
            except Exception:
                (directory/'guest.raw').unlink(missing_ok=True)
                try:directory.rmdir()
                except OSError:pass
                raise
        other_unit = any_running_unit(canvas_id)
        if other_unit and other_unit != unit:
            command('systemctl', 'stop', other_unit)
        if not running(unit):
            refresh_agent(directory)
            (directory/'guest.growing').unlink(missing_ok=True)
            if len(active_units()) >= MAX_ACTIVE:
                raise Unavailable('Runtime capacity reached')
            key=current['resourceTemplate']
            resource_capacity(canvas_id,options.resource_template(key))
            configure_launch(canvas_id,key,backend)
            for name in ('vsock', 'api.sock', 'api.sock.lock'):
                (directory / name).unlink(missing_ok=True)
            command('systemctl', 'start', unit)
        last_used[canvas_id] = time.monotonic()
    return guest_target(canvas_id)


def exchange(path, request, response_timeout=23, on_output=None, port=5000, ready_timeout=25):
    deadline = time.monotonic() + ready_timeout
    while True:
        sent = False
        conn = None
        try:
            conn = open_guest_stream(path, port, timeout=response_timeout)
            sent = True
            with conn.makefile('rb') as reader:
                conn.sendall(json.dumps(request, ensure_ascii=True).encode() + b'\n')
                output_bytes = 0
                while True:
                    response = reader.readline(MAX_RESPONSE + 1)
                    if not response.endswith(b'\n') or len(response) > MAX_RESPONSE:
                        raise Unavailable('Invalid guest response')
                    frame = json.loads(response)
                    if request.get('stream') is True and isinstance(frame,dict) and frame.get('type') == 'output':
                        text = frame.get('output')
                        if not isinstance(text, str): raise Unavailable('Invalid output frame')
                        output_bytes += len(text.encode())
                        if output_bytes > 65536 * 3: raise Unavailable('Output stream too large')
                        if on_output is not None: on_output(text)
                    else:
                        return frame
        except (ConnectionRefusedError, FileNotFoundError, OSError) as error:
            if sent:
                raise Unavailable('Guest connection lost during execution') from error
            if time.monotonic() >= deadline:
                raise Unavailable('Guest did not become ready') from error
            time.sleep(.2)
        finally:
            if conn is not None:
                conn.close()


def gpu_request(canvas_id, payload):
    if not isinstance(payload, dict) or payload.get('operation', 'status') not in ('status', 'cuda_check', 'python_cuda', 'jobs'):
        raise ValueError('Invalid GPU request')
    if not GPU_WORKER_SOCKET.exists():
        return {
            'ok': False,
            'workerOnline': False,
            'error': 'GPU_WORKER_OFFLINE',
            'message': '호스트 GPU 워커(agora-gpu-worker.service)가 실행 중이지 않습니다.',
        }
    req = {**payload, 'canvasId': canvas_id}
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(70)
    try:
        sock.connect(str(GPU_WORKER_SOCKET))
        sock.sendall((json.dumps(req, ensure_ascii=True) + '\n').encode())
        with sock.makefile('rb') as reader:
            raw = reader.readline(MAX_RESPONSE + 1)
        if not raw.endswith(b'\n') or len(raw) > MAX_RESPONSE:
            return {'ok': False, 'error': 'GPU_WORKER_ERROR', 'message': 'Invalid GPU worker response'}
        return json.loads(raw)
    except OSError:
        return {
            'ok': False,
            'workerOnline': False,
            'error': 'GPU_WORKER_OFFLINE',
            'message': '호스트 GPU 워커에 연결할 수 없습니다.',
        }
    finally:
        sock.close()


def settings(canvas_id):
    path=STATE/'settings'/f'{canvas_id}.json'
    stored=json.loads(path.read_text()) if path.exists() else {'revision':0,'languages':{}}
    languages={language:options.normalize(language,stored['languages'].get(language)) for language in options.CATALOG}
    key=stored.get('resourceTemplate',options.DEFAULT_RESOURCE_TEMPLATE)
    options.resource_template(key)
    backend=options.vm_backend(stored.get('vmBackend',options.DEFAULT_VM_BACKEND))
    base=STATE/'base.raw'
    minimum=base.stat().st_size//1024**3 if base.is_file() else options.DEFAULT_DISK_GIB
    return {'revision':stored['revision'],'languages':languages,'catalog':options.catalogue(),
            'resourceTemplate':key,'resourceTemplates':options.RESOURCE_TEMPLATES,
            'vmBackend':backend,'vmBackends':options.VM_BACKENDS,
            'qemuInstalled':qemu_installed(),'gpuRenderDevice':gpu_render_device(),
            'gpuWorkerOnline':GPU_WORKER_SOCKET.exists(),
            'diskGiB':max(minimum,options.disk_size(stored.get('diskGiB',options.DEFAULT_DISK_GIB)),
                          ((CANVASES/str(canvas_id)/'guest.raw').stat().st_size//1024**3 if (CANVASES/str(canvas_id)/'guest.raw').exists() else 0)),
            'diskSizesGiB':[size for size in options.DISK_SIZES_GIB if size>=minimum],
            'lifetime':options.stored_lifetime(stored.get('lifetime')),'idleMinuteChoices':options.IDLE_MINUTES}


def fsync_directory(path):
    if not path.exists(): return
    descriptor=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)


def lifetime(canvas_id):
    try:return settings(canvas_id)['lifetime']
    except (OSError,ValueError,KeyError):return dict(options.DEFAULT_LIFETIME)


def stops_at(canvas_id, policy, now):
    """When (monotonic) an unused VM may be stopped. Call with `guard` held."""
    if policy['mode']=='always':return float('inf')
    deadline=max(last_used.get(canvas_id,0),ide_leases.get(canvas_id,(0,))[0])+policy['idleMinutes']*60
    if policy['mode']=='until':deadline=max(deadline,now+policy['until']/1000-time.time())
    return deadline


def container_activity(canvas_id):
    """Containers or desktop sessions running in a VM, or None when it does not answer."""
    directory=CANVASES/str(canvas_id)
    try:
        version=agent_version();marker=directory/'agent-version'
        # An agent from before this question existed cannot answer it until its VM restarts.
        if not version or not marker.exists() or marker.read_text()!=version:return 0
        found=exchange(guest_target(canvas_id),{'operation':'activity'},response_timeout=10,port=5004,ready_timeout=3)
    except (OSError,ValueError,Unavailable):return None
    if not isinstance(found,dict) or any(type(found.get(key)) is not int for key in ('running','jobs')):return None
    total = found['running'] + found['jobs']
    if settings(canvas_id)['vmBackend']=='qemu':
        try:
            desk=exchange(guest_target(canvas_id),{'operation':'activity'},response_timeout=5,port=5006,ready_timeout=2)
            if isinstance(desk,dict) and type(desk.get('clients')) is int:
                total += desk['clients']
        except (OSError,ValueError,Unavailable):
            pass
    return total


def count_containers(now):
    """Running containers are use: they restart the idle time of their VM, whoever is watching."""
    with guard:
        due=[canvas for canvas in last_used if now-container_use.get(canvas,(float('-inf'),))[0]>=CONTAINER_CHECK_SECONDS]
    for canvas in due:
        if not lifetime(canvas)['keepContainers']:
            with guard:container_use.pop(canvas,None)
            continue
        _,before,misses=container_use.get(canvas,(now,0,0))
        # Not under `guard`: a guest that hangs must not hold up every other canvas.
        found=container_activity(canvas)
        misses=misses+1 if found is None else 0
        if found is None:found=before if misses<=CONTAINER_CHECK_MISSES else 0
        with guard:
            if canvas not in last_used:continue
            container_use[canvas]=(now,found,misses)
            if found:last_used[canvas]=max(last_used[canvas],now)


def rollback_backups():
    """Upgrade rollback disk folders: legacy STATE/backup-* and STATE/backups/backup-*.

    upgrade-guest writes to STATE/backups, which relocated hosts bind-mount onto the
    VM disk filesystem; deleting a canvas must purge its disk from both locations."""
    return [*STATE.glob('backup-*'),*(STATE/'backups').glob('backup-*')]

def delete_runtime(canvas_id):
    # The backend calls this only for a committed canvas deletion. A durable marker
    # prevents an already-authorized, delayed code request from recreating its VM.
    deleted=STATE/'deleted';deleted.mkdir(mode=0o700,exist_ok=True)
    marker=deleted/str(canvas_id)
    with marker.open('a') as stream:os.fsync(stream.fileno())
    fsync_directory(deleted)
    for unit in (f'agora-runtime@{canvas_id}.service', f'agora-qemu-runtime@{canvas_id}.service'):
        command('systemctl','stop',unit)
    command('systemctl','stop',f'agora-runtime-network@{canvas_id}.service')
    if any_running_unit(canvas_id): raise Unavailable('Runtime did not stop')
    directory=CANVASES/str(canvas_id)
    if directory.exists():shutil.rmtree(directory)
    for folder,suffixes in [('settings',['.json','.next']),('launch',['.env','.next'])]:
        for suffix in suffixes:(STATE/folder/f'{canvas_id}{suffix}').unlink(missing_ok=True)
        fsync_directory(STATE/folder)
    for backup in rollback_backups():
        if backup.is_dir() and not backup.is_symlink():
            (backup/f'{canvas_id}.raw').unlink(missing_ok=True)
            fsync_directory(backup)
    command('systemctl','revert',f'agora-runtime@{canvas_id}.service')
    command('systemctl','revert',f'agora-qemu-runtime@{canvas_id}.service')
    fsync_directory(CANVASES)
    last_used.pop(canvas_id,None)
    ide_leases.pop(canvas_id,None)
    container_use.pop(canvas_id,None)
    qemu_cids.pop(canvas_id,None)
    # Tombstone fences delayed holders of the old lock before it is reclaimed.
    locks.pop(canvas_id,None)
    return {'deleted':True}


def validate_terminal_account(account):
    if account is None:
        return None
    if not isinstance(account, dict):
        raise ValueError('Invalid account configuration')
    allowed = {'username', 'password', 'displayName', 'shell', 'startDir', 'promptMode'}
    if set(account) - allowed:
        raise ValueError('Unsupported terminal account field')
    import re
    cleaned = {}
    if 'username' in account and account['username'] is not None:
        if not isinstance(account['username'], str) or not re.fullmatch(r'[a-z][a-z0-9_-]{1,31}', account['username'].strip().lower()):
            raise ValueError('Invalid Linux username')
        cleaned['username'] = account['username'].strip().lower()
    if 'password' in account and account['password'] not in (None, ''):
        password = account['password']
        if not isinstance(password, str) or len(password) < 4 or len(password) > 128 or any(ch in password for ch in ('\x00', '\r', '\n')):
            raise ValueError('Invalid account password')
        cleaned['password'] = password
    if 'displayName' in account and account['displayName'] is not None:
        if not isinstance(account['displayName'], str) or len(account['displayName']) > 128:
            raise ValueError('Invalid display name')
        cleaned['displayName'] = account['displayName'][:64]
    if 'shell' in account and account['shell'] is not None:
        if account['shell'] not in ('/bin/bash', '/bin/sh'):
            raise ValueError('Unsupported shell')
        cleaned['shell'] = account['shell']
    if 'startDir' in account and account['startDir'] is not None:
        if account['startDir'] not in ('workspace', 'home'):
            raise ValueError('Unsupported start directory')
        cleaned['startDir'] = account['startDir']
    if 'promptMode' in account and account['promptMode'] is not None:
        if account['promptMode'] not in ('username', 'displayName'):
            raise ValueError('Unsupported prompt mode')
        cleaned['promptMode'] = account['promptMode']
    return cleaned


def _validate_terminal_identity(request):
    is_admin = request.get('isAdmin', False)
    nickname = request.get('nickname', '')
    if type(is_admin) is not bool or not isinstance(nickname, str) or len(nickname) > 128:
        raise ValueError('Invalid terminal identity')
    return is_admin, nickname


def _terminal_guest_path(canvas_id, operation, lock, defer_upgrade=False):
    directory = CANVASES / str(canvas_id)
    version = agent_version()
    marker = directory / 'agent-version'
    # account_get runs right before open: an outdated guest agent rejects it,
    # so it must upgrade too or the terminal can never reach open.
    if operation in ('open', 'account_get', 'account_upsert') and not defer_upgrade and version and (not marker.exists() or marker.read_text() != version):
        if not lock.acquire(blocking=False):
            raise Unavailable('A program is running; retry terminal after it completes')
        try:
            if (STATE / 'deleted' / str(canvas_id)).exists():
                raise ValueError('Deleted canvas')
            active = any_running_unit(canvas_id)
            if active:
                command('systemctl', 'stop', active)
            return prepare(canvas_id)
        finally:
            lock.release()
    if any_running_unit(canvas_id):
        return guest_target(canvas_id)
    with lock:
        if (STATE / 'deleted' / str(canvas_id)).exists():
            raise ValueError('Deleted canvas')
        return prepare(canvas_id)


CONTAINER_OPERATIONS={'paas_status','paas_deploy','paas_scale','paas_restart','paas_delete','paas_logs','paas_get','status','image_prepare','image_remove','start','stop','remove','logs','exec','network_apply','network_status','prune'}
# Reading containers of a stopped VM must not boot it: the stop ended them all.
# A drawing edit or a look at a stopped VM never boots it: the next container start applies the network.
CONTAINER_PASSIVE={'paas_status','paas_logs','paas_get','status','logs','stop','network_apply','network_status','prune'}


def _cgroup_values(path):
    """cpu, memory and io counters of a systemd unit's cgroup (cumulative; the browser derives rates)."""
    values={}
    for line in (path/'cpu.stat').read_text().splitlines():
        key,_,value=line.partition(' ')
        if key in ('usage_usec','user_usec','system_usec','nr_periods','nr_throttled','throttled_usec'):values[key]=int(value)
    for name in ('memory.current','memory.peak','memory.max','memory.swap.current','pids.current'):
        try:
            text=(path/name).read_text().strip()
            values[name]=int(text) if text.isdigit() else None
        except OSError:pass
    io={'rbytes':0,'wbytes':0,'rios':0,'wios':0}
    try:
        for line in (path/'io.stat').read_text().splitlines():
            for part in line.split()[1:]:
                key,_,value=part.partition('=')
                if key in io and value.isdigit():io[key]+=int(value)
    except OSError:pass
    values.update(io)
    return values


def _vmm_counters(socket_path):
    """Device counters from Cloud Hypervisor's API: disk and virtio-net bytes and operations."""
    conn=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    conn.settimeout(2)
    try:
        conn.connect(str(socket_path))
        conn.sendall(b'GET /api/v1/vm.counters HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\nConnection: close\r\n\r\n')
        data=bytearray()
        while len(data)<262144:
            part=conn.recv(65536)
            if not part:break
            data.extend(part)
    finally:conn.close()
    head,_,body=bytes(data).partition(b'\r\n\r\n')
    if not head.startswith(b'HTTP/1.1 200'):return {}
    if b'transfer-encoding: chunked' in head.lower():
        decoded=bytearray()
        while body:
            size,_,rest=body.partition(b'\r\n')
            length=int(size.split(b';')[0] or b'0',16)
            if not length:break
            decoded.extend(rest[:length]);body=rest[length+2:]
        body=bytes(decoded)
    counters=json.loads(body or b'{}')
    devices={}
    for name,entry in counters.items() if isinstance(counters,dict) else ():
        if not isinstance(entry,dict):continue
        numbers={key:value for key,value in entry.items() if isinstance(value,int) and key in ('read_bytes','write_bytes','read_ops','write_ops','rx_bytes','tx_bytes','rx_frames','tx_frames')}
        if numbers:devices[str(name)[:64]]=numbers
    return devices


def host_metrics(canvas_id, unit_running):
    """What the host sees of a canvas VM: its limits, disk image and, while it runs, its cgroup and devices."""
    directory=CANVASES/str(canvas_id)
    current=settings(canvas_id)
    template=options.resource_template(current['resourceTemplate'])
    result={'sampledAt':int(time.time()*1000),'template':{'key':current['resourceTemplate'],**{key:template[key] for key in ('label','vcpus','memoryMiB','workerMemoryMiB','pids')}},
            'diskGiB':current['diskGiB']}
    disk=directory/'guest.raw'
    if disk.exists():
        stat=disk.stat();result['image']={'size':stat.st_size,'allocated':stat.st_blocks*512}
    if not unit_running:return result
    unit=vm_unit(canvas_id)
    try:
        shown=subprocess.run(['systemctl','show','-p','ControlGroup','-p','ActiveEnterTimestampMonotonic','--value',unit],capture_output=True,text=True,timeout=5).stdout.split('\n')
        group=Path('/sys/fs/cgroup')/shown[0].strip().lstrip('/')
        if shown[0].strip() and group.is_dir():result['cgroup']=_cgroup_values(group)
        if len(shown)>1 and shown[1].strip().isdigit() and int(shown[1]):
            result['runningSeconds']=round(time.monotonic()-int(shown[1])/1e6)
    except (OSError,subprocess.SubprocessError,ValueError):pass
    if current['vmBackend']=='cloud-hypervisor':
        try:result['devices']=_vmm_counters(directory/'api.sock')
        except (OSError,ValueError):result['devices']={}
    else:
        result['devices']={}
    return result


def metrics_request(canvas_id, payload):
    """Live resource use of a canvas VM. Never boots the VM and never counts as activity."""
    if not isinstance(payload,dict) or set(payload)-{'since','detail'}:raise ValueError('Invalid metrics request')
    since,detail=payload.get('since'),payload.get('detail',True)
    if since is not None and (type(since) is not int or since<0):raise ValueError('Invalid metrics request')
    if type(detail) is not bool:raise ValueError('Invalid metrics request')
    unit_running=bool(any_running_unit(canvas_id))
    result={'vm':'running' if unit_running else 'stopped','host':host_metrics(canvas_id,unit_running)}
    with guard:
        deadline, opened, staged = ide_leases.get(canvas_id, (0, False, False))
        now = time.monotonic()
        policy = lifetime(canvas_id)
        ends = stops_at(canvas_id, policy, now)
        # `remainingSeconds` is None for a VM that is never stopped for being idle.
        result['lifecycle'] = {'idleTimeoutSeconds': policy['idleMinutes'] * 60, 'ideOpen': opened and deadline > now,
            'staged': staged and deadline > now, 'remainingSeconds': 0 if not unit_running else None if ends == float('inf') else max(0, int(ends - now)),
            'policy': policy, 'containers': container_use.get(canvas_id, (0, 0, 0))[1] if unit_running and policy['keepContainers'] else 0}
    if not unit_running:return result
    directory=CANVASES/str(canvas_id)
    version=agent_version();marker=directory/'agent-version'
    if not version or not marker.exists() or marker.read_text()!=version:
        result['guestError']='METRICS_AGENT_UPGRADE_REQUIRED';return result
    request={'operation':'metrics','detail':detail,**({'since':since} if since is not None else {})}
    try:
        guest=exchange(guest_target(canvas_id),request,response_timeout=10,port=5005,ready_timeout=3)
    except Unavailable:
        result['guestError']='METRICS_GUEST_UNAVAILABLE';return result
    if not isinstance(guest,dict) or 'error' in guest:
        result['guestError']=str(guest.get('error') if isinstance(guest,dict) else 'METRICS_GUEST_UNAVAILABLE')[:64]
    else:result['guest']=guest
    return result


def container_request(canvas_id, payload):
    if not isinstance(payload,dict) or payload.get('operation') not in CONTAINER_OPERATIONS or len(json.dumps(payload).encode())>700000:
        raise ValueError('Invalid container request')
    with guard:container_lock=locks.setdefault(canvas_id,threading.Lock())
    directory=CANVASES/str(canvas_id)
    if any_running_unit(canvas_id):
        version=agent_version();marker=directory/'agent-version'
        if not version or not marker.exists() or marker.read_text()!=version:
            return {'error':'CONTAINER_AGENT_UPGRADE_REQUIRED'}
        path=guest_target(canvas_id)
    elif payload['operation'] in CONTAINER_PASSIVE:
        operation=payload['operation']
        if operation=='status':return {'vm':'stopped','containers':{},'images':{},'languages':settings(canvas_id)['languages'],**({'network':{}} if payload.get('network') else {})}
        if operation=='prune':return {'vm':'stopped','stopped':[]}
        if operation=='network_apply':return {'vm':'stopped','applied':False}
        if operation=='network_status':return {'vm':'stopped','object':payload.get('object'),'present':False}
        return {'vm':'stopped','output':'','stopped':True}
    else:
        with container_lock:
            if (STATE/'deleted'/str(canvas_id)).exists():raise ValueError('Deleted canvas')
            path=prepare(canvas_id)
    with guard:
        if (STATE/'deleted'/str(canvas_id)).exists():raise Unavailable('Deleted runtime')
        if payload['operation'] not in CONTAINER_PASSIVE:
            last_used[canvas_id]=time.monotonic()
    result=exchange(path,payload,response_timeout=40,port=5004)
    if isinstance(result,dict) and 'error' not in result:
        result['vm']='running'
        # Code built into an image uses the same engines and options as code run in the VM.
        if payload['operation']=='status':result['languages']=settings(canvas_id)['languages']
    return result


def execute(request, on_output=None):
    if not isinstance(request,dict): raise ValueError('Invalid request')
    canvas_id=request.get('canvasId')
    if type(canvas_id) is not int or not 0<canvas_id<=2147483647: raise ValueError('Invalid canvas')
    stream=request.get('stream',False)
    if type(stream) is not bool: raise ValueError('Invalid stream flag')
    action=request.get('action','execute')
    shapes={'ide_lease':{'canvasId','action','open','staged'},'workspace':{'canvasId','action','request'},'container':{'canvasId','action','request'},'metrics':{'canvasId','action','request'},'desktop':{'canvasId','action','request'},'gpu':{'canvasId','action','request'},'notebook':{'canvasId','action','operation','notebook','code'},'terminal':{'canvasId','action','owner','terminal','operation','data','cols','rows','offset'},'terminal_account':{'canvasId','action','owner','operation'},'build':{'canvasId','action','language','code'},'execute':{'canvasId','language','code'},'reset':{'canvasId','action'},'delete':{'canvasId','action'},'java_dependencies':{'canvasId','action'},
            'resources_set':{'canvasId','action','template','revision'},
            'backend_set':{'canvasId','action','backend','revision'},
            'disk_set':{'canvasId','action','sizeGiB','revision'},
            'lifetime_set':{'canvasId','action','lifetime','revision'},
            'settings_get':{'canvasId','action'},'settings_set':{'canvasId','action','language','config','revision'}}
    optional = {'stdin', 'stream', 'env'} if action == 'execute' else ({'isAdmin', 'nickname', 'account'} if action in ('terminal', 'terminal_account') else set())
    if action not in shapes or set(request) - optional != shapes[action]: raise ValueError('Invalid request')
    if action=='notebook':
        import re
        if request['operation'] not in ('prepare','execute','reset') or not isinstance(request['notebook'],str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}',request['notebook']) or not isinstance(request['code'],str) or len(request['code'].encode())>65536:raise ValueError('Invalid notebook request')
    if action in ('execute','build'):
        if 'stdin' in request and (not isinstance(request['stdin'],str) or len(request['stdin'].encode())>65536): raise ValueError('Invalid stdin')
        variables=options.environment(request.get('env'))
        language,code=request['language'],request['code']
        if language not in options.CATALOG or not isinstance(code,str) or len(code.encode())>65536: raise ValueError('Invalid code')
    elif action=='settings_set':
        language=request['language']
        config=options.normalize(language,request['config'])
        if type(request['revision']) is not int or request['revision']<0: raise ValueError('Invalid revision')
    if action=='backend_set':
        options.vm_backend(request['backend'])
        if type(request['revision']) is not int or request['revision']<0: raise ValueError('Invalid revision')
    if action=='resources_set':
        options.resource_template(request['template'])
        if type(request['revision']) is not int or request['revision']<0: raise ValueError('Invalid revision')
    if action=='disk_set':
        options.disk_size(request['sizeGiB'])
        if type(request['revision']) is not int or request['revision']<0: raise ValueError('Invalid revision')
    if action=='lifetime_set':
        wanted=options.lifetime(request['lifetime'],time.time()*1000)
        if type(request['revision']) is not int or request['revision']<0: raise ValueError('Invalid revision')
    if action!='delete' and (STATE/'deleted'/str(canvas_id)).exists(): raise ValueError('삭제된 캔버스의 실행 환경입니다.')
    if action=='settings_get': return settings(canvas_id)
    if action=='ide_lease':
        if any(type(request[k]) is not bool for k in ('open','staged')) or not (request['open'] or request['staged']):
            raise ValueError('Invalid IDE lease')
        with guard:
            lease_lock = locks.setdefault(canvas_id, threading.Lock())
        with lease_lock:
            if (STATE/'deleted'/str(canvas_id)).exists():
                raise Unavailable('Deleted runtime')
            if not any_running_unit(canvas_id):
                prepare(canvas_id)
            with guard:
                # Cover the broker's 30-second renewal interval, even if the browser is suspended.
                last_used[canvas_id] = max(last_used.get(canvas_id, 0), time.monotonic() + 30)
                ide_leases[canvas_id] = (time.monotonic() + 30, request['open'], request['staged'])
        return {'vm': 'running'}
    if action=='workspace':
        # The guest file service has its own listener, so running kernels do not block editing.
        if not isinstance(request['request'],dict) or len(json.dumps(request['request']).encode())>700000:
            raise ValueError('Invalid workspace request')
        with guard:workspace_lock=locks.setdefault(canvas_id,threading.Lock())
        directory=CANVASES/str(canvas_id)
        if any_running_unit(canvas_id):
            version=agent_version();marker=directory/'agent-version'
            if not version or not marker.exists() or marker.read_text()!=version:
                return {'error':'WORKSPACE_AGENT_UPGRADE_REQUIRED'}
            path=guest_target(canvas_id)
        else:
            with workspace_lock:
                if (STATE/'deleted'/str(canvas_id)).exists():raise ValueError('Deleted canvas')
                path=prepare(canvas_id)
        with guard:last_used[canvas_id]=time.monotonic()
        return exchange(path,request['request'],response_timeout=15,port=5003)
    if action=='gpu':
        return gpu_request(canvas_id, request['request'])
    if action=='desktop':
        payload=request['request']
        if not isinstance(payload,dict) or payload.get('operation') not in ('status','start','stop','launch_app','install_browser','install_desktop','telemetry','focus_window','activity'):
            raise ValueError('Invalid desktop request')
        if settings(canvas_id)['vmBackend']!='qemu':
            return {
                'ok': False,
                'error': 'DESKTOP_REQUIRES_QEMU',
                'message': '원격 데스크톱은 QEMU + virgl 프로파일 VM에서만 사용할 수 있습니다. 실행 환경에서 VM 백엔드를 QEMU로 전환하세요.',
            }
        with guard:desktop_lock=locks.setdefault(canvas_id,threading.Lock())
        path=_terminal_guest_path(canvas_id,payload['operation'],desktop_lock)
        with guard:last_used[canvas_id]=time.monotonic()
        return exchange(path,payload,response_timeout=20,port=5006)
    if action=='metrics':return metrics_request(canvas_id,request['request'])
    if action=='container':
        return container_request(canvas_id,request['request'])
    if action=='terminal_account':
        if type(request['owner']) is not int or request['owner']<=0:
            raise ValueError('Invalid account owner')
        if request['operation'] not in ('get','upsert'):
            raise ValueError('Invalid account operation')
        is_admin, nickname = _validate_terminal_identity(request)
        cleaned_account = validate_terminal_account(request.get('account'))
        if request['operation']=='upsert' and cleaned_account is None:
            raise ValueError('Account configuration required')
        if request['operation']=='get' and not any_running_unit(canvas_id) and not (CANVASES/str(canvas_id)/'guest.raw').exists():
            return {'exists':False,'owner':request['owner'],'isAdmin':is_admin,'displayName':nickname[:64],'shell':'/bin/bash','startDir':'workspace','promptMode':'username','passwordSet':False}
        with guard:terminal_lock=locks.setdefault(canvas_id,threading.Lock())
        payload={'operation':'account_'+request['operation'],'owner':request['owner'],'isAdmin':is_admin,'nickname':nickname}
        if request['operation']=='upsert':
            payload['account']=cleaned_account
        path=_terminal_guest_path(canvas_id,payload['operation'],terminal_lock)
        with guard:
            if canvas_id not in locks or (STATE/'deleted'/str(canvas_id)).exists():raise Unavailable('Deleted runtime')
            last_used[canvas_id]=time.monotonic()
        result=exchange(path,payload,response_timeout=10,port=5001)
        if result.get('error')=='TERMINAL_CONFIG_INVALID':
            raise ValueError(result.get('message','Invalid account configuration'))
        if 'error' in result:
            raise Unavailable(f"Guest terminal {payload['operation']} failed: {result.get('message', result['error'])}")
        return result
    if action=='terminal':
        import re
        if type(request['owner']) is not int or request['owner']<=0 or not isinstance(request['terminal'],str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}',request['terminal']):raise ValueError('Invalid terminal owner or object')
        if request['operation'] not in ('open','poll','input','resize','close') or not isinstance(request['data'],str) or len(request['data'].encode())>8192 or type(request['cols']) is not int or not 2<=request['cols']<=300 or type(request['rows']) is not int or not 2<=request['rows']<=150 or type(request['offset']) is not int or request['offset']<0:raise ValueError('Invalid terminal request')
        is_admin, nickname = _validate_terminal_identity(request)
        cleaned_account = validate_terminal_account(request.get('account'))
        with guard:terminal_lock=locks.setdefault(canvas_id,threading.Lock())
        if request['operation']!='open' and not any_running_unit(canvas_id):return {'expired':True}
        payload={key:request[key] for key in ('operation','data','cols','rows','offset')};payload['session']=str(request['owner'])+':'+request['terminal'];payload['pythonEngine']=settings(canvas_id)['languages']['python']['engine']
        if request['operation']=='open':
            payload['isAdmin']=is_admin
            payload['nickname']=nickname
            if cleaned_account is not None:
                payload['account']=cleaned_account
        path=_terminal_guest_path(canvas_id,request['operation'],terminal_lock,defer_upgrade=getattr(request_slot,'defer_upgrade',False))
        with guard:
            if canvas_id not in locks or (STATE/'deleted'/str(canvas_id)).exists():raise Unavailable('Deleted runtime')
            last_used[canvas_id]=time.monotonic()
        result=exchange(path,payload,response_timeout=10 if request['operation']=='open' else 5,port=5001)
        if result.get('error')=='TERMINAL_CONFIG_INVALID':
            raise ValueError(result.get('message','Invalid terminal account configuration'))
        return result
    with guard: lock=locks.setdefault(canvas_id,threading.Lock())
    if not lock.acquire(blocking=False): raise Unavailable('A program is already running in this canvas')
    try:
        if action=='delete':
            with guard:return delete_runtime(canvas_id)
        if (STATE/'deleted'/str(canvas_id)).exists(): raise ValueError('삭제된 캔버스의 실행 환경입니다.')
        if action=='settings_get': return settings(canvas_id)
        if action=='disk_set':
            with guard:
                current=settings(canvas_id)
                if current['revision']!=request['revision']: raise ValueError('다른 사용자가 실행 환경을 변경했습니다. 다시 불러온 뒤 적용하세요.')
                if request['sizeGiB']<current['diskGiB']: raise ValueError('기존 파일을 보호하기 위해 디스크 축소는 지원하지 않습니다.')
                if request['sizeGiB']==current['diskGiB']: return current
                disk=CANVASES/str(canvas_id)/'guest.raw'
                if disk.exists():
                    disk.with_name('guest.growing').unlink(missing_ok=True)
                    disk_capacity(request['sizeGiB']*1024**3)
                    active = any_running_unit(canvas_id)
                    if active: command('systemctl','stop',active)
                    # Resize a private copy and atomically swap only after a successful fs check.
                    replace_disk(disk,disk,request['sizeGiB']*1024**3)
                current['diskGiB']=request['sizeGiB'];current['revision']+=1
                save_settings(canvas_id,current);last_used.pop(canvas_id,None)
                return current
        if action=='lifetime_set':
            # Neither stops nor starts the VM: only when an unused one is stopped changes.
            with guard:
                current=settings(canvas_id)
                if current['revision']!=request['revision']: raise ValueError('다른 사용자가 실행 환경을 변경했습니다. 다시 불러온 뒤 적용하세요.')
                if current['lifetime']==wanted: return current
                current['lifetime']=wanted;current['revision']+=1
                save_settings(canvas_id,current)
                # Look at its containers again soon under the new rule.
                container_use.pop(canvas_id,None)
                return current
        if action=='backend_set':
            with guard:
                current=settings(canvas_id)
                if current['revision']!=request['revision']: raise ValueError('다른 사용자가 실행 환경을 변경했습니다. 다시 불러온 뒤 적용하세요.')
                if request['backend']=='qemu' and not qemu_installed():
                    return {
                        'error': 'QEMU_NOT_INSTALLED',
                        'message': '호스트에 qemu-system-x86_64가 설치되어 있지 않습니다. sudo apt install -y qemu-system-x86 후 다시 시도하세요.',
                    }
                if current['vmBackend']==request['backend']: return current
                active=any_running_unit(canvas_id)
                if active:
                    command('systemctl','stop',active)
                current['vmBackend']=request['backend'];current['revision']+=1
                save_settings(canvas_id,current)
                last_used.pop(canvas_id,None)
                return current
        if action=='resources_set':
            with guard:
                current=settings(canvas_id)
                if current['revision']!=request['revision']: raise ValueError('다른 사용자가 실행 환경을 변경했습니다. 다시 불러온 뒤 적용하세요.')
                if current['resourceTemplate']==request['template']: return current
                # Stop before changing the durable boot template. Files have been synced by the guest.
                active=any_running_unit(canvas_id)
                if active:
                    resource_capacity(canvas_id,options.resource_template(request['template']))
                    command('systemctl','stop',active)
                current['resourceTemplate']=request['template'];current['revision']+=1
                save_settings(canvas_id,current)
                last_used.pop(canvas_id,None)
                return current
        if action=='settings_set':
            current=settings(canvas_id)
            if current['revision']!=request['revision']: raise ValueError('다른 사용자가 실행 환경을 변경했습니다. 다시 불러온 뒤 적용하세요.')
            if current['languages'][language]==config: return current
            if any_running_unit(canvas_id):
                result=exchange(guest_target(canvas_id),{'action':'configure','language':language,'runtime':config})
                if not result.get('configured'): raise Unavailable('Guest configuration failed')
            current['languages'][language]=config
            current['revision']+=1
            save_settings(canvas_id,current)
            return current
        if action=='notebook':
            directory=CANVASES/str(canvas_id);version=agent_version();marker=directory/'agent-version'
            active=any_running_unit(canvas_id)
            if active and version and (not marker.exists() or marker.read_text()!=version):
                if request['operation']!='prepare':return {'exitCode':1,'outputs':[],'error':'환경 준비를 눌러 새 주피터 기능을 적용하세요. VM이 한 번 재시작되며 파일은 유지됩니다.'}
                command('systemctl','stop',active)
            payload={key:request[key] for key in ('action','operation','notebook','code')};payload['runtime']=settings(canvas_id)['languages']['python']
            result=exchange(prepare(canvas_id),payload,response_timeout=210 if request['operation']=='prepare' else 50)
            with guard:last_used[canvas_id]=time.monotonic()
            return result
        if action=='java_dependencies':
            result=exchange(prepare(canvas_id),{'action':'java_dependencies','runtime':settings(canvas_id)['languages']['java']},response_timeout=185)
            with guard:last_used[canvas_id]=time.monotonic()
            return result
        if action=='reset' and not any_running_unit(canvas_id): return {'reset':True}
        payload={'action':'reset'} if action=='reset' else {'language':language,'code':code,'runtime':settings(canvas_id)['languages'][language]}
        if action=='execute' and 'stdin' in request:payload['stdin']=request['stdin']
        if action=='execute' and variables:
            directory=CANVASES/str(canvas_id);version=agent_version();marker=directory/'agent-version'
            # An older guest agent refuses the variables. Restarting it here would end running containers and terminals.
            if any_running_unit(canvas_id) and version and (not marker.exists() or marker.read_text()!=version):
                return {'exitCode':1,'output':'환경 변수를 쓰려면 실행 VM을 한 번 다시 시작해야 합니다. 터미널 객체를 열면 새 버전으로 다시 시작되며 파일은 유지됩니다.','timedOut':False,'truncated':False,'environmentReset':False}
            payload['env']=variables
        if action=='execute' and language=='bash':payload['pythonRuntime']=settings(canvas_id)['languages']['python']
        if action=='build':payload['action']='build'
        if stream:
            payload['stream'] = True
            result=exchange(prepare(canvas_id),payload,on_output=on_output)
        else:
            result=exchange(prepare(canvas_id),payload,response_timeout=70) if action=='build' else exchange(prepare(canvas_id),payload)
        with guard: last_used[canvas_id]=time.monotonic()
        return result
    finally: lock.release()


def reap():
    while True:
        time.sleep(30)
        now = time.monotonic()
        count_containers(now)
        with guard:
            # Re-read under `guard`: whoever started something meanwhile keeps the VM.
            expired = [canvas for canvas in last_used if stops_at(canvas, lifetime(canvas), now) <= now]
            for canvas in expired:
                lock = locks[canvas]
                if not lock.acquire(blocking=False):
                    continue
                try:
                    active = any_running_unit(canvas)
                    if active: command('systemctl', 'stop', active)
                    del last_used[canvas]
                    ide_leases.pop(canvas, None)
                    container_use.pop(canvas, None)
                except (OSError, subprocess.SubprocessError):
                    pass
                finally:
                    lock.release()


def terminal_legacy_attach(request,handler,result):
    canvas_id=request['canvasId'];cursor=result.get('offset',request['offset'])
    base={key:request[key] for key in ('cols','rows')}
    base.update(session=str(request['owner'])+':'+request['terminal'],pythonEngine=settings(canvas_id)['languages']['python']['engine'])
    handler.connection.sendall(json.dumps({'type':'ready',**result}).encode()+b'\n')
    handler.connection.setblocking(False);pending=bytearray(handler.rfile.read1(16384));handler.connection.settimeout(5)
    heartbeat=time.monotonic();refreshed=heartbeat
    while True:
        readable,_,_=select.select([handler.connection],[],[],.02)
        if readable:
            data=handler.rfile.read1(16384)
            if not data:return
            pending.extend(data)
        if len(pending)>60000:raise ValueError('Terminal input too large')
        commands=[]
        while b'\n' in pending:
            wire,_,tail=pending.partition(b'\n');pending=bytearray(tail);command=json.loads(wire)
            if not isinstance(command,dict) or set(command)!={'operation','data','cols','rows'} or command['operation'] not in ('input','resize','close'):raise ValueError('Invalid terminal command')
            commands.append(command)
        if not commands:commands=[{'operation':'poll','data':'',**{key:base[key] for key in ('cols','rows')}}]
        for command in commands:
            result=exchange(guest_target(canvas_id),{**base,**command,'offset':cursor},response_timeout=5,port=5001)
            if result.get('error') or result.get('expired'):raise Unavailable('Terminal session expired')
            cursor=result.get('offset',cursor)
            if result.get('closed'):
                handler.connection.sendall(json.dumps({'type':'closed',**result}).encode()+b'\n');return
            if result.get('data') or result.get('exited') or time.monotonic()-heartbeat>=5:
                handler.connection.sendall(json.dumps({'type':'output',**result}).encode()+b'\n');heartbeat=time.monotonic()
            if result.get('exited'):return
        if time.monotonic()-refreshed>=5:
            with guard:
                if canvas_id not in locks or (STATE/'deleted'/str(canvas_id)).exists():raise Unavailable('Deleted runtime')
                last_used[canvas_id]=time.monotonic()
            refreshed=time.monotonic()

def terminal_attach(request, handler):
    canvas_id=request.get('canvasId');directory=CANVASES/str(canvas_id);marker=directory/'agent-version';version=agent_version()
    legacy=type(canvas_id)is int and bool(any_running_unit(canvas_id)) and version and (not marker.exists() or marker.read_text()!=version)
    initial={**request,'action':'terminal','operation':'open'}
    request_slot.defer_upgrade=True
    try:result=execute(initial)
    finally:
        request_slot.defer_upgrade=False
        if isinstance(initial.get('account'), dict):
            initial['account'].pop('password', None)
    if 'error' in result:raise Unavailable('Terminal could not open')
    if legacy:return terminal_legacy_attach(request,handler,result)
    guest=open_guest_stream(guest_target(canvas_id),5001,timeout=5)
    try:
        payload={key:initial[key] for key in ('data','cols','rows','offset')}
        payload.update(operation='attach',session=str(request['owner'])+':'+request['terminal'],pythonEngine=settings(canvas_id)['languages']['python']['engine'],isAdmin=bool(request.get('isAdmin',False)),nickname=str(request.get('nickname','')))
        guest.sendall(json.dumps(payload).encode()+b'\n')
        handler.connection.setblocking(False)
        pending=handler.rfile.read1(16384)
        handler.connection.settimeout(5)
        if pending:guest.sendall(pending)
        refreshed=time.monotonic()
        while True:
            readable,_,_=select.select([handler.connection,guest],[],[],1)
            for source in readable:
                data=handler.rfile.read1(16384) if source is handler.connection else guest.recv(16384)
                if not data:return
                (guest if source is handler.connection else handler.connection).sendall(data)
            if time.monotonic()-refreshed>=5:
                with guard:
                    if canvas_id not in locks or (STATE/'deleted'/str(canvas_id)).exists():raise Unavailable('Deleted runtime')
                    last_used[canvas_id]=time.monotonic()
                refreshed=time.monotonic()
    finally:guest.close()

def desktop_attach(request, handler, ack_state=None):
    canvas_id = request.get('canvasId')
    owner = request.get('owner')
    mode = request.get('mode', 'private')
    session_id = str(request.get('sessionId') or 'main')
    width = request.get('width', 1280)
    height = request.get('height', 720)
    is_admin = bool(request.get('isAdmin', False))
    nickname = str(request.get('nickname', ''))[:128]
    if type(canvas_id) is not int or not 0 < canvas_id <= 2147483647:
        raise ValueError('Invalid canvas')
    if type(owner) is not int or owner <= 0 or mode not in ('private', 'shared') or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', session_id):
        raise ValueError('Invalid desktop attach request')
    if settings(canvas_id)['vmBackend'] != 'qemu':
        if ack_state is not None:
            ack_state['sent'] = True
        handler.connection.sendall((json.dumps({
            'ok': False,
            'error': 'DESKTOP_REQUIRES_QEMU',
            'message': '원격 데스크톱은 QEMU + virgl 프로파일 VM에서만 사용할 수 있습니다. 실행 환경에서 VM 백엔드를 QEMU로 전환하세요.',
        }) + '\n').encode())
        return
    with guard:
        desktop_lock = locks.setdefault(canvas_id, threading.Lock())
    path = _terminal_guest_path(canvas_id, 'open', desktop_lock)
    deadline = time.monotonic() + 13
    guest = None
    while True:
        try:
            guest = open_guest_stream(path, 5006, timeout=12)
            break
        except (ConnectionRefusedError, FileNotFoundError, OSError) as error:
            if not any_running_unit(canvas_id):
                raise Unavailable(f'QEMU VM이 종료되었습니다. agora-qemu-runtime@{canvas_id}.service 로그를 확인하세요.') from error
            if time.monotonic() >= deadline:
                raise Unavailable('Guest desktop did not become ready') from error
            time.sleep(0.08)
    try:
        payload = {
            'operation': 'connect',
            'mode': mode,
            'owner': owner,
            'sessionId': session_id,
            'width': int(width) if isinstance(width, (int, float)) else 1280,
            'height': int(height) if isinstance(height, (int, float)) else 720,
            'isAdmin': is_admin,
            'nickname': nickname,
        }
        guest.sendall((json.dumps(payload) + '\n').encode())
        ack_buf = bytearray()
        while b'\n' not in ack_buf:
            if len(ack_buf) > 65536:
                raise Unavailable('Invalid desktop ack')
            chunk = guest.recv(4096)
            if not chunk:
                raise Unavailable('Desktop guest closed')
            ack_buf.extend(chunk)
        ack_line, _, extra = bytes(ack_buf).partition(b'\n')
        ack = json.loads(ack_line)
        if not ack.get('ok'):
            if ack_state is not None:
                ack_state['sent'] = True
            handler.connection.sendall(ack_line + b'\n')
            return

        # Optional hardware NVENC H.264 stream when browser supports WebCodecs and host ffmpeg+NVENC is ready.
        want_transport = str(request.get('transport') or 'auto')
        want_webcodecs = bool(request.get('webCodecs'))
        bitrate_kbps = request.get('bitrateKbps', 5000)
        fps = request.get('fps', 60)
        hw_display = bool(ack.get('hwGpuDisplay'))
        qemu_vnc_sock_path = CANVASES / str(canvas_id) / 'qemu-vnc.sock'
        use_hw_sock = hw_display and qemu_vnc_sock_path.exists()

        def _touch_canvas():
            with guard:
                if canvas_id not in locks or (STATE / 'deleted' / str(canvas_id)).exists():
                    raise Unavailable('Deleted runtime')
                last_used[canvas_id] = time.monotonic()

        if want_transport != 'rfb' and want_webcodecs and desktop_h264 is not None and desktop_h264.nvenc_available():
            if desktop_h264.acquire_nvenc_slot():
                vnc_stream = None
                try:
                    if use_hw_sock:
                        vnc_stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        vnc_stream.settimeout(5)
                        vnc_stream.connect(str(qemu_vnc_sock_path))
                        init_bytes = b''
                    else:
                        vnc_stream = guest
                        init_bytes = extra
                    desktop_h264.relay_h264_stream(
                        handler.connection,
                        handler.rfile,
                        vnc_stream,
                        ack,
                        ack_state=ack_state,
                        bitrate_kbps=bitrate_kbps,
                        fps=fps,
                        touch_fn=_touch_canvas,
                        initial_bytes=init_bytes,
                    )
                    return
                except Exception as err:
                    print(f'h264 stream failed (falling back if pre-ack): {type(err).__name__}: {err}'[:400], file=sys.stderr, flush=True)
                    if (ack_state is not None and ack_state.get('sent')) or not use_hw_sock:
                        return
                finally:
                    if vnc_stream is not None and vnc_stream is not guest:
                        try:
                            vnc_stream.close()
                        except OSError:
                            pass
                    desktop_h264.release_nvenc_slot()

        # Standard RFB path (noVNC fallback or explicit RFB mode).
        if use_hw_sock:
            rfb_target = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            rfb_target.settimeout(5)
            rfb_target.connect(str(qemu_vnc_sock_path))
            extra_to_send = b''
        else:
            rfb_target = guest
            extra_to_send = extra
        try:
            ack['transport'] = 'rfb'
            if ack_state is not None:
                ack_state['sent'] = True
            handler.connection.sendall((json.dumps(ack) + '\n').encode())
            if extra_to_send:
                handler.connection.sendall(extra_to_send)
            handler.connection.setblocking(False)
            pending = handler.rfile.read1(131072)
            handler.connection.settimeout(30)
            rfb_target.settimeout(30)
            if pending:
                rfb_target.sendall(pending)
            buf = bytearray(131072)
            view = memoryview(buf)
            refreshed = time.monotonic()
            while True:
                readable, _, _ = select.select([handler.connection, rfb_target], [], [], 5)
                for source in readable:
                    count = source.recv_into(view)
                    if count <= 0:
                        return
                    (rfb_target if source is handler.connection else handler.connection).sendall(view[:count])
                if time.monotonic() - refreshed >= 5:
                    _touch_canvas()
                    refreshed = time.monotonic()
        finally:
            if rfb_target is not guest:
                try:
                    rfb_target.close()
                except OSError:
                    pass
    finally:
        guest.close()


def _describe(request):
    if not isinstance(request, dict): return 'request'
    return ' '.join(f'{key}={request[key]}' for key in ('canvasId', 'action', 'operation') if isinstance(request.get(key), (int, str)))


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(30)
        try:
            data = self.rfile.readline(MAX_REQUEST + 1)
            if len(data) > MAX_REQUEST or not data.endswith(b'\n'):
                raise ValueError('Invalid request')
            request = json.loads(data)
            if isinstance(request,dict) and request.get('action')=='desktop_attach':
                slots.release();request_slot.released=True
                if not desktop_slots.acquire(blocking=False):raise Unavailable('Desktop stream capacity reached')
                ack_state={'sent':False}
                try:desktop_attach(request,self,ack_state)
                except (OSError,ValueError,TypeError,subprocess.SubprocessError,Unavailable) as error:
                    print(f'desktop attach failed: {_describe(request)}: {type(error).__name__}: {error}'[:600], file=sys.stderr, flush=True)
                    if not ack_state['sent']:
                        try:self.connection.sendall((json.dumps({'ok':False,'error':'DESKTOP_UNAVAILABLE','message':str(error)[:240]})+'\n').encode())
                        except OSError:pass
                except Exception as error:
                    print(f'desktop attach crashed: {_describe(request)}: {type(error).__name__}: {error}'[:600], file=sys.stderr, flush=True)
                    if not ack_state['sent']:
                        try:self.connection.sendall((json.dumps({'ok':False,'error':'DESKTOP_ERROR','message':str(error)[:240]})+'\n').encode())
                        except OSError:pass
                finally:desktop_slots.release()
                return
            if isinstance(request,dict) and request.get('action')=='terminal_attach':
                slots.release();request_slot.released=True
                if not terminal_slots.acquire(blocking=False):raise Unavailable('Terminal stream capacity reached')
                try:terminal_attach(request,self)
                finally:terminal_slots.release()
                return
            disconnected = False
            def send_output(text):
                nonlocal disconnected
                if disconnected: return
                try:
                    self.wfile.write(json.dumps({'type':'output','output':text}, ensure_ascii=True).encode()+b'\n')
                    self.wfile.flush()
                except OSError: disconnected = True
            result = execute(request, on_output=send_output) if isinstance(request,dict) and request.get('stream') is True else execute(request)
        except (ValueError, TypeError) as error:
            result = {'error':'RUNTIME_CONFIG_INVALID','message':str(error)[:240]}
        except (OSError, subprocess.SubprocessError, Unavailable) as error:
            # The caller only learns that the runtime is unavailable: keep the reason in the journal.
            print(f'runtime request failed: {_describe(locals().get("request"))}: {type(error).__name__}: {error}'[:600], file=sys.stderr, flush=True)
            result = {'error':'RUNTIME_UNAVAILABLE'}
        try:
            self.wfile.write(json.dumps(result, ensure_ascii=True).encode() + b'\n')
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def process_request(self, request, address):
        if not slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            slots.release()
            raise

    def process_request_thread(self, request, address):
        request_slot.released=False
        try:
            super().process_request_thread(request, address)
        finally:
            if not request_slot.released:slots.release()


def main():
    os.umask(0o077)
    CANVASES.mkdir(mode=0o700, parents=True, exist_ok=True)
    SOCKET.parent.mkdir(mode=0o710, parents=True, exist_ok=True)
    os.chown(SOCKET.parent, 0, 10001)
    os.chmod(SOCKET.parent, 0o710)
    SOCKET.unlink(missing_ok=True)
    for unit in active_units():
        instance = unit.split('@', 1)[1].removesuffix('.service') if '@' in unit else ''
        if instance.isdecimal():
            canvas_id = int(instance)
            locks[canvas_id] = threading.Lock()
            last_used[canvas_id] = time.monotonic()
    with Server(str(SOCKET), Handler) as server:
        os.chown(SOCKET, 0, 10001)
        os.chmod(SOCKET, 0o660)
        threading.Thread(target=reap, daemon=True).start()
        server.serve_forever()


if __name__ == '__main__':
    main()

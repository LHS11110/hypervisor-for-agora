#!/usr/bin/env python3
"""Host-side shared GPU/CUDA worker queue serving both Cloud Hypervisor and QEMU VMs.

Listens strictly on a local Unix socket (/run/agora-gpu/worker.sock). Never exposes
the host GPU or shell directly to the network or untrusted guest VMs.
User Python/CUDA jobs execute ONLY inside isolated NVIDIA Docker containers when
nvidia-container-toolkit is installed.
"""
import collections
import json
import os
import shutil
import socketserver
import subprocess
import threading
import time
import uuid
from pathlib import Path

SOCKET = Path('/run/agora-gpu/worker.sock')
MAX_REQUEST = 160000
MAX_CODE_BYTES = 65536
MAX_OUTPUT_BYTES = 65536
MAX_QUEUE = 16
MAX_TIMEOUT = 60
DEFAULT_TIMEOUT = 30
VRAM_RESERVE_MIB = 1024
ALLOWED_OPS = {'status', 'cuda_check', 'python_cuda', 'jobs'}
DEFAULT_CUDA_IMAGE = os.environ.get('AGORA_CUDA_IMAGE', 'pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime')

_queue_lock = threading.Lock()
_job_slot = threading.BoundedSemaphore(1)
_jobs = collections.deque(maxlen=64)
_waiting = 0
_active = 0


def query_nvidia_smi():
    exe = shutil.which('nvidia-smi')
    if not exe:
        return {'available': False, 'error': 'NVIDIA_SMI_MISSING', 'message': '호스트에서 nvidia-smi를 찾을 수 없습니다.'}
    try:
        out = subprocess.run(
            [exe, '--query-gpu=name,driver_version,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu',
             '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        if not out:
            return {'available': False, 'error': 'GPU_NOT_FOUND', 'message': '감지된 NVIDIA GPU가 없습니다.'}
        parts = [p.strip() for p in out.splitlines()[0].split(',')]
        if len(parts) < 7:
            return {'available': False, 'error': 'GPU_PARSE_ERROR', 'message': 'nvidia-smi 응답 형식을 읽지 못했습니다.'}
        cuda_out = subprocess.run([exe], capture_output=True, text=True, timeout=5).stdout
        cuda_version = ''
        for token in cuda_out.split('CUDA Version:'):
            if len(cuda_out.split('CUDA Version:')) > 1 and token != cuda_out.split('CUDA Version:')[0]:
                cuda_version = token.strip().split()[0]
                break
        return {
            'available': True,
            'name': parts[0],
            'driverVersion': parts[1],
            'cudaVersion': cuda_version,
            'memoryTotalMiB': int(float(parts[2])),
            'memoryUsedMiB': int(float(parts[3])),
            'memoryFreeMiB': int(float(parts[4])),
            'utilizationPct': int(float(parts[5])),
            'temperatureC': int(float(parts[6])),
        }
    except (OSError, subprocess.SubprocessError, ValueError) as err:
        return {'available': False, 'error': 'NVIDIA_SMI_FAILED', 'message': str(err)[:200]}


def has_docker_nvidia_runtime():
    docker = shutil.which('docker')
    if not docker:
        return False
    try:
        info = subprocess.run([docker, 'info', '--format', '{{json .Runtimes}}'], capture_output=True, text=True, timeout=5)
        if info.returncode != 0:
            return False
        runtimes = json.loads(info.stdout.strip() or '{}')
        return isinstance(runtimes, dict) and 'nvidia' in runtimes
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def has_host_cuda_python():
    venv_py = Path('/opt/agora-gpu/venv/bin/python')
    if not venv_py.is_file():
        return False
    try:
        res = subprocess.run(
            [str(venv_py), '-c', 'import torch; print("1" if torch.cuda.is_available() else "0")'],
            capture_output=True, text=True, timeout=10,
        )
        return res.returncode == 0 and res.stdout.strip().endswith('1')
    except (OSError, subprocess.SubprocessError):
        return False


def validate_python_cuda_request(request):
    code = request.get('code')
    if not isinstance(code, str) or not code.strip() or len(code.encode('utf-8')) > MAX_CODE_BYTES:
        raise ValueError('64KB 이하의 Python/CUDA 코드를 입력하세요.')
    timeout = request.get('timeout', DEFAULT_TIMEOUT)
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
        raise ValueError('실행 제한 시간은 1~60초 사이여야 합니다.')
    return code, timeout


def run_python_cuda_job(canvas_id, code, timeout):
    global _waiting, _active
    gpu = query_nvidia_smi()
    if not gpu.get('available'):
        return {'ok': False, 'error': gpu.get('error', 'GPU_UNAVAILABLE'), 'message': gpu.get('message', 'GPU를 사용할 수 없습니다.')}
    if not has_docker_nvidia_runtime():
        return {
            'ok': False,
            'error': 'CUDA_RUNTIME_MISSING',
            'message': '격리된 CUDA 컨테이너 실행기(nvidia-container-toolkit)가 설치되어 있지 않습니다. 호스트에 설치 후 Docker nvidia 런타임을 등록하세요.',
        }
    if gpu.get('memoryFreeMiB', 0) < VRAM_RESERVE_MIB:
        return {
            'ok': False,
            'error': 'VRAM_LOW',
            'message': f'GPU 여유 VRAM이 부족합니다 ({gpu.get("memoryFreeMiB")} MiB / 최소 {VRAM_RESERVE_MIB} MiB 필요).',
        }

    job_id = str(uuid.uuid4())[:12]
    entry = {
        'jobId': job_id,
        'canvasId': canvas_id,
        'status': 'queued',
        'queuedAt': int(time.time() * 1000),
        'finishedAt': None,
        'exitCode': None,
    }
    with _queue_lock:
        if _waiting >= MAX_QUEUE:
            return {'ok': False, 'error': 'GPU_QUEUE_FULL', 'message': '공유 GPU 대기열이 가득 찼습니다. 잠시 후 다시 시도하세요.'}
        _waiting += 1
        _jobs.appendleft(entry)

    acquired = _job_slot.acquire(timeout=20)
    with _queue_lock:
        _waiting = max(0, _waiting - 1)
    if not acquired:
        entry['status'] = 'timeout'
        entry['finishedAt'] = int(time.time() * 1000)
        return {'ok': False, 'error': 'GPU_QUEUE_TIMEOUT', 'jobId': job_id, 'message': 'GPU 대기열 대기 시간을 초과했습니다.'}

    with _queue_lock:
        _active += 1
        entry['status'] = 'running'

    try:
        cmd = [
            shutil.which('docker'), 'run', '--rm', '-i',
            '--gpus', 'all',
            '--network', 'none',
            '--memory', '4g',
            '--cpus', '2',
            '--pids-limit', '256',
            '--read-only',
            '--tmpfs', '/tmp:size=256m',
            '--security-opt', 'no-new-privileges',
            '-e', 'PYTHONDONTWRITEBYTECODE=1',
            '-e', 'OMP_NUM_THREADS=2',
            DEFAULT_CUDA_IMAGE,
            'python3', '-u', '-',
        ]
        proc = subprocess.run(cmd, input=code.encode('utf-8'), capture_output=True, timeout=timeout)
        stdout = proc.stdout[:MAX_OUTPUT_BYTES].decode('utf-8', errors='replace')
        stderr = proc.stderr[:MAX_OUTPUT_BYTES].decode('utf-8', errors='replace')
        truncated = len(proc.stdout) > MAX_OUTPUT_BYTES or len(proc.stderr) > MAX_OUTPUT_BYTES
        entry['status'] = 'completed' if proc.returncode == 0 else 'failed'
        entry['exitCode'] = proc.returncode
        entry['finishedAt'] = int(time.time() * 1000)
        return {
            'ok': proc.returncode == 0,
            'jobId': job_id,
            'exitCode': proc.returncode,
            'output': stdout,
            'error': stderr,
            'truncated': truncated,
            'gpu': gpu['name'],
        }
    except subprocess.TimeoutExpired:
        entry['status'] = 'timeout'
        entry['finishedAt'] = int(time.time() * 1000)
        return {'ok': False, 'error': 'GPU_JOB_TIMEOUT', 'jobId': job_id, 'message': f'GPU 작업 제한 시간({timeout}초)을 초과했습니다.'}
    except (OSError, subprocess.SubprocessError) as err:
        entry['status'] = 'failed'
        entry['finishedAt'] = int(time.time() * 1000)
        return {'ok': False, 'error': 'GPU_EXEC_FAILED', 'jobId': job_id, 'message': str(err)[:200]}
    finally:
        with _queue_lock:
            _active = max(0, _active - 1)
        _job_slot.release()


def handle_request(payload):
    if not isinstance(payload, dict):
        return {'ok': False, 'error': 'INVALID_REQUEST', 'message': 'Invalid GPU worker request'}
    canvas_id = payload.get('canvasId')
    op = payload.get('operation', 'status')
    if type(canvas_id) is not int or not 0 < canvas_id <= 2147483647 or op not in ALLOWED_OPS:
        return {'ok': False, 'error': 'INVALID_REQUEST', 'message': 'Invalid GPU operation or canvasId'}
    if op == 'status':
        gpu = query_nvidia_smi()
        with _queue_lock:
            queue_info = {'active': _active, 'waiting': _waiting, 'maxConcurrent': 1, 'maxQueue': MAX_QUEUE}
        return {
            'ok': True,
            'workerOnline': True,
            'gpu': gpu,
            'queue': queue_info,
            'dockerGpuAvailable': has_docker_nvidia_runtime(),
            'pythonCudaAvailable': has_host_cuda_python(),
            'cudaImage': DEFAULT_CUDA_IMAGE,
        }
    if op == 'cuda_check':
        gpu = query_nvidia_smi()
        docker_gpu = has_docker_nvidia_runtime()
        host_py = has_host_cuda_python()
        return {
            'ok': bool(gpu.get('available') and (docker_gpu or host_py)),
            'gpu': gpu,
            'dockerGpuAvailable': docker_gpu,
            'pythonCudaAvailable': host_py,
            'message': (
                '공유 GPU 및 격리 CUDA 컨테이너 실행이 준비되어 있습니다.'
                if (gpu.get('available') and docker_gpu)
                else 'GPU 드라이버는 정상이지만 격리 CUDA 실행기(nvidia-container-toolkit)가 아직 설치되어 있지 않습니다.'
                if gpu.get('available')
                else gpu.get('message', 'GPU를 사용할 수 없습니다.')
            ),
        }
    if op == 'jobs':
        with _queue_lock:
            items = [dict(j) for j in _jobs if j['canvasId'] == canvas_id][:20]
        return {'ok': True, 'jobs': items}
    try:
        code, timeout = validate_python_cuda_request(payload)
    except ValueError as err:
        return {'ok': False, 'error': 'INVALID_REQUEST', 'message': str(err)}
    return run_python_cuda_job(canvas_id, code, timeout)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(75)
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST or not raw.endswith(b'\n'):
                response = {'ok': False, 'error': 'INVALID_REQUEST'}
            else:
                response = handle_request(json.loads(raw))
        except Exception as err:
            response = {'ok': False, 'error': 'GPU_WORKER_ERROR', 'message': str(err)[:200]}
        try:
            self.wfile.write((json.dumps(response, ensure_ascii=True) + '\n').encode())
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    os.umask(0o077)
    SOCKET.parent.mkdir(mode=0o710, parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    with Server(str(SOCKET), Handler) as server:
        os.chmod(SOCKET, 0o660)
        server.serve_forever()


if __name__ == '__main__':
    main()

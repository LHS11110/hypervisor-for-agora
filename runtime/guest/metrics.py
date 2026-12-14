"""Resource metrics of the canvas VM, read from inside the guest.

A sampler reads /proc and cgroup v2 files every INTERVAL seconds and keeps
HISTORY derived points (CPU, memory, disk, network, pressure) as columns, so a
monitor that opens late still sees the last minutes. A request returns the
points after `since` and a detailed snapshot: per-core CPU, memory breakdown,
filesystems and disks, interfaces and TCP counters, usage by workload (code
runs, terminals, containers), containers and the busiest processes. Only
process names are reported, never command lines, which may carry secrets.

Everything here is read-only and cheap; the host reaches it over VSOCK.
"""
import json
import os
import pwd
import re
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

PORT = 5005
INTERVAL = 2.0
HISTORY = 450  # 15 minutes
MAX_LINE = 4096
TOP_PROCESSES = 15
PROCESS_WINDOW = 15.0  # seconds a process scan stays a valid baseline
CONTAINER_CACHE = 15.0
CONTAINER_UIDS = 1000000
CPU_FIELDS = ('user', 'nice', 'system', 'idle', 'iowait', 'irq', 'softirq', 'steal')
DISK = re.compile(r'(vd[a-z]+|sd[a-z]+|xvd[a-z]+|nvme\d+n\d+)')
CONTAINER_SCOPE = re.compile(r'libpod-([0-9a-f]{64})(?:\.scope)?')
# Workload groups the guest services create (see runner.py, terminal.py, containers.py).
GROUPS = (('agora-job', 'code'), ('agora-terminal', 'terminal'), ('agora-containers', 'containers'))
REAL_FILESYSTEMS = {'ext4', 'ext3', 'ext2', 'xfs', 'btrfs', 'vfat', 'f2fs'}
COLUMNS = ('t', 'cpu', 'user', 'system', 'iowait', 'steal', 'memUsed', 'memCache', 'memAvailable', 'swapUsed',
           'diskRead', 'diskWrite', 'diskReadOps', 'diskWriteOps', 'netRx', 'netTx', 'load1',
           'psiCpu', 'psiMemory', 'psiIo')


def _read(path, default=''):
    try:
        return Path(path).read_text()
    except OSError:
        return default


def _int(text, default=0):
    try:
        return int(str(text).strip().split()[0])
    except (ValueError, IndexError):
        return default


def _rate(now, before, seconds):
    if before is None or seconds <= 0 or now < before:
        return 0.0
    return (now - before) / seconds


def _r(value, digits=1):
    return round(value, digits) if value else 0


class Sampler:
    def __init__(self, proc='/proc', sys='/sys', clock=time.monotonic, wall=time.time, mounts=None,
                 statvfs=os.statvfs, run=subprocess.run, limits=None):
        self.proc, self.sys = Path(proc), Path(sys)
        self.cgroup = self.sys / 'fs' / 'cgroup'
        self.clock, self.wall, self.statvfs, self.run = clock, wall, statvfs, run
        self.mounts = Path(mounts) if mounts else self.proc / 'mounts'
        self.limits = limits or {}
        self.lock = threading.Lock()
        self.history = deque(maxlen=HISTORY)
        self.previous = None
        self.latest = {}
        self.processes = None
        self.container_names = (-CONTAINER_CACHE - 1, {})
        self.container_usage = {}
        self.users = {}

    # --- raw readers ------------------------------------------------------
    def cpu_times(self):
        cores, total, extra = [], None, {}
        for line in _read(self.proc / 'stat').splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0].startswith('cpu'):
                values = [int(value) for value in parts[1:9]] + [0] * (8 - len(parts[1:9]))
                entry = dict(zip(CPU_FIELDS, values))
                if parts[0] == 'cpu':
                    total = entry
                else:
                    cores.append(entry)
            elif parts[0] in ('ctxt', 'intr', 'processes', 'procs_running', 'procs_blocked'):
                extra[parts[0]] = int(parts[1])
        return total or dict.fromkeys(CPU_FIELDS, 0), cores, extra

    def meminfo(self):
        found = {}
        for line in _read(self.proc / 'meminfo').splitlines():
            key, _, rest = line.partition(':')
            parts = rest.split()
            if parts:
                found[key] = int(parts[0]) * (1024 if len(parts) > 1 else 1)
        return found

    def diskstats(self):
        found = {}
        for line in _read(self.proc / 'diskstats').splitlines():
            parts = line.split()
            if len(parts) >= 14 and DISK.fullmatch(parts[2]):
                found[parts[2]] = {'readOps': int(parts[3]), 'readBytes': int(parts[5]) * 512, 'readMs': int(parts[6]),
                                   'writeOps': int(parts[7]), 'writeBytes': int(parts[9]) * 512, 'writeMs': int(parts[10]),
                                   'inFlight': int(parts[11]), 'busyMs': int(parts[12])}
        return found

    def netdev(self, path=None):
        found = {}
        for line in _read(path or (self.proc / 'net' / 'dev')).splitlines()[2:]:
            name, _, rest = line.partition(':')
            parts = rest.split()
            if len(parts) >= 16:
                found[name.strip()] = {'rxBytes': int(parts[0]), 'rxPackets': int(parts[1]), 'rxErrors': int(parts[2]), 'rxDropped': int(parts[3]),
                                       'txBytes': int(parts[8]), 'txPackets': int(parts[9]), 'txErrors': int(parts[10]), 'txDropped': int(parts[11])}
        return found

    def pressure(self):
        found = {}
        for name in ('cpu', 'memory', 'io'):
            for line in _read(self.proc / 'pressure' / name).splitlines():
                parts = line.split()
                if not parts:
                    continue
                values = dict(part.split('=', 1) for part in parts[1:] if '=' in part)
                try:
                    found[f'{name}.{parts[0]}'] = {'avg10': float(values.get('avg10', 0)), 'avg60': float(values.get('avg60', 0)),
                                                   'avg300': float(values.get('avg300', 0)), 'total': int(values.get('total', 0))}
                except ValueError:
                    pass
        return found

    def loadavg(self):
        parts = _read(self.proc / 'loadavg').split()
        try:
            running, total = parts[3].split('/')
            return [float(parts[0]), float(parts[1]), float(parts[2])], int(running), int(total)
        except (IndexError, ValueError):
            return [0.0, 0.0, 0.0], 0, 0

    def group(self, path):
        stat = {}
        for line in _read(path / 'cpu.stat').splitlines():
            key, _, value = line.partition(' ')
            stat[key] = _int(value)
        io = {'rbytes': 0, 'wbytes': 0}
        for line in _read(path / 'io.stat').splitlines():
            for part in line.split()[1:]:
                key, _, value = part.partition('=')
                if key in io:
                    io[key] += _int(value)
        limit = _read(path / 'memory.max').strip()
        pids = _read(path / 'pids.max').strip()
        cpu_max = _read(path / 'cpu.max').split()
        return {'usage': stat.get('usage_usec', 0), 'throttled': stat.get('throttled_usec', 0), 'periods': stat.get('nr_throttled', 0),
                'memory': _int(_read(path / 'memory.current')), 'memoryPeak': _int(_read(path / 'memory.peak')),
                'memoryMax': int(limit) if limit.isdigit() else None, 'pids': _int(_read(path / 'pids.current')),
                'pidsMax': int(pids) if pids.isdigit() else None,
                'cpuMax': round(int(cpu_max[0]) / int(cpu_max[1]), 2) if len(cpu_max) == 2 and cpu_max[0].isdigit() and cpu_max[1].isdigit() else None,
                'readBytes': io['rbytes'], 'writeBytes': io['wbytes']}

    def raw(self):
        total, cores, extra = self.cpu_times()
        return {'clock': self.clock(), 'wall': self.wall(), 'cpu': total, 'cores': cores, 'extra': extra,
                'memory': self.meminfo(), 'disks': self.diskstats(), 'net': self.netdev(), 'pressure': self.pressure(),
                'load': self.loadavg(),
                'groups': {key: self.group(self.cgroup / name) for name, key in GROUPS if (self.cgroup / name).is_dir()},
                'children': {key: {child.name: self.group(child) for child in sorted((self.cgroup / name).iterdir()) if child.is_dir()}
                             for name, key in GROUPS[:2] if (self.cgroup / name).is_dir()}}

    # --- derived ------------------------------------------------------------
    @staticmethod
    def cpu_share(now, before):
        if not before:
            return None
        delta = {key: now[key] - before.get(key, 0) for key in CPU_FIELDS}
        spent = sum(delta.values())
        if spent <= 0:
            return None
        busy = spent - delta['idle'] - delta['iowait']
        return {'cpu': 100 * busy / spent, **{key: 100 * delta[key] / spent for key in CPU_FIELDS}}

    def step(self):
        """Takes one sample and appends the point derived from the previous one."""
        raw = self.raw()
        with self.lock:
            before, self.previous = self.previous, raw
            if before is None:
                return None
            seconds = raw['clock'] - before['clock']
            share = self.cpu_share(raw['cpu'], before['cpu']) or {'cpu': 0, **dict.fromkeys(CPU_FIELDS, 0)}
            cores = [self.cpu_share(now, old) for now, old in zip(raw['cores'], before['cores'])]
            memory = raw['memory']
            total, available = memory.get('MemTotal', 0), memory.get('MemAvailable', memory.get('MemFree', 0))
            cache = memory.get('Cached', 0) + memory.get('Buffers', 0) + memory.get('SReclaimable', 0) - memory.get('Shmem', 0)
            disks = {name: {key: _rate(value, before['disks'].get(name, {}).get(key), seconds) for key, value in entry.items()
                            if key not in ('inFlight',)} for name, entry in raw['disks'].items()}
            for name, entry in disks.items():
                entry['util'] = min(100.0, entry.pop('busyMs') / 10)  # busy ms per second → %
                ops = entry['readOps'] + entry['writeOps']
                entry['await'] = (entry.pop('readMs') + entry.pop('writeMs')) / ops if ops else 0.0
                entry['inFlight'] = raw['disks'][name]['inFlight']
            net = {name: {key: _rate(value, before['net'].get(name, {}).get(key), seconds) for key, value in entry.items()}
                   for name, entry in raw['net'].items()}
            external = [entry for name, entry in net.items() if name != 'lo']
            groups = {}
            for key, entry in raw['groups'].items():
                old = before['groups'].get(key, {})
                groups[key] = {**entry, 'cpu': _rate(entry['usage'], old.get('usage'), seconds) / 1e4,
                               'throttledRate': _rate(entry['throttled'], old.get('throttled'), seconds) / 1e4,
                               'readRate': _rate(entry['readBytes'], old.get('readBytes'), seconds),
                               'writeRate': _rate(entry['writeBytes'], old.get('writeBytes'), seconds)}
            children = {}
            for key, members in raw['children'].items():
                old_members = before['children'].get(key, {})
                children[key] = [{'name': name, 'cpu': _rate(entry['usage'], old_members.get(name, {}).get('usage'), seconds) / 1e4,
                                  'memory': entry['memory'], 'pids': entry['pids']} for name, entry in members.items()]
            pressure = raw['pressure']
            point = {
                't': int(raw['wall'] * 1000), 'cpu': share['cpu'], 'user': share['user'] + share['nice'],
                'system': share['system'] + share['irq'] + share['softirq'], 'iowait': share['iowait'], 'steal': share['steal'],
                'memUsed': max(0, total - available), 'memCache': max(0, cache), 'memAvailable': available,
                'swapUsed': max(0, memory.get('SwapTotal', 0) - memory.get('SwapFree', 0)),
                'diskRead': sum(entry['readBytes'] for entry in disks.values()), 'diskWrite': sum(entry['writeBytes'] for entry in disks.values()),
                'diskReadOps': sum(entry['readOps'] for entry in disks.values()), 'diskWriteOps': sum(entry['writeOps'] for entry in disks.values()),
                'netRx': sum(entry['rxBytes'] for entry in external), 'netTx': sum(entry['txBytes'] for entry in external),
                'load1': raw['load'][0][0],
                'psiCpu': pressure.get('cpu.some', {}).get('avg10', 0), 'psiMemory': pressure.get('memory.some', {}).get('avg10', 0),
                'psiIo': pressure.get('io.some', {}).get('avg10', 0),
            }
            self.history.append(point)
            self.latest = {'seconds': seconds, 'share': share, 'cores': cores, 'disks': disks, 'net': net, 'groups': groups,
                           'children': children,
                           'extra': {key: _rate(raw['extra'].get(key), before['extra'].get(key), seconds) for key in ('ctxt', 'intr', 'processes')}}
            return point

    def loop(self):
        while True:
            started = self.clock()
            try:
                self.step()
            except Exception:  # a bad sample never stops sampling
                pass
            time.sleep(max(0.2, INTERVAL - (self.clock() - started)))

    # --- on request ---------------------------------------------------------
    def series(self, since=None):
        with self.lock:
            points = [point for point in self.history if since is None or point['t'] > since]
        return {column: [(_r(point[column]) if column != 't' else point[column]) if isinstance(point[column], float) else point[column]
                         for point in points] for column in COLUMNS}

    def user(self, uid):
        # Container users are mapped into the subordinate range (containers.py USERNS).
        if uid >= CONTAINER_UIDS:
            return 'container'
        if uid not in self.users:
            try:
                self.users[uid] = pwd.getpwuid(uid).pw_name
            except KeyError:
                self.users[uid] = str(uid)
        return self.users[uid]

    def process_scan(self):
        found = {}
        for entry in self.proc.iterdir():
            if not entry.name.isdigit():
                continue
            text = _read(entry / 'stat')
            if not text:
                continue
            name = text[text.find('(') + 1:text.rfind(')')]
            fields = text[text.rfind(')') + 2:].split()
            if len(fields) < 22:
                continue
            uid = _status_uid(_read(entry / 'status'))
            found[int(entry.name)] = {'name': name[:64], 'state': fields[0], 'ticks': int(fields[11]) + int(fields[12]),
                                      'threads': int(fields[17]), 'start': int(fields[19]), 'rss': int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
                                      'uid': uid}
        return self.clock(), found

    def top_processes(self):
        previous = self.processes
        if previous is None or self.clock() - previous[0] > PROCESS_WINDOW:
            previous = self.process_scan()
            time.sleep(0.5)
        now = self.process_scan()
        self.processes = now
        seconds = max(0.001, now[0] - previous[0])
        hertz = os.sysconf('SC_CLK_TCK')
        rows = []
        for pid, entry in now[1].items():
            old = previous[1].get(pid)
            ticks = entry['ticks'] - old['ticks'] if old and old['start'] == entry['start'] else 0
            rows.append({'pid': pid, 'name': entry['name'], 'user': self.user(entry['uid']) if entry['uid'] >= 0 else '',
                         'state': entry['state'], 'threads': entry['threads'], 'memory': entry['rss'],
                         'cpu': round(100 * ticks / hertz / seconds, 1)})
        states = {}
        for row in rows:
            states[row['state']] = states.get(row['state'], 0) + 1
        by_cpu = sorted(rows, key=lambda row: (-row['cpu'], -row['memory']))[:TOP_PROCESSES]
        by_memory = sorted(rows, key=lambda row: -row['memory'])[:TOP_PROCESSES]
        return {'count': len(rows), 'threads': sum(row['threads'] for row in rows), 'states': states,
                'byCpu': by_cpu, 'byMemory': by_memory}

    def filesystems(self):
        seen, rows = set(), []
        for line in _read(self.mounts).splitlines():
            parts = line.split()
            if len(parts) < 3 or parts[2] not in REAL_FILESYSTEMS or not parts[0].startswith('/dev/') or parts[0] in seen:
                continue
            seen.add(parts[0])
            try:
                stat = self.statvfs(parts[1])
            except OSError:
                continue
            total = stat.f_blocks * stat.f_frsize
            free = stat.f_bavail * stat.f_frsize
            rows.append({'mount': parts[1], 'device': parts[0], 'type': parts[2], 'total': total, 'used': total - stat.f_bfree * stat.f_frsize,
                         'available': free, 'inodes': stat.f_files, 'inodesUsed': stat.f_files - stat.f_ffree})
        return rows

    def interfaces(self, rates):
        try:
            result = self.run(['ip', '-j', 'addr', 'show'], capture_output=True, text=True, timeout=5)
            links = json.loads(result.stdout or '[]') if not result.returncode else []
        except (OSError, ValueError, subprocess.SubprocessError):
            links = []
        rows = []
        counters = self.netdev()
        for link in links:
            name = link.get('ifname')
            if not name or name == 'lo':
                continue
            rate = rates.get(name, {})
            total = counters.get(name, {})
            rows.append({'name': name, 'state': link.get('operstate', ''), 'mac': link.get('address', ''), 'mtu': link.get('mtu'),
                         'addresses': [f"{entry.get('local')}/{entry.get('prefixlen')}" for entry in link.get('addr_info', []) if entry.get('family') == 'inet'][:8],
                         'rx': rate.get('rxBytes', 0), 'tx': rate.get('txBytes', 0), 'rxPackets': rate.get('rxPackets', 0), 'txPackets': rate.get('txPackets', 0),
                         'rxTotal': total.get('rxBytes', 0), 'txTotal': total.get('txBytes', 0),
                         'errors': total.get('rxErrors', 0) + total.get('txErrors', 0), 'dropped': total.get('rxDropped', 0) + total.get('txDropped', 0)})
        rows.sort(key=lambda row: (row['name'] != 'eth0', row['name']))
        return rows[:64]

    def tcp(self):
        lines = [line.split() for line in _read(self.proc / 'net' / 'snmp').splitlines() if line.startswith('Tcp:')]
        tcp = dict(zip(lines[0][1:], (int(value) for value in lines[1][1:]))) if len(lines) >= 2 else {}
        sockets = {}
        for line in _read(self.proc / 'net' / 'sockstat').splitlines():
            key, _, rest = line.partition(':')
            parts = rest.split()
            values = dict(zip(parts[::2], parts[1::2]))
            if key in ('TCP', 'UDP') and 'inuse' in values:
                sockets[key.lower()] = int(values['inuse'])
        return {'established': tcp.get('CurrEstab', 0), 'activeOpens': tcp.get('ActiveOpens', 0), 'passiveOpens': tcp.get('PassiveOpens', 0),
                'retransmits': tcp.get('RetransSegs', 0), 'inErrors': tcp.get('InErrs', 0), 'sockets': sockets}

    def containers(self):
        """Containers of canvas objects, from their cgroups; names come from Podman, cached."""
        base = self.cgroup / 'agora-containers'
        if not base.is_dir():
            return []
        checked, names = self.container_names
        if self.clock() - checked > CONTAINER_CACHE:
            names = {}
            try:
                result = self.run(['podman', 'ps', '--format', 'json'], capture_output=True, text=True, timeout=10)
                for entry in json.loads(result.stdout or '[]') if not result.returncode else []:
                    labels = entry.get('Labels') or {}
                    if labels.get('agora.object'):
                        names[entry.get('Id', '')] = {'object': labels['agora.object'], 'name': (entry.get('Names') or [''])[0]}
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            self.container_names = (self.clock(), names)
        rows = []
        latest, seen = self.container_usage, set()
        for scope in base.iterdir():
            match = CONTAINER_SCOPE.fullmatch(scope.name)
            if not match or match.group(1) not in names:
                continue
            entry = self.group(scope)
            seen.add(scope.name)
            old = latest.get(scope.name)
            now = self.clock()
            cpu = _rate(entry['usage'], old[1]['usage'], now - old[0]) / 1e4 if old else None
            latest[scope.name] = (now, entry)
            pid = _int(_read(scope / 'cgroup.procs'), 0)
            network = None
            if pid and self._own_netns(pid):
                network = {name: counters for name, counters in self.netdev(self.proc / str(pid) / 'net' / 'dev').items() if name != 'lo'}
            rows.append({'object': names[match.group(1)]['object'], 'name': names[match.group(1)]['name'], 'cpu': None if cpu is None else _r(cpu),
                         'memory': entry['memory'], 'memoryMax': entry['memoryMax'], 'pids': entry['pids'],
                         'readBytes': entry['readBytes'], 'writeBytes': entry['writeBytes'],
                         'network': {'rxTotal': sum(value['rxBytes'] for value in network.values()), 'txTotal': sum(value['txBytes'] for value in network.values())} if network is not None else None})
        self.container_usage = {name: value for name, value in latest.items() if name in seen}
        return sorted(rows, key=lambda row: row['object'])

    def _own_netns(self, pid):
        try:
            return os.readlink(self.proc / str(pid) / 'ns' / 'net') != os.readlink(self.proc / '1' / 'ns' / 'net')
        except OSError:
            return False

    def snapshot(self):
        with self.lock:
            latest = dict(self.latest)
            raw = self.previous or self.raw()
        memory = raw['memory']
        share = latest.get('share') or {}
        load, running, tasks = raw['load']
        groups = latest.get('groups', {})
        children = latest.get('children', {})
        result = {
            'uptime': _float(_read(self.proc / 'uptime')), 'kernel': os.uname().release, 'limits': self.limits,
            'cpu': {'count': len(raw['cores']) or os.cpu_count() or 1, 'total': {key: _r(value) for key, value in share.items()},
                    'cores': [_r(core['cpu']) if core else 0 for core in latest.get('cores', [])],
                    'load': load, 'running': running, 'tasks': tasks, 'blocked': raw['extra'].get('procs_blocked', 0),
                    'contextSwitches': _r(latest.get('extra', {}).get('ctxt', 0), 0), 'interrupts': _r(latest.get('extra', {}).get('intr', 0), 0),
                    'forks': _r(latest.get('extra', {}).get('processes', 0), 1)},
            'memory': {key: memory.get(name, 0) for key, name in (
                ('total', 'MemTotal'), ('free', 'MemFree'), ('available', 'MemAvailable'), ('buffers', 'Buffers'), ('cached', 'Cached'),
                ('shared', 'Shmem'), ('anon', 'AnonPages'), ('slab', 'Slab'), ('reclaimable', 'SReclaimable'), ('dirty', 'Dirty'),
                ('writeback', 'Writeback'), ('pageTables', 'PageTables'), ('committed', 'Committed_AS'), ('commitLimit', 'CommitLimit'),
                ('swapTotal', 'SwapTotal'), ('swapFree', 'SwapFree'))},
            'pressure': {key: {name: value for name, value in entry.items() if name != 'total'} for key, entry in raw['pressure'].items()},
            'filesystems': self.filesystems(),
            'disks': [{'name': name, **{key: _r(value) for key, value in entry.items()}} for name, entry in sorted(latest.get('disks', {}).items())],
            'interfaces': self.interfaces(latest.get('net', {})),
            'tcp': self.tcp(),
            'workloads': [{'key': key, 'cpu': _r(entry['cpu']), 'throttled': _r(entry['throttledRate']), 'memory': entry['memory'],
                           'memoryPeak': entry['memoryPeak'], 'memoryMax': entry['memoryMax'], 'pids': entry['pids'], 'pidsMax': entry['pidsMax'],
                           'cpuMax': entry['cpuMax'], 'read': _r(entry['readRate'], 0), 'write': _r(entry['writeRate'], 0),
                           'members': len(children.get(key, [])) if key in children else None}
                          for key, entry in sorted(groups.items())],
            'terminals': [{'cpu': _r(entry['cpu']), 'memory': entry['memory'], 'pids': entry['pids']} for entry in children.get('terminal', [])][:32],
            'containers': self.containers(),
            'processes': self.top_processes(),
        }
        return result


def _status_uid(text):
    for line in text.splitlines():
        if line.startswith('Uid:'):
            return int(line.split()[1])
    return -1


def _float(text):
    try:
        return round(float(text.split()[0]), 1)
    except (ValueError, IndexError):
        return 0.0


class MetricsService:
    def __init__(self, sampler=None):
        self.sampler = sampler or Sampler()

    def handle(self, request):
        if not isinstance(request, dict) or request.get('operation') != 'metrics' or set(request) - {'operation', 'since', 'detail'}:
            raise ValueError('Invalid metrics request')
        since, detail = request.get('since'), request.get('detail', True)
        if since is not None and (type(since) is not int or since < 0):
            raise ValueError('Invalid since')
        if type(detail) is not bool:
            raise ValueError('Invalid detail flag')
        result = {'interval': INTERVAL, 'capacity': HISTORY, 'now': int(self.sampler.wall() * 1000), 'series': self.sampler.series(since)}
        if detail:
            result['detail'] = self.sampler.snapshot()
        return result

    def respond(self, request):
        try:
            return self.handle(request)
        except ValueError as error:
            return {'error': 'METRICS_REQUEST_INVALID', 'message': str(error)[:200]}
        except (OSError, subprocess.SubprocessError) as error:
            return {'error': 'METRICS_UNAVAILABLE', 'message': f'{type(error).__name__}: {error}'[:200]}

    def connection(self, conn, peer, slots):
        try:
            with conn:
                conn.settimeout(15)
                if peer[0] != socket.VMADDR_CID_HOST:
                    return
                with conn.makefile('rb') as reader:
                    wire = reader.readline(MAX_LINE + 1)
                try:
                    result = self.respond(json.loads(wire)) if wire.endswith(b'\n') else {'error': 'METRICS_REQUEST_INVALID'}
                except json.JSONDecodeError:
                    result = {'error': 'METRICS_REQUEST_INVALID'}
                try:
                    conn.sendall(json.dumps(result, ensure_ascii=True, separators=(',', ':')).encode() + b'\n')
                except OSError:
                    pass
        finally:
            slots.release()

    def serve(self):
        threading.Thread(target=self.sampler.loop, daemon=True).start()
        listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        listener.bind((socket.VMADDR_CID_ANY, PORT))
        listener.listen(8)
        slots = threading.BoundedSemaphore(4)
        while True:
            conn, peer = listener.accept()
            if not slots.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=self.connection, args=(conn, peer, slots), daemon=True).start()

import importlib.util
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('agora_metrics', ROOT / 'guest' / 'metrics.py')
metrics = importlib.util.module_from_spec(spec); spec.loader.exec_module(metrics)
spec = importlib.util.spec_from_file_location('agora_manager', ROOT / 'manager.py')
manager = importlib.util.module_from_spec(spec); spec.loader.exec_module(manager)


class FakeMachine:
    """A /proc and cgroup tree whose counters advance between samples."""
    def __init__(self, root):
        self.root = Path(root); self.proc = self.root / 'proc'; self.sys = self.root / 'sys'
        self.clock = 100.0; self.step = 0
        for path in ('net', 'pressure', '1/ns'):
            (self.proc / path).mkdir(parents=True, exist_ok=True)
        (self.proc / 'mounts').write_text('/dev/vda / ext4 rw 0 0\nproc /proc proc rw 0 0\n/dev/vda /again ext4 rw 0 0\n')
        (self.proc / 'uptime').write_text('321.5 100.0\n')
        (self.proc / 'net' / 'snmp').write_text('Tcp: RtoAlgorithm CurrEstab ActiveOpens PassiveOpens RetransSegs InErrs\nTcp: 1 3 10 4 2 0\n')
        (self.proc / 'net' / 'sockstat').write_text('sockets: used 9\nTCP: inuse 5 orphan 0\nUDP: inuse 1 mem 0\n')
        for name in ('cpu', 'memory', 'io'):
            (self.proc / 'pressure' / name).write_text('some avg10=1.50 avg60=0.50 avg300=0.10 total=900\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n')
        group = self.sys / 'fs' / 'cgroup'
        for name in ('agora-job', 'agora-terminal/123', 'agora-containers/libpod-' + 'a' * 64):
            (group / name).mkdir(parents=True, exist_ok=True)
        (group / 'agora-job' / 'memory.max').write_text('805306368\n')
        (group / 'agora-job' / 'cpu.max').write_text('100000 100000\n')
        (group / 'agora-containers' / ('libpod-' + 'a' * 64) / 'cgroup.procs').write_text('77\n')
        os.symlink('net:[1]', self.proc / '1' / 'ns' / 'net')
        (self.proc / '77' / 'ns').mkdir(parents=True); (self.proc / '77' / 'net').mkdir()
        os.symlink('net:[2]', self.proc / '77' / 'ns' / 'net')
        (self.proc / '77' / 'net' / 'dev').write_text('h\nh\n  lo: 1 1 0 0 0 0 0 0 1 1 0 0 0 0 0 0\neth0: 500 5 0 0 0 0 0 0 700 7 0 0 0 0 0 0\n')
        for pid, name in ((1, 'agora-init'), (42, 'python3')):
            (self.proc / str(pid)).mkdir(exist_ok=True)
            (self.proc / str(pid) / 'status').write_text(f'Name:\t{name}\nUid:\t0\t0\t0\t0\n')
        self.advance()

    def advance(self):
        n = self.step; self.step += 1; self.clock += 2.0
        (self.proc / 'stat').write_text(
            f'cpu  {100 + 150 * n} 0 {50 + 50 * n} {1000 + 200 * n} {10 + 0 * n} 0 0 0 0 0\n'
            f'cpu0 {50 + 100 * n} 0 {25 + 50 * n} {500 + 50 * n} 5 0 0 0 0 0\n'
            f'cpu1 {50 + 50 * n} 0 {25} {500 + 150 * n} 5 0 0 0 0 0\n'
            f'ctxt {1000 + 400 * n}\nprocesses {10 + 2 * n}\nprocs_running 2\nprocs_blocked 0\nintr {5000 + 100 * n} 0\n')
        (self.proc / 'meminfo').write_text(
            'MemTotal:        1000000 kB\nMemFree:          200000 kB\nMemAvailable:     600000 kB\nBuffers:           10000 kB\n'
            'Cached:           300000 kB\nShmem:             10000 kB\nSReclaimable:      20000 kB\nSwapTotal:              0 kB\nSwapFree:               0 kB\n')
        (self.proc / 'diskstats').write_text(
            f' 254 0 vda {10 + 5 * n} 0 {2048 + 4096 * n} {20 + 10 * n} {7 + 3 * n} 0 {1024 + 2048 * n} {14 + 6 * n} 0 {100 + 1000 * n} 0 0 0 0\n'
            f' 254 1 vda1 1 0 8 1 1 0 8 1 0 1 0 0 0 0\n')
        (self.proc / 'net' / 'dev').write_text(
            'Inter-|\n face |\n'
            f'    lo: {9999 * n} 1 0 0 0 0 0 0 {9999 * n} 1 0 0 0 0 0 0\n'
            f'  eth0: {1000 + 4000 * n} {10 + 4 * n} 0 0 0 0 0 0 {500 + 2000 * n} {5 + 2 * n} 0 0 0 0 0 0\n')
        (self.proc / 'loadavg').write_text('0.50 0.25 0.10 2/40 99\n')
        group = self.sys / 'fs' / 'cgroup'
        for name, usage in (('agora-job', 1000000 * n), ('agora-terminal', 200000 * n), ('agora-terminal/123', 200000 * n),
                            ('agora-containers', 400000 * n), ('agora-containers/libpod-' + 'a' * 64, 400000 * n)):
            (group / name / 'cpu.stat').write_text(f'usage_usec {usage}\nuser_usec 0\nsystem_usec 0\nnr_throttled {n}\nthrottled_usec {1000 * n}\n')
            (group / name / 'memory.current').write_text(f'{1048576 * (n + 1)}\n')
            (group / name / 'pids.current').write_text('3\n')
            (group / name / 'io.stat').write_text(f'254:0 rbytes={4096 * n} wbytes={8192 * n} rios=1 wios=1\n')
        for pid, ticks in ((1, 10), (42, 10 + 100 * n)):
            (self.proc / str(pid) / 'stat').write_text(f'{pid} (name {pid}) S 0 0 0 0 0 0 0 0 0 0 {ticks} 0 0 0 20 0 1 0 5 0 25\n')

    def sampler(self):
        statvfs = lambda path: SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bfree=400, f_bavail=350, f_files=100, f_ffree=60)
        def run(command, **kwargs):
            if command[:2] == ['ip', '-j']:
                return SimpleNamespace(returncode=0, stdout=json.dumps([{'ifname': 'lo'}, {'ifname': 'eth0', 'operstate': 'UP', 'address': '02:00', 'mtu': 1500,
                                                                         'addr_info': [{'family': 'inet', 'local': '10.0.2.15', 'prefixlen': 24}]}]))
            if command[0] == 'podman':
                return SimpleNamespace(returncode=0, stdout=json.dumps([{'Id': 'a' * 64, 'Names': ['agora-box'], 'Labels': {'agora.object': 'box'}}]))
            raise AssertionError(command)
        return metrics.Sampler(proc=self.proc, sys=self.sys, clock=lambda: self.clock, wall=lambda: self.clock + 1_700_000_000,
                               statvfs=statvfs, run=run, limits={'vcpus': 2})


class SamplerTests(unittest.TestCase):
    def test_points_are_rates_between_samples_and_history_is_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            machine = FakeMachine(root); sampler = machine.sampler()
            self.assertIsNone(sampler.step())
            machine.advance(); point = sampler.step()
            # 200 of 400 jiffies busy; idle+iowait are not busy.
            self.assertAlmostEqual(point['cpu'], 50.0)
            self.assertEqual(point['memUsed'], 400000 * 1024)
            self.assertEqual(point['memCache'], (300000 + 10000 + 20000 - 10000) * 1024)
            self.assertEqual(point['diskRead'], 4096 * 512 / 2)
            self.assertEqual(point['diskReadOps'], 2.5)
            self.assertEqual(point['netRx'], 2000, 'loopback is not network traffic')
            self.assertEqual(point['psiCpu'], 1.5)
            for _ in range(metrics.HISTORY + 5):
                machine.advance(); sampler.step()
            series = sampler.series()
            self.assertEqual(len(series['t']), metrics.HISTORY)
            self.assertEqual(set(series), set(metrics.COLUMNS))
            self.assertEqual(len(sampler.series(since=series['t'][-3])['t']), 2)

    def test_snapshot_details_every_resource_without_command_lines(self):
        with tempfile.TemporaryDirectory() as root:
            machine = FakeMachine(root); sampler = machine.sampler()
            sampler.step(); machine.advance(); sampler.step()
            with patch.object(metrics.time, 'sleep'):
                detail = sampler.snapshot()
                machine.advance(); sampler.step()
                detail = sampler.snapshot()
            self.assertEqual(detail['cpu']['count'], 2)
            self.assertEqual(detail['cpu']['cores'], [75.0, 25.0])
            self.assertEqual(detail['cpu']['contextSwitches'], 200)
            self.assertEqual(detail['memory']['total'], 1000000 * 1024)
            self.assertEqual(detail['filesystems'], [{'mount': '/', 'device': '/dev/vda', 'type': 'ext4', 'total': 4096000, 'used': 2457600,
                                                      'available': 1433600, 'inodes': 100, 'inodesUsed': 40}])
            self.assertEqual([disk['name'] for disk in detail['disks']], ['vda'], 'partitions are not disks')
            self.assertEqual(detail['disks'][0]['util'], 50.0)
            eth0 = detail['interfaces'][0]
            self.assertEqual((eth0['name'], eth0['addresses'], eth0['rx'], eth0['rxTotal']), ('eth0', ['10.0.2.15/24'], 2000.0, 1000 + 4000 * 2))
            self.assertEqual(detail['tcp']['established'], 3)
            workloads = {entry['key']: entry for entry in detail['workloads']}
            self.assertEqual(workloads['code']['cpu'], 50.0)
            self.assertEqual(workloads['code']['memoryMax'], 805306368)
            self.assertEqual(workloads['code']['cpuMax'], 1.0)
            self.assertEqual(workloads['terminal']['members'], 1)
            self.assertEqual(detail['terminals'][0]['cpu'], 10.0)
            box = detail['containers'][0]
            self.assertEqual((box['object'], box['name'], box['network']), ('box', 'agora-box', {'rxTotal': 500, 'txTotal': 700}))
            self.assertEqual(box['cpu'], 20.0, 'container CPU is measured between two requests')
            processes = detail['processes']
            self.assertEqual(processes['byCpu'][0]['pid'], 42)
            self.assertEqual(processes['byCpu'][0]['cpu'], 50.0)
            self.assertEqual(processes['byCpu'][0]['user'], 'root')
            self.assertNotIn('cmdline', json.dumps(processes))
            self.assertEqual(detail['uptime'], 321.5)

    def test_requests_are_validated(self):
        with tempfile.TemporaryDirectory() as root:
            machine = FakeMachine(root); service = metrics.MetricsService(machine.sampler())
            self.assertEqual(service.respond({'operation': 'metrics', 'detail': False})['series']['t'], [])
            for bad in ({'operation': 'shell'}, {'operation': 'metrics', 'since': -1}, {'operation': 'metrics', 'detail': 'yes'}, {'operation': 'metrics', 'x': 1}):
                self.assertEqual(service.respond(bad)['error'], 'METRICS_REQUEST_INVALID')


class ManagerMetricsTests(unittest.TestCase):
    def test_a_stopped_vm_reports_its_limits_without_booting(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            with patch.object(manager, 'STATE', state), patch.object(manager, 'CANVASES', state / 'canvases'), \
                 patch.object(manager, 'running', return_value=False), patch.object(manager, 'prepare') as prepare, patch.object(manager, 'exchange') as exchange:
                (state / 'canvases' / '7').mkdir(parents=True)
                (state / 'canvases' / '7' / 'guest.raw').write_bytes(b'x' * 4096)
                result = manager.execute({'canvasId': 7, 'action': 'metrics', 'request': {}})
                self.assertEqual(result['vm'], 'stopped')
                self.assertEqual(result['host']['template']['key'], 'small')
                self.assertEqual(result['host']['image']['size'], 4096)
                prepare.assert_not_called(); exchange.assert_not_called()
                self.assertNotIn(7, manager.last_used)
                for bad in ({'since': 'x'}, {'detail': 1}, {'shell': True}, []):
                    with self.assertRaises(ValueError):
                        manager.execute({'canvasId': 7, 'action': 'metrics', 'request': bad})

    def test_a_running_vm_adds_cgroup_device_and_guest_metrics(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root); directory = state / 'canvases' / '7'; directory.mkdir(parents=True)
            group = state / 'cg'; group.mkdir()
            (group / 'cpu.stat').write_text('usage_usec 5000\nnr_periods 10\nnr_throttled 2\nthrottled_usec 300\n')
            (group / 'memory.current').write_text('1073741824\n'); (group / 'memory.max').write_text('max\n')
            (group / 'io.stat').write_text('259:0 rbytes=10 wbytes=20 rios=1 wios=2\n')
            # A fake Cloud Hypervisor API socket that answers vm.counters with chunked encoding.
            api = directory / 'api.sock'
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); server.bind(str(api)); server.listen(1)
            body = json.dumps({'_disk0': {'read_bytes': 4, 'write_bytes': 8, 'read_ops': 1, 'write_ops': 2, 'note': 'x'}, '_net1': {'rx_bytes': 16, 'tx_bytes': 32}}).encode()
            def answer():
                conn, _ = server.accept()
                conn.recv(4096)
                conn.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n' + format(len(body), 'x').encode() + b'\r\n' + body + b'\r\n0\r\n\r\n')
                conn.close()
            threading.Thread(target=answer, daemon=True).start()
            shown = SimpleNamespace(stdout=f'/{group.relative_to("/")}\n0\n', returncode=0)
            real_path = Path
            with patch.object(manager, 'STATE', state), patch.object(manager, 'CANVASES', state / 'canvases'), \
                 patch.object(manager, 'running', return_value=True), patch.object(manager, 'agent_version', return_value='v'), \
                 patch.object(manager.subprocess, 'run', return_value=shown), patch.object(manager, 'exchange', return_value={'series': {'t': []}}) as exchange:
                (directory / 'agent-version').write_text('v')
                with patch.object(manager, 'Path', side_effect=lambda value, *rest: real_path(value, *rest) if value != '/sys/fs/cgroup' else real_path('/')):
                    result = manager.execute({'canvasId': 7, 'action': 'metrics', 'request': {'since': 5, 'detail': False}})
            server.close()
            self.assertEqual(result['vm'], 'running')
            self.assertEqual(result['host']['cgroup']['usage_usec'], 5000)
            self.assertIsNone(result['host']['cgroup']['memory.max'])
            self.assertEqual(result['host']['cgroup']['wbytes'], 20)
            self.assertEqual(result['host']['devices'], {'_disk0': {'read_bytes': 4, 'write_bytes': 8, 'read_ops': 1, 'write_ops': 2}, '_net1': {'rx_bytes': 16, 'tx_bytes': 32}})
            self.assertEqual(result['guest'], {'series': {'t': []}})
            self.assertEqual(exchange.call_args.args[1], {'operation': 'metrics', 'detail': False, 'since': 5})
            self.assertEqual(exchange.call_args.kwargs['port'], 5005)

    def test_an_old_guest_agent_still_gets_host_metrics(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root); (state / 'canvases' / '7').mkdir(parents=True)
            with patch.object(manager, 'STATE', state), patch.object(manager, 'CANVASES', state / 'canvases'), \
                 patch.object(manager, 'running', return_value=True), patch.object(manager, 'agent_version', return_value='new'), \
                 patch.object(manager.subprocess, 'run', return_value=SimpleNamespace(stdout='\n', returncode=0)), patch.object(manager, 'exchange') as exchange:
                (state / 'canvases' / '7' / 'agent-version').write_text('old')
                result = manager.execute({'canvasId': 7, 'action': 'metrics', 'request': {}})
            self.assertEqual(result['guestError'], 'METRICS_AGENT_UPGRADE_REQUIRED')
            self.assertEqual(result['host']['devices'], {})
            exchange.assert_not_called()


if __name__ == '__main__':
    unittest.main()

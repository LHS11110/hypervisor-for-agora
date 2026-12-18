import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

guest = Path(__file__).resolve().parents[1] / 'guest'
spec = importlib.util.spec_from_file_location('containers', guest / 'containers.py')
containers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(containers)
paas = containers.paas


class PaasTests(unittest.TestCase):
    def setUp(self):
        self.service = containers.ContainerService()
        self.app = dict(image='nginx:stable-alpine', port=80, route=8088, memory=128,
                        instances=2, env='MODE=production')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = patch.object(paas, 'WORK', Path(folder.name))
        root.start()
        self.addCleanup(root.stop)

    def test_spec_and_operation_allowlist(self):
        self.assertEqual(paas.validate(self.app, containers.normalize_reference),
                         {'MODE': 'production', 'PORT': '80'})
        for change in [dict(route=22), dict(memory=1), dict(instances=13), dict(port=True),
                       dict(image='--privileged'), dict(env='PORT=3'), dict(env='A=1\nA=2'),
                       dict(volumes=['/'])]:
            response = self.service.respond(dict(operation='paas_deploy', container='app',
                                                 spec={**self.app, **change}))
            self.assertEqual(response['error'], 'CONTAINER_REQUEST_INVALID')
        for req in [dict(operation='paas_get', url='http://localhost/'),
                    dict(operation='paas_deploy'), dict(operation='paas_exec')]:
            self.assertIn('error', self.service.respond(dict(container='app', **req)))

    def test_no_daemon_for_read_and_no_host_fallback(self):
        with patch.object(paas.subprocess, 'Popen') as launch:
            self.assertFalse(self.service.handle(dict(operation='paas_status',container='app'))['busy'])
            with patch.object(paas.shutil, 'which', return_value=None):
                with self.assertRaises(ValueError):
                    self.service.paas.engine()
            launch.assert_not_called()

    def test_failed_replacement_keeps_old_route(self):
        platform = self.service.paas
        old = paas.Route(0)
        self.addCleanup(old.listener.close)
        platform.routes['key'] = old
        with patch.object(platform, 'engine'), patch.object(platform, 'read',
                return_value={'spec': self.app, 'names':['previous']}), patch.object(
                paas, 'docker', side_effect=ValueError('pull failed')) as cli:
            platform.apply('key', self.app, 'paas_deploy')
            self.assertEqual(platform.failure['key'], 'pull failed')
            self.assertIs(platform.routes['key'], old)
            self.assertGreaterEqual(old.listener.fileno(), 0)
            self.assertIn('--network=none', cli.call_args_list[0].args)
            self.assertNotIn('previous', cli.call_args_list[-1].args)

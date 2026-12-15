import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ide_manager', Path(__file__).resolve().parents[1]/'manager.py')
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


class Lifecycle(unittest.TestCase):
    def test_editor_and_staging_leases(self):
        with patch.object(manager, 'running', return_value=False), patch.object(manager,'prepare') as start, patch.object(manager.time,'monotonic',return_value=100):
            for opened, staged in [(True, False), (False, True)]:
                manager.execute(dict(canvasId=37,action='ide_lease',open=opened,staged=staged))
                self.assertEqual(manager.ide_leases[37],(130,opened,staged))
            self.assertEqual(start.call_count, 2)
            with self.assertRaises(ValueError):
                manager.execute(dict(canvasId=37,action='ide_lease',open=False,staged=False))
            with patch.object(manager,'command') as stop, patch.object(manager.time,'sleep',side_effect=[None, None, StopIteration]), patch.object(manager.time,'monotonic',side_effect=[1929,1930]):
                with self.assertRaises(StopIteration): manager.reap()
                stop.assert_called_once_with('systemctl','stop','agora-runtime@37.service')

    def test_passive_container_request_does_not_extend_idle(self):
        manager.last_used[38] = 5
        with patch.object(manager,'running',return_value=True), patch.object(manager,'agent_version',return_value='v'), patch.object(Path,'exists',lambda p:p.name=='agent-version'), patch.object(Path,'read_text',return_value='v'), patch.object(manager,'exchange',return_value={}):
            manager.container_request(38,{'operation':'status'})
        self.assertEqual(manager.last_used[38],5)

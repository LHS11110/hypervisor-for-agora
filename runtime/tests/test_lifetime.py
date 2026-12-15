import importlib.util
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('lifetime_manager', Path(__file__).resolve().parents[1]/'manager.py')
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)
options = manager.options


def policy(**changes):
    return {**options.DEFAULT_LIFETIME, **changes}


class Lifetime(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        state = Path(self.folder.name)
        for name, value in (('STATE', state), ('CANVASES', state/'canvases')):
            patcher = patch.object(manager, name, value); patcher.start(); self.addCleanup(patcher.stop)
        for table in (manager.last_used, manager.ide_leases, manager.container_use, manager.locks): table.clear()

    def use(self, canvas, at):
        manager.last_used[canvas] = at; manager.locks[canvas] = threading.Lock()

    def set(self, canvas, **changes):
        return manager.execute({'canvasId': canvas, 'action': 'lifetime_set', 'lifetime': policy(**changes), 'revision': manager.settings(canvas)['revision']})

    def reap(self, now, activity=0):
        """One round at `now`: the units it stops."""
        answer = activity if callable(activity) else lambda canvas: activity
        with patch.object(manager, 'command') as command, patch.object(manager, 'container_activity', side_effect=answer), \
                patch.object(manager.time, 'sleep', side_effect=[None, StopIteration]), patch.object(manager.time, 'monotonic', return_value=now):
            with self.assertRaises(StopIteration): manager.reap()
        return [call.args[2] for call in command.call_args_list]

    def test_running_containers_keep_the_vm_and_then_the_idle_time_starts(self):
        self.use(1, 0)
        for now in range(0, 20000, 600): self.assertEqual(self.reap(now, 2), [])
        self.assertEqual(manager.container_use[1][1], 2)
        self.assertEqual(self.reap(19800+1799), [])
        self.assertEqual(self.reap(19800+1800), ['agora-runtime@1.service'])
        self.assertNotIn(1, manager.container_use)

    def test_containers_do_not_count_when_turned_off(self):
        self.use(1, 0); self.set(1, keepContainers=False)
        self.assertEqual(self.reap(1800, 3), ['agora-runtime@1.service'])

    def test_a_silent_guest_counts_as_before_for_a_while_only(self):
        self.use(1, 0); self.reap(0, 1)
        stopped, now = [], 0
        while not stopped and now < 20000:
            now += 120; stopped = self.reap(now, None)
        self.assertEqual(now, 120*manager.CONTAINER_CHECK_MISSES+1800)

    def test_idle_minutes_until_and_always(self):
        for canvas, changes in ((1, {'idleMinutes': 60}), (2, {'mode': 'always'}), (3, {'mode': 'until', 'until': int((time.time()+7200)*1000)})):
            self.use(canvas, 0); self.set(canvas, **changes)
        self.assertEqual(self.reap(3599), [])
        self.assertEqual(self.reap(3600), ['agora-runtime@1.service'])
        self.assertEqual(self.reap(10**7), [])
        with patch.object(manager.time, 'time', return_value=time.time()+7300):
            self.assertEqual(self.reap(10**7), ['agora-runtime@3.service'])

    def test_settings_are_kept_checked_and_guarded_by_the_revision(self):
        self.assertEqual(manager.settings(5)['lifetime'], options.DEFAULT_LIFETIME)
        saved = self.set(5, idleMinutes=180)
        self.assertEqual((saved['revision'], manager.settings(5)['lifetime']['idleMinutes']), (1, 180))
        with self.assertRaises(ValueError):
            manager.execute({'canvasId': 5, 'action': 'lifetime_set', 'lifetime': policy(), 'revision': 0})
        soon = int(time.time()*1000)
        for wrong in ({'idleMinutes': 7}, {'mode': 'forever'}, {'mode': 'until'}, {'mode': 'until', 'until': soon-1000}, {'mode': 'until', 'until': soon+40*86400000}, {'until': soon+1000}, {'keepContainers': 1}, {'extra': 1}):
            with self.assertRaises(ValueError, msg=str(wrong)): self.set(5, **wrong)

    def test_metrics_tell_what_keeps_the_vm(self):
        self.use(1, time.monotonic()); manager.container_use[1] = (0, 2, 0)
        with patch.object(manager, 'running', return_value=True), patch.object(manager, 'host_metrics', return_value={}):
            shown = manager.metrics_request(1, {})['lifecycle']
            self.assertEqual((shown['containers'], shown['policy']), (2, options.DEFAULT_LIFETIME))
            self.assertTrue(1790 <= shown['remainingSeconds'] <= 1800)
            self.set(1, mode='always')
            self.assertIsNone(manager.metrics_request(1, {})['lifecycle']['remainingSeconds'])

    def test_the_question_goes_only_to_an_agent_that_knows_it(self):
        directory = manager.CANVASES/'1'; directory.mkdir(parents=True)
        with patch.object(manager, 'agent_version', return_value='v2'), patch.object(manager, 'exchange', return_value={'running': 1, 'jobs': 1}) as asked:
            (directory/'agent-version').write_text('v1')
            self.assertEqual(manager.container_activity(1), 0); asked.assert_not_called()
            (directory/'agent-version').write_text('v2')
            self.assertEqual(manager.container_activity(1), 2)
            asked.side_effect = manager.Unavailable('busy')
            self.assertIsNone(manager.container_activity(1))


if __name__ == '__main__':
    unittest.main()

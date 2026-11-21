import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('manager_backups', RUNTIME / 'manager.py')
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


class UpgradeBackupTests(unittest.TestCase):
    def test_rollback_backups_cover_legacy_and_relocatable_locations(self):
        # Deleting a canvas must purge its disk from every rollback folder, wherever upgrade-guest put it.
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            legacy = state / 'backup-20261101T000000Z'
            current = state / 'backups' / 'backup-20261122T000000Z'
            legacy.mkdir()
            current.mkdir(parents=True)
            with patch.object(manager, 'STATE', state):
                self.assertEqual(set(manager.rollback_backups()), {legacy, current})

    def test_upgrade_writes_rollback_disks_under_backups_after_a_space_check(self):
        # Rollback copies of every VM disk must not land on the root disk or start without room.
        script = (RUNTIME / 'upgrade-guest').read_text()
        self.assertIn('BACKUP_ROOT="$STATE/backups"', script)
        self.assertIn('BACKUP="$BACKUP_ROOT/backup-$STAMP"', script)
        check = script.index('(( FREE >= NEEDED ))')
        for later in ('mkdir -p "$BACKUP"', 'systemctl stop agora-runtime-manager.service', 'trap cleanup EXIT'):
            self.assertLess(check, script.index(later), later)

    def test_relocation_also_moves_rollback_disks(self):
        script = (RUNTIME.parent / 'scripts' / 'relocate-runtime-storage.sh').read_text()
        self.assertIn('BSRC=/var/lib/agora-runtime/backups', script)
        # Both the fresh relocation and the already-relocated path set up the backups mount.
        self.assertEqual(script.count('relocate_backups\n') + script.count('relocate_backups;'), 2)


if __name__ == '__main__':
    unittest.main()

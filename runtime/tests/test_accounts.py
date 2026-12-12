import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('agora_accounts', Path(__file__).resolve().parents[1] / 'guest/accounts.py')
accounts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(accounts)


class AccountsTests(unittest.TestCase):

    def test_admin_tools_are_found_without_path(self):
        # The guest runner has no PATH (init execs it with the kernel's bare environment).
        with patch.dict(accounts.os.environ, {}, clear=True), patch.object(accounts.subprocess, 'run') as run:
            accounts._run('groupadd', '-f', 'agora-workspace')
        env = run.call_args.kwargs['env']
        self.assertIn('/usr/sbin', env['PATH'].split(':'))
        self.assertEqual(run.call_args.args[0], ('groupadd', '-f', 'agora-workspace'))
    def test_suggest_username_romanizes_korean_and_avoids_collisions(self):
        self.assertEqual(accounts.suggest_username('홍길동', 7), 'honggildong')
        self.assertEqual(accounts.suggest_username('Alice Kim', 8), 'alice-kim')
        self.assertEqual(accounts.suggest_username('root', 9), 'user9')
        self.assertEqual(accounts.suggest_username('alice', 10, taken={'alice', 'alice2'}), 'alice3')

    def test_upsert_creates_isolated_uids_syncs_admin_and_never_stores_plaintext_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_dir = root / 'accounts'
            reg_path = reg_dir / 'users.json'
            sudoers = root / 'sudoers'
            sudoers.parent.mkdir(parents=True, exist_ok=True)
            commands = []
            homes = []

            def fake_run(*args, input_bytes=None):
                commands.append((args, input_bytes))

            with patch.object(accounts, 'REGISTRY_DIR', reg_dir), \
                 patch.object(accounts, 'REGISTRY_PATH', reg_path), \
                 patch.object(accounts, 'SUDOERS_FILE', sudoers), \
                 patch.object(accounts, '_run', side_effect=fake_run), \
                 patch.object(accounts, '_all_system_usernames', return_value={'root'}), \
                 patch.object(accounts, '_next_available_uid', side_effect=[2000, 2001]), \
                 patch.object(accounts, '_seed_home', side_effect=lambda h, u, g: homes.append((h, u, g))), \
                 patch.object(accounts.os, 'chown'), \
                 patch.object(accounts.os, 'sync'):
                admin = accounts.upsert_account(7, is_admin=True, nickname='관리자', config={
                    'username': 'admin_kim', 'password': 'secret-pass', 'displayName': '김관리',
                    'shell': '/bin/bash', 'startDir': 'home', 'promptMode': 'displayName'
                })
                member = accounts.upsert_account(8, is_admin=False, nickname='홍길동', config={
                    'username': 'gildong', 'password': 'member-pass'
                })

                self.assertEqual(admin['uid'], 2000)
                self.assertEqual(member['uid'], 2001)
                self.assertTrue(admin['isAdmin'])
                self.assertFalse(member['isAdmin'])
                self.assertTrue(admin['passwordSet'])
                self.assertEqual(homes[0], ('/home/admin_kim', 2000, 2000))
                self.assertEqual(homes[1], ('/home/gildong', 2001, 2001))

                # Duplicate username by another owner must fail.
                with self.assertRaises(ValueError):
                    accounts.upsert_account(9, is_admin=False, nickname='Other', config={
                        'username': 'gildong', 'password': 'other-password'
                    })

                # Password was passed via chpasswd stdin only and never persisted in users.json.
                chpasswd_calls = [c for c in commands if c[0][0] == '/usr/sbin/chpasswd']
                self.assertEqual(len(chpasswd_calls), 2)
                self.assertEqual(chpasswd_calls[0][1], b'admin_kim:secret-pass\n')
                self.assertEqual(chpasswd_calls[1][1], b'gildong:member-pass\n')
                raw_registry = reg_path.read_text()
                self.assertNotIn('secret-pass', raw_registry)
                self.assertNotIn('member-pass', raw_registry)

                # Admin demotion strips sudo group cleanly.
                with patch.object(accounts, '_os_user_exists', return_value=True):
                    with self.assertRaises(ValueError):
                        accounts.upsert_account(7, is_admin=True, config={'username': 'renamed'}, active_owner_sessions=True)
                    demoted = accounts.upsert_account(7, is_admin=False, config={'shell': '/bin/sh'})
                    self.assertFalse(demoted['isAdmin'])
                    self.assertEqual(demoted['shell'], '/bin/sh')
                    usermod_groups = [c[0] for c in commands if c[0][0] == 'usermod' and '-G' in c[0]]
                    self.assertIn(('usermod', '-G', accounts.WORKSPACE_GROUP, 'admin_kim'), usermod_groups)
                    self.assertIn('%sudo ALL=(ALL:ALL) ALL', sudoers.read_text())


if __name__ == '__main__':
    unittest.main()

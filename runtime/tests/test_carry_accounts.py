import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('carry_accounts', RUNTIME / 'carry_accounts.py')
carry_accounts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(carry_accounts)


def record(owner, uid, username, **extra):
    return {'owner': owner, 'uid': uid, 'gid': uid, 'username': username, 'homeDir': f'/home/{username}',
            'displayName': '', 'shell': '/bin/bash', 'startDir': 'workspace', 'promptMode': 'username',
            'passwordSet': True, **extra}


class CarryAccountsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.old, self.new = Path(temporary.name) / 'old', Path(temporary.name) / 'new'
        for root in (self.old, self.new):
            (root / 'etc').mkdir(parents=True)
            (root / 'etc/passwd').write_text('root:x:0:0:root:/root:/bin/bash\n')
            (root / 'etc/group').write_text('root:x:0:\ndocker:x:101:\n')
            (root / 'etc/shadow').write_text('root:*:1:0:99999:7:::\n')
            (root / 'etc/gshadow').write_text('root:*::\n')
        self.registry = self.old / carry_accounts.REGISTRY
        self.registry.parent.mkdir(parents=True)

    def save(self, accounts, shadow=''):
        self.registry.write_text(json.dumps({'accounts': accounts}))
        (self.old / 'etc/shadow').write_text('root:$6$oldroot$x:1:0:99999:7:::\n' + shadow)

    def carried(self):
        return json.loads((self.new / carry_accounts.REGISTRY).read_text())['accounts']

    def lines(self, name):
        return (self.new / 'etc' / name).read_text().splitlines()

    def test_accounts_keep_uid_settings_and_password(self):
        self.save({'7': record(7, 2000, 'gildong', displayName='홍길동', shell='/bin/sh', startDir='home', promptMode='displayName'),
                   '8': record(8, 2001, 'alice')}, 'gildong:$y$j9T$salt$hash:20800:0:99999:7:::\nalice:!:20800:0:99999:7:::\n')
        self.assertEqual(carry_accounts.carry(self.old, self.new), (2, 0))
        self.assertEqual(self.carried()['7'], record(7, 2000, 'gildong', displayName='홍길동', shell='/bin/sh', startDir='home', promptMode='displayName'))
        self.assertFalse(self.carried()['8']['passwordSet'])
        self.assertIn('gildong:x:2000:2000:홍길동:/home/gildong:/bin/sh', self.lines('passwd'))
        self.assertIn('gildong:$y$j9T$salt$hash:20800:0:99999:7:::', self.lines('shadow'))
        self.assertIn('gildong:x:2000:', self.lines('group'))
        # The new image's own accounts are untouched.
        self.assertEqual(self.lines('shadow')[0], 'root:*:1:0:99999:7:::')
        self.assertEqual((self.new / carry_accounts.REGISTRY).stat().st_mode & 0o777, 0o600)

    def test_name_claimed_by_the_new_image_is_changed_not_lost(self):
        self.save({'7': record(7, 2000, 'docker')}, 'docker:$y$hash:1:0:99999:7:::\n')
        carry_accounts.carry(self.old, self.new)
        self.assertEqual((self.carried()['7']['username'], self.carried()['7']['homeDir']), ('docker2', '/home/docker'))
        self.assertIn('docker2:$y$hash:1:0:99999:7:::', self.lines('shadow'))

    def test_tampered_records_cannot_inject_or_open_accounts(self):
        self.save({'1': record(1, 0, 'evil'), '2': record(2, 2000, 'a:b'), '3': 'x', '../4': record(4, 2001, 'four'),
                   '5': record(5, 2002, 'five', displayName='x\nroot2::0:0::/:/bin/sh', homeDir='/etc'),
                   '6': record(6, 2002, 'six')}, 'five::1:0:99999:7:::\n')
        self.assertEqual(carry_accounts.carry(self.old, self.new), (1, 5))
        self.assertEqual(len(self.lines('passwd')), 2)
        self.assertEqual(self.lines('passwd')[1].split(':')[2:4] + self.lines('passwd')[1].split(':')[5:], ['2002', '2002', '/home/five', '/bin/bash'])
        self.assertIn('five:!:1:0:99999:7:::', self.lines('shadow'))

    def test_links_and_pipes_on_the_old_disk_are_never_followed(self):
        outside = self.old.parent / 'host-shadow'
        outside.write_text('gildong:$6$host$secret:1:0:99999:7:::\n')
        self.save({'7': record(7, 2000, 'gildong')})
        (self.old / 'etc/shadow').unlink()
        (self.old / 'etc/shadow').symlink_to(outside)
        carry_accounts.carry(self.old, self.new)
        self.assertNotIn('host', (self.new / 'etc/shadow').read_text())
        (self.old / 'etc').rename(self.old / 'etc2')
        (self.old / 'etc').symlink_to(self.old.parent)
        self.assertIsNone(carry_accounts.read_untrusted(self.old, 'etc/host-shadow'))
        self.registry.unlink()
        os.mkfifo(self.registry)
        self.assertEqual(carry_accounts.registry_accounts(self.old), {})

    def test_disks_without_accounts_are_left_alone(self):
        self.assertEqual(carry_accounts.carry(self.old, self.new), (0, 0))
        self.registry.write_text('not json')
        self.assertEqual(carry_accounts.carry(self.old, self.new), (0, 0))
        self.assertFalse((self.new / carry_accounts.REGISTRY).exists())

    def test_upgrade_carries_accounts_and_homes_before_replacing_a_disk(self):
        script = (RUNTIME / 'upgrade-guest').read_text()
        swap = script.index('mv "$directory/guest.next" "$directory/guest.raw"')
        for step in ('KEEP+=(home)', 'runtime/carry_accounts.py" "$TEMP/old" "$TEMP/new"'):
            self.assertLess(script.index(step), swap)
        self.assertLess(script.index('\nROOT='), script.index('runtime/carry_accounts.py'))


if __name__ == '__main__':
    unittest.main()

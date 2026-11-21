import ast,re,unittest
from pathlib import Path

RUNTIME=Path(__file__).resolve().parents[1]

def manager_agent_files():
    tree=ast.parse((RUNTIME/'manager.py').read_text())
    for node in ast.walk(tree):
        if isinstance(node,ast.FunctionDef) and node.name=='agent_version':
            for inner in ast.walk(node):
                if isinstance(inner,ast.Tuple) and all(isinstance(e,ast.Constant) for e in inner.elts):
                    return {e.value for e in inner.elts}
    raise AssertionError('agent_version file list not found')

class InstallManifestTest(unittest.TestCase):
    def test_install_ships_every_guest_file_the_manager_hashes(self):
        # A missing file makes agent_version() return None, silently skipping guest agent refreshes.
        installed=set(re.findall(r'runtime/guest/([\w.-]+)',(RUNTIME/'install').read_text()))
        self.assertLessEqual(manager_agent_files(),installed)

    def test_unit_verification_runs_generators(self):
        # fstab-generated mounts (relocated canvases storage) are invisible to an offline verify.
        for script in ('install','upgrade-guest'):
            for line in (RUNTIME/script).read_text().splitlines():
                if line.startswith('systemd-analyze verify'):
                    self.assertIn('--generators=yes',line,script)

if __name__=='__main__':unittest.main()

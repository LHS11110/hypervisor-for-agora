import ast,unittest
from pathlib import Path
class AgentManifestTests(unittest.TestCase):
 def test_manager_and_updater_hash_the_same_guest_files(self):
  root=Path(__file__).resolve().parents[1]
  def manifest(name):
   tree=ast.parse((root/name).read_text())
   for node in ast.walk(tree):
    if isinstance(node,ast.Tuple) and all(isinstance(n,ast.Constant) and isinstance(n.value,str) for n in node.elts):
     values=tuple(n.value for n in node.elts)
     if 'runner.py' in values and 'workspace-crdt.cjs' in values:return values
   self.fail('Guest manifest not found')
  self.assertEqual(manifest('manager.py'),manifest('agent_update.py'))
  self.assertIn('proof_notebook.py',manifest('manager.py'))
if __name__=='__main__':unittest.main()

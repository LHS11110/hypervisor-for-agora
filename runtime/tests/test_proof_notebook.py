import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'guest'))
from proof_notebook import ProofNotebook
class ProofTests(unittest.TestCase):
 def test_lean_definitions_and_failure_rollback(self):
  p=ProofNotebook();self.assertEqual(p.execute('n','%%lean4 a\ndef addOne (n : Nat) := n + 1')['exitCode'],0)
  self.assertEqual(p.execute('n','%%lean4 b\nexample : addOne 1 = 2 := by rfl')['exitCode'],0)
  self.assertNotEqual(p.execute('n','%%lean4 a\ndef broken := unknown_name')['exitCode'],0)
  self.assertEqual(p.execute('n','%%lean4 b\nexample : addOne 2 = 3 := by rfl')['exitCode'],0)
  p.reset('n');self.assertNotEqual(p.execute('n','%%lean4 b\nexample : addOne 2 = 3 := by rfl')['exitCode'],0)
 def test_rocq_definitions_and_failure(self):
  p=ProofNotebook();self.assertEqual(p.execute('n','%%rocq a\nDefinition addOne (n : nat) := n + 1.')['exitCode'],0)
  self.assertEqual(p.execute('n','%%rocq b\nExample check : addOne 1 = 2. Proof. reflexivity. Qed.')['exitCode'],0)
  self.assertNotEqual(p.execute('n','%%rocq b\nExample check : addOne 1 = 3. Proof. reflexivity. Qed.')['exitCode'],0)
 def test_real_goal_reports(self):
  p=ProofNotebook()
  lean=p.execute('goals','%%lean4 test\nexample (n : Nat) : n = n := by\n  rfl')
  rocq=p.execute('goals','%%rocq test\nExample t : forall n : nat, n = n.\nProof.\nintro n.\nreflexivity.\nQed.')
  self.assertIn('⊢ n = n',lean['outputs'][0]['data']['text/html'])
  self.assertIn('1 goal',rocq['outputs'][0]['data']['text/html'])
  self.assertIn('No more goals',rocq['outputs'][0]['data']['text/html'])
  self.assertIn('증명 소스',lean['outputs'][0]['data']['text/html'])
if __name__=='__main__':unittest.main()

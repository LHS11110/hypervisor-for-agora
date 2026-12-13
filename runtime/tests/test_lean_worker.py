import importlib.util,io,json,os,shutil,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'guest'))
spec=importlib.util.spec_from_file_location('lean_worker',ROOT/'guest/lean_worker.py');lean=importlib.util.module_from_spec(spec);spec.loader.exec_module(lean)
import runtime_options as options
INSTALLED=Path('/usr/local/lib/agora-hypervisor/guest/proof-tools/lean')

class LeanWorkerTests(unittest.TestCase):
 def test_catalog_offers_lean_with_bounded_options(self):
  config=options.normalize('lean4')
  self.assertEqual((config['engine'],config['entry'],config['maxHeartbeats']),('lean4','auto','200000'))
  for bad in ({'entry':'--run'},{'maxHeartbeats':'0'},{'maxHeartbeats':'1 -D x=1'},{'engine':'/bin/sh'}):
   with self.assertRaises((ValueError,TypeError)):options.normalize('lean4',bad)
  self.assertEqual(lean.option_flags(config),['-D','maxHeartbeats=200000'])

 def test_auto_runs_only_files_with_a_top_level_main(self):
  auto=options.normalize('lean4')
  for code in ('def main : IO Unit := pure ()','@[export x] partial def main (args : List String) : IO UInt32 := pure 0','  unsafe def main : IO Unit := pure ()'):
   self.assertTrue(lean.runs_main(code,auto),code)
  for code in ('theorem t : 1 = 1 := rfl','def mainly : Nat := 1','#eval 1 -- see def main below'):
   self.assertFalse(lean.runs_main(code,auto),code)
  self.assertFalse(lean.runs_main('def main : IO Unit := pure ()',options.normalize('lean4',{'entry':'check'})))
  self.assertTrue(lean.runs_main('#eval 1',options.normalize('lean4',{'entry':'run'})))

 def test_summary_separates_errors_and_unfinished_proofs(self):
  self.assertIn('실패',lean.summary(1,'error: unsolved goals'))
  self.assertIn('sorry',lean.summary(0,"Main.lean:1:8: warning: declaration uses 'sorry'"))
  self.assertIn('통과',lean.summary(0,'1024\n'))

 def test_runner_starts_lean_worker_and_precompiled_builds_native_program(self):
  runner_spec=importlib.util.spec_from_file_location('lean_runner',ROOT/'guest/runner.py');runner=importlib.util.module_from_spec(runner_spec)
  runner_spec.loader.exec_module(runner)
  command,env=runner.worker_command('lean4',None,'3')
  self.assertEqual(command[2:4],['/usr/local/lib/lean_worker.py','3'])
  self.assertTrue(env['PATH'].startswith('/opt/agora/proof/lean/bin:'))
  self.assertIn('lean4',runner.LANGUAGES)
  artifact_spec=importlib.util.spec_from_file_location('lean_artifact',ROOT/'guest/artifact_worker.py');artifact=importlib.util.module_from_spec(artifact_spec);artifact_spec.loader.exec_module(artifact)
  source,build,run=artifact.commands('lean4',options.normalize('lean4',{'executionMode':'precompiled'}),Path('/w/x'),'def main : IO Unit := pure ()')
  self.assertEqual((source.name,build[3],run),('Main.lean','--build',['/w/x/program']))

 @unittest.skipUnless((INSTALLED/'bin/lean').is_file(),'Lean toolchain is not installed on this host')
 def test_checks_proofs_and_runs_programs_with_the_installed_toolchain(self):
  with tempfile.TemporaryDirectory() as work,patch.object(lean,'LEAN',INSTALLED),patch.object(lean,'WORK',Path(work)):
   def handle(code,stdin=None,**config):
    output=io.BytesIO()
    class Out:
     buffer=output
     def write(self,text):output.write(text.encode())
     def flush(self):pass
    environ={}
    if stdin is not None:
     fd=os.memfd_create('stdin');os.write(fd,stdin);os.lseek(fd,0,0);environ['AGORA_STDIN_FD']=str(fd)
    with patch.object(lean.sys,'stdout',Out()),patch.dict(os.environ,environ):
     status=lean.handle(options.normalize('lean4',config),{'code':code,'stdinProvided':stdin is not None})
    return status,output.getvalue().decode()
   status,output=handle('theorem t (a b : Nat) : a + b = b + a := Nat.add_comm a b\n#eval 2 ^ 10')
   self.assertEqual(status,0);self.assertIn('1024',output);self.assertIn('통과',output)
   status,output=handle('example (p q : Prop) (hp : p) : p ∧ q := by\n  constructor\n  exact hp')
   self.assertEqual(status,1);self.assertIn('unsolved goals',output);self.assertIn('⊢ q',output)
   status,output=handle('def main : IO Unit := do\n  let line ← (← IO.getStdin).getLine\n  IO.println s!"hi {line.trim}"',stdin=b'lean\n')
   self.assertEqual((status,output.strip()),(0,'hi lean'))

if __name__=='__main__':unittest.main()

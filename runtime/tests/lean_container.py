"""Run as UID 1000 inside the guest image. Real Lean worker and toolchain, no mocks."""
import importlib.util,json,os,socket,subprocess,sys,unittest
sys.path.insert(0,'/usr/local/lib')
spec=importlib.util.spec_from_file_location('runner','/usr/local/lib/agora-runner.py');runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
import artifact_worker
import runtime_options as options
PROGRAM='def fib : Nat → Nat\n  | 0 => 0 | 1 => 1 | n + 2 => fib n + fib (n + 1)\ndef main : IO Unit := do\n  let line ← (← IO.getStdin).getLine\n  IO.println s!"hello {line.trim}, fib 20 = {fib 20}"'
class LeanTests(unittest.TestCase):
 def start(self,config=None):
  self.control,child=socket.socketpair();self.control.settimeout(60);self.input_fd=os.memfd_create('test-stdin')
  command,env=runner.worker_command('lean4',config,str(child.fileno()));env['AGORA_STDIN_FD']=str(self.input_fd)
  self.process=subprocess.Popen(command,env=env,cwd='/workspace',stdin=self.input_fd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,pass_fds=(child.fileno(),self.input_fd));child.close()
  process,control,input_fd=self.process,self.control,self.input_fd
  def cleanup():
   process.kill();process.wait();process.stdout.close();control.close();os.close(input_fd)
  self.addCleanup(cleanup)
 def cell(self,code,stdin=None):
  os.ftruncate(self.input_fd,0);os.lseek(self.input_fd,0,0)
  if stdin is not None:os.write(self.input_fd,stdin.encode())
  os.lseek(self.input_fd,0,0)
  self.control.sendall((json.dumps({'code':code,'stdinProvided':stdin is not None})+'\n').encode());reply=b''
  while not reply.endswith(b'\n'):reply+=self.control.recv(1024)
  os.set_blocking(self.process.stdout.fileno(),False);output=b''
  while True:
   try:chunk=os.read(self.process.stdout.fileno(),65536)
   except BlockingIOError:break
   if not chunk:break
   output+=chunk
  return json.loads(reply)['exitCode'],output.decode()
 def test_proofs_are_checked_and_programs_run(self):
  self.start()
  status,output=self.cell('theorem comm (a b : Nat) : a + b = b + a := Nat.add_comm a b\n#eval 2 ^ 10\n#check comm')
  self.assertEqual(status,0,output);self.assertIn('1024',output);self.assertIn('comm (a b : Nat) : a + b = b + a',output);self.assertIn('✓',output)
  status,output=self.cell('example (p q : Prop) (hp : p) : p ∧ q := by\n  constructor\n  exact hp')
  self.assertEqual(status,1);self.assertIn('unsolved goals',output);self.assertIn('⊢ q',output)
  status,output=self.cell('theorem later (p : Prop) : p := by sorry')
  self.assertEqual(status,0);self.assertIn('sorry',output)
  status,output=self.cell(PROGRAM,stdin='guest\n')
  self.assertEqual((status,output.strip()),(0,'hello guest, fib 20 = 6765'))
 def test_heartbeat_limit_and_check_only(self):
  self.start({'entry':'check','maxHeartbeats':'200000'})
  status,output=self.cell(PROGRAM)
  self.assertEqual(status,0,output);self.assertNotIn('hello',output)
 def test_precompiled_program_is_native(self):
  config=options.normalize('lean4',{'executionMode':'precompiled'})
  self.assertEqual(artifact_worker.handle('lean4',config,{'code':PROGRAM}),1)
  self.assertEqual(artifact_worker.handle('lean4',config,{'code':PROGRAM,'action':'build'}),0)
  self.assertTrue((artifact_worker.artifact_path('lean4',config,PROGRAM)/'program').is_file())
  self.assertEqual(artifact_worker.handle('lean4',config,{'code':'theorem t : 1 = 1 := rfl','action':'build'}),1)
if __name__=='__main__':unittest.main()

"""Exercise the guest's wire protocol against rustc with isolated build caches."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

GUEST = Path(__file__).resolve().parents[1] / 'guest'
sys.path.insert(0,str(GUEST))
import runner
from notebook import NotebookService
from unittest.mock import patch

CODE = '''fn main() {
    let mut line = String::new();
    std::io::stdin().read_line(&mut line).unwrap();
    let values: Vec<i32> = vec![1, line.trim().parse().unwrap()];
    println!("{}", values.iter().sum::<i32>());
}'''


class RustWorkerTests(unittest.TestCase):
    def test_options_and_notebook(self):
        with self.assertRaises(ValueError):
            runner.options.normalize('rust', {'edition':'2021 --emit=asm'})
        with patch.object(runner,'execute',return_value=dict(exitCode=0,output='42',timedOut=False,truncated=False)) as run:
            result=NotebookService(runner).handle(dict(action='notebook',notebook='n',operation='execute',runtime={},code='%%rust test\n'+CODE))
            run.assert_called_once_with({'language':'rust','code':CODE})
            self.assertEqual(result['outputs'][0]['text'],'42')

    @unittest.skipUnless(Path('/usr/bin/rustc').is_file(), 'requires guest rustc')
    def test_program_and_precompiled(self):
        for mode in ('interactive','precompiled'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                with tempfile.TemporaryFile() as stdin:
                    stdin.write(b'41\n')
                    stdin.seek(0)
                    parent,child=socket.socketpair()
                    with parent,child:
                        cmd,_=runner.worker_command('rust',{'executionMode':mode},str(child.fileno()))
                        script=GUEST/Path(cmd[2]).name
                        local=Path(tmp)/script.name
                        local.write_text(script.read_text().replace('/workspace/',tmp+'/'))
                        env={**os.environ,'PYTHONPATH':str(GUEST),'AGORA_STDIN_FD':str(stdin.fileno())}
                        with subprocess.Popen([sys.executable,'-u',str(local),*cmd[3:]],cwd=tmp,pass_fds=(child.fileno(),stdin.fileno()),env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT) as worker:
                            child.close()
                            actions=['execute','build','execute'] if mode=='precompiled' else ['execute','execute']
                            for action in actions:
                                parent.sendall(json.dumps(dict(action=action,code=CODE,stdinProvided=True)).encode()+b'\n')
                            # A rejected build must report diagnostics and never run stale code.
                            bad_action='build' if mode=='precompiled' else 'execute'
                            parent.sendall(json.dumps(dict(action=bad_action,code='fn main(){let n: u32 = "bad";}')).encode()+b'\n')
                            parent.shutdown(socket.SHUT_WR)
                            output=worker.communicate(timeout=30)[0].decode()
                            self.assertEqual(worker.returncode,0,output)
                            with parent.makefile('rb') as replies:
                                codes=[json.loads(line)['exitCode'] for line in replies]
                            self.assertNotEqual(codes.pop(),0,output)
                            self.assertIn('E0308',output)
                            self.assertEqual(codes,[1,0,0] if mode=='precompiled' else [0,0],output)
                            self.assertEqual(output.splitlines().count('42'),1 if mode=='precompiled' else 2)

if __name__=='__main__':
    unittest.main()

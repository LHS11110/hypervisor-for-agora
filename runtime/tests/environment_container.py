"""Variables in every language through runner.execute, inside the guest image.

docker run --rm --privileged --cgroupns=private -v "$PWD/guest:/src:ro" -v "$PWD/tests:/tests:ro" \\
  --entrypoint bash agora-runtime-guest:local -c 'for f in /src/*.py /src/*.cjs; do n=${f##*/}; [ "$n" = runner.py ] && n=agora-runner.py; cp "$f" /usr/local/lib/$n; done; python3 /tests/environment_container.py'
"""
import importlib.util,os,sys,unittest
from pathlib import Path
root=Path('/sys/fs/cgroup');(root/'test').mkdir(exist_ok=True)
for pid in (root/'cgroup.procs').read_text().split():
 try:(root/'test/cgroup.procs').write_text(pid)
 except OSError:pass
(root/'cgroup.subtree_control').write_text('+memory +pids +cpu')
spec=importlib.util.spec_from_file_location('runner','/usr/local/lib/agora-runner.py');runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
runner.resource_limits=lambda:runner.options.resource_template(runner.options.DEFAULT_RESOURCE_TEMPLATE)

VALUE="값 'one' \"two\" $HOME = `x`"
CODE={
 'python':'import os\nprint(os.environ.get("TOKEN","none"))',
 'javascript':'console.log(require("node:process").env.TOKEN ?? "none")',
 'bash':'printf "%s\\n" "${TOKEN-none}"',
 'c':'#include <stdio.h>\n#include <stdlib.h>\nint main(){const char*v=getenv("TOKEN");puts(v?v:"none");return 0;}',
 'cpp':'#include <cstdlib>\n#include <iostream>\nint main(){auto v=std::getenv("TOKEN");std::cout<<(v?v:"none")<<"\\n";return 0;}',
 'java':'class Main{public static void main(String[] a){String v=System.getenv("TOKEN");System.out.println(v==null?"none":v);}}',
 'lean4':'def main : IO Unit := do IO.println ((← IO.getEnv "TOKEN").getD "none")',
}
class EnvironmentTests(unittest.TestCase):
 def tearDown(self):runner.reset()
 def run_code(self,language,code,env=None,runtime=None,**more):
  result=runner.execute({'language':language,'code':code,**({'env':env} if env is not None else {}),**({'runtime':runtime} if runtime else {}),**more})
  self.assertEqual((result.get('exitCode'),result.get('environmentReset')),(0,False),(language,result))
  return result['output'].strip()
 def check(self,language,runtime=None):
  for env,wanted in ((None,'none'),({'TOKEN':VALUE},VALUE),({'TOKEN':'second'},'second'),({'OTHER':'x'},'none'),({'TOKEN':VALUE},VALUE),(None,'none')):
   self.assertEqual(self.run_code(language,CODE[language],env,runtime),wanted,(language,runtime,env))
 def test_stored_engines(self):
  for language in CODE:
   with self.subTest(language=language):self.check(language)
 def test_other_workers(self):
  for language,engine in (('cpp','gcc14'),('c','gcc14'),('cpp','clang21')):
   with self.subTest(language=language,engine=engine):self.check(language,{'engine':engine})
 def test_precompiled(self):
  for language in ('python','javascript','bash','c','java'):
   with self.subTest(language=language):
    runtime={'executionMode':'precompiled'};self.run_code(language,CODE[language],None,runtime,action='build');self.check(language,runtime)
 def test_names_survive_where_the_environment_can_change(self):
  for language,first,then in (('python','kept=41','import os;print(kept+int(os.environ["N"]))'),('javascript','var kept=41','console.log(kept+Number(process.env.N))'),('bash','kept=41','echo $((kept+N))')):
   with self.subTest(language=language):
    self.run_code(language,first);self.assertEqual(self.run_code(language,then,{'N':'1'}),'42')
 def test_a_replaced_default_returns(self):
  self.assertEqual(self.run_code('python','import os;print(os.environ["LANG"])',{'LANG':'ko_KR.UTF-8'}),'ko_KR.UTF-8')
  self.assertEqual(self.run_code('python','import os;print(os.environ["LANG"])'),'C.UTF-8')
  self.assertEqual(self.run_code('bash','echo $LANG',{'LANG':'ko'}).splitlines()[-1],'ko');self.assertEqual(self.run_code('bash','echo $LANG'),'C.UTF-8')
 def test_child_processes_inherit(self):
  self.assertEqual(self.run_code('python','import subprocess;print(subprocess.run(["printenv","TOKEN"],capture_output=True,text=True).stdout,end="")',{'TOKEN':'child'}),'child')
if __name__=='__main__':unittest.main()

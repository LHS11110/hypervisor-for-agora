"""Unprivileged Lean 4 worker for code objects: checks a file as a proof assistant
does, or runs its `main` as a program. One request per line on the control socket."""
import hashlib,json,os,re,shutil,socket,subprocess,sys,tempfile,traceback
from pathlib import Path

LEAN=Path('/opt/agora/proof/lean')
WORK=Path('/workspace/.lean-cache')
# A top-level `def main` (attributes and modifiers allowed) makes the file a program.
MAIN=re.compile(r'^[ \t]*(?:@\[[^\]\n]*\][ \t]*)?(?:(?:private|protected|partial|unsafe|noncomputable)[ \t]+)*def[ \t]+main\b',re.M)
SORRY="declaration uses 'sorry'"

def tool(name='lean'):
 path=LEAN/'bin'/name
 if path.is_file():return str(path)
 found=shutil.which(name)
 if found:return found
 raise FileNotFoundError('Lean 4 실행 도구가 이 VM에 설치되어 있지 않습니다. VM 증명 도구 구성을 확인해주세요.')

def environment(variables=None):
 return {**os.environ,**(variables or {}),'PATH':f'{LEAN}/bin:'+os.environ.get('PATH','/usr/bin:/bin')}

def runs_main(code,config):
 return config['entry']=='run' or (config['entry']=='auto' and bool(MAIN.search(code)))

def option_flags(config):
 return ['-D',f"maxHeartbeats={config['maxHeartbeats']}"]

def stream(command,cwd,stdin,variables=None):
 """Run `command`, forwarding its output as it comes; returns (exit code, output)."""
 process=subprocess.Popen(command,cwd=cwd,env=environment(variables),stdin=stdin,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
 seen=bytearray()
 with process.stdout:
  for chunk in iter(lambda:process.stdout.read1(8192),b''):
   sys.stdout.buffer.write(chunk);sys.stdout.flush()
   if len(seen)<262144:seen.extend(chunk)
 return process.wait(),seen.decode(errors='replace')

def summary(status,output):
 if status!=0:return '✗ Lean 검사 실패: 위 오류를 확인하세요.'
 if SORRY in output:return '△ Lean 검사 통과 · sorry가 남아 있어 증명이 완성되지 않았습니다.'
 return '✓ Lean 검사 통과 · 오류 없음'

def handle(config,request):
 code=request['code']
 WORK.mkdir(parents=True,exist_ok=True)
 with tempfile.TemporaryDirectory(dir=WORK) as directory:
  Path(directory,'Main.lean').write_text(code)
  if runs_main(code,config):
   source='/proc/self/fd/'+os.environ['AGORA_STDIN_FD'] if request.get('stdinProvided') and 'AGORA_STDIN_FD' in os.environ else '/dev/null'
   with open(source,'rb') as stdin:status,_=stream([tool(),*option_flags(config),'--run','Main.lean'],directory,stdin,request.get('env'))
   return status
  status,output=stream([tool(),*option_flags(config),'Main.lean'],directory,subprocess.DEVNULL,request.get('env'))
  if output and not output.endswith('\n'):print()
  print(summary(status,output),flush=True)
  return status

def build(directory,config):
 """Precompiled mode (artifact_worker.py): compile Main.lean in `directory` to a native `program`."""
 code=Path(directory,'Main.lean').read_text()
 if not MAIN.search(code):
  print('사전 빌드에는 main 정의가 필요합니다. 예: def main : IO Unit := IO.println "hello"',flush=True);return 1
 status,_=stream([tool(),*option_flags(config),'-c','program.c','Main.lean'],directory,subprocess.DEVNULL)
 if status:return status
 status,_=stream([tool('leanc'),'-O2','program.c','-o','program'],directory,subprocess.DEVNULL)
 return status

if __name__=='__main__':
 import runtime_options as options
 if sys.argv[1]=='--build':
  raise SystemExit(build(sys.argv[2],options.normalize('lean4',json.loads(sys.argv[3]))))
 control=socket.socket(fileno=int(sys.argv[1]));config=options.normalize('lean4',json.loads(sys.argv[2]))
 for line in control.makefile('rb'):
  try:status=handle(config,json.loads(line))
  except Exception as error:
   print(error if isinstance(error,FileNotFoundError) else traceback.format_exc(),flush=True);status=1
  sys.stdout.flush();sys.stderr.flush();control.sendall(json.dumps({'exitCode':status}).encode()+b'\n')

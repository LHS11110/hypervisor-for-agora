"""Run as root inside the guest image (privileged test container). Real Podman, no mocks.

Prepares cgroups like the guest init, then drives the container service through
registry and Dockerfile images, exec, logs, stop, image removal and cleanup.
"""
import importlib.util,os,time,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('agora_containers','/usr/local/lib/containers.py');containers=importlib.util.module_from_spec(spec);spec.loader.exec_module(containers)
ROOT=Path('/sys/fs/cgroup')

def guest_cgroups():
 # The VM init owns the real cgroup root; a test container must first leave it.
 init=ROOT/'test-init';init.mkdir(exist_ok=True);(init/'cgroup.procs').write_text(str(os.getpid()))
 (ROOT/'cgroup.subtree_control').write_text('+cpu +memory +pids')

class ContainerServiceIntegration(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  guest_cgroups();cls.service=containers.ContainerService(limits={'vcpus':1,'workerMemoryMiB':768,'pids':64});cls.service.setup()
 def wait(self,identifier):
  for _ in range(600):
   state=self.service.handle({'operation':'status','containers':[identifier],'images':[]})['containers'][identifier]
   if state.get('job',{}).get('status') not in ('queued','pulling','building','starting'):return state
   time.sleep(.5)
  self.fail('container job did not finish')
 def test_lifecycle(self):
  s=self.service.handle;registry={'source':'registry','reference':'alpine:3.20'}
  s({'operation':'start','container':'box','image':registry,'env':['GREETING=hi']})
  state=self.wait('box');self.assertEqual(state['status'],'running',state);self.assertEqual(state['image'],'docker.io/library/alpine:3.20')
  out=s({'operation':'exec','container':'box','command':'echo $GREETING; cat /proc/self/uid_map'})
  self.assertEqual(out['exitCode'],0,out);self.assertIn('hi',out['output'])
  outside=int(out['output'].split()[2]);self.assertGreaterEqual(outside,1000000,'container root must not be VM root')
  self.assertTrue(Path('/sys/fs/cgroup/agora-containers').is_dir())
  self.assertTrue(s({'operation':'exec','container':'box','command':'sleep 30'})['timedOut'])
  dockerfile={'source':'dockerfile','dockerfile':'FROM docker.io/library/alpine:3.20\nRUN apk add --no-cache jq >/dev/null\n'}
  s({'operation':'start','container':'box','image':dockerfile,'command':'echo started; exec sleep 3600'})
  state=self.wait('box');self.assertEqual(state['status'],'running',state);self.assertTrue(state['image'].startswith('localhost/agora-dockerfile:'),state)
  self.assertIn('jq-',s({'operation':'exec','container':'box','command':'jq --version'})['output'])
  self.assertIn('started',s({'operation':'logs','container':'box','tail':20})['output'])
  images=s({'operation':'status','containers':[],'images':[state['image'],'alpine:3.20','alpine:0.0-missing']})['images']
  self.assertEqual(images[state['image']]['status'],'ready');self.assertEqual(images['alpine:3.20']['status'],'ready');self.assertEqual(images['alpine:0.0-missing']['status'],'missing')
  self.assertEqual(s({'operation':'stop','container':'box'}),{'stopped':True})
  self.assertEqual(self.wait('box')['status'],'exited')
  self.assertEqual(self.service.respond({'operation':'image_remove','image':dockerfile})['error'],'CONTAINER_REQUEST_INVALID')
  self.assertTrue(s({'operation':'remove','container':'box'})['removed'])
  self.assertEqual(self.wait('box')['status'],'missing')
  self.assertTrue(s({'operation':'image_remove','image':dockerfile})['removed'])
  self.assertEqual(s({'operation':'image_prepare','image':{'source':'registry','reference':'alpine:3.20'}})['status'],'ready')
 def test_missing_image_fails_without_creating_a_container(self):
  self.service.handle({'operation':'start','container':'ghost','image':{'source':'registry','reference':'agora-test/does-not-exist-image:1'}})
  state=self.wait('ghost');self.assertEqual(state['status'],'missing');self.assertEqual(state['job']['status'],'error');self.assertTrue(state['job']['error'])

if __name__=='__main__':unittest.main()

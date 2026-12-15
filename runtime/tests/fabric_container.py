"""Run as root inside the guest image (privileged test container). Real Podman, ip and nft; no mocks.

Draws two switches joined by a router, a NAT router to the Internet, a load
balancer in front of two web containers and an ACL on the client's port, then
checks routing, balancing, health checks, ACL verdicts, isolation and rebuild.
"""
import importlib.util,os,subprocess,time,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('agora_containers','/usr/local/lib/containers.py');containers=importlib.util.module_from_spec(spec);spec.loader.exec_module(containers)
fabric=containers.fabric
ROOT=Path('/sys/fs/cgroup')
WEB='mkdir -p /www && echo "$NAME" > /www/index.html && httpd -p 9000 -h /www && exec httpd -f -p 8080 -h /www'
IMAGE={'source':'registry','reference':'busybox:1.36'}
# Alpine's ping falls back to unprivileged ICMP (ping_group_range); busybox's insists on a raw socket.
CLIENT={'source':'registry','reference':'alpine:3.20'}

def guest_cgroups():
 init=ROOT/'test-init';init.mkdir(exist_ok=True);(init/'cgroup.procs').write_text(str(os.getpid()))
 (ROOT/'cgroup.subtree_control').write_text('+cpu +memory +pids')

def drawn(backends=('c2','c3'),acl_rules=None):
 rules=acl_rules if acl_rules is not None else [{'action':'deny','direction':'out','protocol':'tcp','ports':[9000,9000]},{'action':'deny','direction':'in','protocol':'icmp'}]
 return {
  'switches':[{'id':'swA','name':'front'},{'id':'swB','name':'back','cidr':'192.168.50.0/24'}],
  'routers':[{'id':'r1','name':'core','nat':False},{'id':'r2','name':'edge','nat':True}],
  'containers':[{'id':'c1','name':'client'},{'id':'c2','name':'web-one'},{'id':'c3','name':'web-two'},{'id':'c4','name':'pinger'}],
  'balancers':[{'id':'lb','name':'web','algorithm':'round-robin','health':True,'ports':[{'protocol':'tcp','port':80,'target':8080}],'backends':list(backends)}],
  'acls':[{'id':'acl','name':'guard','default':'allow','rules':rules}],
  'links':[{'node':'c1','switch':'swA','acl':'acl'},{'node':'lb','switch':'swA'},{'node':'r1','switch':'swA'},{'node':'r1','switch':'swB'},
           {'node':'r2','switch':'swB'},{'node':'c2','switch':'swB'},{'node':'c3','switch':'swB'},{'node':'c4','switch':'swB'}]}

class FabricIntegration(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  guest_cgroups();cls.service=containers.ContainerService(limits={'vcpus':1,'workerMemoryMiB':768,'pids':64});cls.service.setup()
  fabric.HEALTH_INTERVAL=1
 def s(self,request):
  result=self.service.respond(request);self.assertNotIn('error',result,result);return result
 def wait(self,identifier):
  for _ in range(600):
   state=self.service.handle({'operation':'status','containers':[identifier],'images':[]})['containers'][identifier]
   if state.get('job',{}).get('status') not in ('queued','pulling','building','starting'):return state
   time.sleep(.5)
  self.fail('container job did not finish')
 def run_in(self,identifier,command):
  return self.s({'operation':'exec','container':identifier,'command':command})
 def fetch(self,identifier,url):
  return self.run_in(identifier,f'wget -qO- -T 3 {url} 2>&1')['output'].strip()

 def test_network_functions(self):
  topology=drawn()
  for identifier,env in (('c2',['NAME=c2']),('c3',['NAME=c3'])):
   self.s({'operation':'start','container':identifier,'image':IMAGE,'command':WEB,'env':env,'topology':topology,'basis':1})
   state=self.wait(identifier);self.assertEqual(state['status'],'running',state)
  for identifier in ('c1','c4'):
   self.s({'operation':'start','container':identifier,'image':CLIENT,'command':'exec sleep 3600','topology':topology,'basis':1})
   self.assertEqual(self.wait(identifier)['status'],'running')
  self.assertEqual(self.service.containers()['c1']['network'],'isolated')
  summary=self.s({'operation':'status','containers':['c1'],'images':[],'network':True})['network']
  self.assertEqual(summary['containers']['c1']['networks'][0]['ip'],'10.88.1.10',summary)
  self.assertEqual(summary['balancers']['lb']['vips'],['10.88.1.11'])

  # addresses, names and routes inside the container; it cannot change them
  self.assertIn('10.88.1.10/24',self.run_in('c1','ip -4 addr')['output'])
  self.assertIn('web-one',self.run_in('c1','cat /etc/hosts')['output'])
  self.assertNotEqual(self.run_in('c1','ip addr add 10.88.1.99/24 dev n'+fabric.short('swA'))['exitCode'],0)
  self.assertNotEqual(self.run_in('c1','nft list ruleset 2>&1 || ip link set lo down')['exitCode'],0)

  # routing through r1 between switches
  for _ in range(20):
   if self.fetch('c1','http://web-one:8080')=='c2':break
   time.sleep(.5)
  self.assertEqual(self.fetch('c1','http://web-one:8080'),'c2')

  # balancing over both backends
  seen={self.fetch('c1','http://web/') for _ in range(6)}
  self.assertEqual(seen,{'c2','c3'})

  # ACL: outbound tcp 9000 dropped; inbound ping dropped but replies to its own pings pass
  self.assertNotEqual(self.fetch('c1','http://web-one:9000'),'c2')
  pinged=self.run_in('c1','ping -c 1 -W 2 pinger');self.assertEqual(pinged['exitCode'],0,pinged)
  self.assertEqual(self.run_in('c4','ping -c 1 -W 2 192.168.50.10')['exitCode'],0)
  self.assertNotEqual(self.run_in('c4','ping -c 1 -W 2 10.88.1.10')['exitCode'],0)
  hits=self.s({'operation':'network_status','object':'acl'})['hits']
  self.assertGreater(hits.get('out:r0',0),0,hits);self.assertGreater(hits.get('in:r1',0),0,hits)

  # health checks: a stopped backend leaves the rotation
  self.s({'operation':'stop','container':'c3'});self.assertEqual(self.wait('c3')['status'],'exited')
  for _ in range(30):
   health={m['id']:m['healthy'] for m in self.s({'operation':'status','containers':[],'images':[],'network':True})['network']['balancers']['lb']['backends']}
   if health.get('c3') is False:break
   time.sleep(.5)
  self.assertEqual(health,{'c2':True,'c3':False})
  self.assertEqual({self.fetch('c1','http://web/') for _ in range(4)},{'c2'})
  details=self.s({'operation':'network_status','object':'lb'})
  self.assertGreater(details['connections'].get('c2',0),0,details)

  # Internet through the NAT router, from both switches
  for identifier in ('c2','c1'):
   probe=self.run_in(identifier,'wget -S --spider -T 6 http://1.1.1.1 2>&1 | head -3')['output']
   self.assertIn('HTTP/',probe,f'{identifier}: {probe}')

  # live tables for the objects on screen
  switch=self.s({'operation':'network_status','object':'swB'})
  self.assertTrue(any(entry['node']=='c2' for entry in switch['macs']),switch)
  router=self.s({'operation':'network_status','object':'r2'})
  self.assertIn('default',[route['dst'] for route in router['routes']])

  # editing the drawing: same topology is a no-op, an older basis is ignored, a change applies
  self.assertEqual(self.s({'operation':'network_apply','topology':topology,'basis':2})['hash'],summary['hash'])
  self.assertTrue(self.s({'operation':'network_apply','topology':drawn(backends=('c2',)),'basis':1}).get('stale'))
  changed=self.s({'operation':'network_apply','topology':drawn(acl_rules=[]),'basis':3})
  self.assertNotEqual(changed['hash'],summary['hash'])
  self.assertEqual(self.fetch('c1','http://web-one:9000'),'c2')

  # an idle VM boots with no namespaces: they are built again and containers rejoin them
  for identifier in ('c1','c2','c3','c4'):
   self.s({'operation':'stop','container':identifier});self.wait(identifier)
  for name in sorted(self.service.fabric.namespaces()):
   subprocess.run(['ip','netns','del',name],check=True)
   (fabric.NETNS/name).touch()  # /run is on disk: the files outlive the boot
  self.service.fabric.restore()
  self.s({'operation':'start','container':'c1','image':CLIENT,'command':'exec sleep 3600'})
  self.assertEqual(self.wait('c1')['status'],'running')
  self.s({'operation':'start','container':'c2','image':IMAGE,'command':WEB,'env':['NAME=c2']});self.wait('c2')
  for _ in range(20):
   if self.fetch('c1','http://web-one:8080')=='c2':break
   time.sleep(.5)
  self.assertEqual(self.fetch('c1','http://web-one:8080'),'c2')

  # detaching from every switch: back to the VM network on the next start
  self.s({'operation':'network_apply','topology':{'containers':[{'id':'c1'}]},'basis':4})
  self.assertEqual(self.service.fabric.namespaces(),{fabric.namespace('container',c) for c in ('c1','c2')},'running ones keep theirs, unplugged')
  for identifier in ('c1','c2','c3','c4'):
   self.s({'operation':'remove','container':identifier})
  self.s({'operation':'start','container':'c1','image':CLIENT,'command':'exec sleep 3600'});self.wait('c1')
  self.assertEqual(self.service.containers()['c1']['network'],'host')
  self.s({'operation':'remove','container':'c1'})

if __name__=='__main__':unittest.main()

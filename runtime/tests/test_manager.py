import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('manager', Path(__file__).resolve().parents[1] / 'manager.py')
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


class ManagerTests(unittest.TestCase):
    def test_paas_uses_guest_disk_floor_and_only_mutations_start_a_vm(self):
        with tempfile.TemporaryDirectory() as root:
            state=Path(root)
            with (state/'base.raw').open('wb') as base:
                base.truncate(12*1024**3)
            with patch.object(manager,'STATE',state),patch.object(manager,'CANVASES',state/'canvases'),patch.object(manager,'running',return_value=False),patch.object(manager,'prepare') as prepare,patch.object(manager,'exchange') as exchange:
                self.assertEqual(manager.settings(7)['diskGiB'],12)
                self.assertEqual(manager.settings(7)['diskSizesGiB'],[12,24])
                for op in ('paas_status','paas_logs','paas_get'):
                    self.assertEqual(manager.container_request(7,{'operation':op,'container':'app'})['vm'],'stopped')
                prepare.assert_not_called()
                exchange.return_value={'busy': True}
                body={'operation':'paas_deploy','container':'app','spec':{}}
                manager.container_request(7,body)
                prepare.assert_called_once_with(7)
                exchange.assert_called_once_with(prepare.return_value,body,response_timeout=40,port=5004)

    def test_container_requests_route_to_the_guest_container_service(self):
        with tempfile.TemporaryDirectory() as root:
            state=Path(root)
            with patch.object(manager,'STATE',state),patch.object(manager,'CANVASES',state/'canvases'):
                (state/'canvases'/'7').mkdir(parents=True)
                status={'canvasId':7,'action':'container','request':{'operation':'status','containers':['a'],'images':[]}}
                with patch.object(manager,'running',return_value=False),patch.object(manager,'prepare') as prepare,patch.object(manager,'exchange') as exchange:
                    # A stopped VM already ended its containers: reading them must not boot it.
                    self.assertEqual(manager.execute(status),{'vm':'stopped','containers':{},'images':{},'languages':manager.options.defaults()})
                    self.assertTrue(manager.execute({**status,'request':{'operation':'stop','container':'a'}})['stopped'])
                    # Network edits wait for the next container start instead of booting the VM.
                    self.assertEqual(manager.execute({**status,'request':{'operation':'network_apply','topology':{},'basis':3}}),{'vm':'stopped','applied':False})
                    self.assertEqual(manager.execute({**status,'request':{'operation':'network_status','object':'sw'}})['present'],False)
                    self.assertEqual(manager.execute({**status,'request':{'operation':'prune','containers':['box']}}),{'vm':'stopped','stopped':[]})
                    self.assertEqual(manager.execute({**status,'request':{**status['request'],'network':True}})['network'],{})
                    prepare.assert_not_called();exchange.assert_not_called()
                    prepare.return_value=state/'canvases'/'7'/'vsock';exchange.return_value={'container':'a'}
                    start={**status,'request':{'operation':'start','container':'a','image':{'source':'registry','reference':'alpine'}}}
                    self.assertEqual(manager.execute(start),{'container':'a','vm':'running'})
                    prepare.assert_called_once_with(7);self.assertEqual(exchange.call_args.kwargs['port'],5004)
                with patch.object(manager,'running',return_value=True),patch.object(manager,'agent_version',return_value='new'),patch.object(manager,'exchange') as exchange:
                    (state/'canvases'/'7'/'agent-version').write_text('old')
                    self.assertEqual(manager.execute(status),{'error':'CONTAINER_AGENT_UPGRADE_REQUIRED'});exchange.assert_not_called()
                    (state/'canvases'/'7'/'agent-version').write_text('new');exchange.return_value={'containers':{},'images':{}}
                    self.assertEqual(manager.execute(status)['vm'],'running')
                for bad in ({'operation':'privileged'},[],{'operation':'status','data':'x'*700001}):
                    with self.assertRaises(ValueError):manager.execute({**status,'request':bad})

    def test_rejects_invalid_canvas_and_language_before_starting_a_vm(self):
        for request in ({'canvasId': -1, 'language': 'python', 'code': ''},
                        {'canvasId': 1, 'language': 'ruby', 'code': ''},
                        {'canvasId': True, 'language': 'python', 'code': ''},
                        {'canvasId': 1, 'language': 'python', 'code': '한' * 22000}):
            with self.assertRaises(ValueError):
                manager.execute(request)

    def test_stdin_is_forwarded_and_invalid_inputs_never_boot_vm(self):
        for value in [None, 5, '한'*22000]:
            with patch.object(manager,'prepare') as prepare:
                with self.assertRaises(ValueError):manager.execute({'canvasId':123,'language':'python','code':'input()','stdin':value})
                prepare.assert_not_called()
        with patch.object(manager,'prepare',return_value='vsock'), patch.object(manager,'settings',return_value={'languages':{'python':{}}}), patch.object(manager,'exchange',return_value={'exitCode':0}) as exchange:
            manager.execute({'canvasId':123,'language':'python','code':'input()','stdin':'one\ntwo\n'})
            self.assertEqual(exchange.call_args.args[1]['stdin'],'one\ntwo\n')

    def test_variables_reach_the_guest_and_an_older_agent_is_not_restarted(self):
        request={'canvasId':123,'language':'python','code':'x'}
        for env in ({'PATH':'/x'},{'A':1},'A=1'):
            with patch.object(manager,'prepare') as prepare:
                with self.assertRaises(ValueError):manager.execute({**request,'env':env})
                prepare.assert_not_called()
        with self.assertRaises(ValueError):manager.execute({**request,'action':'build','env':{'A':'1'}})
        with patch.object(manager,'prepare',return_value='vsock') as prepare, patch.object(manager,'settings',return_value={'languages':{'python':{}}}), patch.object(manager,'exchange',return_value={'exitCode':0}) as exchange, patch.object(manager,'command') as command:
            with patch.object(manager,'running',return_value=False):manager.execute({**request,'env':{'A':'1'}})
            self.assertEqual(exchange.call_args.args[1]['env'],{'A':'1'})
            exchange.reset_mock()
            with patch.object(manager,'running',return_value=True), patch.object(manager,'agent_version',return_value='new'):
                self.assertIn('환경 변수',manager.execute({**request,'env':{'A':'1'}})['output'])
                exchange.assert_not_called();command.assert_not_called()
                # Without variables nothing new is asked of it.
                manager.execute({**request,'env':{}});self.assertNotIn('env',exchange.call_args.args[1])

    def test_build_uses_stored_configuration_and_compile_timeout(self):
        config={'executionMode':'precompiled'}
        with patch.object(manager,'prepare',return_value='vsock'), patch.object(manager,'settings',return_value={'languages':{'python':config}}), patch.object(manager,'exchange',return_value={'exitCode':0}) as exchange:
            manager.execute({'canvasId':123,'action':'build','language':'python','code':'print(1)'})
            exchange.assert_called_once_with('vsock',{'action':'build','language':'python','code':'print(1)','runtime':config},response_timeout=70)

    def test_streaming_output_is_forwarded_before_final_guest_response(self):
        import json, socket, threading
        with tempfile.TemporaryDirectory() as temporary:
            path = str(Path(temporary) / 'guest.sock')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path);server.listen(1)
            received = threading.Event();errors=[]
            def guest():
                try:
                    conn,_ = server.accept()
                    with conn, conn.makefile('rb') as reader:
                        self.assertEqual(reader.readline(), b'CONNECT 5000\n')
                        conn.sendall(b'OK 5000\n');request=json.loads(reader.readline())
                        self.assertTrue(request['stream'])
                        conn.sendall(b'{"type":"output","output":"first"}\n')
                        self.assertTrue(received.wait(2))
                        conn.sendall(b'{"exitCode":0,"output":"firstlast"}\n')
                except BaseException as error:errors.append(error)
            thread=threading.Thread(target=guest);thread.start()
            chunks=[]
            try:
                result=manager.exchange(path, {'stream':True},on_output=lambda text:(chunks.append(text),received.set()))
                self.assertEqual(chunks,['first']);self.assertEqual(result['output'],'firstlast')
            finally:server.close();thread.join(3)
            if errors:raise errors[0]

    def test_stream_request_is_bounded_and_forwarded_without_changing_old_protocol(self):
        with patch.object(manager,'prepare',return_value='vsock'), patch.object(manager,'settings',return_value={'languages':{'python':{}}}), patch.object(manager,'exchange',return_value={'exitCode':0}) as exchange:
            callback=lambda text:None
            manager.execute({'canvasId':123,'language':'python','code':'print(1)','stream':True},on_output=callback)
            self.assertTrue(exchange.call_args.args[1]['stream']);self.assertIs(exchange.call_args.kwargs['on_output'],callback)
        for value in [1,'true',None]:
            with self.assertRaises(ValueError):manager.execute({'canvasId':123,'language':'python','code':'print(1)','stream':value})

    def test_reset_does_not_boot_an_inactive_canvas(self):
        with patch.object(manager, 'running', return_value=False), patch.object(manager, 'prepare') as prepare:
            self.assertEqual(manager.execute({'canvasId': 123, 'action': 'reset'}), {'reset': True})
            prepare.assert_not_called()

    def test_reset_is_serialized_and_forwarded_to_active_guest(self):
        with patch.object(manager, 'running', return_value=True), patch.object(manager, 'prepare', return_value='vsock'), \
             patch.object(manager, 'exchange', return_value={'reset': True}) as exchange:
            self.assertEqual(manager.execute({'canvasId': 123, 'action': 'reset'}), {'reset': True})
            exchange.assert_called_once_with('vsock', {'action': 'reset'})
        with self.assertRaises(ValueError):
            manager.execute({'canvasId': 123, 'action': 'unsupported'})

    def test_refuses_new_disk_if_storage_reserve_would_be_consumed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'base.raw').write_bytes(b'x' * 16)
            canvases = root / 'canvases'
            canvases.mkdir()
            disk_usage = type('DiskUsage', (), {'free': manager.DISK_RESERVE + 15})()
            with patch.object(manager, 'STATE', root), patch.object(manager, 'CANVASES', canvases), \
                 patch.object(manager.shutil, 'disk_usage', return_value=disk_usage):
                with self.assertRaises(ValueError):
                    manager.prepare(123)
            self.assertFalse((canvases / '123').exists())

    def test_terminal_account_get_skips_cold_boot_and_upsert_validates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'canvases').mkdir()
            with patch.object(manager, 'STATE', root), patch.object(manager, 'CANVASES', root / 'canvases'), \
                 patch.object(manager, 'running', return_value=False), patch.object(manager, 'prepare') as prepare:
                res = manager.execute({'canvasId': 42, 'action': 'terminal_account', 'owner': 7, 'operation': 'get', 'isAdmin': True, 'nickname': '홍길동'})
                self.assertFalse(res['exists'])
                self.assertTrue(res['isAdmin'])
                prepare.assert_not_called()
                with self.assertRaises(ValueError):
                    manager.execute({'canvasId': 42, 'action': 'terminal_account', 'owner': 7, 'operation': 'upsert', 'account': {'username': 'BAD USER', 'password': '12'}})
                prepare.assert_not_called()


    def test_terminal_account_get_upgrades_outdated_guest_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'canvases' / '42').mkdir(parents=True)
            (root / 'canvases' / '42' / 'guest.raw').touch()
            (root / 'canvases' / '42' / 'agent-version').write_text('old')
            with patch.object(manager, 'STATE', root), patch.object(manager, 'CANVASES', root / 'canvases'), \
                 patch.object(manager, 'agent_version', return_value='new'), \
                 patch.object(manager, 'running', return_value=True), patch.object(manager, 'command') as command, \
                 patch.object(manager, 'prepare', return_value=root / 'canvases' / '42' / 'vsock') as prepare, \
                 patch.object(manager, 'exchange', return_value={'exists': False}) as exchange:
                manager.execute({'canvasId': 42, 'action': 'terminal_account', 'owner': 7, 'operation': 'get'})
                command.assert_called_once_with('systemctl', 'stop', 'agora-runtime@42.service')
                prepare.assert_called_once_with(42)
                self.assertEqual(exchange.call_args.args[1]['operation'], 'account_get')

    def test_terminal_account_guest_failure_is_unavailable_with_its_reason(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'canvases' / '42').mkdir(parents=True)
            failure = {'error': 'Terminal unavailable or invalid request', 'message': "FileNotFoundError: [Errno 2] No such file or directory: 'groupadd'"}
            with patch.object(manager, 'STATE', root), patch.object(manager, 'CANVASES', root / 'canvases'), \
                 patch.object(manager, 'agent_version', return_value=None), patch.object(manager, 'running', return_value=True), \
                 patch.object(manager, 'exchange', return_value=failure):
                with self.assertRaisesRegex(manager.Unavailable, 'account_upsert failed: FileNotFoundError'):
                    manager.execute({'canvasId': 42, 'action': 'terminal_account', 'owner': 7, 'operation': 'upsert', 'account': {'username': 'alice', 'password': 'abcd'}})

if __name__ == '__main__':
    unittest.main()

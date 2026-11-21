import importlib.util
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME_DIR = Path(__file__).resolve().parents[1]

spec_cli = importlib.util.spec_from_file_location('cli_agent', RUNTIME_DIR / 'guest' / 'cli_agent.py')
cli_agent = importlib.util.module_from_spec(spec_cli)
spec_cli.loader.exec_module(cli_agent)

spec_mgr = importlib.util.spec_from_file_location('manager', RUNTIME_DIR / 'manager.py')
manager = importlib.util.module_from_spec(spec_mgr)
spec_mgr.loader.exec_module(manager)


class CliAgentTests(unittest.TestCase):
    def test_local_bridge_and_cli_subcommands_round_trip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / 'bridge.sock'
            calls = []

            def fake_host(name, args):
                calls.append((name, args))
                if name == 'list_objects':
                    return {'objects': [{'id': 'obj-1', 'item': {'kind': 'text'}}], 'next_offset': None}
                if name == 'get_objects':
                    return {'objects': [{'id': 'obj-1', 'revision': 3, 'item': {'kind': 'text', 'text': 'hello'}}]}
                if name == 'create_objects':
                    return {'object_ids': ['agent-new1'], 'revision': 4}
                if name == 'patch_objects':
                    return {'object_ids': ['obj-1'], 'revision': 5}
                if name == 'delete_objects':
                    return {'object_ids': ['obj-1'], 'revision': 6}
                return {}

            bridge = cli_agent.LocalCanvasBridge(sock_path, fake_host, allow_delete=False)
            bridge.start()
            try:
                old_env = cli_agent.os.environ.get('AGORA_CANVAS_SOCKET')
                cli_agent.os.environ['AGORA_CANVAS_SOCKET'] = str(sock_path)
                try:
                    buf = io.StringIO()
                    with patch('sys.stdout', buf):
                        rc = cli_agent.cli_main(['list', '--kind', 'text', '--limit', '10'])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(buf.getvalue())['objects'][0]['id'], 'obj-1')

                    buf = io.StringIO()
                    with patch('sys.stdout', buf):
                        rc = cli_agent.cli_main(['get', 'obj-1'])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(buf.getvalue())['objects'][0]['revision'], 3)

                    buf = io.StringIO()
                    with patch('sys.stdout', buf):
                        rc = cli_agent.cli_main([
                            'create',
                            '{"kind":"text","renderMode":"code","language":"python","text":"print(1)","x":0.1,"y":0.1,"width":0.4,"height":0.3}',
                        ])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(buf.getvalue())['object_ids'], ['agent-new1'])

                    buf = io.StringIO()
                    with patch('sys.stdout', buf):
                        rc = cli_agent.cli_main(['delete', '[{"id":"obj-1","revision":3}]'])
                    self.assertEqual(rc, 1)
                    self.assertEqual(json.loads(buf.getvalue())['error'], 'AGENT_DELETE_DISABLED')
                finally:
                    if old_env is None:
                        cli_agent.os.environ.pop('AGORA_CANVAS_SOCKET', None)
                    else:
                        cli_agent.os.environ['AGORA_CANVAS_SOCKET'] = old_env
            finally:
                bridge.stop()

            self.assertEqual([c[0] for c in calls], ['list_objects', 'get_objects', 'create_objects'])

    def test_mcp_stdio_supports_newline_and_content_length_framing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / 'bridge.sock'

            def fake_host(name, args):
                return {'objects': [{'id': 'o1'}]}

            bridge = cli_agent.LocalCanvasBridge(sock_path, fake_host, allow_delete=False)
            bridge.start()
            try:
                env = {**cli_agent.os.environ, 'AGORA_CANVAS_SOCKET': str(sock_path), 'AGORA_ALLOW_DELETE': '0'}
                req1 = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}}) + '\n'
                req2 = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}) + '\n'
                req3_body = json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'list_objects', 'arguments': {'limit': 5}}}).encode('utf-8')
                req3 = f'Content-Length: {len(req3_body)}\r\n\r\n'.encode('ascii') + req3_body

                # Run newline session
                proc1 = subprocess.run(
                    [sys.executable, str(RUNTIME_DIR / 'guest' / 'cli_agent.py'), '--mcp-test'] if False else ['python3', '-c', (
                        'import importlib.util, sys; '
                        f'spec=importlib.util.spec_from_file_location("c", {str(RUNTIME_DIR / "guest" / "cli_agent.py")!r}); '
                        'm=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(m.mcp_main())'
                    )],
                    input=(req1 + req2).encode('utf-8'),
                    capture_output=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc1.returncode, 0)
                lines = [json.loads(l) for l in proc1.stdout.decode('utf-8').splitlines() if l.strip()]
                self.assertEqual(lines[0]['result']['serverInfo']['name'], 'agora-canvas-mcp')
                tool_names = [t['name'] for t in lines[1]['result']['tools']]
                self.assertEqual(tool_names, ['list_objects', 'get_objects', 'create_objects', 'patch_objects'])

                # Run Content-Length framed session
                proc2 = subprocess.run(
                    ['python3', '-c', (
                        'import importlib.util, sys; '
                        f'spec=importlib.util.spec_from_file_location("c", {str(RUNTIME_DIR / "guest" / "cli_agent.py")!r}); '
                        'm=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(m.mcp_main())'
                    )],
                    input=req3,
                    capture_output=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc2.returncode, 0)
                out = proc2.stdout.decode('utf-8')
                self.assertIn('Content-Length:', out)
                body = json.loads(out.split('\r\n\r\n', 1)[1])
                self.assertEqual(json.loads(body['result']['content'][0]['text'])['objects'][0]['id'], 'o1')
            finally:
                bridge.stop()

    def test_stream_parsers_and_ops_file_apply(self):
        state = {'final_answer': '', 'assistant_chunks': [], 'plain_lines': [], 'error_messages': [], 'is_error': False}
        self.assertEqual(
            cli_agent.parse_stream_line('claude', json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'mcp__agora_canvas__create_objects'}]}}), state),
            'CLI 도구 호출: mcp__agora_canvas__create_objects',
        )
        cli_agent.parse_stream_line('claude', json.dumps({'type': 'result', 'result': '완료했습니다.'}), state)
        self.assertEqual(cli_agent.extract_final_answer(state), '완료했습니다.')

        codex_state = {'final_answer': '', 'assistant_chunks': [], 'plain_lines': [], 'error_messages': [], 'is_error': False}
        self.assertEqual(
            cli_agent.parse_stream_line('codex', json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '코드 객체 추가됨'}}), codex_state),
            '코드 객체 추가됨',
        )
        self.assertEqual(cli_agent.extract_final_answer(codex_state), '코드 객체 추가됨')

        with tempfile.TemporaryDirectory() as tmpdir:
            ops_file = Path(tmpdir) / 'canvas-ops.json'
            ops_file.write_text(json.dumps({
                'create': [{'kind': 'note', 'text': 'hi', 'x': 0.2, 'y': 0.2, 'width': 0.2, 'height': 0.2}],
                'delete': [{'id': 'x', 'revision': 1}],
            }), encoding='utf-8')
            seen = []
            svc = cli_agent.CliAgentService()
            applied = svc._apply_canvas_ops_file(
                ops_file,
                lambda name, args: (seen.append(name), {'object_ids': ['a1'] if name == 'create_objects' else []})[1],
                allow_delete=False,
                send_output=lambda _t: None,
            )
            self.assertEqual(seen, ['create_objects'])
            self.assertEqual(applied, ['a1'])
            self.assertFalse(ops_file.exists())

    def test_manager_cli_agent_exchange_relays_outputs_tools_and_result(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            guest_sock = Path(tmpdir) / 'vsock'
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(guest_sock))
            server.listen(1)
            errors = []

            def guest():
                try:
                    conn, _ = server.accept()
                    with conn, conn.makefile('rb') as reader:
                        self.assertEqual(reader.readline(), b'CONNECT 5004\n')
                        conn.sendall(b'OK 5004\n')
                        req = json.loads(reader.readline())
                        self.assertEqual(req['operation'], 'run')
                        self.assertEqual(req['cli_tool'], 'claude')
                        conn.sendall(b'{"type":"output","output":"running"}\n')
                        conn.sendall(b'{"type":"tool","id":1,"name":"list_objects","arguments":{"offset":0}}\n')
                        tool_res = json.loads(reader.readline())
                        self.assertEqual(tool_res['type'], 'tool_result')
                        self.assertEqual(tool_res['id'], 1)
                        self.assertEqual(tool_res['result']['objects'][0]['id'], 'obj-9')
                        conn.sendall(b'{"answer":"done via cli","engine":"cli","cli_tool":"claude"}\n')
                except BaseException as exc:
                    errors.append(exc)

            thread = threading.Thread(target=guest)
            thread.start()

            client_a, client_b = socket.socketpair()
            try:
                class FakeHandler:
                    def __init__(self, sock):
                        self.connection = sock
                        self.rfile = sock.makefile('rb')
                        self.wfile = sock.makefile('wb')

                handler = FakeHandler(client_a)

                def host_side():
                    with client_b.makefile('rb') as hr, client_b.makefile('wb') as hw:
                        out = json.loads(hr.readline())
                        self.assertEqual(out, {'type': 'output', 'output': 'running'})
                        tool = json.loads(hr.readline())
                        self.assertEqual(tool['type'], 'tool')
                        self.assertEqual(tool['name'], 'list_objects')
                        hw.write((json.dumps({'type': 'tool_result', 'id': tool['id'], 'result': {'objects': [{'id': 'obj-9'}]}}) + '\n').encode())
                        hw.flush()
                        final = json.loads(hr.readline())
                        self.assertEqual(final['answer'], 'done via cli')

                host_thread = threading.Thread(target=host_side)
                host_thread.start()

                with (
                    patch.object(manager, 'STATE', Path(tmpdir)),
                    patch.object(manager, 'running', return_value=False),
                    patch.object(manager, 'prepare', return_value=guest_sock),
                ):
                    (Path(tmpdir) / 'deleted').mkdir()
                    res = manager.cli_agent_exchange(
                        {'canvasId': 10, 'action': 'cli_agent', 'operation': 'run', 'cli_tool': 'claude', 'message': 'hello'},
                        handler,
                    )
                    self.assertIsNone(res)
                host_thread.join(3)
                handler.rfile.close()
                handler.wfile.close()
            finally:
                client_a.close()
                client_b.close()
                server.close()
                thread.join(3)
            if errors:
                raise errors[0]


if __name__ == '__main__':
    unittest.main()

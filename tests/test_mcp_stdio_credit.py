import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading


def test_post_tool_hook_credits_only_verified_ranges_in_mcp_stdio(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    source = workspace / 'sample.py'
    source.write_text('VALUE = 1\nOTHER = 2\nEND = 3\n', encoding='utf-8')
    env = {**os.environ, 'PYTHONPATH': str(repo / 'src'), 'PYTHONIOENCODING': 'utf-8',
           'FROSTBYTE_GUARD_READS': '1'}
    proc = subprocess.Popen([sys.executable, '-m', 'frostbyte', 'mcp'], cwd=workspace, env=env,
                            text=True, encoding='utf-8', stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    responses = queue.Queue()

    def read_stdout():
        for line in proc.stdout:
            responses.put(line)
        responses.put(None)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    request_id = 0

    def rpc(method, params=None):
        nonlocal request_id
        request_id += 1
        req = dict(jsonrpc='2.0', id=request_id, method=method, params=params or {})
        proc.stdin.write(json.dumps(req) + '\n')
        proc.stdin.flush()
        line = responses.get(timeout=12)
        assert line is not None, 'MCP server terminated'
        reply = json.loads(line)
        assert reply['id'] == request_id and 'error' not in reply, reply
        return reply['result']

    def edit(old, new):
        return rpc('tools/call', {'name': 'fb_apply_edits', 'arguments': {
            'edits': [{'path': source.name, 'target': old, 'replacement': new}],
        }})['content'][0]['text']

    def credit(line, mode, text):
        output = (f'name: sample\nfile_path: "{source.as_posix()}"\nstart_line: {line}\n'
                  f'end_line: {line}\nsource_mode: {mode}\nsource: |\n  {text}\ncallers: 0\n')
        event = dict(tool_name='mcp__codebase-memory-mcp__get_code_snippet',
                     tool_input={'qualified_name': 'sample'}, tool_response=output, cwd=str(workspace))
        hook = subprocess.run([sys.executable, str(repo / 'plugin/scripts/hook_entry.py'), '--post-tool-use'],
                              cwd=workspace, env=env, input=json.dumps(event), capture_output=True,
                              encoding='utf-8', timeout=12, check=True)
        assert json.loads(hook.stdout) == {}

    try:
        rpc('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}})
        assert any(t['name'] == 'fb_apply_edits' for t in rpc('tools/list')['tools'])
        assert 'Read-before-edit gate:' in edit('VALUE = 1', 'VALUE = 4')
        credit(2, 'outline', 'OTHER = 2')
        credit(3, 'full', 'END = 9')
        assert 'Read-before-edit gate:' in edit('OTHER = 2', 'OTHER = 8')
        assert 'Read-before-edit gate:' in edit('END = 3', 'END = 9')
        credit(1, 'full', 'VALUE = 1')
        assert 'Applied 1 edit' in edit('VALUE = 1', 'VALUE = 4')
        assert source.read_text(encoding='utf-8') == 'VALUE = 4\nOTHER = 2\nEND = 3\n'
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=8)
        reader.join(timeout=5)
        proc.stdout.close()
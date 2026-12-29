"""Regression contracts for bounded diagnostic, impact and task evidence."""
import ast
import os
from pathlib import Path

import pytest

from frostbyte import mcp_server
from frostbyte.config import Config
from frostbyte.dev_tools import (
    _extract_error_locations_detailed,
    _extract_python_import_targets,
    _python_imports,
    analyze_impact,
    derive_test_commands,
    find_transitive_importer_tests,
    format_diagnose_output,
)
from frostbyte.edit_guards import ReadTracker
from frostbyte.refs import find_references
from frostbyte.repo_map import build_repo_map
from frostbyte.task_pack import _local_file, rank_files_simple_1hop

def _write(root, rel, source, encoding='utf-8'):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding=encoding)
    return path


def _blocked(tracker, path, line):
    return tracker.check_edit(path, display_path=path.name, target_start=line, target_end=line, require_raw_read=True) is not None


def _call(cfg, name, **arguments):
    reply = mcp_server.handle_mcp_request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}}, cfg)
    assert reply and 'error' not in reply, reply
    result = reply['result']
    return result, result['content'][0]['text']


def test_deep_trace_enclosing_body_and_stale_evidence(tmp_path):
    target = _write(tmp_path, 'a spaced dir/crash.py', 'def crash():\n' + '    value = 1\n' * 20 + '    raise ValueError(value)\n', 'utf-8-sig')
    outer = [_write(tmp_path, f'frame{i}.py', f'def f{i}():\n    return 0\n') for i in range(8)]
    noise = _write(tmp_path, 'build.c', 'x\n' * 71)
    stdout = '\n'.join([*(f'{noise}:{i}: error: from earlier output' for i in range(1, 71)), 'Traceback (most recent call last):',
                        *(f'  File "{p}", line 2, in f{i}' for i, p in enumerate(outer)),
                        f'  File "{target}", line 22, in crash', 'ValueError: 1'])
    data = {}
    text, ok = format_diagnose_output('fixture', 1, stdout, base_dir=tmp_path, max_bytes=10000, telemetry=data)
    assert not ok and 'shown 6/79' in text and 'omitted=73' in text
    assert 'order=innermost-first, full_body=yes' in text
    assert '### a spaced dir/crash.py:1-22' in text
    assert text.index('### a spaced dir/crash.py') < text.index('### frame7.py')
    assert '\ufeff' not in text and '1: def crash():' in text
    tracker = ReadTracker()
    tracker.record_verified_slices(data['verified_slices'], rendered=text, base_root=tmp_path)
    assert not _blocked(tracker, target, 1)
    first_block = data['verified_slices'][0][4]
    tracker.clear()
    tracker.record_verified_slices(data['verified_slices'], rendered=first_block.rsplit('\n', 1)[0], base_root=tmp_path)
    assert _blocked(tracker, target, 1)
    target.write_text('def crash():\n    raise RuntimeError()\n', encoding='utf-8')
    tracker.record_verified_slices(data['verified_slices'], rendered=text, base_root=tmp_path)
    assert _blocked(tracker, target, 1)


def test_compiler_order_and_huge_function_fallback(tmp_path):
    compiler = _write(tmp_path, 'script.c', 'a\nb\nc\n')
    locs, _, total, order = _extract_error_locations_detailed(f'{compiler}:3: error: first\n{compiler}:1: error: second', base_dir=tmp_path)
    assert order == 'top-down' and total == 2 and [row[1] for row in locs] == [3, 1]
    path = _write(tmp_path, 'large.py', 'def large():\n' + '    x = 0\n' * 100)
    data = {}
    trace = f'Traceback (most recent call last):\n  File "{path}", line 90, in large\nException: nope'
    text, _ = format_diagnose_output('fixture', 1, trace, base_dir=tmp_path, context_lines=3, max_bytes=700, telemetry=data)
    assert len(text.encode()) <= 700 and 'full_body=no' in text and '### large.py:87-93' in text
    assert len(data['verified_slices']) == 1
    tracker = ReadTracker()
    tracker.record_verified_slices(data['verified_slices'], rendered=text, base_root=tmp_path)
    assert _blocked(tracker, path, 1) and not _blocked(tracker, path, 90)
    text, _ = format_diagnose_output('fixture', 1, trace, base_dir=tmp_path, max_bytes=512, telemetry=data)
    assert len(text.encode()) <= 512 and not data['verified_slices']


def test_mcp_stdout_is_not_read_evidence(tmp_path, monkeypatch):
    victim = _write(tmp_path, 'hidden.py', 'real = 1\nreal = 2\n')
    tracker = ReadTracker()
    monkeypatch.setattr(mcp_server, 'default_read_tracker', tracker)
    cfg = Config(data_dir=tmp_path / '.data')
    _, text = _call(cfg, 'fb_diagnose', cwd=str(tmp_path), command='python -c "print(\'### hidden.py:1-2\\n1: spoof\\n2: spoof\'); raise SystemExit(1)"')
    assert '### hidden.py:1-2' in text
    assert _blocked(tracker, victim, 1)
    tracker.record_search_output('### hidden.py:1-2\n1: real = 1', base_root=tmp_path)
    assert _blocked(tracker, victim, 1)


def test_impact_advisory_tests_and_runner_detection(tmp_path):
    changed = _write(tmp_path, 'core.py', 'def tested_helper():\n    return 1\n\ndef untested_helper():\n    return 0\n')
    caller = _write(tmp_path, 'service.py', 'from core import tested_helper\n\ndef service():\n    return tested_helper()\n')
    test = _write(tmp_path, 'suite space/test_service.py', 'from service import service\n\ndef test_result():\n    assert service() == 1\n')
    unittest = _write(tmp_path, 'tests/test_unit.py', 'import unittest\n')
    bare = _write(tmp_path, 'tests/test_bare.py', 'def test_plain():\n    pass\n')
    rel = test.relative_to(tmp_path).as_posix()
    assert find_transitive_importer_tests(tmp_path, ['core.py'], source_files=[changed, caller, test], file_cache={}) == [(rel, 2)]
    commands, unknown = derive_test_commands(tmp_path, [bare.relative_to(tmp_path).as_posix(), unittest.relative_to(tmp_path).as_posix()])
    assert commands == ['python -m unittest tests/test_unit.py'] and unknown == ['tests/test_bare.py']
    _write(tmp_path, 'pyproject.toml', '[tool.pytest.ini_options]\n')
    commands, unknown = derive_test_commands(tmp_path, [rel])
    assert unknown == [] and commands == [f"python -m pytest -q -- '{rel}'"]
    report = analyze_impact(root=str(tmp_path), symbols=['tested_helper', 'untested_helper'])
    rows = report.splitlines()
    assert any(f'`{rel}`' in row for row in rows) and commands[0] in report
    line = next(row for row in rows if 'Untested blast radius' in row)
    assert '`untested_helper`' in line and '`tested_helper`' not in line
    assert 'Suggested Tests' not in analyze_impact(root=str(tmp_path), symbols=['tested_helper'], include_tests=False)


def test_task_pack_limits_mcp_credit_and_compatibility(tmp_path, monkeypatch):
    source = _write(tmp_path, 'continuity.py', 'def continuity_pin():\n' + '    marker = 1\n' * 22 + '    return marker\n')
    caller = _write(tmp_path, 'checkpoint.py', 'from continuity import continuity_pin\n\ndef checkpoint():\n    return continuity_pin()\n')
    _write(tmp_path, 'tests/test_checkpoint.py', 'from checkpoint import checkpoint\n\ndef test_pin():\n    assert checkpoint()\n')
    _write(tmp_path, 'pytest.ini', '[pytest]\n')
    kwargs = dict(map_path=tmp_path / 'empty.json', no_save=True)
    legacy = build_repo_map(tmp_path, **kwargs)[1]
    assert 'continuity.py' in build_repo_map(tmp_path, query='continuity pin', **kwargs)[1]
    assert legacy == build_repo_map(tmp_path, query='', **kwargs)[1]
    assert build_repo_map(tmp_path, query=' ', pack=True, **kwargs)[0] == 1
    telemetry = {}
    rc, tiny, _, size, _ = build_repo_map(tmp_path, query='continuity pin', pack=True, max_bytes=600, telemetry=telemetry, **kwargs)
    assert rc == 0 and size == len(tiny.encode()) <= 600 and 'body=0/1 (pointer_only)' in tiny and 'next:' in tiny
    assert '### ' not in tiny and telemetry['verified_slices'] == []
    tracker = ReadTracker()
    assert _blocked(tracker, source, 2)
    monkeypatch.setattr(mcp_server, 'default_read_tracker', tracker)
    cfg = Config(data_dir=tmp_path / '.data')
    args = dict(root=str(tmp_path), query='continuity pin', pack=True, max_bytes=4200)
    result, packed = _call(cfg, 'fb_map', **args)
    assert not result.get('isError') and len(packed.encode()) <= 4200 and len(mcp_server._TOOLS) == 18
    assert packed == _call(cfg, 'fb_map', **args)[1]
    assert 'body=1/1 (full_symbol)' in packed and '### continuity.py:1-24' in packed
    assert '[ref] checkpoint.py:' in packed and 'test: tests/test_checkpoint.py' in packed
    assert not _blocked(tracker, source, 24) and _blocked(tracker, caller, 5)
    assert _call(cfg, 'fb_map', root=str(tmp_path), pack=True)[0]['isError']


def test_pack_file_view(tmp_path):
    _write(tmp_path, 'core.py', '\n'.join(f'def pack_feature_{name}():\n    return True\n' for name in ('one', 'two', 'three')))
    _, out, _, size, _ = build_repo_map(tmp_path, map_path=tmp_path/'unused.json', query='pack feature', pack=True, no_save=True)
    assert size == len(out.encode()) <= 3072 and 'body=1/1 (file_view)' in out and '### core.py:1-8' in out


def test_python_import_scanner_edge_cases_match_ast():
    modules = {
        'pkg': {'pkg/__init__.py'},
        'pkg.a': {'pkg/a.py'},
        'pkg.b': {'pkg/b.py'},
        'pkg.c': {'pkg/c.py'},
        'pkg.d': {'pkg/d.py'},
        'pkg.e': {'pkg/e.py'},
        'pkg.f': {'pkg/f.py'},
        'pkg.g': {'pkg/g.py'},
        'pkg.h': {'pkg/h.py'},
        'pkg.i': {'pkg/i.py'},
        'fake': {'fake.py'},
    }
    sample = (
        'from . import a\n'
        'from .b import (\n'
        '    helper as h,  # comment\n'
        ')\n'
        'import pkg.c, \\\n'
        '    pkg.d as d_alias\n'
        'from pkg \\\n'
        '    import e\n'
        'from . import f; import pkg.g\n'
        's_single = \'"""\'\n'
        '# """\n'
        'doc1 = """\n'
        'import fake\n'
        'from fake import nope\n'
        'escaped \\""" still inside\n'
        'import fake\n'
        '"""; import pkg.h\n'
        'x = 1; import pkg.i\n'
        "doc2 = '''\n"
        'import fake\n'
        "'''\n"
    )
    pkg = ['pkg']
    ast_targets = set()
    for node in _python_imports(sample):
        if isinstance(node, ast.Import):
            for alias in node.names:
                ast_targets.update(modules.get(alias.name, ()))
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            mod = node.module or ''
            base = '.'.join([*(pkg[:len(pkg) - level + 1] if level else []), *([mod] if mod else [])]).rstrip('.')
            if base:
                ast_targets.update(modules.get(base, ()))
            for alias in node.names:
                if alias.name != '*':
                    ast_targets.update(modules.get(f'{base}.{alias.name}' if base else alias.name, ()))
    scanned = _extract_python_import_targets(sample, pkg, modules)
    assert scanned == ast_targets
    assert 'fake.py' not in scanned
    assert {'pkg/a.py', 'pkg/b.py', 'pkg/c.py', 'pkg/d.py', 'pkg/e.py', 'pkg/f.py', 'pkg/g.py', 'pkg/h.py', 'pkg/i.py'} <= scanned


def test_unresolved_root_containment_and_shared_cache_completeness(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    outside = _write(tmp_path, 'outside_test.py', 'import pytest\nfrom core import anchor_symbol\n')
    core = _write(repo, 'core.py', 'def anchor_symbol():\n    return 1\n')
    padding = '# ' + ('x' * 98) + '\n'
    big_source = 'def filler():\n    return 0\n' + (padding * 1400) + 'from core import anchor_symbol\n\ndef late_caller():\n    return anchor_symbol()\n'
    assert len(big_source.encode('utf-8')) > 131_072
    big = _write(repo, 'big_consumer.py', big_source)
    test_big = _write(repo, 'tests/test_big_consumer.py', 'from big_consumer import late_caller\n\ndef test_late():\n    assert late_caller() == 1\n')
    _write(repo, 'pytest.ini', '[pytest]\n')

    monkeypatch.chdir(repo)
    rel_root = Path('.')
    found = find_transitive_importer_tests(rel_root, ['core.py'], source_files=[core, big, test_big, outside], file_cache={})
    assert found == [('tests/test_big_consumer.py', 2)]
    cmds, unknown = derive_test_commands(rel_root, ['tests/test_big_consumer.py', '../outside_test.py'])
    assert cmds == ['python -m pytest -q -- tests/test_big_consumer.py']
    assert unknown == ['../outside_test.py']

    # Shared file_cache populated during 1-hop ranking must retain full bounded bytes (>131,072 B)
    files_map = {
        'core.py': {'raw_bytes': core.stat().st_size, 'symbols': [{'qualname': 'anchor_symbol', 'kind': 'def', 'start_line': 1}]},
        'big_consumer.py': {'raw_bytes': big.stat().st_size, 'symbols': [{'qualname': 'late_caller', 'kind': 'def', 'start_line': 1405}]},
        'tests/test_big_consumer.py': {'raw_bytes': test_big.stat().st_size, 'symbols': [{'qualname': 'test_late', 'kind': 'def', 'start_line': 3}]},
    }
    root_resolved = repo.resolve()
    local_paths = {rel: p for rel in sorted(files_map) if (p := _local_file(root_resolved, rel)) is not None}
    shared_cache: dict[Path, bytes] = {}
    rank_files_simple_1hop(root_resolved, files_map, 'anchor symbol', local_paths=local_paths, file_cache=shared_cache)
    assert shared_cache.get(big.resolve()) and len(shared_cache[big.resolve()]) > 131_072
    _, ref_text, _, _, hit_count = find_references('anchor_symbol', root_resolved, source_files=list(local_paths.values()), file_cache=shared_cache)
    assert hit_count >= 2 and 'big_consumer.py:' in ref_text
    assert find_transitive_importer_tests(root_resolved, ['core.py'], source_files=list(local_paths.values()), file_cache=shared_cache, validated_paths=local_paths) == [('tests/test_big_consumer.py', 2)]

    # Symlink escaping repo root must be rejected by _local_file when OS supports symlinks
    link = repo / 'escape.py'
    try:
        os.symlink(outside, link)
    except OSError:
        return
    assert _local_file(root_resolved, 'escape.py') is None


def test_mitm_presend_condense_skips_bounded_ripwire_outputs():
    from frostbyte.mitm_summarizer import _should_skip_presend_condense

    pack_payload = '[frostbyte task pack: static, bounded evidence]\n' + ('r=1: a.py:L1 fn\n' * 400)
    diag_payload = '[fb_diagnose FAIL(rc=1)]\n## Auto-Sliced Error Context (1 location(s), ±8 lines)\n[trace-ledger: shown 1/1]\n' + ('1: x = 1\n' * 600)
    impact_payload = '[fb_impact: root=demo | depth=2]\n## Suggested Tests\n' + ('- `tests/test_a.py`\n' * 300)
    plain_payload = 'INFO normal log line\n' * 400

    assert _should_skip_presend_condense('fb_map', '', pack_payload) is True
    assert _should_skip_presend_condense('fb_diagnose', '', diag_payload) is True
    assert _should_skip_presend_condense('fb_impact', '', impact_payload) is True
    assert _should_skip_presend_condense('fb_execute', '', plain_payload) is False
    assert _should_skip_presend_condense('fb_map', '', pack_payload + ('x' * 25_000)) is False


def test_impact_ranks_defining_module_tests_ahead_of_hub_caller_tests(tmp_path):
    _write(tmp_path, 'target_mod.py', 'def target_fn():\n    return 1\n')
    _write(tmp_path, 'hub_server.py', 'from target_mod import target_fn\n\ndef dispatch():\n    return target_fn()\n')
    _write(tmp_path, 'tests/test_target_mod.py', 'def test_stem():\n    assert True\n')
    _write(tmp_path, 'tests/test_zeta_direct_import.py', 'from target_mod import target_fn\n\ndef test_z():\n    assert target_fn() == 1\n')
    for i in range(15):
        _write(tmp_path, f'tests/test_aaa_hub_{i:02d}.py', 'from hub_server import dispatch\n\ndef test_hub():\n    assert callable(dispatch)\n')
    _write(tmp_path, 'pytest.ini', '[pytest]\n')

    report = analyze_impact(root=str(tmp_path), symbols=['target_fn'])
    suggested = [ln for ln in report.splitlines() if ln.startswith('- `tests/')]
    assert any('tests/test_target_mod.py' in ln and '(stem)' in ln for ln in suggested[:3])
    assert any('tests/test_zeta_direct_import.py' in ln for ln in suggested[:3])
    idx_stem = next(i for i, ln in enumerate(suggested) if 'test_target_mod.py' in ln)
    idx_hub = next((i for i, ln in enumerate(suggested) if 'test_aaa_hub_' in ln), len(suggested))
    assert idx_stem < idx_hub

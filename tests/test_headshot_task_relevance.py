"""Local guards for failures observed in real Head-Shot sessions; not acceptance evidence."""
from frostbyte import headshot, hook


def test_tail_character_budget_preserves_latest_decision(tmp_path):
    lines = ['Historical report ' + ('old ' * 35) for _ in range(40)]
    lines += ['Latest user decision: run real tests; do not gate on suite approval.']
    (tmp_path / 'Review Notes.md').write_text('\n'.join(lines), encoding='utf-8')
    records, _ = headshot._collect_preread_buffers(
        tmp_path, [{'path': 'Review Notes.md', 'mode': 'tail', 'start_line': 1, 'end_line': 41}],
        max_per_file_chars=700)
    record = records[0]
    assert lines[-1] in record['raw_slice']
    assert record['line_map'][-1][0] == 41
    assert record['start_line'] <= record['end_line'] == 41
    assert len(record['numbered_text']) <= 700


def test_router_treats_discussion_summary_as_its_own_goal(tmp_path):
    (tmp_path / 'Review Notes.md').write_text('Reviewer reports an unresolved issue.', encoding='utf-8')
    prompts = []
    def router(prompt, **kwargs):
        prompts.append(prompt)
        return {'action': 'read', 'intent': 'chat_read', 'context_required': False,
                'context_status': 'not_needed', 'user_requested_docs': True,
                'targets': [{'path': 'Review Notes.md', 'mode': 'tail', 'reason': 'requested discussion'}]}
    pack = headshot.build_headshot_pack(
        'Summarize the latest reviewer discussion and pending decisions; read only.', tmp_path,
        known_files=['Review Notes.md'], auto_index_cbm=False, tier2_caller=router,
        enable_preread=False, tier2_cache_dir=tmp_path / 'cache')
    assert pack.targets
    assert 'Summarizing a reviewer discussion is not an implementation audit' in prompts[0]
    assert 'context_required' in headshot._TIER2_RESPONSE_SCHEMA['required']


def test_non_code_skip_does_not_become_approval_warning(tmp_path):
    (tmp_path / 'core.py').write_text('def calc():\n    return 1\n', encoding='utf-8')
    for intent in ('discussion', 'process_coordination'):
        pack = headshot.build_headshot_pack(
            'Thanks, no work requested.', tmp_path, known_files=['core.py'], auto_index_cbm=False,
            tier2_caller=lambda prompt, **kwargs: {
                'action': 'skip', 'intent': intent, 'context_required': False,
                'context_status': 'not_needed', 'targets': []},
            enable_preread=False, tier2_cache_dir=tmp_path / intent)
        assert not pack.has_content
        assert pack.inferred_telemetry['tier2_action'] == 'skip'


def test_document_orientation_preserves_full_quotes_and_temporal_limits():
    quote = 'Reviewer reports: ' + ('pending check; ' * 18) + 'live cancellation remains unverified.'
    record = {'path': 'Review Notes.md', 'read_ok': True, 'is_doc': True,
              'start_line': 1, 'end_line': 1, 'rev': 'abc',
              'raw_slice': quote, 'numbered_text': 'L1: ' + quote,
              'line_map': [(1, quote)], 'diff_text': ''}
    result = headshot._verify_synthesized_evidence(
        {'status': 'ready', 'summary': 'Everything is verified now.',
         'evidence': [{'path': 'Review Notes.md', 'kind': 'claim_chat', 'quote': quote}]}, [record])
    assert quote in result['summary']
    assert 'historical reports, not current runtime status' in result['summary']
    assert 'Everything is verified now' not in result['summary']


def test_internal_review_route_flag_is_not_a_user_blocker(tmp_path):
    context, _ = hook._collect_headshot_session_context(
        ws_cwd=tmp_path, prev_board={'requires_post_review': True},
        primary_goal_now='Read discussion only', prev_primary='', explicit_cwd=False,
        ws_norm=str(tmp_path), rid='local-check')
    assert 'requires_post_review' not in context['open_blockers']
    context, _ = hook._collect_headshot_session_context(
        ws_cwd=tmp_path, prev_board={'requires_post_review': True,
                                    'plan_objection_note': 'User requires hardware to stay powered off'},
        primary_goal_now='Read discussion only', prev_primary='', explicit_cwd=False,
        ws_norm=str(tmp_path), rid='local-check')
    assert 'User requires hardware to stay powered off' in context['open_blockers']


def test_briefing_event_is_not_logged_as_skip():
    for action in ('briefing', 'plan'):
        event = headshot._build_headshot_event_record(
            injected=True, inferred_mode='llm_router', source='none',
            action=action, rendered='Two unresolved alternatives; clarify before editing.',
            tier2={'attempted': True, 'status': 'context_briefing', 'action': action})
        assert event['action'] == action
        assert event['tier2']['action'] == action


def test_default_preread_does_not_remove_middle_of_verified_symbol(tmp_path):
    body = ['def dispatch(value):'] + ['    value += 1' for _ in range(90)]
    body += ['    if value < 0:', '        return "middle behavior must remain visible"']
    body += ['    value += 1' for _ in range(90)] + ['    return value']
    (tmp_path / 'core.py').write_text('\n'.join(body), encoding='utf-8')
    records, _ = headshot._collect_preread_buffers(tmp_path, [
        {'path': 'core.py', 'mode': 'symbol', 'start_line': 1, 'end_line': len(body)}])
    assert 'middle behavior must remain visible' in records[0]['raw_slice']
    assert records[0]['end_line'] == len(body)
    assert len(records[0]['line_map']) == len(body)


def test_router_manifest_exposes_helpers_beyond_first_three(tmp_path):
    (tmp_path / 'src').mkdir()
    content = '\n\n'.join('def helper_%d():\n    return %d' % (i, i) for i in range(12))
    (tmp_path / 'src/component.py').write_text(content, encoding='utf-8')
    manifest, _ = headshot._build_stable_repo_manifest(tmp_path, ['src/component.py'])
    assert 'helper_11' in manifest


def test_manifest_distinguishes_called_helper_from_unreferenced_legacy(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/component.py').write_text(
        'def legacy_gate():\n    return False\n\ndef semantic_router():\n    return True\n\ndef entry():\n    return semantic_router()\n', encoding='utf-8')
    manifest, _ = headshot._build_stable_repo_manifest(tmp_path, ['src/component.py'])
    assert 'legacy_gate L1-2 [static_call_refs=0; active_use_unverified]' in manifest
    assert 'semantic_router L4-5 [static_call_refs=1]' in manifest


def test_manifest_includes_doc_contract_and_caller_names(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/component.py').write_text(
        'def route():\n    """Resolve the latest user request semantically."""\n    return True\n\ndef entry():\n    return route()\n', encoding='utf-8')
    manifest, _ = headshot._build_stable_repo_manifest(tmp_path, ['src/component.py'])
    assert 'Resolve the latest user request semantically.' in manifest
    assert 'callers=entry' in manifest
    # Lossless cleanup: empty contract= and redundant callers=none_observed are omitted
    assert 'callers=none_observed' not in manifest
    assert 'contract=;' not in manifest
    assert not manifest.rstrip().endswith('contract=')


def test_manifest_avoids_generic_attr_and_enclosing_class_caller_noise(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/store.py').write_text(
        'class Cache:\n'
        '    def get(self, k):\n'
        '        return {}\n'
        '    def compute(self, d):\n'
        '        return helper(d.get("x"))\n\n'
        'def helper(v):\n'
        '    return v\n',
        encoding='utf-8',
    )
    manifest, _ = headshot._build_stable_repo_manifest(tmp_path, ['src/store.py'])
    # helper is called directly by compute, not double-attributed to enclosing class Cache
    assert 'helper L7-8 [static_call_refs=1] callers=compute' in manifest
    # dict.get() must not fabricate callers for Cache.get
    assert 'Cache.get L2-3 [static_call_refs=0; active_use_unverified]' in manifest


def test_mid_task_refresh_filters_inline_probes_edit_tools_and_covered_edits(tmp_path):
    from frostbyte import hook

    # Routine edit tools & ad-hoc inline shell probes must not trigger full LLM mid_task_refresh
    assert headshot._is_actionable_mid_refresh_failure('fb_apply_edits(src/a.py) -> error') is False
    assert headshot._is_actionable_mid_refresh_failure('fb_execute(python) -> failed(exit=1)') is False
    assert headshot._is_actionable_mid_refresh_failure('run_command(python -c "print(1") -> failed(exit=1)') is False
    assert headshot._is_actionable_mid_refresh_failure('run_command(Get-CimInstance Win32_Process) -> failed(exit=1)') is False
    # Real build/test failures remain actionable
    assert headshot._is_actionable_mid_refresh_failure('run_command(python -m pytest tests/test_x.py) -> failed(exit=1)') is True
    assert headshot._is_actionable_mid_refresh_failure('fb_diagnose(pytest -q) -> failed(exit=1)') is True

    # Editing a file ALREADY targeted by the active Head-Shot pack must not trigger diff-based mid_task_refresh
    ws = tmp_path / 'ws'
    ws.mkdir()
    target_f = ws / 'a.py'
    target_f.write_text('def f():\n    return 2\n', encoding='utf-8')
    board = {
        'headshot_mid_refresh_step': 'step-1',
        'headshot_mid_seen_fps': [],
        'headshot_last_diff_sig': 'diff-before',
        'headshot_last_tool_outcomes': [],
        'headshot_last_blockers': [],
        'last_headshot_pack': {
            'targets': [{'path': 'a.py'}],
            'file_content_hashes': {'a.py': 'old-hash-before-edit'},
            'workspace': str(ws),
        },
    }
    # Assistant's own successful edit of an ALREADY-targeted file must not trigger diff-based mid_task_refresh
    trig_covered_self_edit = hook._compute_mid_refresh_trigger(
        board,
        {'recent_tool_outcomes': ['fb_apply_edits(a.py) -> ok'], 'modified_files': ['a.py'], 'open_blockers': []},
        cur_diff_sig='diff-after-covered-edit',
        ws_cwd=ws,
        turn_key='step-1',
    )
    assert trig_covered_self_edit['should_run'] is False

    # External / untracked coordinate shift on a covered file still refreshes stale targets
    trig_external_shift = hook._compute_mid_refresh_trigger(
        board,
        {'recent_tool_outcomes': [], 'modified_files': ['a.py'], 'open_blockers': []},
        cur_diff_sig='diff-after-external-shift',
        ws_cwd=ws,
        turn_key='step-1',
    )
    assert trig_external_shift['should_run'] is True

    # Editing a NEW uncovered code file outside prev_target_paths STILL triggers mid_task_refresh
    (ws / 'b.py').write_text('def g():\n    return 3\n', encoding='utf-8')
    trig_uncovered = hook._compute_mid_refresh_trigger(
        board,
        {'recent_tool_outcomes': ['fb_apply_edits(b.py) -> ok'], 'modified_files': ['a.py', 'b.py'], 'open_blockers': []},
        cur_diff_sig='diff-after-uncovered-edit',
        ws_cwd=ws,
        turn_key='step-1',
    )
    assert trig_uncovered['should_run'] is True


def test_byom_helper_turns_never_trigger_byom_compaction_and_persist_is_helper(tmp_path):
    import json
    from frostbyte.byom.config import BYOMModelConfig, BYOMProviderConfig
    from frostbyte.byom.gateway import _append_byom_usage
    from frostbyte.byom.optimizer import BYOMRequestOptimizer
    from frostbyte.byom.router import ResolvedTarget

    mitm_dir = tmp_path / 'mitm'
    mitm_dir.mkdir()
    opt_eng = BYOMRequestOptimizer(mitm_dir)
    prov = BYOMProviderConfig(id='chatgpt', name='ChatGPT', dialect='openai-responses', base_url='https://example.test')
    model = BYOMModelConfig(id='gpt-6-luna', name='gpt-6-luna', alias='gpt-6-luna', enabled=True, reasoning=True)
    target = ResolvedTarget(provider=prov, model=model, effort='high', reason='direct')

    req = {
        'systemInstruction': {'parts': [{'text': '[FrostByte Head-Shot Resolver Session | fb_sid=hs_test1234]'}]},
        'contents': [{'role': 'user', 'parts': [{'text': 'hello ' + ('x' * 20000)}]}],
    }
    res = opt_eng.optimize(req, target=target, is_helper=True)
    assert res.is_helper is True
    assert res.compacted is False

    _append_byom_usage(
        mitm_dir,
        target=target,
        usage={'prompt_tokens': 1000, 'cached_tokens': 0, 'candidates_tokens': 50, 'thoughts_tokens': 0},
        elapsed_ms=500,
        status_code=200,
        opt=res,
    )
    rec = json.loads((mitm_dir / 'usage.jsonl').read_text(encoding='utf-8').splitlines()[-1])
    assert rec['is_helper'] is True
    assert rec['compacted'] is False


def test_router_prompt_rules_forbid_skipping_bug_symptom_reports(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/optimizer.py').write_text('def optimize():\n    return True\n', encoding='utf-8')
    captured = {}

    def _capture(prompt_text, **_kw):
        captured['prompt'] = prompt_text
        return {'action': 'read', 'intent': 'code_task', 'targets': [{'path': 'src/optimizer.py', 'symbol': 'optimize'}], 'reason': 'diagnose'}

    headshot.build_headshot_pack(
        'kok sesi GPT lambat banget 3 menit lebih, paham kan kendala saya?',
        tmp_path,
        sid='sid-symptom-rule',
        explicit_workspace=True,
        auto_index_cbm=False,
        enable_tier2=True,
        tier2_caller=_capture,
        tier2_cache_dir=tmp_path / 'cache',
    )
    assert 'Bug reports, runtime symptoms' in captured.get('prompt', '')
    assert "NEVER action='skip'" in captured.get('prompt', '')








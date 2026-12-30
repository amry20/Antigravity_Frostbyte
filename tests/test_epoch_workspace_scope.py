import pytest

from frostbyte.context_store import ContextStore
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.post_compact_continuity import PostCompactContinuityStore, post_compact_scope_key


@pytest.mark.parametrize('fb_sid', ['shared', ''])
def test_epoch_scope_isolated_across_workspaces_and_providers(tmp_path, fb_sid):
    runtime = tmp_path / 'mitm'
    pipe = MitmPipeline(mitm_dir=runtime)
    store = ContextStore(tmp_path / 'context.db')
    byom = PostCompactContinuityStore(runtime)
    identity = dict(fb_sid=fb_sid, truth_key='shared-truth')
    request = dict(method='POST', host='example.test', path='/v1/gen')
    summary = '# Resuming from a compaction\nIdentical summary across workspaces'
    for name, cwd in [('alpha', str(tmp_path / 'Alpha')), ('beta', str(tmp_path / 'Beta')), ('unknown', '')]:
        contents = [
            {'role': 'model', 'parts': [{'text': f'DECISION:\n- Preserve the {name} policy.\nFILES:\n- src/{name}_marker.py\n'}]},
            {'role': 'user', 'parts': [{'text': 'summarize'}]},
        ]
        if name != 'beta':
            pipe._capture_native_checkpoint_epoch_memory(contents, request_cwd=cwd, **identity, **request)
        if name != 'alpha':
            stats = byom.capture_checkpoint(contents, store=store, request_cwd=cwd, enabled=False, **identity)
            assert stats['epoch_saved'] == (1 if cwd else 0)
    for workspace, own, foreign in [('Alpha', 'alpha', 'beta'), ('Beta', 'beta', 'alpha')]:
        cwd = str(tmp_path / workspace)
        scoped = post_compact_scope_key(cwd, **identity)
        memory = str(store.load_epoch_memory(scoped)['memory'])
        assert f'{own}_marker' in memory and f'{foreign}_marker' not in memory
        assert 'unknown_marker' not in memory
        contents = [{'role': 'user', 'parts': [{'text': summary}]}]
        assert pipe._apply_native_compact_epoch_memory(contents, request_cwd=cwd, **identity, **request)
        output = contents[0]['parts'][0]['text']
        assert f'{own}_marker' in output and f'{foreign}_marker' not in output
        restarted = [{'role': 'user', 'parts': [{'text': summary}]}]
        assert PostCompactContinuityStore(runtime).apply_post_compact_injection(
            restarted, store=store, request_cwd=cwd, **identity,
        )[0]
        assert restarted == contents
    unknown = [{'role': 'user', 'parts': [{'text': summary}]}]
    assert not pipe._apply_native_compact_epoch_memory(unknown, request_cwd='', **identity, **request)
    assert unknown[0]['parts'][0]['text'] == summary


def test_workspace_scope_preserves_posix_case():
    assert post_compact_scope_key('/repo/Alpha', 's') != post_compact_scope_key('/repo/alpha', 's')
    assert post_compact_scope_key('C:/Repo/Alpha', 's') == post_compact_scope_key(r'c:\repo\alpha', 's')
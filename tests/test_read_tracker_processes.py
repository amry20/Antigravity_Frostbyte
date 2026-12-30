import os
from pathlib import Path
import subprocess
import sys

from frostbyte.edit_guards import ReadTracker


_WORKER = '''
import sys
from pathlib import Path
from frostbyte.edit_guards import ReadTracker
tracker = ReadTracker(persist_path=Path(sys.argv[1]))
print('ready', flush=True)
if input() == 'write':
    tracker.record_raw(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[3]))
    tracker.record_written(Path(sys.argv[4]), 1)
'''


def test_tracker_processes_preserve_credit_and_do_not_resurrect_clear(tmp_path):
    files = [tmp_path / name for name in ('shared.py', 'a.py', 'b.py')]
    for path in files:
        path.write_text('a\nb\nc\n', encoding='utf-8')
    persist = tmp_path / 'tracker.json'
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
    workers = [subprocess.Popen(
        [sys.executable, '-c', _WORKER, str(persist), str(files[0]), str(line), str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    ) for line, path in zip((1, 3), files[1:])]
    try:
        for proc in workers:
            assert proc.stdout.readline().strip() == 'ready'
        for proc in workers:
            proc.stdin.write('write\n')
            proc.stdin.flush()
        for proc in workers:
            out, err = proc.communicate(timeout=10)
            assert proc.returncode == 0, (out, err)
    finally:
        for proc in workers:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    def blocked(tracker, path, line):
        return tracker.check_edit(path, display_path=path.name, target_start=line,
                                  target_end=line, require_raw_read=True) is not None

    observer = ReadTracker(persist_path=persist)
    assert not blocked(observer, files[0], 1)
    assert blocked(observer, files[0], 2)
    assert not blocked(observer, files[0], 3)
    assert all(not blocked(observer, path, 1) for path in files[1:])
    ReadTracker(persist_path=persist).clear()
    assert blocked(observer, files[0], 1)
    observer.record_raw(files[1], 2, 2)
    fresh = ReadTracker(persist_path=persist)
    assert not blocked(fresh, files[1], 2) and blocked(fresh, files[0], 1)
    files[1].write_text('new contents\n', encoding='utf-8')
    assert blocked(fresh, files[1], 2)
    assert not list(tmp_path.glob('*.tmp'))
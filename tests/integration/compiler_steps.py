"""Isolated compiler workspaces and visible timings for HTTP integration fixtures."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic

WORKSPACES = Path(__file__).resolve().parents[2] / '.trn' / 'integration-workspaces'


@contextmanager
def fixture_workspace(suite, name):
    """Keep Terrane's own cache across runs; never share mutable inputs concurrently."""
    if os.environ.get('TERRANE_HTTP_TEST_COLD') == '1':
        with tempfile.TemporaryDirectory(prefix=f'http-{suite}-{name}-') as directory:
            yield Path(directory)
        return

    directory = WORKSPACES / suite / name
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.fixture.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def write_input(path, text):
    """Avoid invalidating mtime-sensitive compiler inputs on an unchanged rerun."""
    data = text.encode('utf-8')
    try:
        if path.read_bytes() == data:
            return
    except FileNotFoundError:
        pass
    path.write_bytes(data)


def run_compiler(args, *, label, **kwargs):
    step = f'terrane {args[1]}: {label}'
    print(f'\n  {step} ...', file=sys.stderr, flush=True)
    started = monotonic()
    try:
        result = subprocess.run(args, **kwargs)
    except (OSError, subprocess.SubprocessError) as error:
        print(f'  {step}: {error} ({monotonic() - started:.1f}s)', file=sys.stderr, flush=True)
        raise
    print(f'  {step}: exit {result.returncode} ({monotonic() - started:.1f}s)', file=sys.stderr, flush=True)
    return result

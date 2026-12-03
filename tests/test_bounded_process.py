"""Bounded fixtures only; no model execution or physical qualification."""
import os
import sys

import pytest

from long_haul.bounded_process import run_bounded


def fixture_environment():
    if os.name == 'nt':
        root = os.environ.get('SystemRoot') or os.environ['SYSTEMROOT']
        return {'SystemRoot': root, 'PATH': root + r'\System32'}
    return {'PATH': os.defpath}


@pytest.mark.parametrize(('program', 'limit', 'status', 'stdout', 'stderr'), [
    ("import os;os.write(1,b'1234')", 4, 'completed', b'1234', b''),
    ("import os;os.write(1,b'12345')", 4, 'output_limit', b'1234', b''),
    ("import os;os.write(2,b'12345')", 4, 'output_limit', b'', b'1234'),
    ("import os;os.write(1,b'12');os.write(2,b'34')", 4, 'completed', b'12', b'34'),
    ("import os;os.write(1,b'\\xff')", 4, 'completed', b'\xff', b''),
])
def test_bounded_byte_streams(program, limit, status, stdout, stderr):
    result = run_bounded([sys.executable, '-c', program], env=fixture_environment(), timeout=2, max_output_bytes=limit)
    assert (result.status, result.stdout, result.stderr) == (status, stdout, stderr)


@pytest.mark.parametrize('program', ["import time;time.sleep(2)",
                                    "import os,time;os.close(1);os.close(2);time.sleep(2)"])
def test_deadline_covers_silent_and_closed_pipes(program):
    result = run_bounded([sys.executable, '-c', program], env=fixture_environment(), timeout=0.2, max_output_bytes=32)
    assert result.status == 'timeout'




@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object fixture')
def test_windows_job_kills_inherited_pipe_descendant(tmp_path):
    import time

    marker = tmp_path / 'must-not-appear'
    started = tmp_path / 'started'
    child = ("import pathlib,sys,time;pathlib.Path(sys.argv[1]).write_text('started');"
             "time.sleep(3);pathlib.Path(sys.argv[2]).write_text('late')")
    launcher = ("import subprocess,sys; subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]]); "
                "sys.exit(0)")
    env = {'SystemRoot': os.environ['SystemRoot'], 'PATH': os.environ['SystemRoot'] + r'\System32'}
    result = run_bounded([sys.executable, '-c', launcher, child, str(started), str(marker)], env=env, timeout=2, max_output_bytes=32)
    assert result.status == 'timeout'
    assert started.exists()
    time.sleep(3.1)
    assert not marker.exists()


@pytest.mark.skipif(os.name != 'nt', reason='Windows llama adapter integration')
def test_windows_real_llama_probe_and_inference_output_limit(tmp_path, monkeypatch):
    from long_haul.adapters import llama_cpp
    from long_haul.models import InferenceProfile, ModelArtifact
    from long_haul.runtime import ExecutionRequest, FailureClass

    adapter = llama_cpp.LlamaCppAdapter(sys.executable)
    identity = adapter.identity()
    assert identity.capabilities['identity_probe'] == 'ready'
    assert identity.version.startswith('Python ')
    model = tmp_path / 'fixture.gguf'
    model.write_bytes(b'fixture')
    profile = InferenceProfile(id='fixture', runtime_id='llama.cpp', strategy='resident',
                               artifact=ModelArtifact(foundation='fixture'), participating_resources=['cpu'],
                               options={'model_path': str(model)})
    request = ExecutionRequest(request_id='fixture', profile=profile, prompt='fixture')
    monkeypatch.setattr(adapter, '_command', lambda _: [sys.executable, '-c', "print('abcdef')"])
    monkeypatch.setattr(llama_cpp, 'INFERENCE_OUTPUT_BYTES', 4)
    result = adapter.execute(request)
    assert not result.success and result.error_class is FailureClass.RESOURCE
    assert result.error_detail == 'llama.cpp output_limit'
    monkeypatch.setattr(adapter, '_command', lambda _: [str(tmp_path / 'absent.exe')])
    failed_launch = adapter.execute(request)
    assert not failed_launch.success and failed_launch.error_class == FailureClass.SYSTEM
    assert failed_launch.error_detail == 'llama.cpp missing'


def test_windows_completion_rechecks_reader_limit_after_join_observation():
    import threading
    import time

    from long_haul.windows_bounded_process import _await_result

    exceeded, failed = threading.Event(), threading.Event()
    class Process:
        def poll(self):
            return 0
    class Reader:
        def is_alive(self):
            exceeded.set()
            return False
    assert _await_result(Process(), [Reader()], exceeded, failed, time.monotonic() + 1) == 'output_limit'


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group implementation')
def test_cancellation_reaps_owned_process(monkeypatch):
    from long_haul import bounded_process

    created = []
    start = bounded_process.subprocess.Popen
    def track(*args, **kwargs):
        process = start(*args, **kwargs)
        created.append(process)
        return process
    def cancel(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(bounded_process.subprocess, 'Popen', track)
    monkeypatch.setattr(bounded_process, 'read_bounded', cancel)
    with pytest.raises(KeyboardInterrupt):
        run_bounded([sys.executable, '-c', 'import time; time.sleep(2)'],
                    env=fixture_environment(), timeout=1, max_output_bytes=32)
    assert created[0].poll() is not None
    assert created[0].stdout.closed and created[0].stderr.closed


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group implementation')
@pytest.mark.parametrize(('clean', 'expected'), [(True, 'io_error'), (False, 'cleanup_failed')])
def test_posix_read_error_is_typed_after_cleanup(monkeypatch, clean, expected):
    from long_haul import bounded_process

    real_cleanup = bounded_process.cleanup_process_group
    def fail_read(*args, **kwargs):
        raise OSError('injected read failure')
    def cleanup(process):
        assert real_cleanup(process)
        return clean
    monkeypatch.setattr(bounded_process, 'read_bounded', fail_read)
    monkeypatch.setattr(bounded_process, 'cleanup_process_group', cleanup)
    result = run_bounded([sys.executable, '-c', 'import time; time.sleep(2)'],
                         env=fixture_environment(), timeout=1, max_output_bytes=32)
    assert result.status == expected
    assert result.stdout == result.stderr == b''


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process-group implementation')
def test_posix_cancellation_remains_cancellation_when_cleanup_is_unconfirmed(monkeypatch):
    from long_haul import bounded_process

    real_cleanup = bounded_process.cleanup_process_group
    def cancel(*args, **kwargs):
        raise KeyboardInterrupt
    def cleanup(process):
        real_cleanup(process)
        return False
    monkeypatch.setattr(bounded_process, 'read_bounded', cancel)
    monkeypatch.setattr(bounded_process, 'cleanup_process_group', cleanup)
    with pytest.raises(KeyboardInterrupt):
        run_bounded([sys.executable, '-c', 'import time; time.sleep(2)'],
                    env=fixture_environment(), timeout=1, max_output_bytes=32)


def test_windows_cleanup_closes_pipes_without_started_readers():
    import io
    from types import SimpleNamespace

    from long_haul.windows_bounded_process import _cleanup

    process = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO(),
                              poll=lambda: 0, wait=lambda timeout: 0)
    assert _cleanup(SimpleNamespace(CloseHandle=lambda _: 1), object(), process, [], True, [])
    assert process.stdin.closed and process.stdout.closed and process.stderr.closed


def test_launch_status_channel_rejects_missing_and_error_status():
    import threading

    from long_haul.windows_bounded_process import _read_launch_status

    for message, expected, status in ((b'S', False, []), (b'M', True, ['missing']),
                                      (b'D', True, ['denied']), (b'E', True, ['io_error']),
                                      (b'', True, ['io_error'])):
        reader, writer = os.pipe()
        if message:
            os.write(writer, message)
        os.close(writer)
        failed = threading.Event()
        launch_failure = []
        _read_launch_status(reader, failed, launch_failure)
        assert failed.is_set() is expected
        assert launch_failure == status


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object fixture')
def test_windows_distinguishes_failed_target_launch_from_exit_125(tmp_path):
    from long_haul.adapters.llama_cpp import _version_probe

    env = fixture_environment()
    missing = run_bounded([str(tmp_path / 'missing.exe')], env=env, timeout=4, max_output_bytes=128)
    assert missing.status == 'missing'
    assert _version_probe(tmp_path / 'missing.exe', 4) == ('missing', None)
    child = run_bounded([sys.executable, '-c', 'import sys; sys.exit(125)'],
                        env=env, timeout=4, max_output_bytes=128)
    assert child.status == 'completed'
    assert child.returncode == 125

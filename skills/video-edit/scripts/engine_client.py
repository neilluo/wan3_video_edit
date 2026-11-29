"""Engine CLI transport: bounded pipe draining, one core JSON, fixed executable."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

from contracts import VideoEditError, non_secret, redact

_LIMIT = 2 * 1024 * 1024
_SAFE_READ = {'doctor', 'config-check', 'schema', 'status', 'inspect'}
_IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')


def _fail(code):
    raise VideoEditError(code, 'Pipeline guard stopped; retain checkpoint and core facts')


class EngineCLI:
    """Bounded pipe draining, one core JSON, fixed executable, never shell strings."""

    def __init__(self, logger=None):
        self.logger = logger
        self.login_shell = None
        self.last_outcome = None
        self.cli = str(Path(__file__).with_name('video_edit.py'))

    def _execute(self, arguments, timeout_seconds, login_shell=None):
        self.last_outcome = None
        argv = [sys.executable, self.cli, *arguments]
        if login_shell:
            argv = [login_shell, '-lic', 'exec "$@"', 'video-edit', *argv]
        started = time.monotonic()
        if self.logger:
            self.logger.emit('engine_start', command=arguments[0], login_shell=bool(login_shell))
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   shell=False, start_new_session=True)
        deadline = started + timeout_seconds
        buffers, sizes = [bytearray(), bytearray()], [0, 0]

        def drain(index, stream):
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                sizes[index] += len(chunk)
                if len(buffers[index]) < _LIMIT:
                    buffers[index].extend(chunk[:_LIMIT - len(buffers[index])])
            stream.close()

        threads = [threading.Thread(target=drain, args=(i, stream), daemon=True)
                   for i, stream in enumerate((process.stdout, process.stderr))]
        for thread in threads:
            thread.start()
        timed_out = False
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
            for thread in threads:
                thread.join(timeout=max(0, deadline - time.monotonic()))
            timed_out = any(thread.is_alive() for thread in threads)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if timed_out or process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=1)
            cleanup_deadline = time.monotonic() + 0.5
            for thread in threads:
                thread.join(timeout=max(0, cleanup_deadline - time.monotonic()))
        elapsed = time.monotonic() - started
        if self.logger:
            self.logger.emit('engine_end', command=arguments[0], elapsed_seconds=elapsed,
                             exit_code=process.returncode, stdout_bytes=sizes[0], stderr_bytes=sizes[1],
                             stderr='SUPPRESSED', timed_out=timed_out, queue_seconds=0,
                             first_event_seconds=None)
        if timed_out:
            _fail('ENGINE_TIMEOUT')
        if sizes[0] > _LIMIT:
            _fail('ENGINE_OUTPUT_LIMIT')
        records = []
        for line in bytes(buffers[0]).decode('utf-8', errors='replace').splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and type(value.get('ok')) is bool:
                records.append(value)
        if len(records) != 1:
            _fail('ENGINE_INVALID_JSON')
        value = redact(records[0])
        if process.returncode and value.get('ok'):
            _fail('ENGINE_EXIT_MISMATCH')
        self.last_outcome = {'command': arguments[0], 'process_exited': True,
                             'exit_code': process.returncode, 'error_code': value.get('error_code')}
        return value

    def call(self, arguments: list[str], timeout_seconds=120):
        if (not isinstance(arguments, list) or not arguments
                or any(not isinstance(a, str) or '\x00' in a for a in arguments)):
            _fail('INVALID_ARGUMENT')
        non_secret(arguments)
        value = self._execute(arguments, timeout_seconds, self.login_shell)
        if arguments[0] == 'doctor' and value.get('error_code') == 'MISSING_API_KEY' and not self.login_shell:
            shell = os.environ.get('SHELL', '/bin/zsh' if sys.platform == 'darwin' else '')
            if shell not in ('/bin/zsh', '/bin/bash') or not os.path.isfile(shell):
                _fail('ENVIRONMENT_RECOVERY_UNAVAILABLE')
            value = self._execute(arguments, timeout_seconds, shell)
            if value.get('ok'):
                self.login_shell = shell
        if value.get('error_code') == 'TASK_BUSY' and arguments[0] in _SAFE_READ:
            value = self._execute(arguments, timeout_seconds, self.login_shell)
        return value


class TaskEngine:
    """Bind an EngineCLI to a specific job store: build --task args and wrap in a logger span."""

    def __init__(self, store, client):
        self.store = store
        self.client = client

    @property
    def last_outcome(self):
        return getattr(self.client, 'last_outcome', None)

    def call(self, command, *arguments, timeout_seconds=120):
        store = self.store
        args = [command]
        if command not in ('doctor', 'prepare', 'config-check', 'schema'):
            args += ['--task', str(store.task)]
        args += [str(a) for a in arguments]
        with store.logger.span(command, task_id=store.state.get('task_id'), attempt=1) as annotate:
            value = self.client.call(args, timeout_seconds=timeout_seconds)
            non_secret(value)
            annotate.annotate(error_code=value.get('error_code'), ok=value.get('ok'))
        if value.get('ok') is not True:
            code = value.get('error_code')
            raise VideoEditError(code if isinstance(code, str) and _IDENTIFIER.fullmatch(code) else 'ENGINE_ERROR',
                                 'Engine stopped; retain its verified outcome',
                                 details={'engine_outcome': getattr(self.client, 'last_outcome', None),
                                          'core_details': value.get('details')})
        return value

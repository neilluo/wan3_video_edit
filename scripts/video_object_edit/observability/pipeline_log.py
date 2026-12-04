from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit


_MASK = "REDACTED"
_CPU_SCOPE = "constructing_thread_only"
_MAX_RECORD_BYTES = 65536
_RESERVED = frozenset({
    "event", "trace_id", "span_id", "parent_span_id", "stage", "status",
    "attempt", "errors", "seq", "ts", "mono", "thread", "thread_cpu_ms",
    "wall_ms", "thread_cpu_scope", "thread_cpu_scope_id",
    "thread_cpu_start_ms", "thread_cpu_end_ms",
})
_TOKEN_COUNTERS = frozenset({
    "input_tokens", "output_tokens", "total_tokens", "max_output_tokens",
    "cache_tokens", "thinking_tokens",
})
_SECRET_KEY = re.compile(
    r"secret|password|passwd|authorization|credential|apikey|token|accesskey|"
    r"privatekey|signature|cookie", re.I,
)
_URL = re.compile(r"\bhttps?://[^\s<>\"']+", re.I)
_DATA = re.compile(r"data:[^\s<>\"']+", re.I)
_BASE64 = re.compile(r"(?<![\w+/])[A-Za-z0-9+/_-]{128,}={0,2}(?![\w+/])")
_SECRET_VALUE = re.compile(
    r"\bsk-[A-Za-z0-9_-]+|\bBearer\s+[^\s\"'<>;,]+|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bLTAI[A-Za-z0-9]{8,}\b|"
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", re.I,
)
_ASSIGNMENT = re.compile(
    r"\bauthorization[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\r\n]*)|"
    r"\b(?:[\w-]*(?:secret|password|passwd|credential|token)[\w-]*|"
    r"api[_ -]?key|access[_ -]?key|private[_ -]?key)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.I,
)
_PROMPT_TEXT = re.compile(r"\b(?:raw[_ -]?prompt|prompt)[\"']?\s*[:=]\s*[^\r\n]*", re.I)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S,
)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _key_name(key):
    return re.sub(r"[^a-z0-9]", "", key.casefold())


def _scrub_url(match):
    original = match.group(0)
    try:
        parts = urlsplit(original)
        names = [_key_name(unquote(key)) for key, _ in parse_qsl(parts.query)]
        signed = any(
            _SECRET_KEY.search(name) or name.startswith(("xamz", "xoss"))
            or name in {"sig", "expires", "aksignature", "auth"}
            or "prompt" in name or "base64" in name
            for name in names
        )
        credentials = "@" in parts.netloc
        if signed or credentials:
            return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))
        return original
    except ValueError:
        return _MASK


def _redact_text(value):
    value = _PRIVATE_KEY.sub(_MASK, value)
    value = _URL.sub(_scrub_url, value)
    value = _DATA.sub(_MASK, value)
    value = _SECRET_VALUE.sub(_MASK, value)
    value = _ASSIGNMENT.sub(_MASK, value)
    value = _PROMPT_TEXT.sub(_MASK, value)
    value = _BASE64.sub(_MASK, value)
    return value if len(value) <= 8192 else value[:8192] + "[TRUNCATED]"


def _redact(value, seen=None, depth=0):
    if isinstance(value, str):
        return _redact_text(value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if _number(value) else None
    if isinstance(value, Path):
        return _redact_text(str(value))
    if not isinstance(value, (dict, list, tuple)) or depth >= 32:
        return _MASK
    seen = set() if seen is None else seen
    identity = id(value)
    if identity in seen:
        return _MASK
    seen.add(identity)
    try:
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    key = str(key) if key is None or isinstance(key, (int, float, bool)) else _MASK
                name = _key_name(key)
                safe_key = _redact_text(key)
                if key.casefold() in _TOKEN_COUNTERS and (item is None or _number(item)):
                    result[safe_key] = item
                elif _SECRET_KEY.search(name) or "base64" in name or "b64" in name:
                    result[safe_key] = _MASK
                elif "prompt" in name and name != "promptsummary":
                    result[safe_key] = _MASK
                else:
                    result[safe_key] = _redact(item, seen, depth + 1)
            return result
        return [_redact(item, seen, depth + 1) for item in value]
    finally:
        seen.remove(identity)


def _fields(fields):
    return _redact({key: value for key, value in fields.items() if key.casefold() not in _RESERVED})


def _check_directory(fd, private=False):
    info = os.fstat(fd)
    uid = os.geteuid()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, uid}:
        raise PermissionError(errno.EPERM, "Unsafe log directory ownership")
    if private:
        if info.st_uid != uid:
            raise PermissionError(errno.EPERM, "Log directory is not owned by this user")
    elif info.st_mode & 0o022:
        if not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise PermissionError(errno.EPERM, "Writable log ancestor is unsafe")


def _open_directory(path, create=False):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("Parent traversal is not allowed for logs")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        _check_directory(fd)
        components = path.parts[1:]
        for index, component in enumerate(components):
            try:
                child = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
                child = os.open(component, flags, dir_fd=fd)
            try:
                _check_directory(child, private=create and index == len(components) - 1)
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        if create:
            _check_directory(fd, private=True)
            os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_file(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "Log file must be a regular file")
    if info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise PermissionError(errno.EPERM, "Unsafe log file links or ownership")
    return info


def _open_file(directory_fd, name, create=False):
    flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    flags |= os.O_RDWR | os.O_CREAT | os.O_APPEND if create else os.O_RDONLY
    fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
    try:
        _check_file(fd)
        if create:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in log record")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Non-finite number in log record")


def _read_records(fd):
    trace = None
    previous = -1
    os.lseek(fd, 0, os.SEEK_SET)
    with os.fdopen(os.dup(fd), "rb") as stream:
        while True:
            line = stream.readline(_MAX_RECORD_BYTES + 1)
            if not line:
                break
            if len(line) > _MAX_RECORD_BYTES or not line.endswith(b"\n"):
                raise ValueError("Oversized or unterminated log record")
            try:
                record = json.loads(line.decode("utf-8"), object_pairs_hook=_json_object,
                                    parse_constant=_invalid_constant)
            except (UnicodeError, ValueError, RecursionError) as exc:
                raise ValueError("Malformed JSONL log record") from exc
            if not isinstance(record, dict):
                raise ValueError("Log record must be an object")
            record_trace = record.get("trace_id")
            seq = record.get("seq")
            if not isinstance(record_trace, str) or not record_trace:
                raise ValueError("Missing trace attribution")
            if trace is not None and record_trace != trace:
                raise ValueError("Log contains mismatching traces")
            if not isinstance(seq, int) or isinstance(seq, bool) or seq <= previous:
                raise ValueError("Log sequence must be strictly increasing")
            if not _number(record.get("mono")) or not isinstance(record.get("event"), str):
                raise ValueError("Invalid log event or timestamp")
            trace, previous = record_trace, seq
            yield record


class Span:
    def __init__(self, logger, stage, fields):
        if not isinstance(stage, str) or not stage:
            raise ValueError("Span stage must be a nonempty string")
        attempt = fields.get("attempt", 1)
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            raise ValueError("Span attempt must be a positive integer")
        self._logger = logger
        self.trace_id = logger.trace_id
        self.span_id = uuid.uuid4().hex
        self.parent_span_id = None
        self.stage = _redact_text(stage)
        self._attempt = attempt
        self._fields = _fields(fields)
        self._owner = None
        self._entered = False
        self._active = False
        self._start_mono = None
        self._start_cpu_ms = None

    def __enter__(self):
        if self._entered:
            raise ValueError("A span cannot be entered twice")
        self._entered = True
        self._owner = threading.current_thread()
        stack = self._logger._stack()
        self.parent_span_id = stack[-1].span_id if stack else None
        stack.append(self)
        try:
            record = self._logger._emit("span_start", self._fields, span=self)
        except BaseException:
            stack.pop()
            raise
        self._start_mono = record["mono"]
        self._start_cpu_ms = record["thread_cpu_ms"]
        self._active = True
        return self

    def annotate(self, **fields):
        if not self._active or threading.current_thread() is not self._owner:
            raise ValueError("Only the active span's thread can annotate it")
        self._fields.update(_fields(fields))

    def __exit__(self, exc_type, exc, traceback):
        stack = self._logger._stack()
        if not self._active or threading.current_thread() is not self._owner or stack[-1] is not self:
            raise ValueError("Spans must exit in order on their owning thread")
        try:
            errors = [] if exc is None else [_redact_text(f"{exc_type.__name__}: {exc}")]
            self._logger._emit("span_end", self._fields, span=self,
                               status="ok" if exc is None else "error", errors=errors, ending=True)
        finally:
            stack.pop()
            self._active = False
        return False


class PipelineLogger:
    def __init__(self, log_dir: Path, trace_id: str):
        if not isinstance(trace_id, str) or not trace_id or _redact_text(trace_id) != trace_id:
            raise ValueError("Trace ID must be nonempty and contain no credentials or payloads")
        self.trace_id = trace_id
        self.log_dir = Path(log_dir).absolute()
        self.log_file = self.log_dir / "events.jsonl"
        self._owner = threading.current_thread()
        self._cpu_origin = time.thread_time()
        self._cpu_scope_id = uuid.uuid4().hex
        self._root_span_id = uuid.uuid4().hex
        self._local = threading.local()
        self._condition = threading.Condition()
        self._items = deque()
        self._queue_limit = 256
        self._failure = None
        self._closing = False
        self._done = False
        self._seq = 1
        self._directory_fd = _open_directory(self.log_dir, create=True)
        self._fd = None
        try:
            self._fd = _open_file(self._directory_fd, "events.jsonl", create=True)
            for record in _read_records(self._fd):
                if record["trace_id"] != trace_id:
                    raise ValueError("Existing log belongs to a different trace")
                if _redact(record) != record:
                    raise ValueError("Existing log contains unsafe credential or payload text")
                self._seq = record["seq"] + 1
            os.fchmod(self._fd, 0o600)
            self._worker = threading.Thread(target=self._writer,
                                            name=f"pipeline-log-{self._cpu_scope_id[:8]}", daemon=True)
            self._worker.start()
        except BaseException:
            if self._fd is not None:
                os.close(self._fd)
            os.close(self._directory_fd)
            raise

    def _stack(self):
        if not hasattr(self._local, "spans"):
            self._local.spans = []
        return self._local.spans

    def _raise_failure(self):
        if self._failure is not None:
            raise self._failure

    def emit(self, event, **fields) -> dict:
        return self._emit(event, _fields(fields))

    def _emit(self, event, fields, span=None, status="running", errors=None, ending=False):
        if not isinstance(event, str) or not event:
            raise ValueError("Event must be a nonempty string")
        event = _redact_text(event)
        if span is None:
            stack = self._stack()
            span = stack[-1] if stack else None
        with self._condition:
            self._condition.wait_for(
                lambda: len(self._items) < self._queue_limit or self._failure is not None or self._closing
            )
            self._raise_failure()
            if self._closing:
                raise ValueError("Logger is closed")
            mono = time.monotonic()
            cpu = ((time.thread_time() - self._cpu_origin) * 1000
                   if threading.current_thread() is self._owner else None)
            record = dict(fields)
            record.update({
                "event": event,
                "trace_id": self.trace_id,
                "span_id": span.span_id if span else self._root_span_id,
                "parent_span_id": span.parent_span_id if span else None,
                "stage": span.stage if span else None,
                "status": status if span else "ok",
                "attempt": span._attempt if span else 1,
                "errors": [] if errors is None else errors,
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "mono": mono,
                "thread": _redact_text(threading.current_thread().name),
                "thread_cpu_ms": cpu,
                "thread_cpu_scope": _CPU_SCOPE,
                "thread_cpu_scope_id": self._cpu_scope_id,
            })
            if ending:
                record["wall_ms"] = max(0.0, (mono - span._start_mono) * 1000)
                record["thread_cpu_start_ms"] = span._start_cpu_ms
                record["thread_cpu_end_ms"] = cpu
                record["thread_cpu_ms"] = (max(0.0, cpu - span._start_cpu_ms)
                                            if cpu is not None and span._start_cpu_ms is not None else None)
            data = (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
            if len(data) > _MAX_RECORD_BYTES:
                raise ValueError("Redacted log record exceeds the size limit")
            self._seq += 1
            self._items.append(("record", data))
            self._condition.notify_all()
            return record

    def span(self, stage, **fields) -> Span:
        return Span(self, stage, fields)

    def _check_destination(self):
        info = _check_file(self._fd)
        _check_directory(self._directory_fd, private=True)
        directory = os.fstat(self._directory_fd)
        configured_fd = _open_directory(self.log_dir)
        try:
            configured = os.fstat(configured_fd)
            if (configured.st_dev, configured.st_ino) != (directory.st_dev, directory.st_ino):
                raise PermissionError(errno.EPERM, "Log directory was replaced")
        finally:
            os.close(configured_fd)
        named = os.stat("events.jsonl", dir_fd=self._directory_fd, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino) or stat.S_ISLNK(named.st_mode):
            raise PermissionError(errno.EPERM, "Log destination was replaced")
        if stat.S_IMODE(info.st_mode) != 0o600 or stat.S_IMODE(directory.st_mode) != 0o700:
            raise PermissionError(errno.EPERM, "Log destination permissions changed")

    def _write(self, data):
        self._check_destination()
        remaining = memoryview(data)
        while remaining:
            try:
                written = os.write(self._fd, remaining)
            except InterruptedError:
                continue
            if written <= 0:
                raise OSError(errno.EIO, "Log writer made no progress")
            remaining = remaining[written:]

    def _sync(self):
        self._check_destination()
        os.fsync(self._fd)
        os.fsync(self._directory_fd)

    def _writer(self):
        failure = None
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: bool(self._items))
                    kind, payload = self._items.popleft()
                    self._condition.notify_all()
                if kind == "record":
                    self._write(payload)
                else:
                    self._sync()
                    with self._condition:
                        payload.set()
                        self._condition.notify_all()
                    if kind == "close":
                        break
        except BaseException as exc:
            failure = exc
        finally:
            for fd in (self._fd, self._directory_fd):
                try:
                    os.close(fd)
                except BaseException as exc:
                    if failure is None:
                        failure = exc
            with self._condition:
                self._failure = failure
                self._closing = True
                self._done = True
                self._items.clear()
                self._condition.notify_all()

    def flush(self):
        with self._condition:
            self._condition.wait_for(
                lambda: len(self._items) < self._queue_limit or self._failure is not None or self._closing
            )
            self._raise_failure()
            if self._closing:
                self._condition.wait_for(lambda: self._done)
                self._raise_failure()
                return
            barrier = threading.Event()
            self._items.append(("flush", barrier))
            self._condition.notify_all()
            self._condition.wait_for(lambda: barrier.is_set() or self._done)
            self._raise_failure()

    def close(self):
        with self._condition:
            if not self._closing:
                self._closing = True
                self._condition.notify_all()
                self._condition.wait_for(lambda: len(self._items) < self._queue_limit or self._done)
                if not self._done:
                    self._items.append(("close", threading.Event()))
                    self._condition.notify_all()
            self._condition.wait_for(lambda: self._done)
        self._worker.join()
        self._raise_failure()


def _union(intervals):
    total = 0.0
    end = None
    for start, stop in sorted(intervals):
        if end is None or start > end:
            total += stop - start
        elif stop > end:
            total += stop - end
        end = stop if end is None else max(end, stop)
    return total


def _cpu_total(groups):
    return sum(_union(intervals) for intervals in groups.values()) if groups else None


def _reported(records, key):
    values = [record[key] for record in records
              if record.get("event") != "span_start" and _number(record.get(key)) and record[key] >= 0]
    return sum(values) if values else None


def summarize_events(log_file):
    path = Path(log_file).absolute()
    directory_fd = _open_directory(path.parent)
    try:
        fd = _open_file(directory_fd, path.name)
    finally:
        os.close(directory_fd)
    try:
        records = list(_read_records(fd))
    finally:
        os.close(fd)
    if not records:
        raise ValueError("Cannot summarize an empty log")
    starts = {}
    intervals = []
    cpu_groups = {}
    stage_data = {}
    for record in records:
        if record["event"] == "span_start":
            starts[record.get("span_id")] = record
            continue
        if record["event"] != "span_end":
            continue
        stage = record.get("stage")
        if not isinstance(stage, str) or not _number(record.get("wall_ms")) or record["wall_ms"] < 0:
            raise ValueError("Invalid completed span")
        start = starts.pop(record.get("span_id"), None)
        stop = record["mono"]
        begin = start["mono"] if start is not None else stop - record["wall_ms"] / 1000
        if begin > stop:
            raise ValueError("Span interval runs backwards")
        interval = (begin, stop)
        intervals.append(interval)
        data = stage_data.setdefault(stage, {"records": [], "intervals": [], "cpu": {}})
        data["records"].append(record)
        data["intervals"].append(interval)
        cpu_start = record.get("thread_cpu_start_ms")
        cpu_end = record.get("thread_cpu_end_ms")
        scope_id = record.get("thread_cpu_scope_id")
        if record.get("thread_cpu_scope") == _CPU_SCOPE and isinstance(scope_id, str):
            if _number(cpu_start) and _number(cpu_end):
                if cpu_end < cpu_start:
                    raise ValueError("CPU interval runs backwards")
                cpu_interval = (cpu_start, cpu_end)
                cpu_groups.setdefault(scope_id, []).append(cpu_interval)
                data["cpu"].setdefault(scope_id, []).append(cpu_interval)
    stages = {}
    for stage, data in stage_data.items():
        ends = data["records"]
        errors = [record.get("errors", []) for record in ends]
        if any(not isinstance(items, list) or any(not isinstance(item, str) for item in items) for items in errors):
            raise ValueError("Invalid span errors")
        stages[stage] = {
            "attempts": len(ends),
            "errors": sum(len(items) for items in errors),
            "status": ends[-1].get("status"),
            "wall_ms": _union(data["intervals"]) * 1000,
            "thread_cpu_ms": _cpu_total(data["cpu"]),
            "prefill_ms": _reported(ends, "prefill_ms"),
            "decode_ms": _reported(ends, "decode_ms"),
        }
    return {
        "trace_id": records[0]["trace_id"],
        "events": len(records),
        "wall_ms": _union(intervals) * 1000,
        "thread_cpu_ms": _cpu_total(cpu_groups),
        "thread_cpu_scope": _CPU_SCOPE,
        "prefill_ms": _reported(records, "prefill_ms"),
        "decode_ms": _reported(records, "decode_ms"),
        "stages": stages,
    }

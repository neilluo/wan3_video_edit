"""Private append-only prompt log: verbatim (unredacted) key prompt events.

Entries are validated against a strict allowlist and rejected (never redacted)
when they carry credential-like text or inline base64 payloads. Each log file is
deduplicated independently by event_id and history is never rewritten.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from video_object_edit.contracts import VideoEditError, non_secret
from video_object_edit.storage.state import _absolute_fd, _io_error

SCHEMA_VERSION = 'video-edit-prompt-log/1'
LOG_NAME = 'prompt-log.jsonl'
EVENTS = frozenset({'REJECTED', 'NEEDS_USER_CHOICE', 'CANCELLED', 'PLANNED', 'STOPPED',
                    'SUBMITTING', 'SUBMITTED', 'SUBMISSION_UNKNOWN', 'NOT_SUBMITTED', 'FINAL'})
MAX_LINE_BYTES = 256 * 1024
ORIGINAL_PROMPT_LIMIT = 32000  # Same bound as the intent classifier, so every accepted request is loggable.

_EVENT_ID = re.compile(r'[A-Za-z0-9_-]{8,128}')
_STATUS = re.compile(r'[A-Za-z0-9_-]{1,64}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
# Rejected, never redacted: inline media and credential formats specific enough to avoid product names.
_FORBIDDEN = (
    re.compile(r';base64,', re.I),
    re.compile(r'[A-Za-z0-9+/_-]{128,}'),
    re.compile(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b', re.A),
    re.compile(r'\bLTAI[A-Za-z0-9]{8,}\b', re.A),
    re.compile(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', re.A),
    re.compile(r'-----BEGIN [^-]*PRIVATE KEY-----'),
)
_REQUIRED = ('event_id', 'event', 'original_prompt', 'status')
_TEXT = {'request_ref': None, 'task_id': None, 'wan_prompt': 20000, 'planning_mode': None,
         'grounding': None, 'choice_kind': None, 'intent': None,
         'error_code': None, 'wan_model': None, 'wan_resolution': None, 'provider_task_id': None,
         'mode': None, 'edit_brief': 8000, 'prompt_draft': 20000,
         'reason': 4000, 'question': 4000}
_LISTS = ('user_choice', 'options')
_OPTIONAL = (*_TEXT, *_LISTS, 'request_sha256')
_IDENTIFIER_FIELDS = frozenset({'event_id', 'request_ref', 'task_id', 'provider_task_id', 'request_sha256'})
_AUTOMATIC = ('schema_version', 'recorded_at', 'prompts_identical')
_APPEND = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC


def _invalid(message):
    raise VideoEditError('PROMPT_LOG_INVALID', message)


def project_log_path(project):
    return Path(project) / '.video-edit' / LOG_NAME


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _forbidden(text):
    return any(pattern.search(text) for pattern in _FORBIDDEN)


def validate_prompt(text):
    """Fail before any model call when an original prompt could not be logged verbatim."""
    if not isinstance(text, str) or not text or len(text) > ORIGINAL_PROMPT_LIMIT:
        _invalid(f'original_prompt must be a nonempty string of at most {ORIGINAL_PROMPT_LIMIT} characters')
    if _forbidden(text):
        _invalid('Inline media or credential-like text is forbidden in the prompt log')
    non_secret(text)


def _normalize(entry):
    if not isinstance(entry, dict):
        _invalid('Prompt log entry must be an object')
    if any(not isinstance(key, str) for key in entry):
        _invalid('Prompt log field names must be strings')
    if set(entry) & set(_AUTOMATIC):
        _invalid('Automatic prompt log fields cannot be supplied')
    if set(entry) - set(_REQUIRED) - set(_OPTIONAL):
        _invalid('Unknown prompt log field')
    if any(key not in entry for key in _REQUIRED):
        _invalid('Missing required prompt log field')
    event_id, event, prompt, status = (entry[key] for key in _REQUIRED)
    if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
        _invalid('Invalid event_id')
    if not isinstance(event, str) or event not in EVENTS:
        _invalid('Unknown prompt log event')
    if not isinstance(prompt, str) or not prompt or len(prompt) > ORIGINAL_PROMPT_LIMIT:
        _invalid(f'original_prompt must be a nonempty string of at most {ORIGINAL_PROMPT_LIMIT} characters')
    if not isinstance(status, str) or not _STATUS.fullmatch(status):
        _invalid('Invalid status')
    result = {key: entry[key] for key in _REQUIRED}
    for key, limit in _TEXT.items():
        value = entry.get(key)
        if value is not None and (not isinstance(value, str) or (limit is not None and len(value) > limit)):
            _invalid(f'Invalid {key}')
        result[key] = value
    for key in _LISTS:
        value = entry.get(key)
        if value is not None and (not isinstance(value, list) or any(not isinstance(item, str) for item in value)):
            _invalid(f'{key} must be a list of strings')
        result[key] = None if value is None else list(value)
    digest = entry.get('request_sha256')
    if digest is not None and (not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
        _invalid('request_sha256 must be 64 lowercase hex characters')
    result['request_sha256'] = digest
    if any(_forbidden(text) for key, value in result.items() if key not in _IDENTIFIER_FIELDS
           for text in _strings(value)):
        _invalid('Inline media or credential-like text is forbidden in the prompt log')
    result['schema_version'] = SCHEMA_VERSION
    result['recorded_at'] = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    wan_prompt = result['wan_prompt']
    result['prompts_identical'] = None if wan_prompt is None else prompt == wan_prompt
    non_secret(result)
    return result


def _serialize(entry):
    try:
        line = (json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                           allow_nan=False) + '\n').encode('utf-8')
    except (TypeError, ValueError, UnicodeError):
        _invalid('Prompt log entry is not serializable')
    if len(line) > MAX_LINE_BYTES:
        _invalid('Prompt log entry exceeds 256 KiB')
    return line


def _safe_file(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
        raise VideoEditError('UNSAFE_PATH', 'Prompt log must be a private, unlinked regular file')
    return info


def _event_ids(payload):
    found = set()
    for raw in payload.split(b'\n'):
        try:
            record = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError):
            continue  # A torn trailing line is not a recorded event.
        if isinstance(record, dict) and isinstance(record.get('event_id'), str):
            found.add(record['event_id'])
    return found


def _append(directory, line, event_id, *, create):
    """Append one line under an exclusive lock; True if written, False if deduplicated."""
    try:
        folder = _absolute_fd(os.fspath(directory), directory=True, create_directory=create)
    except OSError as error:
        raise _io_error(error) from None
    fd = reader = None
    try:
        fd = os.open(LOG_NAME, _APPEND, 0o600, dir_fd=folder)
        info = _safe_file(fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        reader = os.open(LOG_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
        current = _safe_file(reader)
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise VideoEditError('UNSAFE_PATH', 'Prompt log was replaced while opening')
        chunks = []
        while block := os.read(reader, 1024 * 1024):
            chunks.append(block)
        payload = b''.join(chunks)
        if event_id in _event_ids(payload):
            return False
        data = (b'\n' + line) if payload and not payload.endswith(b'\n') else line
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.fsync(folder)
        return True
    except OSError as error:
        raise _io_error(error) from None
    finally:
        for handle in (reader, fd, folder):
            if handle is not None:
                os.close(handle)


def append_entry(project, entry, *, job_root=None):
    normalized = _normalize(entry)
    line = _serialize(normalized)
    targets = []
    if job_root is not None:
        targets.append((Path(job_root), False))
    targets.append((Path(project) / '.video-edit', True))
    written, skipped = [], []
    for directory, create in targets:
        path = str(directory / LOG_NAME)
        (written if _append(directory, line, normalized['event_id'], create=create) else skipped).append(path)
    return {'entry': normalized, 'written': written, 'skipped': skipped}


def read_entries(path, *, skip_invalid=False):
    try:
        fd = _absolute_fd(os.fspath(path))
    except OSError as error:
        raise _io_error(error) from None
    with os.fdopen(fd, 'rb') as stream:
        payload = stream.read()
    entries = []
    for raw in payload.split(b'\n'):
        if not raw:
            continue
        try:
            record = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError):
            if skip_invalid:
                continue  # A torn line from an interrupted append is not a recorded event.
            _invalid('Prompt log contains an invalid line')
        if not isinstance(record, dict):
            if skip_invalid:
                continue
            _invalid('Prompt log line is not an object')
        entries.append(record)
    return entries

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time
import uuid

from video_object_edit.application.pipeline_state import _identifier, _path
from video_object_edit.application.prompt_evaluation import _read_cases, _material_path
from video_object_edit.contracts import VideoEditError, non_secret
from video_object_edit.storage import state

SOURCE_ROOT = Path(__file__).resolve().parents[2]
_ARMS = ('baseline', 'candidate')
_INSTRUCTION_LIMIT = 64 * 1024


def _fail(code: str, message: str) -> None:
    raise VideoEditError(code, message)


def _outside_package(path: Path) -> None:
    roots = [SOURCE_ROOT]
    plugin = SOURCE_ROOT.parent.parent
    if (plugin / '.qoder-plugin' / 'plugin.json').is_file():
        roots.append(plugin)
    if any(path.is_relative_to(root) for root in roots):
        _fail('UNSAFE_PATH', 'PoC 工作根必须位于源码及 Plugin 安装目录之外。')


def _instructions(path: Path) -> tuple[str, str]:
    try:
        with state._parent(str(path.parent), path.name) as (directory, leaf):
            fd = os.open(leaf, state._FILE | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    _fail('POC_INSTRUCTIONS_INVALID', '候选理解指令必须是普通 UTF-8 文件。')
                raw = stream.read(_INSTRUCTION_LIMIT + 1)
        if len(raw) > _INSTRUCTION_LIMIT:
            _fail('POC_INSTRUCTIONS_INVALID', '理解指令文件不能超过 64 KiB。')
        text = raw.decode('utf-8')
    except UnicodeError:
        _fail('POC_INSTRUCTIONS_INVALID', '理解指令必须为 UTF-8。')
    except OSError as error:
        raise state._io_error(error) from None
    non_secret(text)
    if not text.strip() or len(text) > 16000:
        _fail('POC_INSTRUCTIONS_INVALID', '完整理解指令须非空且不超过 16000 字。')
    return text, hashlib.sha256(raw).hexdigest()


def _source_hashes() -> dict:
    files = sorted((SOURCE_ROOT / 'scripts').rglob('*.py'))
    files.extend([SOURCE_ROOT / 'scripts' / 'video_pipeline.sh',
                  SOURCE_ROOT / 'config' / 'model-capabilities.json'])
    return {str(path.relative_to(SOURCE_ROOT)): state.hash_file(path) for path in files}


def _new_run(project: Path, run_id: str) -> Path:
    relative = '.video-edit/poc/' + run_id
    try:
        with state._parent(str(project), relative, create=True) as (directory, leaf):
            os.mkdir(leaf, 0o700, dir_fd=directory)
            os.fsync(directory)
    except OSError as error:
        raise state._io_error(error) from None
    return project / relative


def _write_instructions(root: Path, arm: str, text: str) -> str:
    relative = 'instructions/' + arm + '.txt'
    with state.locked(str(root)):
        state._atomic_payload(str(root), relative, text.encode('utf-8'), create_only=True)
    return str(root / relative)


def _verify(manifest: dict, root: Path) -> None:
    if (manifest.get('schema_version') != 'poc-run-manifest/1'
            or manifest.get('source_root') != str(SOURCE_ROOT)
            or manifest.get('run_root') != str(root)):
        _fail('POC_BINDING_MISMATCH', '对照清单不属于当前源码和运行目录。')
    project = _path(manifest['work_root'], directory=True)
    _outside_package(project)
    if not root.is_relative_to(project / '.video-edit' / 'poc'):
        _fail('POC_BINDING_MISMATCH', '运行目录不属于冻结的私有工作根。')
    if _source_hashes() != manifest['source_hashes']:
        _fail('POC_SOURCE_CHANGED', '源码已变化，保留本轮记录，不继续对照。')
    for path, digest in manifest['input_hashes'].items():
        if state.hash_file(path) != digest:
            _fail('POC_INPUT_CHANGED', '本轮输入或指令已变化，保留冻结记录。')
    from video_object_edit.engine.configuration import resolve_llm_config
    if resolve_llm_config(project)['fingerprint'] != manifest['llm_config_fingerprint']:
        _fail('LLM_CONFIG_CHANGED', '两臂只能使用同一冻结的百炼配置。')


def run_worker(run_root: str, arm: str, repetition: int) -> dict:
    root = _path(run_root, directory=True)
    manifest = state._read_json(str(root), 'manifest.json')
    if arm not in _ARMS or type(repetition) is not int or not 0 <= repetition < manifest['repetitions']:
        _fail('POC_ARGUMENT_INVALID', '实验臂或 repetition 不属于本轮声明。')
    _verify(manifest, root)
    spec = next(item for item in manifest['arms'] if item['id'] == arm)
    text, digest = _instructions(Path(spec['instruction_file']))
    if digest != spec['instruction_sha256']:
        _fail('POC_INPUT_CHANGED', '实验臂指令不匹配冻结 hash。')
    from video_object_edit.stages import understanding_stage
    from video_object_edit.application.prompt_evaluation import run_prompt_tests
    # A worker owns its process; the stage computes its normal identity from this exact instruction.
    understanding_stage._UNDERSTANDING_INSTRUCTIONS = text
    identifier = 'poc-' + state.fingerprint({'run_id': manifest['run_id'], 'arm': arm,
                                            'repetition': repetition})[:32]
    report = run_prompt_tests(manifest['work_root'], manifest['cases_file'], identifier)
    _verify(manifest, root)
    return {'completed': report['completed'], 'phase': report['phase'],
            'run_id': identifier, 'report_path': report['report_path']}


def _failure(code: str) -> dict:
    return {'completed': False, 'phase': 'STOPPED', 'error_code': code}


def _dispatch(root: Path, manifest: dict, arm: str, repetition: int) -> dict:
    identifier = 'poc-' + state.fingerprint({'run_id': manifest['run_id'], 'arm': arm,
                                            'repetition': repetition})[:32]
    arguments = [sys.executable, '-B', str(SOURCE_ROOT / 'scripts' / 'video_poc.py'),
                 'worker', '--run-root', str(root), '--arm', arm,
                 '--repetition', str(repetition)]
    started = time.monotonic()
    outcome = {'arm': arm, 'repetition': repetition, 'run_id': identifier,
               'started': False, 'timed_out': False, 'exit_code': None, 'stderr': 'SUPPRESSED'}
    process = None
    try:
        _verify(manifest, root)
        from video_object_edit.application.video_pipeline import precheck_model
        preflight = precheck_model(manifest['work_root'])
        environment = None
        outcome['environment_inheritance'] = 'CURRENT_PROCESS'
        if not preflight.get('completed'):
            if (preflight.get('error_code') != 'MISSING_API_KEY'
                    or preflight.get('provider') != 'dashscope-bailian'
                    or preflight.get('network_checked') is not False
                    or os.environ.get('_VIDEO_EDIT_LOGIN_ENV') == '1'):
                _fail(preflight.get('error_code') or 'POC_ENVIRONMENT_NOT_READY', '本地百炼环境未就绪，不启动实验。')
            login_shell = os.environ.get('SHELL', '/bin/zsh' if sys.platform == 'darwin' else '')
            if login_shell not in ('/bin/zsh', '/bin/bash') or not os.path.isfile(login_shell):
                _fail('ENVIRONMENT_RECOVERY_UNAVAILABLE', '无法继承已验证登录 Shell 的环境。')
            arguments = [login_shell, '-lic', 'exec "$@"', 'video-poc', *arguments]
            environment = {**os.environ, '_VIDEO_EDIT_LOGIN_ENV': '1'}
            outcome['environment_inheritance'] = 'LOGIN_SHELL_ONCE_BEFORE_REQUESTS'
        process = subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   cwd=str(SOURCE_ROOT), shell=False, start_new_session=True, env=environment)
        outcome['started'] = True
        try:
            stdout, _ = process.communicate(timeout=manifest['timeout_seconds'])
        except subprocess.TimeoutExpired:
            outcome['timed_out'] = True
            os.killpg(process.pid, signal.SIGKILL)
            stdout, _ = process.communicate()
        outcome['exit_code'] = process.returncode
        if outcome['timed_out']:
            outcome['error'] = _failure('POC_WORKER_TIMEOUT')
        elif len(stdout) > 65536:
            outcome['error'] = _failure('POC_WORKER_OUTPUT_LIMIT')
        else:
            try:
                receipt = json.loads(stdout, object_pairs_hook=state._pairs,
                                     parse_constant=state._bad_constant)
                non_secret(receipt)
                if not isinstance(receipt, dict):
                    raise ValueError('receipt')
                outcome['receipt'] = receipt
                if receipt.get('error_code'):
                    outcome['error'] = _failure(receipt['error_code'])
                elif (receipt.get('run_id') != identifier
                      or receipt.get('report_path') != str(Path(manifest['work_root']) / '.video-edit'
                                                           / 'prompt-tests' / identifier / 'report.json')):
                    outcome['error'] = _failure('POC_BINDING_MISMATCH')
                elif process.returncode != (0 if receipt.get('completed') is True else 2):
                    outcome['error'] = _failure('POC_WORKER_EXIT_MISMATCH')
            except (ValueError, UnicodeError, TypeError):
                outcome['error'] = _failure('POC_WORKER_RECEIPT_INVALID')
        directory = Path(manifest['work_root']) / '.video-edit' / 'prompt-tests' / identifier
        try:
            report = state._read_json(str(directory), 'report.json')
            if (report.get('run_id') != identifier
                    or report.get('project') != manifest['work_root']
                    or report.get('cases_sha256') != manifest['cases_sha256']):
                _fail('POC_BINDING_MISMATCH', '实际测试报告不匹配本轮冻结输入。')
            outcome['report'] = report
            receipt = outcome.get('receipt', {})
            if (not outcome.get('error')
                    and (receipt.get('completed') != report.get('completed')
                         or receipt.get('phase') != report.get('phase'))):
                outcome['error'] = _failure('POC_WORKER_REPORT_MISMATCH')
        except VideoEditError as error:
            if error.code != 'NOT_FOUND':
                raise
            records = []
            for case in manifest['cases']:
                try:
                    records.append(state._read_json(str(directory), case['id'] + '.json'))
                except VideoEditError as missing:
                    if missing.code != 'NOT_FOUND':
                        raise
            outcome['report'] = {'cases': records, 'completed': False, 'phase': 'STOPPED'}
        _verify(manifest, root)
    except VideoEditError as error:
        outcome['error'] = _failure(error.code)
    except OSError:
        outcome['error'] = _failure('POC_WORKER_IO_ERROR')
    finally:
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    outcome['elapsed_seconds'] = round(time.monotonic() - started, 3)
    return outcome


def _answer_contract(record: dict) -> list:
    contract = []
    for answer in record.get('test_answers', []):
        option = next((item for item in answer.get('options', [])
                       if item.get('id') == answer.get('option_id')), None)
        contract.append({'question': answer.get('question'), 'choice_kind': answer.get('kind'),
                         'label': option.get('label') if option else None,
                         'description': option.get('description') if option else None})
    return contract


def _pairs(manifest: dict, outcomes: list[dict]) -> list[dict]:
    pairs = []
    for repetition in range(manifest['repetitions']):
        arms = {item['arm']: item for item in outcomes if item['repetition'] == repetition}
        for case in manifest['cases']:
            pair = {'id': case['id'], 'repetition': repetition}
            for arm in _ARMS:
                outcome = arms.get(arm, {})
                record = next((item for item in outcome.get('report', {}).get('cases', [])
                               if item.get('id') == case['id']), None)
                valid = (record is not None and record.get('source') == case['source']
                         and record.get('product') == case['product']
                         and record.get('source_hash') == manifest['input_hashes'][case['source']]
                         and record.get('product_hash') == manifest['input_hashes'][case['product']]
                         and record.get('original_request', {}).get('target') == case['target'])
                result = record.get('result', {}) if record else {}
                completed = (valid and record.get('completed') is True
                             and result.get('mode') == 'PLAN_ONLY' and result.get('phase') == 'PLANNED'
                             and isinstance(result.get('prompt_draft'), str) and bool(result['prompt_draft'].strip())
                             and result.get('video') is None and result.get('wan_prompt') is None
                             and not outcome.get('error'))
                arm_run_id = 'poc-' + state.fingerprint({'run_id': manifest['run_id'], 'arm': arm,
                                                         'repetition': repetition})[:32]
                request_ref = 'prompt-tests-' + state.fingerprint({'run_id': arm_run_id, 'case_id': case['id']})[:32]
                job_root = Path(manifest['work_root']) / '.video-edit' / 'pipelines' / request_ref
                pair[arm] = {'completed': bool(completed),
                             'phase': record.get('phase') if record else 'STOPPED' if outcome.get('started') else 'NOT_STARTED',
                             'request_ref': record.get('request_ref') if record else request_ref,
                             'worker_started': bool(outcome.get('started')), 'terminal_record_observed': record is not None,
                             'job_root': str(job_root), 'checkpoint_path': str(job_root / 'checkpoint.json'),
                             'evidence_scope': '确定性作业定位；缺少终态报告时不证明已完成或已外发。',
                             'input_binding_valid': bool(valid),
                             'edit_brief': result.get('edit_brief'), 'prompt_draft': result.get('prompt_draft'),
                             'answer_contract': _answer_contract(record) if record else None,
                             'test_answers': record.get('test_answers', []) if record else [],
                             'error': outcome.get('error') or (record.get('error') if record else None)}
            pair['both_planned'] = all(pair[arm]['completed'] for arm in _ARMS)
            pair['answer_contract_equal'] = (pair['both_planned']
                and pair['baseline']['answer_contract'] == pair['candidate']['answer_contract'])
            pair['semantic_acceptance'] = 'PENDING'
            pairs.append(pair)
    return pairs


def compare(project: str, cases: str, candidate_instructions: str, *,
            repetitions: int = 1, timeout_seconds: int = 1200, run_id: str | None = None) -> dict:
    if (type(repetitions) is not int or repetitions < 1
            or type(timeout_seconds) is not int or timeout_seconds <= 0):
        _fail('POC_ARGUMENT_INVALID', 'repetitions 与 timeout-seconds 必须为正整数。')
    project_path = _path(project, directory=True)
    _outside_package(project_path)
    cases_path = _path(cases)
    candidate_path = _path(candidate_instructions)
    original, cases_digest = _read_cases(cases_path)
    candidate, candidate_digest = _instructions(candidate_path)
    from video_object_edit.stages.understanding_stage import _UNDERSTANDING_INSTRUCTIONS
    baseline = _UNDERSTANDING_INSTRUCTIONS
    if candidate == baseline:
        _fail('POC_NO_INTERVENTION', '候选指令与基线相同，不能构成对照干预。')
    from video_object_edit.engine.configuration import resolve_llm_config
    config = resolve_llm_config(project_path)
    frozen_cases = [{**case, 'source': _material_path(cases_path.parent, case['source']),
                     'product': _material_path(cases_path.parent, case['product'])} for case in original['cases']]
    inputs = {str(cases_path): cases_digest, str(candidate_path): candidate_digest}
    for case in frozen_cases:
        for name in ('source', 'product'):
            inputs[case[name]] = state.hash_file(case[name])
    identifier = _identifier(run_id or str(uuid.uuid4()))
    source_hashes = _source_hashes()
    root = _new_run(project_path, identifier)
    state.atomic_json(str(root), 'cases.json', {'schema_version': 'prompt-tests/3', 'cases': frozen_cases}, create_only=True)
    frozen_path = root / 'cases.json'
    inputs[str(frozen_path)] = state.hash_file(frozen_path)
    arms = []
    for arm, text in (('baseline', baseline), ('candidate', candidate)):
        path = _write_instructions(root, arm, text)
        digest = state.hash_file(path)
        inputs[path] = digest
        arms.append({'id': arm, 'model': config['snapshot']['model'],
                     'parameters': config['snapshot']['call_parameters']['edit_understanding'],
                     'instruction_file': path, 'instruction_sha256': digest,
                     'instruction_fingerprint': state.fingerprint(text)})
    manifest = {'schema_version': 'poc-run-manifest/1', 'run_id': identifier,
                'source_root': str(SOURCE_ROOT), 'work_root': str(project_path), 'run_root': str(root),
                'result_root': str(root / 'results'), 'capture_root': str(root / 'captures'),
                'source_hashes': source_hashes, 'source_version': state.fingerprint(source_hashes),
                'input_hashes': inputs, 'cases_file': str(frozen_path), 'cases_sha256': inputs[str(frozen_path)],
                'original_cases_file': str(cases_path), 'original_cases_sha256': cases_digest,
                'cases': frozen_cases, 'arms': arms, 'repetitions': repetitions,
                'timeout_seconds': timeout_seconds, 'llm_config_fingerprint': config['fingerprint'],
                'mode': 'PLAN_ONLY', 'until': 'prompt', 'answer_policy': 'current-test-responder',
                'planned_sample_count': 6 * repetitions}
    state.atomic_json(str(root), 'manifest.json', manifest, create_only=True)
    outcomes = []
    for repetition in range(repetitions):
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='prompt-poc') as pool:
            futures = [pool.submit(_dispatch, root, manifest, arm, repetition) for arm in _ARMS]
            current = [future.result() for future in futures]
        outcomes.extend(current)
        for outcome in current:
            label = f"{outcome['arm']}-{repetition}.json"
            state.atomic_json(str(root), 'captures/' + label,
                              {key: value for key, value in outcome.items() if key != 'report'}, create_only=True)
            state.atomic_json(str(root), 'results/' + label, outcome, create_only=True)
        if any(item.get('error') for item in current):
            break
    pairs = _pairs(manifest, outcomes)
    commands = [command for item in outcomes for case in item.get('report', {}).get('cases', [])
                for command in case.get('engine_commands', [])]
    from video_object_edit.application.prompt_evaluation import _wan_operations
    operations = _wan_operations(commands)
    completed_count = sum(pair[arm]['completed'] for pair in pairs for arm in _ARMS)
    pending_count = sum(pair[arm]['phase'] == 'NEEDS_USER_CHOICE' for pair in pairs for arm in _ARMS)
    not_started_count = sum(pair[arm]['phase'] == 'NOT_STARTED' for pair in pairs for arm in _ARMS)
    completed = completed_count == manifest['planned_sample_count']
    report = {'schema_version': 'video-prompt-contrast/1', 'run_id': identifier,
              'completed': completed,
              'phase': 'PLANNED' if completed else 'NEEDS_USER_CHOICE' if pending_count else 'STOPPED',
              'mode': 'PLAN_ONLY', 'until': 'prompt', 'video': None, 'wan_prompt': None,
              'planned_sample_count': manifest['planned_sample_count'], 'completed_sample_count': completed_count,
              'pending_sample_count': pending_count, 'not_started_sample_count': not_started_count,
              'failed_sample_count': manifest['planned_sample_count'] - completed_count - pending_count - not_started_count,
              'started_arm_count': sum(item['started'] for item in outcomes),
              'complete_pair_count': sum(pair['both_planned'] for pair in pairs),
              'same_answer_pair_count': sum(pair['answer_contract_equal'] for pair in pairs),
              'manifest_path': str(root / 'manifest.json'), 'report_path': str(root / 'report.json'),
              'outcomes': outcomes, 'pairs': pairs, 'engine_commands': commands, 'wan_operations': operations,
              'semantic_acceptance': 'PENDING', 'video_acceptance': 'NOT_RUN',
              'validation_scope': '真实两臂 Prompt-only；完成率不是准确率。答案合同不同的结果不能作为同条件语义对照。'}
    state.atomic_json(str(root), 'report.json', report, create_only=True)
    return {key: value for key, value in report.items() if key not in ('outcomes', 'pairs', 'engine_commands')}

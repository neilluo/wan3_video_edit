from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
from urllib.parse import unquote, urlsplit
import zipfile

from video_object_edit.application.pipeline_state import _path
from video_object_edit.contracts import VideoEditError, non_secret
from video_object_edit.storage import state

_PRODUCTION = 'skills/video-object-edit-v2'
_POC = 'skills/video-object-edit-poc'
_POC_SOURCE = '.qoder/skills/video-object-edit-poc'
_CONFIG = ('llm.example.toml', 'wan.example.toml', 'model-capabilities.json', 'prompt-tests.example.json')
_REFERENCES = ('runtime.md', 'engine-runtime.md', 'agent-prompts.md')
_PRIVATE_PATH = re.compile(r'/(?:Users|home|root)/[^\s<>"\'`]+|/(?:private/)?var/folders/[^\s<>"\'`]+')
_LINK = re.compile(r'!?\[[^\]\n]*\]\(([^\s()]+)\)')


def _fail(code: str, message: str) -> None:
    raise VideoEditError(code, message, _environment_redaction=False)


def _read(source: Path, name: str) -> bytes:
    try:
        with state._parent(str(source), name) as (directory, leaf):
            fd = os.open(leaf, state._FILE | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 8 * 1024 * 1024:
                    _fail('PLUGIN_SOURCE_INVALID', '发布输入必须是普通文本且不超过 8 MiB。')
                payload = stream.read(8 * 1024 * 1024 + 1)
        text = payload.decode('utf-8')
    except (OSError, UnicodeError):
        _fail('PLUGIN_SOURCE_INVALID', '白名单发布输入必须是可读取的普通 UTF-8 文件。')
    if len(payload) > 8 * 1024 * 1024 or _PRIVATE_PATH.search(text):
        _fail('PLUGIN_PRIVATE_PATH', '发布输入过大或含机器私人路径，不回显内容。')
    return payload


def _paths(source: Path) -> dict[str, str]:
    names = {'SKILL.md', 'pyproject.toml', 'uv.lock', 'scripts/video_pipeline.py',
             'scripts/video_edit.py', 'scripts/video_pipeline.sh', 'scripts/video_poc.py'}
    for namespace in ('video_object_edit', 'video_object_edit_poc'):
        for path in (source / 'scripts' / namespace).rglob('*.py'):
            if not any(part.startswith('.') or part == '__pycache__' for part in path.relative_to(source).parts):
                names.add(str(path.relative_to(source)))
    names.update('config/' + name for name in _CONFIG)
    names.update('references/' + name for name in _REFERENCES)
    paths = {name: _PRODUCTION + '/' + name for name in sorted(names)}
    paths['config/video-plugin.json'] = '.qoder-plugin/plugin.json'
    paths[_POC_SOURCE + '/SKILL.md'] = _POC + '/SKILL.md'
    paths[_POC_SOURCE + '/references/prompt-contrast.md'] = _POC + '/references/prompt-contrast.md'
    return paths


def _replace(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        _fail('PLUGIN_SOURCE_CHANGED', '已知安装路径适配锚点变化，停止装配。')
    return text.replace(old, new, 1)


def _adapt(files: dict[str, bytes]) -> None:
    name = _PRODUCTION + '/SKILL.md'
    text = files[name].decode().replace('[--project "<工作根>"]', '--project "<插件之外的绝对工作根>"')
    text = _replace(text,
        '脚本解析安装软链接；工作根未提供时使用真实 Skill 根的兄弟目录 `.video-object-edit-v2-work`，只使用其 `.video-edit/.venv/bin/python`。',
        '脚本解析安装软链接；必须在操作前显式传入 `--project` 和整个 Plugin 根之外的已有规范绝对工作根，没有默认工作根。只使用其 `.video-edit/.venv/bin/python`。')
    files[name] = text.replace('(docs/architecture/overview.md)', '(#规划链路)').encode()
    name = _PRODUCTION + '/references/runtime.md'
    text = _replace(files[name].decode(),
        '按显式工作根（`--project` 在子命令前）或默认兄弟目录 `.video-object-edit-v2-work` 选择 `.video-edit/.venv/bin/python`。',
        '必须按显式外部工作根（`--project` 在子命令前）选择 `.video-edit/.venv/bin/python`，没有默认工作根，拒绝整个 Plugin 根内的运行数据目录。')
    files[name] = text.replace('(../docs/architecture/overview.md)', '(../SKILL.md#规划链路)').encode()
    name = _PRODUCTION + '/scripts/video_pipeline.sh'
    text = _replace(files[name].decode(),
        'project="$skill_root/../.video-object-edit-v2-work"\n'
        'if [ "${1-}" = --project ]; then\n'
        '    [ "$#" -ge 2 ] && [ -n "$2" ] || stop PROJECT_REQUIRED \'请提供工作根目录。\'\n'
        '    project=$2\n'
        '    shift 2\n'
        'fi',
        'plugin_root=$(CDPATH= cd -P -- "$skill_root/../.." && pwd -P) || stop PLUGIN_NOT_FOUND \'无法定位 Plugin。\'\n'
        '[ "${1-}" = --project ] || stop PROJECT_REQUIRED \'必须显式提供插件之外的工作根。\'\n'
        '[ "$#" -ge 2 ] && [ -n "$2" ] || stop PROJECT_REQUIRED \'请提供工作根目录。\'\n'
        'project=$2\nshift 2\n'
        'case "$project" in /*) ;; *) stop UNSAFE_PATH \'工作根必须为绝对路径。\' ;; esac\n'
        'case "$project" in *//*|*/./*|*/../*|*/.|*/..) stop UNSAFE_PATH \'工作根须为规范绝对路径。\' ;; esac')
    files[name] = _replace(text, 'python="$project/.video-edit/.venv/bin/python"',
        'case "$project" in "$plugin_root"|"$plugin_root"/*) stop PROJECT_INSIDE_PLUGIN \'运行数据必须位于整个 Plugin 根之外。\' ;; esac\n'
        'python="$project/.video-edit/.venv/bin/python"').encode()
    name = _POC + '/SKILL.md'
    text = files[name].decode()
    files[name] = text.replace('"<真实视频Skill根>/scripts/video_poc.py" package',
                              '"<完整开发源码根>/scripts/video_poc.py" package').encode()


def _validate(files: dict[str, bytes]) -> dict:
    try:
        metadata = json.loads(files['.qoder-plugin/plugin.json'], object_pairs_hook=state._pairs,
                              parse_constant=state._bad_constant)
        non_secret(metadata, _environment=False)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _fail('PLUGIN_MANIFEST_INVALID', 'Plugin 元数据须为非秘密合法 JSON。')
    fields = {'name', 'displayName', 'version', 'description', 'keywords'}
    if (not isinstance(metadata, dict) or set(metadata) != fields
            or any(not isinstance(metadata[key], str) or not metadata[key].strip()
                   for key in ('name', 'version', 'displayName', 'description'))
            or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', metadata['name'])
            or not re.fullmatch(r'\d+\.\d+\.\d+', metadata['version'])
            or not isinstance(metadata['keywords'], list) or not metadata['keywords']
            or any(not isinstance(word, str) or not word.strip() for word in metadata['keywords'])):
        _fail('PLUGIN_MANIFEST_INVALID', 'Plugin 元数据须为合法身份、版本和非秘密主题。')
    for directory, name in ((_PRODUCTION, 'video-object-edit-v2'), (_POC, 'video-object-edit-poc')):
        text = files[directory + '/SKILL.md'].decode()
        if not re.match(r'\A---\nname: ' + re.escape(name) + r'\ndescription: [^\n]+\n---\n', text):
            _fail('PLUGIN_SKILL_INVALID', '两个 Skill 必须具有与目录一致的合法 frontmatter。')
    required = ('scripts/video_pipeline.py', 'scripts/video_edit.py', 'scripts/video_poc.py',
                'scripts/video_object_edit/__init__.py', 'scripts/video_object_edit/application/prompt_evaluation.py',
                'scripts/video_object_edit/stages/understanding_stage.py',
                'scripts/video_object_edit_poc/__init__.py', 'scripts/video_object_edit_poc/prompt_contrast.py',
                'scripts/video_object_edit_poc/plugin_package.py')
    if any(_PRODUCTION + '/' + name not in files for name in required):
        _fail('PLUGIN_SOURCE_INCOMPLETE', '缺少同包业务或开发入口。')
    compiled = 0
    for name, payload in files.items():
        if name.startswith('/') or any(part in ('', '.', '..') for part in name.split('/')):
            _fail('UNSAFE_PATH', '发布成员必须是安全相对路径。')
        text = payload.decode('utf-8')
        if _PRIVATE_PATH.search(text):
            _fail('PLUGIN_PRIVATE_PATH', '发布包不能包含机器私人路径。')
        if name.endswith('.py'):
            try:
                compile(payload, name, 'exec')
            except (SyntaxError, ValueError, UnicodeError):
                _fail('PLUGIN_COMPILE_FAILED', '发布 Python 源码语法无效，不回显内容。')
            compiled += 1
        if name.endswith('.md'):
            if re.search(r'^\s*\[[^\]]+\]:', text, re.M):
                _fail('PLUGIN_LINK_INVALID', '仅支持当前包的直接 Markdown 引用，不自动修复新格式。')
            for target in _LINK.findall(text):
                try:
                    link = urlsplit(target)
                except ValueError:
                    _fail('PLUGIN_LINK_INVALID', '发布文档包含无效引用，不回显原文。')
                if link.scheme in ('http', 'https', 'mailto', 'tel'):
                    continue
                destination = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(link.path))) if link.path else name
                if link.scheme or link.netloc or destination not in files:
                    _fail('PLUGIN_LINK_INVALID', '发布包存在缺失或越界的本地引用。')
                if link.fragment:
                    headings = re.findall(r'^#{1,6}\s+(.+)$', files[destination].decode(), re.M)
                    anchors = {re.sub(r'[^\w\s-]', '', heading.lower()).replace(' ', '-') for heading in headings}
                    if unquote(link.fragment) not in anchors:
                        _fail('PLUGIN_LINK_INVALID', '发布包存在缺失的引用锚点。')
    shell = files[_PRODUCTION + '/scripts/video_pipeline.sh']
    if (b'.video-object-edit-v2-work' in shell or b'PROJECT_INSIDE_PLUGIN' not in shell
            or b'.video-object-edit-v2-work' in files[_PRODUCTION + '/SKILL.md']
            or b'.video-object-edit-v2-work' in files[_PRODUCTION + '/references/runtime.md']):
        _fail('PLUGIN_PROJECT_BOUNDARY_INVALID', 'Plugin 必须要求显式外部工作根。')
    result = subprocess.run(['/bin/sh', '-n'], input=shell, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10)
    if result.returncode:
        _fail('PLUGIN_SHELL_INVALID', '生成的 Shell 语法无效。')
    return {'manifest': True, 'skill_frontmatter': True, 'required_files': True,
            'python_compiled': compiled, 'markdown_links': True, 'shell_syntax': True,
            'private_path_scan': True, 'runtime_executed': False}


def build_plugin(source_root: Path, output: str) -> dict:
    source = _path(source_root, directory=True)
    destination = _path(output, directory=True)
    if (destination.is_relative_to(source) or source.is_relative_to(destination)
            or any((parent / '.qoder-plugin').exists() for parent in (destination, *destination.parents))):
        _fail('PLUGIN_OUTPUT_UNSAFE', '发布父目录必须位于源码及 Plugin 安装目录之外。')
    paths = _paths(source)
    originals = {name: _read(source, name) for name in paths}
    hashes = {name: hashlib.sha256(payload).hexdigest() for name, payload in originals.items()}
    files = {paths[name]: payload for name, payload in originals.items()}
    _adapt(files)
    files['README.md'] = (
        '# 视频对象编辑与开发 PoC\n\n'
        '- 日常入口：[video-object-edit-v2](skills/video-object-edit-v2/SKILL.md)。\n'
        '- 开发入口：[video-object-edit-poc](skills/video-object-edit-poc/SKILL.md)。\n'
        '- 生产与开发是独立命名空间，只有一份业务代码；PoC 单向复用同包生产源码。\n'
        '- 必须显式提供整个 Plugin 根之外的已有绝对工作根，生产 Shell 的 --project 在子命令前。\n'
        '- 外部环境需预先配置 Python 3.12、pyproject/uv.lock 锁定依赖、FFmpeg/FFprobe、工作根的 .video-edit/.venv/bin/python 与百炼聊天配置；凭据仅注入运行环境，不随包发布。\n'
        '- PoC 只到 Prompt，不调用 Wan，不代替真实生产确认；技术完成不是准确率或成片验收。\n'
        '- 工程 AGENTS、历史 Spec 和架构审计不发布；架构导航指向同包 Skill 的规划链路。\n'
        '- package 仅针对完整开发源码，不承诺本安装包可重建工程目录。打包不安装、注册或启用。\n'
    ).encode()
    validation = _validate(files)
    metadata = json.loads(files['.qoder-plugin/plugin.json'])
    name = metadata['name'] + '-' + metadata['version']
    root = destination / name
    archive_path = destination / (name + '.zip')
    for path in (root, archive_path):
        with state._parent(str(destination), path.name) as (directory, leaf):
            try:
                os.stat(leaf, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
        _fail('ALREADY_EXISTS', '同名发布目录或 ZIP 已存在，不覆盖。')
    def unchanged():
        if _paths(source) != paths or any(hashlib.sha256(_read(source, key)).hexdigest() != digest for key, digest in hashes.items()):
            _fail('PLUGIN_SOURCE_CHANGED', '构建期间源码变化，不能作为已验发布物。')
    unchanged()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, payload in sorted(files.items()):
            archive.writestr(path, payload)
    archive_bytes = buffer.getvalue()
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        if set(archive.namelist()) != set(files) or archive.testzip() is not None:
            _fail('PLUGIN_ZIP_INVALID', 'ZIP 成员或 CRC 验证失败。')
    try:
        with state._parent(str(destination), name) as (directory, leaf):
            os.mkdir(leaf, 0o700, dir_fd=directory)
            os.fsync(directory)
        for path, payload in files.items():
            state._atomic_payload(str(root), path, payload, create_only=True)
        state._atomic_payload(str(destination), archive_path.name, archive_bytes, create_only=True)
    except OSError as error:
        raise state._io_error(error) from None
    unchanged()
    return {'completed': True, 'phase': 'PACKAGED', 'name': metadata['name'], 'version': metadata['version'],
            'plugin_root': str(root), 'archive_path': str(archive_path), 'file_count': len(files),
            'archive_sha256': hashlib.sha256(archive_bytes).hexdigest(), 'validation': validation,
            'installed': False, 'enabled': False, 'model_calls': 0, 'wan_operations': 0}

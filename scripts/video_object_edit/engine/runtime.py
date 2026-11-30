"""Single owner of the engine runtime boundary helpers: error, module and path checks."""
import importlib
from pathlib import Path


class _BoundaryError(Exception):
    def __init__(self, code, message, *, exit_code=2, details=None):
        super().__init__(message)
        self.code, self.exit_code, self.details = code, exit_code, details


def _error(code, message, exit_code=2, details=None):
    try:
        cls = importlib.import_module('video_object_edit.contracts').VideoEditError
    except (ImportError, AttributeError):
        cls = _BoundaryError
    raise cls(code, message, exit_code=exit_code, details=details)


def _module(name):
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        _error('RUNTIME_API_UNAVAILABLE', f'{name} 模块或依赖尚不可用: {exc}', 4)


def _absolute(value, *, exists=False, directory=False):
    path = Path(value)
    if not path.is_absolute():
        _error('UNSAFE_PATH', 'CLI 路径必须为绝对路径')
    if any(p.is_symlink() for p in (path, *path.parents)):
        _error('UNSAFE_PATH', '不接受符号链接路径')
    if exists and not path.exists():
        _error('FILE_NOT_FOUND', f'文件不存在: {path}')
    if directory and not path.is_dir():
        _error('UNSAFE_PATH', f'不是已有目录: {path}')
    return path

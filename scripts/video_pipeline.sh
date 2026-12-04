#!/bin/sh
set -eu

stop() {
    printf '{"completed":false,"phase":"STOPPED","error_code":"%s","message":"%s"}\n' "$1" "$2"
    exit 2
}

skill_root=$(CDPATH= cd -P -- "$(dirname -- "$0")/.." && pwd -P) ||
    stop SKILL_NOT_FOUND '无法定位 Skill 的真实源码目录。'
project="$skill_root/../.video-object-edit-v2-work"
if [ "${1-}" = --project ]; then
    [ "$#" -ge 2 ] && [ -n "$2" ] || stop PROJECT_REQUIRED '请提供工作根目录。'
    project=$2
    shift 2
fi
case "${1-}" in
    run|analyze|resume|generate|status|prompt-tests) action=$1; shift ;;
    *) stop MODE_MISMATCH '请使用 run、analyze、resume、generate、status 或 prompt-tests；--project 须放在操作之前。' ;;
esac
project=$(CDPATH= cd -P -- "$project" 2>/dev/null && pwd -P) ||
    stop PROJECT_NOT_FOUND '工作根不存在；请提供已配置的工作根。'
python="$project/.video-edit/.venv/bin/python"
[ -x "$python" ] || stop DEPENDENCY_UNAVAILABLE '缺少工作根的锁定 Python 环境。'
exec "$python" -B "$skill_root/scripts/video_pipeline.py" "$action" "$@" --project "$project"

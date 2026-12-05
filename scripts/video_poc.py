import argparse
import json

from video_object_edit.contracts import VideoEditError


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description='视频 Skill 的开发 PoC 与 Plugin 打包；不会调用 Wan。')
    sub = parser.add_subparsers(dest='command', required=True)
    compare = sub.add_parser('compare', allow_abbrev=False, help='同输入对比当前与候选理解指令，仅到 Prompt')
    compare.add_argument('--project', required=True)
    compare.add_argument('--cases', required=True, help='外部 prompt-tests/3 三例清单')
    compare.add_argument('--candidate-instructions', required=True, help='完整候选理解指令的 UTF-8 文件')
    compare.add_argument('--repetitions', type=int, default=1)
    compare.add_argument('--timeout-seconds', type=int, default=1200)
    compare.add_argument('--run-id')
    worker = sub.add_parser('worker', allow_abbrev=False, help='执行本轮冻结清单的一个独立实验臂')
    worker.add_argument('--run-root', required=True)
    worker.add_argument('--arm', choices=('baseline', 'candidate'), required=True)
    worker.add_argument('--repetition', type=int, required=True)
    package = sub.add_parser('package', allow_abbrev=False, help='装配并检查 Plugin 源码和 ZIP，不安装')
    package.add_argument('--output', required=True, help='已有的外部输出父目录')
    args = parser.parse_args(argv)
    try:
        if args.command == 'compare':
            from video_object_edit_poc.prompt_contrast import compare as run_compare
            result = run_compare(args.project, args.cases, args.candidate_instructions,
                                 repetitions=args.repetitions, timeout_seconds=args.timeout_seconds,
                                 run_id=args.run_id)
        elif args.command == 'worker':
            from video_object_edit_poc.prompt_contrast import run_worker
            result = run_worker(args.run_root, args.arm, args.repetition)
        else:
            from video_object_edit_poc.prompt_contrast import SOURCE_ROOT
            from video_object_edit_poc.plugin_package import build_plugin
            result = build_plugin(SOURCE_ROOT, args.output)
    except VideoEditError as error:
        result = {'completed': False, 'phase': 'STOPPED', 'error_code': error.code, 'message': error.message}
    except (OSError, ImportError):
        result = {'completed': False, 'phase': 'STOPPED', 'error_code': 'POC_DEPENDENCY_OR_IO_ERROR',
                  'message': '依赖或文件不可用；保留当前记录，不重建环境或重试请求。'}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0 if result.get('completed') else 2


if __name__ == '__main__':
    raise SystemExit(main())

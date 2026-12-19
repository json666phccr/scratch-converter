# -*- coding: utf-8 -*-
"""命令行入口：子命令分发与演示。

与 ``converter`` 模块分离，保持转换器类本身不依赖命令行逻辑；
``python converter.py ...`` 仍由 converter.py 末尾转发到这里。
"""

import argparse
import json
import os
import sys
from contextlib import ExitStack, redirect_stderr, redirect_stdout

from convert_log import LEVELS, LOG
from converter import ScratchConverter
from python_generator import generate_python
from scratch_parser import parse_scratch_project

def _extract_log_args(args):
    """从命令行参数中提取日志选项，返回 (剩余参数, 级别, 日志文件)"""
    level = None
    log_file = None
    rest = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ('--log-level', '--log-file', '--log') and index + 1 < len(args):
            if arg == '--log-level':
                level = args[index + 1]
            else:
                log_file = args[index + 1]
            index += 2
            continue
        if arg.startswith('--log-level='):
            level = arg.split('=', 1)[1]
        elif arg.startswith('--log-file=') or arg.startswith('--log='):
            log_file = arg.split('=', 1)[1]
        elif arg in ('-v', '--verbose'):
            level = 'debug'
        elif arg == '--quiet':
            level = 'quiet'
        else:
            rest.append(arg)
        index += 1
    return rest, level, log_file


class _ScratchArguments(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _nonnegative(value):
    number = int(value)
    if number < 0:
        raise ValueError('预算必须为非负整数')
    return number


def _scratch2py(args):
    parser = _ScratchArguments(prog='converter.py scratch2py', allow_abbrev=False,
                               add_help=False)
    parser.add_argument('-h', '--help', action='store_true')
    parser.add_argument('input_path', nargs='?')
    parser.add_argument('output_path', nargs='?')
    parser.add_argument('--split', action='store_true')
    bundling = parser.add_mutually_exclusive_group()
    bundling.add_argument('--bundle', dest='bundle', action='store_true', default=True)
    bundling.add_argument('--no-bundle', dest='bundle', action='store_false')
    parser.add_argument('--compatibility', action='store_true')
    parser.add_argument('--strict', action='store_true', help='优先于兼容模式')
    parser.add_argument('--json-report', action='store_true', help='标准输出仅写一份 JSON 报告')
    for option in ('entries', 'asset-bytes', 'total-bytes', 'json-depth', 'json-nodes',
                   'blocks', 'ir-depth', 'ir-nodes'):
        parser.add_argument('--max-' + option, type=_nonnegative, default=argparse.SUPPRESS)
    logging = parser.add_mutually_exclusive_group()
    logging.add_argument('-v', '--verbose', dest='log_level', action='store_const', const='debug')
    logging.add_argument('--quiet', dest='log_level', action='store_const', const='quiet')
    logging.add_argument('--log-level', type=str.lower, choices=LEVELS)
    parser.add_argument('--log-file', '--log', help='写入新日志文件（不覆盖已有文件）')
    converter = ScratchConverter()
    report = converter.conversion_report('arguments', 'invalid_arguments', '命令参数无效')
    # Detect the mode even when argparse rejects other flags; honor literal paths after --.
    json_report = '--json-report' in args[:args.index('--') if '--' in args else len(args)]
    previous = LOG.level, LOG.stream, LOG.timestamps
    with ExitStack() as stack:
        debug = False
        try:
            options = vars(parser.parse_args(args))
            options.pop('json_report')
            show_help = options.pop('help')
            input_path = options.pop('input_path')
            output_path = options.pop('output_path')
            level = options.pop('log_level')
            log_file = options.pop('log_file')
            if show_help:
                parser.print_help(sys.stderr if json_report else sys.stdout)
                report.update(status='success', code='help', message='已显示命令帮助')
            else:
                if not input_path:
                    raise ValueError('缺少输入文件')
                output_path = output_path or os.path.splitext(input_path)[0] + '.py'
                report = converter.conversion_report('logging', 'logging_failed', '无法打开日志文件')
                stream = (stack.enter_context(open(log_file, 'x', encoding='utf-8'))
                          if log_file else (sys.stderr if json_report else sys.stdout))
                LOG.configure(level=level or ('warning' if json_report else None),
                              stream=stream, timestamps=bool(log_file))
                # Full exception details require an explicit debug option.
                debug = level == 'debug'
                if LOG.debug_enabled and not debug:
                    LOG.configure(level='info')
                if not json_report:
                    LOG.info('[Scratch -> Python] 正在转换')
                with open(os.devnull, 'w', encoding='utf-8') as quiet:
                    with redirect_stdout(stream if debug else quiet), redirect_stderr(
                            stream if debug else quiet):
                        converter.scratch_to_python(input_path, output_path, **options)
                report = converter.last_report
                if not json_report and report['published']:
                    path = converter._bundle_paths(output_path)[1] if options['bundle'] else output_path
                    LOG.info('  Python代码已保存: %s' % path)
                    LOG.info('[转换完成] %s' % report['message'])
                if not json_report and report['status'] == 'partial':
                    checks = report['checks']
                    LOG.warning('转换部分完成：缺少素材 %d 个，未支持积木 %d 个' % (
                        checks['assets']['missing_count'], checks['unsupported']['count']))
        except Exception as error:
            report = getattr(converter, 'last_report', report)
            if debug:
                try:
                    LOG.exception(error, '转换失败')
                except (OSError, UnicodeError):
                    pass
            if not json_report:
                # If opening/writing the log failed, the safe summary still goes to stderr.
                print('转换失败 [%s]: %s' % (report['code'], report['message']), file=sys.stderr)
        finally:
            LOG.level, LOG.stream, LOG.timestamps = previous
    if json_report:
        print(json.dumps(report, sort_keys=True, ensure_ascii=True))
        return {'success': 0, 'failure': 2, 'partial': 3}[report['status']]
    if report['status'] == 'failure':
        return 1 if report['stage'] == 'arguments' else 2
    return 0


def main():
    """命令行入口"""
    raw_args = sys.argv[1:]
    prefix = []
    # Keep supporting global logging flags before the command without accepting
    # other unrecognized tokens or stripping flags after the option terminator.
    index = 0
    while index < len(raw_args):
        arg = raw_args[index]
        if arg == 'scratch2py':
            sys.exit(_scratch2py(prefix + raw_args[index + 1:]))
        if arg in ('--log-level', '--log-file', '--log') and index + 1 < len(raw_args):
            prefix.extend(raw_args[index:index + 2])
            index += 2
        elif arg in ('-v', '--verbose', '--quiet', '--json-report') or arg.startswith(
                ('--log-level=', '--log-file=', '--log=')):
            prefix.append(arg)
            index += 1
        else:
            break
    converter = ScratchConverter()
    args, log_level, log_file = _extract_log_args(raw_args)
    try:
        LOG.configure(level=log_level, path=log_file,
                      timestamps=bool(log_file))
    except ValueError as error:
        print(error)
        sys.exit(1)

    try:
        _dispatch(converter, args)
    except KeyboardInterrupt:
        raise
    except Exception as error:
        LOG.exception(error, '转换失败: %s: %s'
                      % (type(error).__name__, error))
        if not LOG.debug_enabled:
            LOG.error('可加 -v 查看完整调用栈')
        sys.exit(2)
    finally:
        LOG.close()


def _dispatch(converter, args):
    """按子命令执行转换"""
    if not args:
        print("Scratch 3.0 <-> Python 双向转换器")
        print()
        print("用法:")
        print("  python converter.py scratch2py <input.sb3> [output.py] [--split] [--no-bundle]")
        print("  python converter.py py2scratch <input.py> [output.sb3] [--mode dsl|general|auto]")
        print("  python converter.py scpy2scratch <工程目录> [output.sb3]")
        print("  python converter.py sb32scpy <input.sb3> <工程目录> [--no-macros]")
        print("  python converter.py sb3obf <input.sb3> [output.py] [--no-embed-assets] [--no-fold] [--seed N]")
        print("  python converter.py roundtrip-sb3 <input.sb3> [output.sb3]")
        print("  python converter.py roundtrip-py <input.py> [output.py]")
        print("  python converter.py demo")
        print()
        print("日志选项（可放在任意位置）:")
        print("  -v, --verbose        输出详细转换日志")
        print("  --quiet              只输出错误")
        print("  --log-level LEVEL    debug/info/warning/error/quiet")
        print("  --log-file FILE      把日志写入文件（含时间戳）")
        sys.exit(1)

    command = args[0]

    if command == 'scratch2py':
        sys.exit(_scratch2py(args[1:]))

    elif command == 'py2scratch':
        args = args[1:]
        mode = 'auto'
        if '--mode' in args:
            index = args.index('--mode')
            mode = args[index + 1] if index + 1 < len(args) else 'auto'
            del args[index:index + 2]
        if not args:
            print("用法: python converter.py py2scratch <input.py> [output.sb3] "
                  "[--mode dsl|general|auto]")
            sys.exit(1)
        input_path = args[0]
        output_path = args[1] if len(args) > 1 else input_path.replace('.py', '.sb3')
        converter.python_to_scratch(input_path, output_path, mode)

    elif command == 'scpy2scratch':
        args = args[1:]
        if not args:
            print("用法: python converter.py scpy2scratch <工程目录> [output.sb3]")
            sys.exit(1)
        from scpython import export_project
        folder = args[0]
        output_path = args[1] if len(args) > 1 else (
            os.path.abspath(folder.rstrip('\\/')) + '.sb3')
        path = export_project(folder, output_path)
        print(f"  ScPython 工程已导出: {path}")

    elif command == 'sb32scpy':
        args = args[1:]
        split_macros = '--no-macros' not in args
        args = [item for item in args if item != '--no-macros']
        if len(args) < 2:
            print("用法: python converter.py sb32scpy <input.sb3> <工程目录> "
                  "[--no-macros]")
            sys.exit(1)
        from scpython import sb3_to_scpython
        path = sb3_to_scpython(args[0], args[1],
                               split_macros=split_macros)
        print(f"  ScPython 工程已生成: {path}")

    elif command == 'sb3obf':
        args = args[1:]
        embed_assets = '--no-embed-assets' not in args
        fold = '--no-fold' not in args
        seed = None
        if '--seed' in args:
            index = args.index('--seed')
            if index + 1 >= len(args):
                print("--seed 需要一个整数参数", file=sys.stderr)
                sys.exit(2)
            try:
                seed = int(args[index + 1])
            except ValueError:
                print("--seed 需要一个整数参数", file=sys.stderr)
                sys.exit(2)
            del args[index:index + 2]
        args = [item for item in args if item not in (
            '--no-embed-assets', '--no-fold')]
        unknown = [item for item in args if item.startswith('--')]
        if unknown:
            print(f"未知参数: {' '.join(unknown)}", file=sys.stderr)
            print("sb3obf 仅支持: --no-embed-assets / --no-fold / --seed N；"
                  "许可证与 --native 请改用 "
                  "python -m obfuscator.cli ...", file=sys.stderr)
            sys.exit(2)
        if not args:
            print("用法: python converter.py sb3obf <input.sb3> [output.py] "
                  "[--no-embed-assets] [--no-fold] [--seed N]")
            sys.exit(1)
        from obfuscator import obfuscate_sb3
        result = obfuscate_sb3(
            args[0], args[1] if len(args) > 1 else None,
            embed_assets=embed_assets, fold=fold, seed=seed)
        print(f"  混淆 Python 已生成: {result.output}")
        print(f"  大小: {result.size} 字节；资产 {result.asset_count} 个")

    elif command == 'roundtrip-sb3':
        if len(args) < 2:
            print("用法: python converter.py roundtrip-sb3 <input.sb3> [output.sb3]")
            sys.exit(1)
        input_path = args[1]
        output_path = args[2] if len(args) > 2 else input_path.replace('.sb3', '_roundtrip.sb3')
        converter.roundtrip_scratch(input_path, output_path)

    elif command == 'roundtrip-py':
        if len(args) < 2:
            print("用法: python converter.py roundtrip-py <input.py> [output.py]")
            sys.exit(1)
        input_path = args[1]
        output_path = args[2] if len(args) > 2 else input_path.replace('.py', '_roundtrip.py')
        converter.roundtrip_python(input_path, output_path)

    elif command == 'demo':
        run_demo(converter)

    else:
        print(f"未知命令: {command}")
        sys.exit(1)


def run_demo(converter: ScratchConverter):
    """运行演示"""
    print("=" * 60)
    print("Scratch 3.0 <-> Python 双向转换器 演示")
    print("=" * 60)

    # 创建一个示例Scratch项目
    scratch_json = {
        "targets": [
            {
                "isStage": True,
                "name": "Stage",
                "variables": {},
                "lists": {},
                "broadcasts": {},
                "blocks": {},
                "comments": {},
                "currentCostume": 0,
                "costumes": [{"name": "backdrop1", "dataFormat": "svg", "assetId": "", "md5ext": ""}],
                "sounds": [],
                "volume": 100,
                "layerOrder": 0,
                "tempo": 60,
                "videoTransparency": 50,
                "videoState": "on",
                "textToSpeechLanguage": None
            },
            {
                "isStage": False,
                "name": "Cat",
                "variables": {"var_counter": ["counter", 0]},
                "lists": {"list_items": ["items", ["apple", "banana", "cherry"]]},
                "broadcasts": {},
                "blocks": {
                    "block1": {
                        "opcode": "event_whenflagclicked",
                        "next": "block2",
                        "parent": None,
                        "inputs": {},
                        "fields": {},
                        "shadow": False,
                        "topLevel": True,
                        "x": 100,
                        "y": 100
                    },
                    "block2": {
                        "opcode": "data_setvariableto",
                        "next": "block3",
                        "parent": "block1",
                        "inputs": {"VALUE": [1, "0"]},
                        "fields": {"VARIABLE": ["counter", "var_counter"]},
                        "shadow": False,
                        "topLevel": False
                    },
                    "block3": {
                        "opcode": "control_repeat",
                        "next": "block6",
                        "parent": "block2",
                        "inputs": {
                            "TIMES": [1, "5"],
                            "SUBSTACK": [2, "block4"]
                        },
                        "fields": {},
                        "shadow": False,
                        "topLevel": False
                    },
                    "block4": {
                        "opcode": "data_changevariableby",
                        "next": "block5",
                        "parent": "block3",
                        "inputs": {"VALUE": [1, "1"]},
                        "fields": {"VARIABLE": ["counter", "var_counter"]},
                        "shadow": False,
                        "topLevel": False
                    },
                    "block5": {
                        "opcode": "looks_say",
                        "next": None,
                        "parent": "block4",
                        "inputs": {"MESSAGE": [1, ["10", "Hello!"]]},
                        "fields": {},
                        "shadow": False,
                        "topLevel": False
                    },
                    "block6": {
                        "opcode": "motion_movesteps",
                        "next": None,
                        "parent": "block3",
                        "inputs": {"STEPS": [1, "10"]},
                        "fields": {},
                        "shadow": False,
                        "topLevel": False
                    }
                },
                "comments": {},
                "currentCostume": 0,
                "costumes": [{"name": "costume1", "dataFormat": "svg", "assetId": "", "md5ext": ""}],
                "sounds": [],
                "visible": True,
                "x": 0,
                "y": 0,
                "size": 100,
                "direction": 90,
                "draggable": False,
                "rotationStyle": "all around",
                "volume": 100,
                "layerOrder": 1
            }
        ],
        "monitors": [],
        "extensions": [],
        "meta": {
            "semver": "3.0.0",
            "vm": "0.2.0",
            "agent": ""
        }
    }

    # 1. Scratch -> Python
    print("\n[1] Scratch -> Python")
    print("-" * 40)
    ir = parse_scratch_project(scratch_json)
    python_code = generate_python(ir)
    print(python_code)

    # 2. Python -> Scratch
    print("\n[2] Python -> Scratch")
    print("-" * 40)
    restored_json = converter.python_code_to_scratch_json(python_code, "Cat")
    print(json.dumps(restored_json, indent=2, ensure_ascii=False)[:2000] + "...")

    # 3. 从恢复的JSON再生成Python
    print("\n[3] 恢复的 JSON -> Python")
    print("-" * 40)
    ir2 = parse_scratch_project(restored_json)
    python_code2 = generate_python(ir2)
    print(python_code2)

    print("\n" + "=" * 60)
    print("演示完成!")
    print("=" * 60)


if __name__ == '__main__':
    main()

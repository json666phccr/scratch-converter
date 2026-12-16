# -*- coding: utf-8 -*-
"""命令行入口：子命令分发与演示。

与 ``converter`` 模块分离，保持转换器类本身不依赖命令行逻辑；
``python converter.py ...`` 仍由 converter.py 末尾转发到这里。
"""

import json
import os
import sys

from convert_log import LOG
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


def main():
    """命令行入口"""
    converter = ScratchConverter()
    args, log_level, log_file = _extract_log_args(sys.argv[1:])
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
        args = args[1:]
        split = '--split' in args
        bundle = '--no-bundle' not in args
        args = [item for item in args
                if item not in ('--split', '--bundle', '--no-bundle')]
        if not args:
            print("用法: python converter.py scratch2py <input.sb3> [output.py] "
                  "[--split] [--no-bundle]")
            sys.exit(1)
        input_path = args[0]
        output_path = args[1] if len(args) > 1 else input_path.replace('.sb3', '.py').replace('.json', '.py')
        converter.scratch_to_python(input_path, output_path, split=split,
                                    bundle=bundle)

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

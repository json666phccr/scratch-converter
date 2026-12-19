# -*- coding: utf-8 -*-
"""ScPython 命令行入口。"""

from __future__ import annotations

import argparse
import os
import sys
import json
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

from .compiler import ProjectCompiler
from .errors import ScPythonError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scpython",
        description="ScPython：Python 风格、Scratch 语义的 .scpy 工程编译器")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="检查 ScPython 运行依赖")
    doctor.add_argument("--fix", action="store_true", help="尝试安装缺失的 pygame 依赖")
    init = subparsers.add_parser("init", help="初始化 ScPython 工程")
    init.add_argument("folder", help="新工程目录；目录必须不存在或为空")

    export = subparsers.add_parser("export", help="导出 sb3")
    export.add_argument("folder", help="工程目录")
    export.add_argument("-o", "--output", help="输出 .sb3/.json 路径")
    export.add_argument("--verbose", action="store_true", help="输出详细信息")

    check = subparsers.add_parser("check", help="只检查语法并打印摘要")
    check.add_argument("folder", help="工程目录")
    check.add_argument("--verbose", action="store_true", help="输出详细信息")

    lint = subparsers.add_parser(
        "lint", help="静态检查未使用的变量/列表/自制积木/宏")
    lint.add_argument("folder", help="工程目录")

    run = subparsers.add_parser("run", help="编译后在本机 VM 中无头运行")
    run.add_argument("folder", help="工程目录")
    run.add_argument("--debug", action="store_true", help="交互调试模式")
    run.add_argument("--trace-live", action="store_true", help="实时打印每条积木执行记录")
    run.add_argument("--trace-size", type=int, default=2000, help="调试轨迹缓存大小")
    run.add_argument("--no-overlay", action="store_true", help="关闭窗口调试面板")
    run.add_argument("--dump-vars", action="store_true", help="退出时打印变量/列表")
    run.add_argument("--break-opcode", action="append", default=[], metavar="OP", help="按 opcode 设断点")
    run.add_argument("--break-if", action="append", default=[], metavar="EXPR", help="条件断点")
    run.add_argument("--break-sprite", action="append", default=[], metavar="NAME", help="按角色设断点")
    run.add_argument("--break-block", action="append", default=[], metavar="ID", help="按 block id 设断点")
    run.add_argument("--no-fencing", action="store_true", help="允许角色超出舞台边缘")
    run.add_argument("--stage-size", help="覆盖舞台尺寸，如 640x360")
    run.add_argument("--fps", type=int, help="覆盖帧率")
    run.add_argument("--infinite-clones", action="store_true", help="解除克隆体数量限制")
    run.add_argument("--windowed", action="store_true", help="普通窗口启动")
    run.add_argument("--pause-on-start", action="store_true", help="启动时暂停")
    run.add_argument("--break-source", action="append", default=[], metavar="FILE:LINE",
                     help="按 ScPython 源文件与行号设断点")
    run.add_argument("--seconds", type=float,
                     help="运行秒数上限（普通无头运行默认 2 秒）")
    run.add_argument("--frames", type=int, help="运行帧数上限")
    run.add_argument("--extension", action="append", default=[], metavar="FILE",
                     help="显式加载可信本地 Python 扩展（可重复）")
    run.add_argument("--trace", type=int, metavar="N", help="打印最近 N 条执行记录")
    run.add_argument("--watch", action="append", default=[], metavar="EXPR",
                     help="运行结束后求值的表达式，可重复")
    run.add_argument("--stats", action="store_true", help="打印执行统计")
    run.add_argument("--no-vars", action="store_true", help="结束后不打印变量/列表")
    run.add_argument("--json", action="store_true", help="以 JSON 输出运行结果")
    run.add_argument("--seed", type=int, help="随机种子")
    run.add_argument("--turbo", action="store_true", help="立即模式")
    run.add_argument("--audio", action="store_true", help="启用声音")

    imp = subparsers.add_parser("import", help="把 sb3 转成 ScPython 工程目录")
    imp.add_argument("input", help="输入 .sb3/.json")
    imp.add_argument("-o", "--output", required=True, help="输出工程目录")
    imp.add_argument("--no-macros", action="store_true",
                     help="不把相同的自制积木抽到 macros.scpy")
    return parser


def _summary(compiler: ProjectCompiler, project) -> None:
    print(f"舞台: {project.stage.name if project.stage else '-'}")
    print(f"角色: {len(project.sprites) - (1 if project.stage else 0)} 个")
    for sprite in project.sprites:
        if sprite.is_stage:
            continue
        variables = len(sprite.variables)
        lists = len(sprite.lists)
        scripts = len([stmt for stmt in sprite.statements
                       if stmt.type.name.startswith('WHEN_')
                       or stmt.type.name in ('START_AS_CLONE',
                                             'EXTENSION_HAT')])
        procedures = len([stmt for stmt in sprite.statements
                          if stmt.type.name == 'PROCEDURE_DEFINE'])
        print(f"  - {sprite.name}: 脚本 {scripts}，自制积木 {procedures}，"
              f"变量 {variables}，列表 {lists}")
    print(f"资产: {len(compiler.assets)} 个")
    print(f"扩展: {', '.join(sorted(project.extensions)) or '无'}")
    for warning in compiler.warnings:
        print(f"[警告] {warning}")


def _source_excerpt(error: ScPythonError) -> str:
    """返回出错行与列指示"""
    if not error.path or not error.line or not os.path.isfile(error.path):
        return ''
    try:
        with open(error.path, encoding='utf-8') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return ''
    if not 1 <= error.line <= len(lines):
        return ''
    width = len(str(error.line))
    text = lines[error.line - 1]
    parts = [f"  {error.line:>{width}} | {text}"]
    column = error.column or (len(text) - len(text.lstrip()) + 1)
    caret = ' ' * max(0, column - 1)
    parts.append(f"  {' ' * width} | {caret}^")
    return '\n'.join(parts)


def _print_error(error: ScPythonError) -> None:
    print(f"错误: {error}", file=sys.stderr)
    excerpt = _source_excerpt(error)
    if excerpt:
        print(excerpt, file=sys.stderr)


def _print_variables(entries) -> None:
    for entry in entries:
        suffix = '#clone' if entry.get('is_clone') else ''
        print(f"[{entry['name']}{suffix}]")
        for name, value in entry['variables'].items():
            if name.startswith('__scpy_'):
                continue  # 编译器内部临时变量
            print(f"  变量 {name} = {value!r}")
        for name, value in entry['lists'].items():
            print(f"  列表 {name} = {value!r}")


def _run_command(folder: str, args) -> int:
    import math
    import random
    import tempfile

    if not args.debug and (args.pause_on_start or args.break_source or
                           args.break_opcode or args.break_sprite or
                           args.break_block or args.break_if):
        print("暂停和断点选项需要 --debug", file=sys.stderr)
        return 2
    if args.json and (args.debug or args.trace_live):
        print("--json 不能与 --debug 或 --trace-live 同用", file=sys.stderr)
        return 2
    if ((args.seconds is not None and (not math.isfinite(args.seconds) or args.seconds <= 0))
            or (args.frames is not None and args.frames <= 0)
            or (args.fps is not None and args.fps <= 0)
            or args.trace_size <= 0 or (args.trace is not None and args.trace <= 0)):
        print("运行时长、帧数、帧率和轨迹数量必须为正数", file=sys.stderr)
        return 2
    seconds = args.seconds
    if seconds is None and args.frames is None and not (args.debug or args.windowed):
        seconds = 2.0
    breakpoints = [(kind, value) for kind, values in (
        ('source', args.break_source), ('opcode', args.break_opcode),
        ('sprite', args.break_sprite), ('block', args.break_block),
        ('cond', args.break_if)) for value in values]
    source_map = {}

    os.environ.setdefault('PYGAME_HIDE_SUPPORT_PROMPT', '1')
    from scratch_vm import run_project

    if args.seed is not None:
        random.seed(args.seed)
    with tempfile.TemporaryDirectory() as tmp:
        sb3 = os.path.join(tmp, 'project.sb3')
        compiler = ProjectCompiler(folder)
        compiler.export(sb3, source_map=source_map)
        for warning in compiler.warnings:
            print(f"[警告] {warning}", file=sys.stderr)
        from scratch_vm.cli import _parse_stage_size
        from scratch_vm import ExtensionLoadError, LoadError

        try:
            result = run_project(
                sb3, headless=not args.windowed, max_seconds=seconds,
                max_frames=args.frames, audio=args.audio, turbo=args.turbo,
                trace=args.trace, watch=args.watch, extensions=args.extension,
                debug=args.debug, overlay=args.windowed and not args.no_overlay,
                trace_print=args.trace_live, trace_size=args.trace_size,
                pause_on_start=args.pause_on_start, source_map=source_map,
                source_texts=compiler.source_texts, error_output=sys.stderr,
                breakpoints=breakpoints, fps=args.fps, fencing=not args.no_fencing,
                infinite_clones=args.infinite_clones, maximize=False,
                stage_size=_parse_stage_size(args.stage_size))
        except (ValueError, SyntaxError, argparse.ArgumentTypeError,
                ExtensionLoadError, LoadError) as error:
            print(f"运行配置错误: {error}", file=sys.stderr)
            return 2

    errors = result['errors']
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 1 if errors else 0

    if result.get('trace'):
        print("[trace]")
        for item in result['trace']:
            location = f" source={item['source']}" if item.get('source') else ''
            print(f"  #{item['seq']} f{item['frame']} {item['sprite']} "
                  f"{item['opcode']} block={item['block_id'] or '-'}{location}")
    if result.get('watches'):
        print("[watch]")
        for expression, value in result['watches']:
            print(f"  {expression} = {value!r}")
    if args.stats:
        stats = result['stats']
        print(f"帧 {stats['frames']} 语句 {stats['total_steps']} "
              f"克隆 {stats['clones']} 耗时 {stats['elapsed']:.2f}s")
    if args.dump_vars or not args.no_vars:
        _print_variables(result['variables'])
    return 1 if errors else 0


def _doctor_command(fix: bool = False) -> int:
    import importlib.util
    checks = [("Python", sys.version_info >= (3, 9), sys.version.split()[0],
               "安装 Python 3.9 或更新版本，并确保 python 在 PATH 中")]
    executable = shutil.which("scpython")
    checks.append(("ScPython 命令", True,
                   executable or f"python -m scpython（{sys.executable}）",
                   "在仓库根目录运行 python -m scpython；或安装项目后使用 scpython"))
    pygame_ok = importlib.util.find_spec("pygame") is not None
    if fix and not pygame_ok:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "pygame"])
            pygame_ok = importlib.util.find_spec("pygame") is not None
        except subprocess.CalledProcessError:
            pass
    checks.append(("pygame", pygame_ok, "已安装" if pygame_ok else "未安装",
                   f'"{sys.executable}" -m pip install pygame'))
    for name, ok, detail, hint in checks:
        print(f"[{'通过' if ok else '缺失'}] {name}: {detail}")
        if not ok:
            print(f"  修复提示: {hint}")
    return 0 if all(item[1] for item in checks) else 1


def _init_command(folder: str) -> int:
    from pathlib import Path
    target = Path(folder)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        print("错误: 工程目录必须不存在或为空", file=sys.stderr)
        return 2
    target.mkdir(parents=True, exist_ok=True)
    stage = target / "stage.scpy"
    if not stage.exists():
        stage.write_text("init:\n    name = 'Stage'\n    var score = 0\n\nwhen green_flag:\n    score = 1\n", encoding="utf-8")
    print(f"已创建 ScPython 工程: {target.resolve()}")
    return 0


def _lint_command(folder: str) -> int:
    from .lint import lint_project
    issues = lint_project(folder)
    for issue in issues:
        print(issue)
    if not issues:
        print("未发现问题")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == 'doctor':
        return _doctor_command(args.fix)
    if args.command == 'init':
        return _init_command(args.folder)
    if args.command == 'import':
        from .importer import import_sb3
        try:
            path = import_sb3(args.input, args.output,
                              split_macros=not args.no_macros)
            print(f"已导入: {path}")
            return 0
        except ScPythonError as error:
            _print_error(error)
            return 2
    folder = os.path.abspath(args.folder)
    try:
        if args.command == 'lint':
            return _lint_command(folder)
        if args.command == 'run':
            return _run_command(folder, args)
        compiler = ProjectCompiler(folder, verbose=args.verbose)
        if args.command == 'check':
            project = compiler.compile()
            _summary(compiler, project)
            return 0

        output = args.output
        if not output:
            name = os.path.basename(folder.rstrip('\\/')) or 'project'
            output = os.path.join(os.path.dirname(folder), name + '.sb3')
        path = compiler.export(output)
        project = compiler.last_project
        _summary(compiler, project)
        print(f"已导出: {path}")
        return 0
    except ScPythonError as error:
        _print_error(error)
        return 2


if __name__ == '__main__':
    sys.exit(main())

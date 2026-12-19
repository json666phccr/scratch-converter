# -*- coding: utf-8 -*-
"""Tier 2 原生编译管线（P6）。

把多态壳 loader 与游戏模块分别用 Cython 编译为平台扩展
（Windows .pyd / Linux .so），分发形态::

    <name>_native/
      main.py            纯 Python 壳（import core）
      core.cpXXX-xxx.pyd loader：解密 + 许可证绑定 + 探针全在原生代码里
      game.cpXXX-xxx.pyd stage1 + 真实 main（D4；簇副本不参与编译）

原生编译改变分发格式，不是保密边界。许可证只用于授权，不能保证
客户端数据保密；服务端凭据和不允许分发的内容不得编入产物。

注意：native 模式下 loader 的调用栈指纹校验被禁用（Cython 代码的
co_filename 是编译期 .pyx 路径，指纹语义不适用）；loader 整体收进
单一入口函数，模块命名空间在启动后不再暴露片段/分段表/字符串表。
game 模块顶层常量会在 import 时求值字符串表，loader 因此先把 Vault
临时挂到 builtins，导入后立即移入 game 命名空间并删除该属性。
"""

from __future__ import annotations

import ast
import builtins
import os
import shutil
import subprocess
import sys
import tempfile
from typing import List, Optional

from . import ObfuscationError

_MAIN_STUB = '''\
# -*- coding: utf-8 -*-
"""Tier 2 原生产物入口：全部解密与执行逻辑在原生扩展内。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core
'''

_SETUP_STUB = '''\
# -*- coding: utf-8 -*-
import shutil
import sys

from setuptools import Extension, setup
from Cython.Build import cythonize

macros = []
if sys.maxsize > 2 ** 32:
    macros.append(('MS_WIN64', None))
    macros.append(('SIZEOF_VOID_P', '8'))

# F2/D2：不生成调试信息，避免 DWARF 泄露加载器变量词汇表
extra = ['-g0'] if shutil.which('gcc') else []

mods = {modules!r}
exts = [Extension(name, [name + '.pyx'], define_macros=macros,
                  language='c', extra_compile_args=extra)
        for name in mods]
setup(ext_modules=cythonize(exts, language_level=3))
'''


def _pick_compiler() -> list:
    """构建命令参数：Windows 优先 MinGW gcc，否则走默认（MSVC）"""
    if sys.platform == 'win32' and shutil.which('gcc'):
        return ['--compiler=mingw32']
    return []


def _module_globals(source: str) -> List[str]:
    """收集 game 源码中需要按“未知全局名”声明的标识符。

    Cython 对既非模块级定义、也非 builtin 的名字直接报
    ``undeclared name not builtin``（纯 Python 运行期才解析）。这里把
    所有被读取但模块级从未绑定的名字找出来，由 ``game_preamble`` 用
    ``global`` 声明；运行期仍按模块字典 -> builtins 的顺序解析。
    """
    tree = ast.parse(source)
    bound = set()
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            bound.add(node.name)
            continue                     # 不进入函数/类体
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split('.')[0])
            continue
        if isinstance(node, ast.Name) and isinstance(
                node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        stack.extend(ast.iter_child_nodes(node))

    loaded = {node.id for node in ast.walk(tree)
              if isinstance(node, ast.Name) and isinstance(node.ctx,
                                                           ast.Load)}
    skip = set(dir(builtins)) | {
        '__file__', '__name__', '__doc__', '__loader__', '__package__',
        '__spec__', '__builtins__', '__dict__', '__annotations__',
    }
    return sorted(loaded - bound - skip)


def assemble_game_source(stage1_source: str,
                         clusters: List[str],
                         main_name: str) -> str:
    """拼出 game 模块源码：stage1 + 簇里的真实 main。

    stage1 已包含全部函数与类（`_split_clusters` 仅把 main 换成
    trampoline），簇是其加密副本。native 只需要把唯一的真实 main 函数
    追加到 stage1 末尾覆盖 trampoline；编译其余簇副本只会增加体积与
    构建时间，并可能让诱饵类在 import 期执行。
    """
    for chunk in clusters:
        try:
            tree = ast.parse(chunk)
        except SyntaxError:
            continue
        for node in tree.body:
            if (isinstance(node, ast.FunctionDef)
                    and node.name == main_name):
                return stage1_source + "\n\n" + ast.unparse(node)
    return stage1_source


def game_preamble(source: str) -> str:
    """生成 game.pyx 前缀：恢复隐藏的模块 import + 未知全局名声明。"""
    lines = [
        "import os, sys, math, time, random, re, array, decimal, io, "
        "base64, argparse, threading, json, functools, heapq, _thread",
        "try:",
        "    import pygame",
        "except ImportError:",
        "    pygame = None",
        "def _obf_decl():",
    ]
    names = _module_globals(source)
    if not names:
        lines.append("    pass")
    for start in range(0, len(names), 24):
        lines.append("    global " + ", ".join(names[start:start + 24]))
    return "\n".join(lines) + "\n"


def build_native(loader_source_text: str, output_dir: str,
                 seed=None, game_source: Optional[str] = None) -> str:
    """把 loader（以及可选的 game 模块）编译为原生扩展。

    game_source 提供时（D4），stage1 与真实 main 被拼成单模块
    ``game.pyx`` 一同编译；加载器导入它并注入字符串表/模块命名空间，
    分发物中不再包含 game 逻辑的 Python 字节码。

    返回构建目录路径。编译器/Cython 缺失时抛 ObfuscationError。
    """
    try:
        import Cython  # noqa: F401
    except ImportError as exc:
        raise ObfuscationError(
            "native 模式需要 Cython：pip install cython"
            "（或改用纯 Python 模式）") from exc

    if os.path.exists(output_dir) and os.listdir(output_dir):
        raise ObfuscationError(f"输出目录已存在且非空: {output_dir}")
    os.makedirs(output_dir, exist_ok=True)

    modules = ['core']
    if game_source is not None:
        modules.append('game')

    workdir = tempfile.mkdtemp(prefix='obf_native_')
    try:
        pyx_path = os.path.join(workdir, 'core.pyx')
        with open(pyx_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write('# cython: language_level=3\n'
                         '# cython: binding=False\n')
            handle.write(loader_source_text)
        if game_source is not None:
            game_path = os.path.join(workdir, 'game.pyx')
            with open(game_path, 'w', encoding='utf-8',
                      newline='\n') as handle:
                # game 代码会写函数属性（装饰器 __name__/scratch_meta），
                # binding=False 会把这些函数变成不可写属性的 builtin，
                # 因此 game 扩展必须保留 Cython 的 Python 函数绑定语义。
                handle.write('# cython: language_level=3\n'
                             '# cython: binding=True\n')
                handle.write(game_source)
        setup_path = os.path.join(workdir, 'setup.py')
        with open(setup_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(_SETUP_STUB.format(modules=modules))

        cmd = [sys.executable, setup_path, 'build_ext', '--inplace']
        cmd += _pick_compiler()
        # 整个运行时编进单个 pyx，C 文件可达数十 MB，放宽总超时
        proc = subprocess.run(cmd, cwd=workdir, capture_output=True,
                              text=True, timeout=1800)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or '')[-1500:]
            raise ObfuscationError(
                f"原生编译失败（检查 C 编译器是否可用）:\n{detail}")

        # 先验证每个模块都恰好有一个当前解释器可加载的产物。
        from importlib.machinery import EXTENSION_SUFFIXES
        artifacts = []
        for mod in modules:
            matches = [mod + suffix for suffix in EXTENSION_SUFFIXES
                       if os.path.isfile(os.path.join(workdir, mod + suffix))]
            if len(matches) != 1 or not os.path.getsize(os.path.join(workdir, matches[0])):
                raise ObfuscationError(f'缺少有效或唯一的原生扩展: {mod}')
            artifacts.append(matches[0])
        for name in artifacts:
            src_file = os.path.join(workdir, name)
            # F2/D2：strip 兜底（-g0 已禁止生成调试段）
            strip = shutil.which('strip')
            if strip:
                try:
                    subprocess.run([strip, '--strip-debug', src_file],
                                   capture_output=True, timeout=60)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        created = []
        try:
            for name in artifacts:
                dest = os.path.join(output_dir, name)
                with open(os.path.join(workdir, name), 'rb') as src, open(dest, 'xb') as dst:
                    created.append(dest)
                    shutil.copyfileobj(src, dst)
            main_path = os.path.join(output_dir, 'main.py')
            with open(main_path, 'x', encoding='utf-8', newline='\n') as handle:
                created.append(main_path)
                handle.write(_MAIN_STUB)
        except OSError as exc:
            for path in reversed(created):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            raise ObfuscationError(f'原生产物发布失败: {exc}') from exc
        return output_dir
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

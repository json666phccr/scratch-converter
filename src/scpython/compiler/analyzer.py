# -*- coding: utf-8 -*-
"""模块分析：语法限制校验、顶层结构、变量/列表推断"""

from __future__ import annotations


import ast
import os
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from ..errors import ScPythonError, ScPythonSyntaxError
from ..preprocess import preprocess
from .helpers import (
    _call_name, _constant, _is_special_with, _parse_function, _string_list,
    _target_name, _with_call)
from .model import FunctionInfo, ModuleInfo
from .rules import (
    _FORBIDDEN_NODES, _LIST_FUNCTIONS, _LIST_METHODS, _MATH_FUNCTIONS,
    _PROPERTY_KEYS, _SENSING_FUNCTIONS)


class ModuleAnalyzer:
    """把单个 .scpy 文件解析成 ModuleInfo"""

    def __init__(self, path: str, rel_path: str, is_stage: bool):
        self.path = path
        self.rel_path = rel_path
        self.is_stage = is_stage

    def analyze(self, source_texts=None) -> ModuleInfo:
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                source = handle.read()
        except OSError as error:
            raise ScPythonError(f"无法读取文件: {error}", path=self.path)

        if source_texts is not None:
            source_texts[self.rel_path] = source
        try:
            transformed = preprocess(source)
        except ScPythonSyntaxError as error:
            error.path = self.path
            raise

        try:
            tree = ast.parse(transformed, filename=self.path)
        except SyntaxError as error:
            raise ScPythonError(
                f"语法错误: {error.msg}", path=self.path,
                line=error.lineno, column=error.offset) from error

        self._reject(tree)
        name = os.path.splitext(os.path.basename(self.path))[0]
        module = ModuleInfo(
            path=self.path,
            rel_path=self.rel_path,
            name='Stage' if self.is_stage else name,
            is_stage=self.is_stage,
            tree=tree,
        )
        self._collect_top_level(module)
        self._scan_symbols(module)
        self._validate_names(module)
        return module

    # ---------- 语法限制 ----------

    def _reject(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, _FORBIDDEN_NODES):
                raise ScPythonError(
                    f"ScPython 不支持 {type(node).__name__}；"
                    "仅支持 Python 基础语法（无 class/装饰器/字典/集合/"
                    "推导式/异常/生成器等）",
                    path=self.path, line=getattr(node, 'lineno', None))
            if isinstance(node, ast.With) and not _is_special_with(node):
                raise ScPythonError(
                    "with 语句仅用于 when/init 头",
                    path=self.path, line=getattr(node, 'lineno', None))
            if isinstance(node, ast.Attribute) and isinstance(
                    node.ctx, ast.Store):
                raise ScPythonError(
                    "不支持属性赋值；请使用变量或列表下标",
                    path=self.path, line=getattr(node, 'lineno', None))
            if isinstance(node, ast.Subscript) and isinstance(
                    node.slice, ast.Slice):
                raise ScPythonError(
                    "不支持列表/字符串切片；Scratch 列表只支持 1 起始下标",
                    path=self.path, line=getattr(node, 'lineno', None))

    # ---------- 顶层结构 ----------

    def _collect_top_level(self, module: ModuleInfo) -> None:
        for node in module.tree.body:
            if isinstance(node, ast.FunctionDef):
                # 兼容「初始化函数」写法：def init(): ...
                if node.name == 'init' and not node.decorator_list \
                        and not (node.args.posonlyargs or node.args.args
                                 or node.args.kwonlyargs or node.args.vararg
                                 or node.args.kwarg):
                    self._parse_init_body(module, node.body)
                    continue
                info = _parse_function(node, self.path)
                if info.name in module.functions:
                    raise ScPythonError(
                        f"重复的自定义积木/函数: {info.name}",
                        path=self.path, line=node.lineno)
                module.functions[info.name] = info
                module.source_order.append(('def', info))
            elif isinstance(node, ast.With):
                call = _with_call(node)
                fname = _call_name(call)
                if fname == '__sprite_init__':
                    self._parse_init(module, node)
                elif fname == '__hat__':
                    module.scripts.append(node)
                    module.source_order.append(('hat', node))
                else:
                    raise ScPythonError(
                        f"未知的 with 头: {fname}",
                        path=self.path, line=node.lineno)
            elif isinstance(node, ast.Assign):
                self._parse_init_assignment(module, node)
            elif isinstance(node, ast.Expr) \
                    and isinstance(node.value, ast.Constant) \
                    and isinstance(node.value.value, str):
                continue  # 模块 docstring
            elif isinstance(node, ast.Pass):
                continue
            else:
                raise ScPythonError(
                    "顶层只能出现 when 头、init 块、def 自定义积木"
                    "以及初始化赋值",
                    path=self.path, line=getattr(node, 'lineno', None))

    def _parse_init(self, module: ModuleInfo, node: ast.With) -> None:
        self._parse_init_body(module, node.body)

    def _parse_init_body(self, module: ModuleInfo,
                         body: List[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Assign):
                self._parse_init_assignment(module, stmt)
            elif isinstance(stmt, ast.Pass):
                continue
            elif isinstance(stmt, ast.Expr) \
                    and isinstance(stmt.value, ast.Constant) \
                    and isinstance(stmt.value.value, str):
                continue
            elif isinstance(stmt, ast.Expr) \
                    and isinstance(stmt.value, ast.Call) \
                    and isinstance(stmt.value.func, ast.Attribute) \
                    and isinstance(stmt.value.func.value, ast.Name) \
                    and stmt.value.func.value.id == 'debug':
                self._parse_debug_init(module, stmt.value.func.attr,
                                       stmt.value, stmt.lineno)
            else:
                raise ScPythonError(
                    "init 块只能包含初始化赋值/调试指令",
                    path=self.path, line=getattr(stmt, 'lineno', None))

    def _parse_init_assignment(self, module: ModuleInfo,
                               node: ast.Assign) -> None:
        if len(node.targets) != 1 or not isinstance(
                node.targets[0], ast.Name):
            raise ScPythonError(
                "初始化赋值的目标必须是单个变量名",
                path=self.path, line=node.lineno)
        name = node.targets[0].id
        value = node.value

        if name == 'name':
            text = _constant(value, self.path, 'name')
            if not isinstance(text, str):
                raise ScPythonError("name 必须是字符串", path=self.path,
                                    line=node.lineno)
            module.name = text
            module.meta['name'] = text
            return
        if name == 'costume_names':
            module.meta['costume_names'] = _string_list(
                value, self.path, 'costume_names')
            return
        if name == 'sound_names':
            module.meta['sound_names'] = _string_list(
                value, self.path, 'sound_names')
            return
        if name == 'macros':
            module.meta['force_macros'] = _string_list(
                value, self.path, 'macros')
            return
        if name in ('variable_aliases', 'list_aliases'):
            pairs = _constant(value, self.path, name)
            if not isinstance(pairs, list) or any(
                    not isinstance(pair, (list, tuple)) or len(pair) != 2
                    or not all(isinstance(item, str) for item in pair)
                    for pair in pairs):
                raise ScPythonError(
                    f"{name} 必须是 [[标识符, 原名], ...]",
                    path=self.path, line=node.lineno)
            module.meta[name] = {str(a): str(b) for a, b in pairs}
            return
        if name == 'costumes':
            module.costumes = _string_list(value, self.path, 'costumes')
            return
        if name == 'sounds':
            module.sounds = _string_list(value, self.path, 'sounds')
            return
        if name == 'extensions':
            module.extensions = _string_list(value, self.path, 'extensions')
            return
        if name in _PROPERTY_KEYS:
            module.meta[name] = _constant(value, self.path, name)
            return

        # list xs = txt("data.txt") / list xs = __list__(txt("..."))
        if isinstance(value, ast.Call) and isinstance(
                value.func, ast.Name) and value.func.id == '__list__' \
                and len(value.args) == 1 \
                and isinstance(value.args[0], ast.Call) \
                and isinstance(value.args[0].func, ast.Name) \
                and value.args[0].func.id in ('txt', '__txt__'):
            items = self._read_text_lines(value.args[0], name, node.lineno)
            self._declare_list(module, name, items, node.lineno)
            return
        if isinstance(value, ast.Call) and isinstance(
                value.func, ast.Name) and value.func.id in ('txt', '__txt__'):
            items = self._read_text_lines(value, name, node.lineno)
            self._declare_list(module, name, items, node.lineno)
            return

        # var x = ... / list xs = [...]
        if isinstance(value, ast.Call) and isinstance(
                value.func, ast.Name) and value.func.id in (
                    '__var__', '__list__'):
            args = value.args
            if len(args) != 1:
                raise ScPythonError(
                    f"{value.func.id} 声明需要一个初始值",
                    path=self.path, line=node.lineno)
            initial = _constant(args[0], self.path, name)
            if value.func.id == '__list__':
                if not isinstance(initial, list):
                    raise ScPythonError(
                        f"列表 {name} 的初始值必须是列表字面量",
                        path=self.path, line=node.lineno)
                self._declare_list(module, name, initial, node.lineno)
            else:
                if isinstance(initial, (list, dict, set, tuple)):
                    raise ScPythonError(
                        f"变量 {name} 的初始值必须是数字/字符串/布尔",
                        path=self.path, line=node.lineno)
                self._declare_var(module, name, initial, node.lineno)
            return

        if isinstance(value, ast.List):
            items = _constant(value, self.path, name)
            self._declare_list(module, name, items, node.lineno)
            return

        initial = _constant(value, self.path, name)
        if isinstance(initial, (dict, set, tuple)):
            raise ScPythonError(
                f"变量 {name} 的初始值类型不受支持",
                path=self.path, line=node.lineno)
        self._declare_var(module, name, initial, node.lineno)

    def _read_text_lines(self, call: ast.Call, name: str,
                         lineno: int) -> List[str]:
        if not call.args or not isinstance(call.args[0], ast.Constant) \
                or not isinstance(call.args[0].value, str):
            raise ScPythonError(
                f"{name} 的 txt/文件路径必须是字符串字面量",
                path=self.path, line=lineno)
        relative = call.args[0].value
        base = os.path.dirname(os.path.abspath(self.path))
        full = os.path.abspath(os.path.join(base, relative))
        if not os.path.isfile(full):
            raise ScPythonError(
                f"找不到数据文件 {relative!r}（相对于 {base}）",
                path=self.path, line=lineno)
        with open(full, 'r', encoding='utf-8-sig') as handle:
            return handle.read().splitlines()

    def _parse_debug_init(self, module: ModuleInfo, action: str,
                          call: ast.Call, lineno: int) -> None:
        args = call.args
        if action == 'import_list':
            if len(args) != 2:
                raise ScPythonError(
                    "debug.import_list(list, path) 需要两个参数",
                    path=self.path, line=lineno)
            name = _target_name(args[0])
            if name is None:
                raise ScPythonError(
                    "debug.import_list 的第一个参数必须是列表名",
                    path=self.path, line=lineno)
            items = self._read_text_lines(
                ast.Call(func=ast.Name(id='txt', ctx=ast.Load()),
                         args=[args[1]], keywords=[]),
                name, lineno)
            self._declare_list(module, name, items, lineno)
            return
        if action == 'set_default':
            if len(args) != 2:
                raise ScPythonError(
                    "debug.set_default(var, value) 需要两个参数",
                    path=self.path, line=lineno)
            name = _target_name(args[0])
            if name is None:
                raise ScPythonError(
                    "debug.set_default 的第一个参数必须是变量名",
                    path=self.path, line=lineno)
            self._declare_var(module, name,
                              _constant(args[1], self.path, name), lineno)
            return
        if action == 'set_list_default':
            if len(args) != 2:
                raise ScPythonError(
                    "debug.set_list_default(list, values) 需要两个参数",
                    path=self.path, line=lineno)
            name = _target_name(args[0])
            values = _constant(args[1], self.path, str(name))
            if name is None or not isinstance(values, list):
                raise ScPythonError(
                    "debug.set_list_default 需要 (列表名, 列表字面量)",
                    path=self.path, line=lineno)
            self._declare_list(module, name, values, lineno)
            return
        if action in ('watch', 'print', 'trace', 'assert'):
            # 编译期调试指令：不生成 Scratch 块，记录到工程警告中
            module.meta.setdefault('debug_notes', []).append(
                f"{action}: {ast.unparse(call)}")
            return
        raise ScPythonError(
            f"未知 debug 初始化指令: {action}",
            path=self.path, line=lineno)

    def _declare_var(self, module: ModuleInfo, name: str,
                     value: Any, lineno: int) -> None:
        if name in module.declared_lists:
            raise ScPythonError(
                f"{name} 已声明为列表，不能再次声明为变量",
                path=self.path, line=lineno)
        module.declared_vars.add(name)
        module.explicit_vars.add(name)
        module.variables[name] = value

    def _declare_list(self, module: ModuleInfo, name: str,
                      items: List[Any], lineno: int) -> None:
        if name in module.declared_vars:
            raise ScPythonError(
                f"{name} 已声明为变量，不能再次声明为列表",
                path=self.path, line=lineno)
        module.declared_lists.add(name)
        module.explicit_lists.add(name)
        module.lists[name] = list(items)

    # ---------- 列表/变量推断 ----------

    def _scan_nodes(self, module: ModuleInfo):
        for node in module.tree.body:
            if isinstance(node, ast.FunctionDef):
                if node.name == 'init':
                    continue  # 初始化函数只提供元数据
                yield from ast.walk(node)
            elif isinstance(node, ast.With):
                call = _with_call(node)
                if _call_name(call) == '__hat__':
                    yield from ast.walk(node)

    def _scan_symbols(self, module: ModuleInfo) -> None:
        """单趟扫描收集列表与变量声明。

        列表推断与变量收集原本各扫一遍模块树；合并后先收集全部列表名，
        再用「赋值目标 - 列表名」得到变量名，语义与分两趟保持一致
        （冲突检查仍在写入新变量之前进行）。
        """
        assigned: set = set()
        for node in self._scan_nodes(module):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and isinstance(
                            target.value, ast.Name):
                        module.declared_lists.add(target.value.id)
                    elif isinstance(target, ast.Name):
                        assigned.add(target.id)
            elif isinstance(node, ast.AugAssign):
                if isinstance(node.target, ast.Subscript) and isinstance(
                        node.target.value, ast.Name):
                    module.declared_lists.add(node.target.value.id)
                elif isinstance(node.target, ast.Name):
                    assigned.add(node.target.id)
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and isinstance(
                            target.value, ast.Name):
                        module.declared_lists.add(target.value.id)
            elif isinstance(node, ast.For):
                if isinstance(node.iter, ast.Name):
                    module.declared_lists.add(node.iter.id)
                if isinstance(node.target, ast.Name) and node.target.id != '_':
                    assigned.add(node.target.id)
            elif isinstance(node, ast.Call) and isinstance(
                    node.func, ast.Attribute) and isinstance(
                        node.func.value, ast.Name):
                if node.func.attr in _LIST_METHODS:
                    module.declared_lists.add(node.func.value.id)
            elif isinstance(node, ast.Call) and isinstance(
                    node.func, ast.Name) and node.func.id in _LIST_FUNCTIONS:
                if node.args and isinstance(node.args[0], ast.Name):
                    module.declared_lists.add(node.args[0].id)

        for name in module.declared_lists:
            if name in module.declared_vars:
                raise ScPythonError(
                    f"{name} 同时被当作变量和列表使用",
                    path=self.path)
        module.declared_vars.update(assigned - module.declared_lists)
        for name in module.declared_vars:
            module.variables.setdefault(name, 0)

    def _validate_names(self, module: ModuleInfo) -> None:
        for name in module.declared_lists:
            if name in _MATH_FUNCTIONS or name in _SENSING_FUNCTIONS:
                raise ScPythonError(
                    f"列表名 {name} 与内置函数冲突", path=self.path)


def analyze_macros(path: str) -> Dict[str, FunctionInfo]:
    """解析宏文件，只允许函数定义与 docstring"""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            source = handle.read()
        tree = ast.parse(preprocess(source), filename=path)
    except (OSError, SyntaxError, ScPythonSyntaxError) as error:
        if isinstance(error, ScPythonSyntaxError):
            error.path = path
            raise
        raise ScPythonError(f"宏文件解析失败: {error}", path=path) from error

    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(
                node.value, ast.Constant) and isinstance(
                    node.value.value, str):
            continue
        if isinstance(node, ast.FunctionDef):
            continue
        raise ScPythonError(
            "宏文件只能包含 def 自定义积木定义",
            path=path, line=getattr(node, 'lineno', None))

    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_NODES):
            raise ScPythonError(
                f"宏文件中不支持 {type(node).__name__}",
                path=path, line=getattr(node, 'lineno', None))

    result = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            info = _parse_function(node, path)
            info.is_macro = True
            result[info.name] = info
    return result

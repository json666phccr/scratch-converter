# -*- coding: utf-8 -*-
"""AST/IR 辅助函数（模块级，供分析器与角色编译共用）"""

from __future__ import annotations


import ast
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from ir import (
    BlockType, Expr, ExprType, ProjectIR, SpriteIR, Statement,
    make_boolean, make_number, make_string, make_variable,
    sanitize_name,
)
from ..errors import ScPythonError, ScPythonSyntaxError
from .model import FunctionInfo, Param


def _is_special_with(node: ast.With) -> bool:
    if len(node.items) != 1:
        return False
    name = _call_name(node.items[0].context_expr)
    return name in ('__hat__', '__sprite_init__')


def _with_call(node: ast.With) -> ast.Call:
    expr = node.items[0].context_expr
    if not isinstance(expr, ast.Call):
        raise ScPythonError("内部错误: with 头不是调用")
    return expr


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return ast.unparse(node.func)
    if isinstance(node, ast.Name):
        return node.id
    return ''


def _constant(node: ast.AST, path: str, what: str = '值') -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError) as error:
        raise ScPythonError(
            f"{what} 必须是编译期常量（数字/字符串/布尔/列表字面量）",
            path=path, line=getattr(node, 'lineno', None)) from error


def _string_list(node: ast.AST, path: str, what: str) -> List[str]:
    value = _constant(node, path, what)
    if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value):
        raise ScPythonError(f"{what} 必须是字符串列表", path=path,
                            line=getattr(node, 'lineno', None))
    return list(value)


def _literal_expr(value: Any) -> Expr:
    """把 Python 常量转成 IR 字面量表达式（用于 debug.reset 的默认值）"""
    if isinstance(value, bool):
        return make_boolean(value)
    if isinstance(value, (int, float)):
        return make_number(value)
    return make_string('' if value is None else str(value))


def _target_name(node: ast.AST) -> Optional[str]:
    """接受 "名字" 字符串字面量或裸变量名两种写法"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return node.id
    return None


def _parse_function(node: ast.FunctionDef, path: str) -> FunctionInfo:
    if node.decorator_list:
        raise ScPythonError(
            "ScPython 不支持装饰器；自定义积木请用 def 的 * 元信息参数",
            path=path, line=node.lineno)
    args = node.args
    if args.vararg or args.kwarg:
        raise ScPythonError(
            "自定义积木不支持 *args / **kwargs",
            path=path, line=node.lineno)

    positional = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(positional) - len(args.defaults)) + \
        list(args.defaults)
    params: List[Param] = []
    for index, arg in enumerate(positional):
        default_node = defaults[index]
        has_default = default_node is not None
        default = _constant(default_node, path, '参数默认值') \
            if has_default else ''
        params.append(Param(arg.arg, 's', default, has_default))

    metadata = {}
    for arg, default_node in zip(args.kwonlyargs, args.kw_defaults):
        if default_node is None:
            raise ScPythonError(
                f"元信息参数 {arg.arg} 必须有默认值",
                path=path, line=node.lineno)
        if arg.arg not in ('types', 'warp', 'label', 'proccode'):
            raise ScPythonError(
                f"未知的元信息参数 {arg.arg}；只支持 types/warp/label",
                path=path, line=node.lineno)
        metadata[arg.arg] = _constant(default_node, path, arg.arg)

    types = metadata.get('types')
    if types is not None:
        if not isinstance(types, str) or len(types) != len(params) or any(
                char not in 'snb' for char in types):
            raise ScPythonError(
                "types 必须是和参数数量相同的字符串，字符只能是 s/n/b",
                path=path, line=node.lineno)
        for param, char in zip(params, types):
            param.type = char
    else:
        for param in params:
            if isinstance(param.default, bool):
                param.type = 'b'
            elif isinstance(param.default, (int, float)):
                param.type = 'n'

    label = metadata.get('label') or metadata.get('proccode')
    for param in params:
        if not param.has_default:
            param.default = False if param.type == 'b' else ''
    if label is None:
        placeholders = ' '.join(
            '%b' if param.type == 'b'
            else '%n' if param.type == 'n' else '%s'
            for param in params)
        proccode = node.name + (f" {placeholders}" if placeholders else '')
    else:
        if not isinstance(label, str):
            raise ScPythonError("label 必须是字符串", path=path,
                                line=node.lineno)
        proccode = label
        if len(params) != proccode.count('%'):
            raise ScPythonError(
                "label 中的 %s/%n/%b 数量必须与参数数量一致",
                path=path, line=node.lineno)

    warp = metadata.get('warp', False)
    if not isinstance(warp, bool):
        raise ScPythonError("warp 必须是 True/False", path=path,
                            line=node.lineno)
    return FunctionInfo(node.name, node, params, proccode, warp, path)


def _chain(statements: List[Statement]) -> Optional[Statement]:
    result = None
    for stmt in reversed(statements):
        stmt.next = result
        result = stmt
    return result


def _with_prefix(prefix: List[Statement], stmt: Statement) -> Statement:
    """把前置语句接到 stmt 前面，返回新的链头"""
    return _chain(prefix + [stmt])


def _binary(operator: str, left: Expr, right: Expr) -> Expr:
    return Expr(ExprType.BINARY_OP, name=operator, left=left, right=right)


def _number(value: Any) -> Any:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return value
    return 0


def _contains_break_continue(body: List[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, (ast.Break, ast.Continue)):
            return True
        if isinstance(stmt, ast.If):
            if _contains_break_continue(stmt.body) or \
                    _contains_break_continue(stmt.orelse):
                return True
        # 嵌套循环自己处理 break/continue
    return False

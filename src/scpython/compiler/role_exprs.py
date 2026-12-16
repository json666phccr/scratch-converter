# -*- coding: utf-8 -*-
"""角色编译：表达式级编译（运算、比较、调用、内置函数）"""

from __future__ import annotations


import ast
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from ir import (
    BlockType, Expr, ExprType, ProjectIR, SpriteIR, Statement,
    make_boolean, make_number, make_string, make_variable,
    sanitize_name,
)
from ..errors import ScPythonError, ScPythonSyntaxError
from ..extensions import (
    ExtensionBlock, ExtensionRegistry, bind_extension_args,
    builtin_extension,
)
from .helpers import _binary
from .model import FunctionInfo
from .rules import (
    _LIST_EXPR_FUNCTIONS, _MATH_FUNCTIONS, _PROPERTY_FUNCTIONS,
    _SENSING_FUNCTIONS)


class RoleExprsMixin:

    def _expr(self, node: ast.AST) -> Expr:
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                return make_boolean(value)
            if isinstance(value, (int, float)):
                return make_number(value)
            if isinstance(value, str):
                return make_string(value)
            raise ScPythonError(
                f"不支持的字面量: {value!r}", path=self.module.path,
                line=getattr(node, 'lineno', None))

        if isinstance(node, ast.Name):
            if self.param_stack and node.id in self.param_stack[-1]:
                param = self.param_stack[-1][node.id]
                expr = Expr(ExprType.ARGUMENT, name=param.name)
                expr.extra['boolean'] = param.type == 'b'
                return expr
            if node.id in self.local_vars:
                return self._var_expr(node.id)
            if self._is_list_name(node.id):
                raise ScPythonError(
                    "列表不能作为值使用；请用 item_of/length_of/"
                    "list_contents/contains_item",
                    path=self.module.path, line=node.lineno)
            return self._var_expr(node.id)

        if isinstance(node, ast.BinOp):
            operator = {
                ast.Add: '+', ast.Sub: '-', ast.Mult: '*',
                ast.Div: '/', ast.Mod: '%',
            }.get(type(node.op))
            if operator is None:
                raise ScPythonError(
                    "只支持 + - * / % 运算（Scratch 没有幂运算积木）",
                    path=self.module.path, line=node.lineno)
            return _binary(operator, self._expr(node.left),
                           self._expr(node.right))

        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return Expr(ExprType.NOT, right=self._expr(node.operand))
            if isinstance(node.op, ast.USub):
                return Expr(ExprType.BINARY_OP, name='-',
                            left=make_number(0),
                            right=self._expr(node.operand))
            if isinstance(node.op, ast.UAdd):
                return self._expr(node.operand)
            raise ScPythonError("不支持的一元运算",
                                path=self.module.path, line=node.lineno)

        if isinstance(node, ast.BoolOp):
            values = [self._expr(item) for item in node.values]
            result = values[0]
            kind = ExprType.AND if isinstance(node.op, ast.And) else ExprType.OR
            for value in values[1:]:
                result = Expr(kind, left=result, right=value)
            return result

        if isinstance(node, ast.Compare):
            return self._compare(node)

        if isinstance(node, ast.Call):
            return self._call_expr(node)

        if isinstance(node, ast.Subscript):
            list_name = self._list_name(node.value, node.lineno)
            list_name, list_id = self.ensure_list(list_name)
            return self._list_expr(
                ExprType.ITEM_OF_LIST, list_name, list_id,
                self._expr(node.slice))

        if isinstance(node, ast.IfExp):
            raise ScPythonError(
                "不支持条件表达式 a if c else b；请用 if 语句",
                path=self.module.path, line=node.lineno)

        raise ScPythonError(
            f"不支持的表达式: {type(node).__name__}",
            path=self.module.path, line=getattr(node, 'lineno', None))

    def _compare(self, node: ast.Compare) -> Expr:
        if len(node.ops) == 1:
            op = node.ops[0]
            if isinstance(op, (ast.In, ast.NotIn)):
                return self._compare_in(
                    op, node.left, node.comparators[0], node)
            return self._compare_one(
                op, self._expr(node.left),
                self._expr(node.comparators[0]), node)
        # a < b < c -> (a < b) and (b < c)
        result = None
        left = node.left
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)):
                part = self._compare_in(op, left, right, node)
            else:
                part = self._compare_one(
                    op, self._expr(left), self._expr(right), node)
            result = part if result is None else Expr(
                ExprType.AND, left=result, right=part)
            left = right
        return result

    def _compare_one(self, op: ast.cmpop, left: Expr, right: Expr,
                     node: ast.AST) -> Expr:
        if isinstance(op, ast.Eq):
            return Expr(ExprType.EQUAL, left=left, right=right)
        if isinstance(op, ast.NotEq):
            return Expr(ExprType.NOT, right=Expr(
                ExprType.EQUAL, left=left, right=right))
        if isinstance(op, ast.Lt):
            return Expr(ExprType.LESS_THAN, left=left, right=right)
        if isinstance(op, ast.Gt):
            return Expr(ExprType.GREATER_THAN, left=left, right=right)
        if isinstance(op, ast.LtE):
            return Expr(ExprType.NOT, right=Expr(
                ExprType.GREATER_THAN, left=left, right=right))
        if isinstance(op, ast.GtE):
            return Expr(ExprType.NOT, right=Expr(
                ExprType.LESS_THAN, left=left, right=right))
        raise ScPythonError("不支持 is / is not 比较",
                            path=self.module.path,
                            line=getattr(node, 'lineno', None))

    def _compare_in(self, op: ast.cmpop, left_node: ast.AST,
                    right_node: ast.AST, node: ast.AST) -> Expr:
        needle = self._expr(left_node)
        if isinstance(right_node, ast.Name) and \
                self._is_list_name(right_node.id):
            name, list_id = self.ensure_list(right_node.id)
            contains = self._list_expr(
                ExprType.LIST_CONTAINS, name, list_id, needle)
        elif isinstance(right_node, ast.Constant) and \
                isinstance(right_node.value, str):
            contains = Expr(ExprType.CONTAINS_STRING, left=needle,
                            right=make_string(right_node.value))
        else:
            raise ScPythonError(
                "in 只支持「值 in 列表变量」或「子串 in '字符串常量'」；"
                "其他情况请用 contains/has_item 函数",
                path=self.module.path,
                line=getattr(node, 'lineno', None))
        if isinstance(op, ast.NotIn):
            return Expr(ExprType.NOT, right=contains)
        return contains

    def _call_expr(self, call: ast.Call) -> Expr:
        if isinstance(call.func, ast.Name):
            name = call.func.id
            if name == 'ext':
                return self._generic_extension_expr(call)
            builtin = self._builtin_expr(name, call)
            if builtin is not None:
                return builtin
            function = self.module.functions.get(name)
            if function is not None:
                return self._procedure_call_expr(function, call)
            if name in _LIST_EXPR_FUNCTIONS:
                return self._list_expr_function(name, call)
            raise ScPythonError(
                f"未知函数 {name}；宏/自定义积木需要先定义",
                path=self.module.path, line=call.lineno)
        if isinstance(call.func, ast.Attribute):
            value = call.func.value
            if isinstance(value, ast.Name):
                if call.func.attr == 'index':
                    list_name, list_id = self.ensure_list(value.id)
                    args = self._call_args(call)
                    self._require_args(args, 1, 'index')
                    return self._list_expr(
                        ExprType.ITEM_NUMBER_OF_LIST, list_name, list_id,
                        self._expr(args[0]))
                spec = self.compiler.extensions.resolve(
                    value.id, call.func.attr)
                if spec is not None:
                    inputs, fields = bind_extension_args(
                        spec, call.args, call.keywords, self._expr,
                        self._const_node, self.module.path)
                    self.used_extensions.add(spec.namespace)
                    expr = Expr(ExprType.EXTENSION_CALL)
                    expr.extra.update({
                        'namespace': spec.namespace,
                        'opcode': spec.opcode,
                        'inputs': inputs,
                        'fields': fields,
                    })
                    return expr
                # math.xxx / random.xxx 语法糖
                if value.id == 'math' and call.func.attr in _MATH_FUNCTIONS:
                    return self._math_expr(call.func.attr, call)
                if value.id == 'random' and call.func.attr in (
                        'randint', 'random'):
                    return self._random_expr(call)
            raise ScPythonError(
                f"不支持的表达式调用 {ast.unparse(call.func)}",
                path=self.module.path, line=call.lineno)
        raise ScPythonError("不支持的表达式调用",
                            path=self.module.path, line=call.lineno)

    def _procedure_call_expr(self, function: FunctionInfo,
                             call: ast.Call) -> Expr:
        args = self._call_args(call)
        if len(args) > len(function.params):
            raise ScPythonError(
                f"{function.name} 最多接受 {len(function.params)} 个参数",
                path=self.module.path, line=call.lineno)
        expr = Expr(ExprType.PROCEDURE_CALL, name=function.name,
                    args=[self._expr(arg) for arg in args])
        expr.extra.update({
            'proccode': function.proccode,
            'arg_types': [param.type
                          for param in function.params[:len(args)]],
            'argumentids': function.argumentids[:len(args)],
            'warp': function.warp,
            # TurboWarp 用 mutation.return 判断调用块是否为运算块
            'returns': function.name in self.reporter_functions,
        })
        return expr

    def _list_expr_function(self, name: str, call: ast.Call) -> Expr:
        args = self._call_args(call)
        list_name = self._list_arg(args, 0, name)
        list_name, list_id = self.ensure_list(list_name)
        if name == 'item_of':
            self._require_args(args, 2, name)
            return self._list_expr(
                ExprType.ITEM_OF_LIST, list_name, list_id,
                self._expr(args[1]))
        if name == 'item_number_of':
            self._require_args(args, 2, name)
            return self._list_expr(
                ExprType.ITEM_NUMBER_OF_LIST, list_name, list_id,
                self._expr(args[1]))
        if name == 'length_of':
            self._require_args(args, 1, name)
            return self._list_expr(
                ExprType.LENGTH_OF_LIST, list_name, list_id)
        if name == 'contains_item':
            self._require_args(args, 2, name)
            return self._list_expr(
                ExprType.LIST_CONTAINS, list_name, list_id,
                self._expr(args[1]))
        if name == 'list_contents':
            self._require_args(args, 1, name)
            return self._list_expr(
                ExprType.LIST_ACCESS, list_name, list_id)
        raise ScPythonError(f"未知列表表达式 {name}",
                            path=self.module.path, line=call.lineno)

    def _builtin_expr(self, name: str,
                      call: ast.Call) -> Optional[Expr]:
        args = self._call_args(call)
        if name in _MATH_FUNCTIONS:
            return self._math_expr(name, call)
        if name == 'round':
            self._require_args(args, 1, name)
            return Expr(ExprType.ROUND, right=self._expr(args[0]))
        if name == 'abs':
            self._require_args(args, 1, name)
            return Expr(ExprType.ABS, right=self._expr(args[0]))
        if name == 'join':
            self._require_args(args, 2, name)
            return Expr(ExprType.JOIN, left=self._expr(args[0]),
                        right=self._expr(args[1]))
        if name == 'letter_of':
            self._require_args(args, 2, name)
            return Expr(ExprType.LETTER_OF, left=self._expr(args[0]),
                        right=self._expr(args[1]))
        if name in ('length', 'len'):
            self._require_args(args, 1, name)
            if isinstance(args[0], ast.Name) and \
                    self._is_list_name(args[0].id):
                list_name, list_id = self.ensure_list(args[0].id)
                return self._list_expr(
                    ExprType.LENGTH_OF_LIST, list_name, list_id)
            return Expr(ExprType.LENGTH_OF_STRING,
                        right=self._expr(args[0]))
        if name == 'contains':
            self._require_args(args, 2, name)
            return Expr(ExprType.CONTAINS_STRING,
                        left=self._expr(args[0]),
                        right=self._expr(args[1]))
        if name in ('random', 'randint'):
            return self._random_expr(call)
        if name in _SENSING_FUNCTIONS:
            self._require_args(args, 0, name)
            return Expr(_SENSING_FUNCTIONS[name])
        if name == 'username':
            self._require_args(args, 0, name)
            return Expr(ExprType.FUNCTION_CALL, name='username')
        if name == 'current':
            self._require_args(args, 1, name)
            unit = str(self._const_node(args[0])).upper()
            return Expr(ExprType.CURRENT, name=unit)
        if name == 'key_pressed':
            self._require_args(args, 1, name)
            key = str(self._const_node(args[0]))
            return Expr(ExprType.FUNCTION_CALL, name='key_pressed',
                        args=[make_string(key)])
        if name == 'touching':
            self._require_args(args, 1, name)
            target = str(self._const_node(args[0]))
            return Expr(ExprType.FUNCTION_CALL, name='touching',
                        args=[make_string(target)])
        if name == 'distance_to':
            self._require_args(args, 1, name)
            target = str(self._const_node(args[0]))
            return Expr(ExprType.FUNCTION_CALL, name='distance_to',
                        args=[make_string(target)])
        if name in _PROPERTY_FUNCTIONS:
            self._require_args(args, 0, name)
            return Expr(ExprType.PROPERTY,
                        name=_PROPERTY_FUNCTIONS[name])
        if name == 'to_number':
            self._require_args(args, 1, name)
            return _binary('+', self._expr(args[0]), make_number(0))
        if name == 'to_string':
            self._require_args(args, 1, name)
            return Expr(ExprType.JOIN, left=self._expr(args[0]),
                        right=make_string(''))
        if name == 'to_boolean':
            self._require_args(args, 1, name)
            return Expr(ExprType.NOT,
                        right=Expr(ExprType.NOT, right=self._expr(args[0])))
        if name in ('str', 'int', 'float', 'bool'):
            self._require_args(args, 1, name)
            value = self._expr(args[0])
            if name == 'str':
                return Expr(ExprType.JOIN, left=value,
                            right=make_string(''))
            if name == 'bool':
                return Expr(ExprType.NOT,
                            right=Expr(ExprType.NOT, right=value))
            return _binary('+', value, make_number(0))
        if name == 'ext':
            return self._generic_extension_expr(call)
        return None

    def _math_expr(self, name: str, call: ast.Call) -> Expr:
        args = self._call_args(call)
        self._require_args(args, 1, name)
        return Expr(_MATH_FUNCTIONS[name], right=self._expr(args[0]))

    def _random_expr(self, call: ast.Call) -> Expr:
        args = self._call_args(call)
        self._require_args(args, 2, 'random')
        return Expr(ExprType.RANDOM, left=self._expr(args[0]),
                    right=self._expr(args[1]))

    def _generic_extension_expr(self, call: ast.Call) -> Expr:
        args = list(call.args)
        if len(args) < 2:
            raise ScPythonError("ext 需要 namespace 和 opcode",
                                path=self.module.path, line=call.lineno)
        namespace = str(self._const_node(args[0]))
        opcode = str(self._const_node(args[1]))
        inputs, fields = self._extension_kwargs(call)
        expr = Expr(ExprType.EXTENSION_CALL)
        expr.extra.update({
            'namespace': namespace,
            'opcode': opcode,
            'inputs': inputs,
            'fields': fields,
        })
        self.used_extensions.add(namespace)
        return expr

    def _arg_or(self, args: List[ast.AST], index: int, default: Expr) -> Expr:
        return self._expr(args[index]) if index < len(args) else default

    @staticmethod
    def _require_args(args: List[ast.AST], count: int, name: str,
                      path: str = '') -> None:
        if len(args) != count:
            raise ScPythonError(
                f"{name} 需要 {count} 个参数，收到 {len(args)} 个", path=path)

    def _need(self, args: List[ast.AST], index: int,
              name: str) -> ast.AST:
        if index >= len(args):
            raise ScPythonError(f"{name} 缺少第 {index + 1} 个参数",
                                path=self.module.path)
        return args[index]

    def _list_arg(self, args: List[ast.AST], index: int,
                  name: str) -> str:
        node = self._need(args, index, name)
        return self._list_name(node, getattr(node, 'lineno', 0))

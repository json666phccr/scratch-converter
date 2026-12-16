# -*- coding: utf-8 -*-
"""函数定义与调用：签名登记、列表参数、多返回值"""


import ast
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class _ListArgRenamer(ast.NodeTransformer):
    """把函数体里作为列表使用的参数名改写成隐藏列表名"""

    def __init__(self, mapping: Dict[str, str]):
        self.mapping = mapping

    def visit_Name(self, node: ast.Name):
        if node.id in self.mapping:
            node.id = self.mapping[node.id]
        return node


class FunctionsMixin:

    def _register_general_function(self, node: ast.FunctionDef):
        """登记函数签名与返回变量（解析函数体之前调用）"""
        if node.args.vararg or node.args.kwarg or node.args.kwonlyargs:
            self.warn('可变参数函数')
            return
        if node.decorator_list:
            self.warn('函数装饰器')
        name = node.name
        args = [arg.arg for arg in node.args.args]
        result_var = f'__py_ret_{name}'
        self.sprite.variables[result_var] = 0
        self._result_vars[name] = result_var
        meta = {
            'name': name,
            'args': args,
            'arg_types': ['s'] * len(args),
            'warp': False,
        }
        # 多返回值：return a, b -> __py_ret_<fn> / __py_ret_<fn>__1 ...
        arity = 1
        for sub in ast.walk(node):
            if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Tuple):
                arity = max(arity, len(sub.value.elts))
        for index in range(1, arity):
            self.sprite.variables[self._result_var(name, index)] = 0
        # 列表参数：函数体里按列表方法/下标/for/len 使用 -> 走隐藏列表
        list_args = self._detect_list_args(node, args)
        for param in list_args:
            self._list_arg_name(name, param)
        self._function_meta[name] = {
            'ret_arity': arity,
            'list_args': list_args,
        }
        self._user_functions[name] = meta
        self._procedure_meta[name] = meta

    def _result_var(self, func_name: str, index: int = 0) -> str:
        """第 index 个返回值变量（0 为原有的 __py_ret_<fn>）"""
        base = self._result_vars[func_name]
        if index == 0:
            return base
        name = f'{base}__{index}'
        self.sprite.variables.setdefault(name, 0)
        return name

    def _list_arg_name(self, func_name: str, param: str) -> str:
        """列表参数对应的隐藏列表名"""
        name = f'__py_arglist_{func_name}_{param}'
        self.sprite.lists.setdefault(name, [])
        self._list_vars.add(name)
        return name

    @classmethod
    def _detect_list_args(cls, node: ast.FunctionDef, args: List[str]) -> set:
        """找出函数体里被当作列表使用的参数

        列表方法是明确信号；下标/for/len 单独出现时无法区分列表与字符串，
        因此只要参数还出现字符串用法（字符串方法、与字符串常量比较/拼接、
        切片或负下标），就保持原有的标量参数行为。
        """
        names = set(args)
        list_used: set = set()
        ambiguous: set = set()
        string_used: set = set()

        def negative(index_node) -> bool:
            return isinstance(index_node, ast.UnaryOp) \
                and isinstance(index_node.op, ast.USub)

        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) \
                    and isinstance(sub.func.value, ast.Name) \
                    and sub.func.value.id in names:
                if sub.func.attr in cls._LIST_METHOD_NAMES:
                    list_used.add(sub.func.value.id)
                elif sub.func.attr in cls._STRING_METHOD_NAMES:
                    string_used.add(sub.func.value.id)
            elif isinstance(sub, ast.Subscript) and isinstance(
                    sub.value, ast.Name) and sub.value.id in names:
                if isinstance(sub.slice, ast.Slice) or negative(sub.slice):
                    string_used.add(sub.value.id)
                else:
                    ambiguous.add(sub.value.id)
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                    and sub.func.id == 'len' and sub.args \
                    and isinstance(sub.args[0], ast.Name) \
                    and sub.args[0].id in names:
                ambiguous.add(sub.args[0].id)
            elif isinstance(sub, ast.For) and isinstance(sub.iter, ast.Name) \
                    and sub.iter.id in names:
                ambiguous.add(sub.iter.id)
            elif isinstance(sub, ast.Compare):
                operands = [sub.left] + list(sub.comparators)
                for index in range(len(sub.ops)):
                    for left, right in ((operands[index], operands[index + 1]),
                                        (operands[index + 1], operands[index])):
                        if isinstance(left, ast.Name) and left.id in names \
                                and isinstance(right, ast.Constant) \
                                and isinstance(right.value, str):
                            string_used.add(left.id)
            elif isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Add):
                for left, right in ((sub.left, sub.right),
                                    (sub.right, sub.left)):
                    if isinstance(left, ast.Name) and left.id in names \
                            and isinstance(right, ast.Constant) \
                            and isinstance(right.value, str):
                        string_used.add(left.id)
        return (list_used | ambiguous) - string_used

    def _infer_string_functions(self, functions: List[ast.FunctionDef]):
        """粗略推断哪些用户函数返回字符串（供下标/拼接判断类型）"""

        def returns_string(value: Optional[ast.expr]) -> bool:
            if value is None:
                return False
            if isinstance(value, ast.Constant):
                return isinstance(value.value, str)
            if isinstance(value, ast.JoinedStr):
                return True
            if isinstance(value, ast.Call):
                func = value.func
                if isinstance(func, ast.Name):
                    return func.id in ('str', 'input') \
                        or func.id in self._string_functions
                if isinstance(func, ast.Attribute):
                    return func.attr in ('join', 'format', 'upper', 'lower',
                                         'strip', 'lstrip', 'rstrip',
                                         'replace')
            if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
                return self._is_string_expr(value.left) \
                    or self._is_string_expr(value.right)
            if isinstance(value, ast.IfExp):
                return self._is_string_expr(value.body) \
                    or self._is_string_expr(value.orelse)
            return False

        changed = True
        while changed:
            changed = False
            for node in functions:
                if node.name in self._string_functions:
                    continue
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Return) \
                            and returns_string(sub.value):
                        self._string_functions.add(node.name)
                        changed = True
                        break

    @staticmethod
    def _infer_string_args(node: ast.FunctionDef, arg_names: set) -> set:
        """从切片、与字符串常量比较/拼接推断哪些参数是字符串"""
        result = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Subscript) \
                    and isinstance(sub.value, ast.Name) \
                    and sub.value.id in arg_names \
                    and isinstance(sub.slice, ast.Slice):
                result.add(sub.value.id)
            elif isinstance(sub, ast.Compare):
                operands = [sub.left] + list(sub.comparators)
                for index, operator in enumerate(sub.ops):
                    if not isinstance(operator, (ast.Eq, ast.NotEq)):
                        continue
                    left = operands[index]
                    right = operands[index + 1]
                    for name_node, other in ((left, right), (right, left)):
                        if isinstance(name_node, ast.Name) \
                                and name_node.id in arg_names \
                                and isinstance(other, ast.Constant) \
                                and isinstance(other.value, str):
                            result.add(name_node.id)
            elif isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Add):
                for name_node, other in ((sub.left, sub.right),
                                         (sub.right, sub.left)):
                    if isinstance(name_node, ast.Name) \
                            and name_node.id in arg_names \
                            and isinstance(other, ast.Constant) \
                            and isinstance(other.value, str):
                        result.add(name_node.id)
        return result

    def _parse_general_function(self, node: ast.FunctionDef):
        if node.args.vararg or node.args.kwarg or node.args.kwonlyargs:
            return
        name = node.name
        meta = self._user_functions.get(name)
        if meta is None:
            return
        stmt = Statement(type=BlockType.PROCEDURE_DEFINE, extra=meta)

        # 列表参数：函数体里的参数名改写成隐藏列表名（数据由调用点拷入）
        list_args = self._function_meta.get(name, {}).get('list_args') or set()
        if list_args:
            if name in self._recursive_functions:
                self.warn('递归函数的列表参数')
            _ListArgRenamer({param: self._list_arg_name(name, param)
                             for param in list_args}).visit(node)

        previous_args = self._procedure_args
        previous_function = self._current_function
        self._procedure_args = {arg: arg for arg in meta['args']}
        self._current_function = name
        global_names = {
            item for sub in ast.walk(node)
            if isinstance(sub, ast.Global) for item in sub.names
        }
        # 参数类型只在当前函数内生效，避免把一个函数的字符串参数
        # 误当成另一个函数/顶层同名变量的类型
        saved_strings = set(self._string_vars)
        self._string_vars |= self._infer_string_args(node, set(meta['args']))
        try:
            stmt.body = self._parse_stmt_list(node.body)
        finally:
            self._string_vars = saved_strings
            self._procedure_args = previous_args
            self._current_function = previous_function
        self._isolate_function_variables(
            name, stmt, list(meta['args']), global_names)
        self.sprite.add_statement(stmt)

    def _copy_string_to_list(self, text: Expr, target: str) -> List[Statement]:
        """把字符串逐字符写入目标列表（列表参数传入字符串时使用）"""
        self._ensure_list(target)
        text_var = self._new_temp('__py_txt')
        cursor = self._new_temp('__py_idx')
        self._string_vars.add(text_var)
        loop = Statement(
            type=BlockType.REPEAT,
            value=Expr(ExprType.LENGTH_OF_STRING, right=make_variable(text_var)))
        loop.body = [
            Statement(type=BlockType.ADD_TO_LIST,
                      value=self._letter_at(text_var, cursor),
                      extra={'name': target}),
            Statement(type=BlockType.CHANGE_VARIABLE, extra={'name': cursor},
                      value=make_number(1)),
        ]
        return [
            Statement(type=BlockType.DELETE_ALL_FROM_LIST,
                      extra={'name': target}),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': text_var},
                      value=text),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=make_number(0)),
            loop,
        ]

    def _emit_user_call(self, func_name: str, call: ast.Call) -> List[Statement]:
        """生成调用自制积木的语句

        列表参数先拷入函数的隐藏列表，调用结束后拷回实参列表，
        使函数内对列表的修改对调用方可见（Python 的引用语义）。
        """
        meta = self._user_functions[func_name]
        list_args = self._function_meta.get(func_name, {}).get('list_args') \
            or set()
        params = meta['args']
        before: List[Statement] = []
        after: List[Statement] = []
        args: List[Expr] = []
        for index, argument in enumerate(call.args):
            param = params[index] if index < len(params) else None
            if param not in list_args:
                args.append(self._parse_expr_to_ir(argument))
                continue
            hidden = self._list_arg_name(func_name, param)
            if isinstance(argument, ast.Name) and self._is_list(argument.id):
                before.extend(self._copy_list_statements(argument.id, hidden))
                after.extend(self._copy_list_statements(hidden, argument.id))
            elif isinstance(argument, ast.List):
                source = self._literal_list(argument)
                if source is None:
                    self.warn(f'列表参数 {param}')
                else:
                    before.extend(self._copy_list_statements(source, hidden))
            elif self._is_string_expr(argument):
                before.extend(self._copy_string_to_list(
                    self._parse_expr_to_ir(argument), hidden))
            else:
                self.warn(f'列表参数 {param}')
            args.append(make_string(''))
        return before + [Statement(
            type=BlockType.PROCEDURE_CALL,
            extra={'name': func_name, 'args': args})] + after

    def _parse_multi_return_assignment(self, target: ast.Tuple,
                                       call: ast.Call) -> Optional[Statement]:
        """a, b = f(x)：调用后把各返回值变量抄到解构目标"""
        func_name = call.func.id
        arity = self._function_meta.get(func_name, {}).get('ret_arity', 1)
        names = [item.id for item in target.elts]
        if arity < len(names):
            self.warn('多返回值解构数量')
            return None
        statements = self._emit_user_call(func_name, call)
        for index, name in enumerate(names):
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': name},
                value=make_variable(self._result_var(func_name, index))))
        return self._chain_list(statements)

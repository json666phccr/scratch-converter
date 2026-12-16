# -*- coding: utf-8 -*-
"""表达式解析：运算/比较/条件表达式/内置函数"""


import ast
import math
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class ExprsMixin:

    def _power(self, base: Expr, exponent_node: ast.expr) -> Expr:
        """Python ** -> 重复乘法（小整数指数）或 e^(b*ln(a))（一般指数）"""
        exponent = self._const_int(exponent_node)
        if exponent == 0:
            return make_number(1)
        if exponent is not None and 0 < exponent <= 16:
            result = base
            for _ in range(exponent - 1):
                result = make_binary_op('*', result, base)
            return result
        if exponent is not None and exponent < 0:
            return make_binary_op(
                '/', make_number(1),
                self._power(base, ast.Constant(value=-exponent)))
        self.warn('幂运算（非整数指数按对数近似）')
        exponent_expr = self._parse_expr_to_ir(exponent_node)
        return Expr(ExprType.EXP, right=make_binary_op(
            '*', exponent_expr, Expr(ExprType.LN, right=base)))

    @staticmethod
    def _minmax_pair(kind: str, first: Expr, second: Expr) -> Expr:
        """min = (a+b-|a-b|)/2，max = (a+b+|a-b|)/2，避免依赖条件表达式"""
        total = make_binary_op('+', first, second)
        span = Expr(ExprType.ABS, right=make_binary_op('-', first, second))
        combined = make_binary_op('-' if kind == 'min' else '+', total, span)
        return make_binary_op('/', combined, make_number(2))

    def _minmax_expr(self, kind: str, args: List[ast.expr]) -> Expr:
        if len(args) == 1:
            target = args[0]
            if isinstance(target, ast.Name) and self._is_list(target.id):
                return self._list_minmax(kind, target.id)
            if isinstance(target, ast.List):
                list_name = self._literal_list(target)
                if list_name is not None:
                    return self._list_minmax(kind, list_name)
            self.warn(f'内置函数 {kind}')
            return make_number(0)
        if len(args) >= 2:
            result = self._parse_expr_to_ir(args[0])
            for arg in args[1:]:
                result = self._minmax_pair(kind, result,
                                           self._parse_expr_to_ir(arg))
            return result
        self.warn(f'内置函数 {kind}')
        return make_number(0)

    def _sum_expr(self, args: List[ast.expr]) -> Expr:
        if len(args) == 1 and isinstance(args[0], ast.Name) \
                and self._is_list(args[0].id):
            list_name = args[0].id
            result = self._new_temp()
            cursor = self._new_temp()
            loop = Statement(
                type=BlockType.REPEAT,
                value=Expr(ExprType.LENGTH_OF_LIST, name=list_name))
            loop.body = [
                Statement(type=BlockType.CHANGE_VARIABLE,
                          extra={'name': result},
                          value=make_list_access(list_name,
                                                 make_variable(cursor))),
                Statement(type=BlockType.CHANGE_VARIABLE,
                          extra={'name': cursor}, value=make_number(1)),
            ]
            self._pending.extend([
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': result}, value=make_number(0)),
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': cursor}, value=make_number(1)),
                loop,
            ])
            return make_variable(result)
        self.warn('内置函数 sum')
        return make_number(0)

    def _parse_expr_to_ir(self, node: ast.AST) -> Expr:
        if isinstance(node, ast.JoinedStr):
            return self._joined_str(node)

        if isinstance(node, ast.IfExp):
            return self._if_expr(node)

        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Pow):
                return self._power(self._parse_expr_to_ir(node.left),
                                   node.right)
            if isinstance(node.op, ast.FloorDiv):
                # Python // -> floor(a / b)
                return Expr(ExprType.FLOOR, right=make_binary_op(
                    '/', self._parse_expr_to_ir(node.left),
                    self._parse_expr_to_ir(node.right)))
            if isinstance(node.op, ast.Add):
                if self._is_string_expr(node.left) \
                        or self._is_string_expr(node.right):
                    return Expr(ExprType.JOIN,
                                left=self._parse_expr_to_ir(node.left),
                                right=self._parse_expr_to_ir(node.right))
            if isinstance(node.op, ast.Mult):
                # 字符串重复："-" * 20、text * n
                if self._is_string_expr(node.left):
                    return self._string_repeat(node.left, node.right)
                if self._is_string_expr(node.right):
                    return self._string_repeat(node.right, node.left)

        if isinstance(node, ast.Compare):
            if len(node.ops) > 1:
                parts = []
                left_node = node.left
                for operator, comparator in zip(node.ops, node.comparators):
                    parts.append(self._compare_node(operator, left_node, comparator))
                    left_node = comparator
                result = parts[0]
                for part in parts[1:]:
                    result = Expr(ExprType.AND, left=result, right=part)
                return result
            if isinstance(node.ops[0], (ast.In, ast.NotIn)):
                return self._compare_node(node.ops[0], node.left, node.comparators[0])

        if isinstance(node, ast.Call):
            return self._parse_call_expr(node)

        if isinstance(node, ast.Subscript):
            # 字符串切片 s[a:b] / 下标 s[i] / 负下标 s[-1]
            if self._is_string_expr(node.value):
                if isinstance(node.slice, ast.Slice):
                    return self._string_slice_expr(node.value, node.slice)
                return self._string_index_expr(node.value, node.slice)
            if isinstance(node.value, ast.Name):
                list_name = node.value.id
                if self._is_list(list_name):
                    index = self._py_index(self._parse_expr_to_ir(node.slice))
                    return make_list_access(list_name, index)

        if isinstance(node, ast.List):
            self.warn('列表字面量（仅赋值时支持）')
            return make_string('')

        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == 'math':
            constants = {'pi': math.pi, 'e': math.e, 'tau': math.tau}
            if node.attr in constants:
                return make_number(constants[node.attr])

        return super()._parse_expr_to_ir(node)

    def _if_expr(self, node: ast.IfExp) -> Expr:
        """a if cond else b -> 临时变量 + 如果/否则（两条分支都会先求值）"""
        condition = self._parse_expr_to_ir(node.test)
        else_value = self._parse_expr_to_ir(node.orelse)
        then_value = self._parse_expr_to_ir(node.body)
        flag = self._new_temp()
        temp = self._new_temp()
        if self._is_string_expr(node.body) or self._is_string_expr(node.orelse):
            self._string_vars.add(temp)
        branch = Statement(type=BlockType.IF, condition=make_variable(flag))
        branch.body = [Statement(type=BlockType.SET_VARIABLE,
                                 extra={'name': temp}, value=then_value)]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': flag},
                      value=condition),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': temp},
                      value=else_value),
            branch,
        ])
        return make_variable(temp)

    def _compare_node(self, operator: ast.cmpop, left_node: ast.expr,
                      right_node: ast.expr) -> Expr:
        left = self._parse_expr_to_ir(left_node)
        right = self._parse_expr_to_ir(right_node)
        if isinstance(operator, (ast.In, ast.NotIn)):
            if isinstance(right_node, ast.Name) and self._is_list(right_node.id):
                contains = Expr(ExprType.LIST_CONTAINS, name=right_node.id,
                                left=left)
            else:
                # 字符串包含：Scratch 的“包含”积木是“大字符串包含小字符串”
                contains = Expr(ExprType.CONTAINS_STRING, left=right,
                                right=left)
            return Expr(ExprType.NOT, right=contains) \
                if isinstance(operator, ast.NotIn) else contains
        if isinstance(operator, ast.Lt):
            return Expr(ExprType.LESS_THAN, left=left, right=right)
        if isinstance(operator, ast.LtE):
            return Expr(ExprType.NOT, right=Expr(
                ExprType.GREATER_THAN, left=left, right=right))
        if isinstance(operator, ast.Gt):
            return Expr(ExprType.GREATER_THAN, left=left, right=right)
        if isinstance(operator, ast.GtE):
            return Expr(ExprType.NOT, right=Expr(
                ExprType.LESS_THAN, left=left, right=right))
        if isinstance(operator, (ast.Eq, ast.Is)):
            return Expr(ExprType.EQUAL, left=left, right=right)
        if isinstance(operator, (ast.NotEq, ast.IsNot)):
            return Expr(ExprType.NOT, right=Expr(
                ExprType.EQUAL, left=left, right=right))
        self.warn('比较运算符')
        return make_boolean(False)

    def _parse_call_expr(self, node: ast.Call) -> Expr:
        func = node.func
        func_name = ''
        if isinstance(func, ast.Name):
            func_name = func.id
        elif isinstance(func, ast.Attribute):
            func_name = func.attr

        # 用户函数：先调用，再立刻把返回值抄到独立临时变量
        # （Scratch自制积木没有返回值；同一表达式里有多个调用或递归时，
        #  结果变量会被后续调用覆盖，必须逐个捕获）
        if func_name in self._user_functions:
            call_statements = self._emit_user_call(func_name, node)
            if self._function_meta.get(func_name, {}).get('ret_arity', 1) > 1:
                self.warn('多返回值整体使用')
            result_var = self._result_vars[func_name]
            temp = self._new_temp('__py_call')
            self._pending.extend(call_statements)
            self._pending.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': temp},
                value=make_variable(result_var)))
            return make_variable(temp)

        if func_name == 'input':
            prompt = self._parse_expr_to_ir(node.args[0]) if node.args else make_string('')
            self._pending.append(Statement(type=BlockType.ASK_AND_WAIT, value=prompt))
            return Expr(ExprType.ANSWER)

        if func_name == 'len':
            if not node.args:
                return make_number(0)
            arg = node.args[0]
            if isinstance(arg, ast.Name) and self._is_list(arg.id):
                return Expr(ExprType.LENGTH_OF_LIST, name=arg.id)
            return Expr(ExprType.LENGTH_OF_STRING,
                        right=self._parse_expr_to_ir(arg))

        if func_name in ('int', 'float', 'str', 'bool'):
            return self._parse_expr_to_ir(node.args[0]) if node.args else make_string('')

        if func_name in ('min', 'max'):
            return self._minmax_expr(func_name, node.args)

        if func_name == 'sum':
            return self._sum_expr(node.args)

        # time.sleep(n) -> 等待 n 秒
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'time' and func.attr == 'sleep':
            seconds = self._parse_expr_to_ir(node.args[0]) \
                if node.args else make_number(1)
            self._pending.append(Statement(type=BlockType.WAIT, value=seconds))
            return make_string('')

        # random 模块
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'random':
            if func.attr == 'random':
                return make_random(make_number(0), make_number(1))
            if func.attr == 'randint' and len(node.args) >= 2:
                return make_random(self._parse_expr_to_ir(node.args[0]),
                                   self._parse_expr_to_ir(node.args[1]))
            if func.attr == 'uniform' and len(node.args) >= 2:
                low = self._parse_expr_to_ir(node.args[0])
                high = self._parse_expr_to_ir(node.args[1])
                span = make_binary_op('-', high, low)
                return make_binary_op(
                    '+', low,
                    make_binary_op('*', make_random(make_number(0),
                                                    make_number(1)), span))
            if func.attr == 'choice' and node.args:
                target = node.args[0]
                if isinstance(target, ast.Name) and self._is_list(target.id):
                    return make_list_access(target.id, make_string('random'))
                if isinstance(target, ast.Constant) \
                        and isinstance(target.value, str) and target.value:
                    index = make_random(make_number(1),
                                        make_number(len(target.value)))
                    return Expr(ExprType.LETTER_OF, left=index,
                                right=make_string(target.value))
            self.warn(f'random.{func.attr}')
            return make_string('')

        # pow(a, b) / math.pow(a, b) / math.fabs(x)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'math':
            if func.attr == 'pow' and len(node.args) >= 2:
                return self._power(self._parse_expr_to_ir(node.args[0]),
                                   node.args[1])
            if func.attr == 'fabs' and node.args:
                return Expr(ExprType.ABS,
                            right=self._parse_expr_to_ir(node.args[0]))
        if func_name == 'pow' and len(node.args) >= 2:
            return self._power(self._parse_expr_to_ir(node.args[0]),
                               node.args[1])

        # round(x, n) -> round(x * 10^n) / 10^n
        if func_name == 'round' and len(node.args) >= 2:
            digits = self._const_int(node.args[1])
            value = self._parse_expr_to_ir(node.args[0])
            if digits is None:
                self.warn('round 动态位数')
                return value
            if digits == 0:
                return Expr(ExprType.ROUND, right=value)
            factor = 10 ** digits
            return make_binary_op(
                '/', Expr(ExprType.ROUND,
                          right=make_binary_op('*', value,
                                               make_number(factor))),
                make_number(factor))

        if func_name in ('sorted', 'reversed', 'open'):
            self.warn(f'内置函数 {func_name}')
            return make_string('')

        # 列表方法：nums.pop() / nums.index(x) / nums.count(x)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and self._is_list(func.value.id):
            result = self._parse_list_method(func.value.id, node,
                                             want_value=True)
            if result is not None:
                return result
            self.warn(f'列表方法 {func_name}')
            return make_string('')

        # "分隔符".join(列表)
        if isinstance(func, ast.Attribute) and func.attr == 'join' and node.args:
            argument = node.args[0]
            separator = self._parse_expr_to_ir(func.value)
            if isinstance(argument, ast.Name) and self._is_list(argument.id):
                return self._join_list(separator, argument.id)
            if isinstance(argument, ast.Call) \
                    and isinstance(argument.func, ast.Attribute) \
                    and argument.func.attr == 'split':
                list_name = self._string_split_list(argument)
                if list_name is not None:
                    return self._join_list(separator, list_name)

        if isinstance(func, ast.Attribute) and func.attr in (
                'upper', 'lower', 'strip', 'lstrip', 'rstrip', 'replace',
                'find', 'startswith', 'endswith', 'split', 'format'):
            if func.attr in ('split', 'format'):
                # split 产出列表，只能在赋值/for/join 中使用；format 暂不支持
                self.warn(f'字符串方法 {func.attr}')
                return make_string('')
            result = self._string_method_expr(node)
            return result if result is not None else make_string('')

        if func_name in self.PASSTHROUGH_CALLS:
            return super()._parse_expr_to_ir(node)

        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'math' and func_name in self.PASSTHROUGH_CALLS:
            return super()._parse_expr_to_ir(node)

        self.warn(f'函数调用 {func_name}')
        return make_string('')

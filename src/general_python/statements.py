# -*- coding: utf-8 -*-
"""语句解析：赋值/分支/返回/调用语句与语句链拼装"""


import ast
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class StatementsMixin:

    def _chain(self, statements: List[Statement]) -> Optional[Statement]:
        """把语句列表串成 next 链；保留语句自身已有的链（for/return 会产生）"""
        previous = None
        for stmt in statements:
            if previous is not None:
                tail = previous
                while tail.next is not None:
                    tail = tail.next
                tail.next = stmt
            previous = stmt
        return statements[0] if statements else None

    def _parse_stmt_list(self, nodes: List[ast.stmt]) -> List[Statement]:
        """解析语句列表，并把表达式里提升出来的调用语句插到对应位置

        在循环体内：一旦某条语句可能执行 break/continue，后续语句会被包进
        `如果 <没有 break 且没有 continue>` 里，保证控制流立刻生效。
        """
        result: List[Statement] = []
        target: List[Statement] = result
        for node in nodes:
            saved = self._pending
            self._pending = []
            context = self._loop_stack[-1] if self._loop_stack else None
            if context is not None:
                context['saw_control'] = False
            try:
                stmt = self._parse_statement(node)
                pending = self._pending
            finally:
                self._pending = saved
            target.extend(pending)
            if stmt is not None:
                target.append(stmt)
            if context is not None and context['saw_control']:
                # 后续语句必须等 break/continue 标志检查通过才执行；
                # 用嵌套的“如果”保证同一层里多次控制流也正确。
                nested = Statement(type=BlockType.IF,
                                   condition=self._loop_guard(context))
                target.append(nested)
                target = nested.body
        return result

    def _parse_statement(self, node: ast.AST) -> Optional[Statement]:
        if isinstance(node, ast.Break):
            return self._parse_break_or_continue(node, 'break')
        if isinstance(node, ast.Continue):
            return self._parse_break_or_continue(node, 'continue')
        if isinstance(node, ast.FunctionDef):
            self.warn('嵌套函数')
            return None
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal)):
            return None
        if isinstance(node, ast.Return):
            return self._parse_return(node)
        if isinstance(node, ast.AnnAssign):
            if node.value is None:
                return None
            fake = ast.Assign(targets=[node.target], value=node.value)
            ast.copy_location(fake, node)
            return self._parse_assignment(fake)
        if isinstance(node, (ast.Assert, ast.Try, ast.With, ast.Raise)):
            self.warn(type(node).__name__)
            return None
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return None  # docstring / 无副作用的常量
        return super()._parse_statement(node)

    def _parse_break_or_continue(self, node: ast.stmt, kind: str) -> Optional[Statement]:
        if not self._loop_stack:
            self.warn(f'循环外 {kind}')
            return None
        context = self._loop_stack[-1]
        context['used'] = True
        context['saw_control'] = True
        return Statement(type=BlockType.SET_VARIABLE,
                         extra={'name': context[kind]}, value=make_number(1))

    def _parse_return(self, node: ast.Return) -> Optional[Statement]:
        func_name = self._current_function
        if func_name is None:
            self.warn('顶层 return')
            return Statement(type=BlockType.STOP, extra={'option': 'this script'})
        if node.value is None:
            return Statement(type=BlockType.STOP, extra={'option': 'this script'})
        if isinstance(node.value, ast.Tuple) and len(node.value.elts) >= 2:
            # 多返回值：逐个写入 __py_ret_<fn> / __py_ret_<fn>__1 ...
            statements: List[Statement] = []
            for index, element in enumerate(node.value.elts):
                saved = self._pending
                self._pending = []
                try:
                    value = self._parse_expr_to_ir(element)
                    pending = self._pending
                finally:
                    self._pending = saved
                statements.extend(pending)
                statements.append(Statement(
                    type=BlockType.SET_VARIABLE,
                    extra={'name': self._result_var(func_name, index)},
                    value=value))
            statements.append(Statement(type=BlockType.STOP,
                                        extra={'option': 'this script'}))
            return self._chain_list(statements)
        value = self._parse_expr_to_ir(node.value)
        set_stmt = Statement(type=BlockType.SET_VARIABLE,
                             extra={'name': self._result_vars[func_name]},
                             value=value)
        set_stmt.next = Statement(type=BlockType.STOP,
                                  extra={'option': 'this script'})
        return set_stmt

    def _parse_if(self, node: ast.If) -> Statement:
        condition = self._parse_expr_to_ir(node.test)
        if node.orelse:
            stmt = Statement(type=BlockType.IF_ELSE, condition=condition)
            stmt.body = self._parse_stmt_list(node.body)
            if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
                stmt.else_body = [self._parse_if(node.orelse[0])]
            else:
                stmt.else_body = self._parse_stmt_list(node.orelse)
            return stmt
        stmt = Statement(type=BlockType.IF, condition=condition)
        stmt.body = self._parse_stmt_list(node.body)
        return stmt

    def _parse_assignment(self, node: ast.Assign) -> Optional[Statement]:
        if len(node.targets) > 1:
            # a = b = 0：右侧只求值一次，再依次赋值
            if not all(isinstance(item, ast.Name) for item in node.targets):
                self.warn('链式解构赋值')
                return None
            value = self._parse_expr_to_ir(node.value)
            if self._is_string_expr(node.value):
                for item in node.targets:
                    self._string_vars.add(item.id)
            statements = [
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': item.id}, value=value)
                for item in node.targets
            ]
            for current, following in zip(statements, statements[1:]):
                current.next = following
            return statements[0]
        target = node.targets[0]

        # 多返回值解构：a, b = f(x)
        if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Name) \
                and node.value.func.id in self._user_functions:
            if not all(isinstance(item, ast.Name) for item in target.elts):
                self.warn('多返回值解构')
                return None
            return self._parse_multi_return_assignment(target, node.value)

        # 元组交换/解构：a, b = b, a
        if isinstance(target, ast.Tuple) and isinstance(
                node.value, (ast.Tuple, ast.List)) \
                and len(target.elts) == len(node.value.elts) \
                and all(isinstance(item, ast.Name) for item in target.elts):
            statements: List[Statement] = []
            temps: List[str] = []
            for element in node.value.elts:
                # 每个右侧表达式单独收集提升语句，避免自制积木返回值互相覆盖
                saved = self._pending
                self._pending = []
                expr = self._parse_expr_to_ir(element)
                pending = self._pending
                self._pending = saved
                statements.extend(pending)
                temp = self._new_temp()
                statements.append(Statement(type=BlockType.SET_VARIABLE,
                                            extra={'name': temp}, value=expr))
                temps.append(temp)
            for item, element in zip(target.elts, node.value.elts):
                if self._is_string_expr(element):
                    self._string_vars.add(item.id)
            for item, temp in zip(target.elts, temps):
                statements.append(Statement(type=BlockType.SET_VARIABLE,
                                            extra={'name': item.id},
                                            value=make_variable(temp)))
            return self._chain_list(statements)

        # 列表按值拷贝：alias = old_list（Python 语义是复制，不是别名）
        if isinstance(target, ast.Name) and isinstance(node.value, ast.Name) \
                and self._is_list(node.value.id) and node.value.id != target.id:
            return self._chain_list(
                self._copy_list_statements(node.value.id, target.id))

        # b = a.copy() / b = sorted(a) / b = reversed(a)
        if isinstance(target, ast.Name) and isinstance(node.value, ast.Call):
            value = node.value
            if isinstance(value.func, ast.Attribute) \
                    and value.func.attr == 'copy' \
                    and isinstance(value.func.value, ast.Name) \
                    and self._is_list(value.func.value.id):
                return self._chain_list(
                    self._copy_list_statements(value.func.value.id, target.id))
            if isinstance(value.func, ast.Name) \
                    and value.func.id in ('sorted', 'reversed'):
                prepared = self._prepare_sorted_iterable(value)
                if prepared is None:
                    return None
                return self._chain_list(
                    self._copy_list_statements(prepared, target.id))

        # 列表推导式：nums2 = [x * 2 for x in nums]
        if isinstance(target, ast.Name) and isinstance(node.value, ast.ListComp):
            return self._parse_list_comp_assignment(target.id, node.value)

        # 字符串切分：parts = s.split(sep)，结果直接落到目标列表
        if isinstance(target, ast.Name) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Attribute) \
                and node.value.func.attr == 'split':
            self._string_split_list(node.value, target.id)
            return None

        # 列表切片：part = nums[1:3]
        if isinstance(target, ast.Name) \
                and isinstance(node.value, ast.Subscript) \
                and isinstance(node.value.value, ast.Name) \
                and self._is_list(node.value.value.id) \
                and isinstance(node.value.slice, ast.Slice):
            return self._list_slice_copy(
                node.value.value.id, target.id, node.value.slice)

        # 列表字面量：nums = [1, 2, 3]
        if isinstance(target, ast.Name) and isinstance(node.value, ast.List):
            values = self._const_values(node.value)
            if values is None:
                self.warn('动态列表字面量')
                return None
            self.sprite.lists[target.id] = values
            self._list_vars.add(target.id)
            return None

        # 列表下标赋值：nums[i] = v
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
            list_name = target.value.id
            self._ensure_list(list_name)
            index = self._py_index(self._parse_expr_to_ir(target.slice))
            item = self._parse_expr_to_ir(node.value)
            return Statement(type=BlockType.REPLACE_IN_LIST, value=index,
                             extra={'name': list_name, 'item': item})

        if isinstance(target, ast.Attribute):
            self.warn('对象属性赋值')
            return None

        if isinstance(target, ast.Name):
            if self._is_string_expr(node.value):
                self._string_vars.add(target.id)
            else:
                self._string_vars.discard(target.id)
        return super()._parse_assignment(node)

    def _parse_aug_assignment(self, node: ast.AugAssign) -> Optional[Statement]:
        if isinstance(node.target, ast.Name):
            name = node.target.id
            value = self._parse_expr_to_ir(node.value)
            if isinstance(node.op, ast.Add):
                if name in self._string_vars or self._is_string_expr(node.value):
                    # 字符串累加：Python 是拼接，Scratch 的“增加”会转成数字
                    self._string_vars.add(name)
                    return Statement(type=BlockType.SET_VARIABLE,
                                     extra={'name': name},
                                     value=Expr(ExprType.JOIN,
                                                left=make_variable(name),
                                                right=value))
                return Statement(type=BlockType.CHANGE_VARIABLE,
                                 extra={'name': name}, value=value)
            if isinstance(node.op, ast.Sub):
                return Statement(type=BlockType.CHANGE_VARIABLE,
                                 extra={'name': name},
                                 value=make_binary_op('-', make_number(0), value))
            if isinstance(node.op, ast.Mult):
                item = make_binary_op('*', make_variable(name), value)
            elif isinstance(node.op, ast.Div):
                item = make_binary_op('/', make_variable(name), value)
            elif isinstance(node.op, ast.FloorDiv):
                item = Expr(ExprType.FLOOR, right=make_binary_op(
                    '/', make_variable(name), value))
            elif isinstance(node.op, ast.Mod):
                item = Expr(ExprType.MOD, left=make_variable(name), right=value)
            elif isinstance(node.op, ast.Pow):
                item = self._power(make_variable(name), node.value)
            else:
                self.warn('复合赋值运算符')
                return None
            return Statement(type=BlockType.SET_VARIABLE,
                             extra={'name': name}, value=item)
        if isinstance(node.target, ast.Subscript) and isinstance(node.target.value, ast.Name):
            list_name = node.target.value.id
            self._ensure_list(list_name)
            index = self._py_index(self._parse_expr_to_ir(node.target.slice))
            operators = {
                ast.Add: '+', ast.Sub: '-', ast.Mult: '*', ast.Div: '/',
                ast.Mod: '%',
            }
            operator = operators.get(type(node.op))
            if operator is None:
                self.warn('列表复合赋值运算符')
                return None
            item = make_binary_op(operator, make_list_access(list_name, index),
                                  self._parse_expr_to_ir(node.value))
            return Statement(type=BlockType.REPLACE_IN_LIST, value=index,
                             extra={'name': list_name, 'item': item})
        return super()._parse_aug_assignment(node)

    def _parse_function_call(self, call: ast.Call) -> Optional[Statement]:
        func = call.func
        func_name = ''
        if isinstance(func, ast.Name):
            func_name = func.id
        elif isinstance(func, ast.Attribute):
            func_name = func.attr

        # 列表方法：nums.append(x) / insert / clear
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and self._is_list(func.value.id):
            list_name = func.value.id
            if func.attr == 'append':
                item = self._parse_expr_to_ir(call.args[0]) if call.args else make_string('')
                return Statement(type=BlockType.ADD_TO_LIST, value=item,
                                 extra={'name': list_name})
            if func.attr == 'insert':
                index = self._parse_expr_to_ir(call.args[0]) if call.args else make_number(0)
                item = self._parse_expr_to_ir(call.args[1]) if len(call.args) > 1 else make_string('')
                return Statement(type=BlockType.INSERT_IN_LIST,
                                 value=self._py_index(index),
                                 extra={'name': list_name, 'item': item})
            if func.attr == 'clear':
                return Statement(type=BlockType.DELETE_ALL_FROM_LIST,
                                 extra={'name': list_name})
            if func.attr == 'extend' and call.args:
                source = None
                argument = call.args[0]
                if isinstance(argument, ast.Name) and self._is_list(argument.id):
                    source = argument.id
                elif isinstance(argument, ast.List):
                    source = self._literal_list(argument)
                if source is None:
                    self.warn('列表方法 extend')
                    return None
                cursor = self._new_temp()
                loop = Statement(
                    type=BlockType.REPEAT,
                    value=Expr(ExprType.LENGTH_OF_LIST, name=source))
                loop.body = [
                    Statement(type=BlockType.ADD_TO_LIST,
                              value=make_list_access(source, make_binary_op(
                                  '+', make_variable(cursor), make_number(1))),
                              extra={'name': list_name}),
                    Statement(type=BlockType.CHANGE_VARIABLE,
                              extra={'name': cursor}, value=make_number(1)),
                ]
                return self._chain_list([
                    Statement(type=BlockType.SET_VARIABLE,
                              extra={'name': cursor}, value=make_number(0)),
                    loop,
                ])
            if func.attr in ('pop', 'index', 'count', 'remove',
                             'reverse', 'sort'):
                self._parse_list_method(list_name, call, want_value=False)
                return None
            self.warn(f'列表方法 {func.attr}')
            return None

        # "分隔符".join(列表)
        if isinstance(func, ast.Attribute) and func.attr == 'join' and call.args \
                and isinstance(call.args[0], ast.Name) \
                and self._is_list(call.args[0].id):
            self._join_list(self._parse_expr_to_ir(func.value),
                            call.args[0].id)
            return None

        # 字符串方法（结果被丢弃的独立语句，Scratch 没有对应积木）
        if isinstance(func, ast.Attribute) and func.attr in (
                'upper', 'lower', 'strip', 'lstrip', 'rstrip', 'replace',
                'find', 'startswith', 'endswith', 'split', 'format'):
            self.warn(f'字符串方法 {func.attr}')
            return None

        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'time' and func.attr == 'sleep':
            seconds = self._parse_expr_to_ir(call.args[0]) \
                if call.args else make_number(1)
            return Statement(type=BlockType.WAIT, value=seconds)

        # random.shuffle(列表)：原地 Fisher-Yates 洗牌
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'random' and func.attr == 'shuffle':
            if call.args and isinstance(call.args[0], ast.Name) \
                    and self._is_list(call.args[0].id):
                return self._shuffle_list(call.args[0].id)
            self.warn('random.shuffle')
            return None

        if func_name == 'print':
            return Statement(type=BlockType.SAY, value=self._print_value(call.args))

        if func_name == 'input':
            prompt = self._parse_expr_to_ir(call.args[0]) if call.args else make_string('')
            return Statement(type=BlockType.ASK_AND_WAIT, value=prompt)

        if func_name in self._user_functions:
            return self._chain_list(self._emit_user_call(func_name, call))

        if func_name in ('range', 'enumerate', 'zip', 'map', 'filter'):
            self.warn(f'迭代器 {func_name}')
            return None

        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == 'self':
            self.warn('self 方法调用')
            return None

        self.warn(f'函数调用 {func_name}')
        return None

    def _print_value(self, args: List[ast.expr]) -> Expr:
        if not args:
            return make_string('')
        value = self._parse_expr_to_ir(args[0])
        for arg in args[1:]:
            value = Expr(ExprType.JOIN, left=value,
                         right=Expr(ExprType.JOIN, left=make_string(' '),
                                    right=self._parse_expr_to_ir(arg)))
        return value

    def _parse_delete(self, node: ast.Delete) -> Optional[Statement]:
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Subscript) \
                and isinstance(node.targets[0].value, ast.Name):
            list_name = node.targets[0].value.id
            self._ensure_list(list_name)
            index = self._py_index(
                self._parse_expr_to_ir(node.targets[0].slice))
            return Statement(type=BlockType.DELETE_FROM_LIST, value=index,
                             extra={'name': list_name})
        self.warn('del 非列表下标')
        return None

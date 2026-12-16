# -*- coding: utf-8 -*-
"""循环解析：while/for/range/列表/字符串/zip 与 break/continue 保护"""


import ast
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class LoopsMixin:

    @staticmethod
    def _loop_guard(context: Dict[str, Any]) -> Expr:
        return Expr(
            ExprType.AND,
            left=Expr(ExprType.NOT, right=make_variable(context['break'])),
            right=Expr(ExprType.NOT, right=make_variable(context['continue'])))

    def _new_loop_context(self) -> Dict[str, Any]:
        self._loop_serial += 1
        return {
            'break': f'__py_break_{self._loop_serial}',
            'continue': f'__py_continue_{self._loop_serial}',
            'used': False,
            'saw_control': False,
        }

    def _loop_flags_init(self, context: Dict[str, Any]) -> List[Statement]:
        self.sprite.variables[context['break']] = 0
        self.sprite.variables[context['continue']] = 0
        return [
            Statement(type=BlockType.SET_VARIABLE,
                      extra={'name': context['break']}, value=make_number(0)),
            Statement(type=BlockType.SET_VARIABLE,
                      extra={'name': context['continue']}, value=make_number(0)),
        ]

    def _parse_loop_body(self, nodes: List[ast.stmt],
                         context: Dict[str, Any]) -> List[Statement]:
        self._loop_stack.append(context)
        try:
            return self._parse_stmt_list(nodes)
        finally:
            self._loop_stack.pop()

    @staticmethod
    def _chain_list(statements: List[Statement]) -> Optional[Statement]:
        for current, following in zip(statements, statements[1:]):
            current.next = following
        return statements[0] if statements else None

    def _parse_while_loop(self, node: ast.While) -> Optional[Statement]:
        if isinstance(node.test, ast.Constant) and node.test.value is False:
            return None
        if node.orelse:
            self.warn('循环 else')
        is_forever = isinstance(node.test, ast.Constant) and node.test.value is True

        # 条件里可能包含 min/sum/函数调用等需要提升成语句的表达式
        saved = self._pending
        self._pending = []
        condition = None if is_forever else self._parse_expr_to_ir(node.test)
        condition_stmts = self._pending
        self._pending = saved

        context = self._new_loop_context()
        body = self._parse_loop_body(node.body, context)

        if condition_stmts and condition is not None:
            # 条件每轮都要重新求值：放进循环体开头，用 break 标志结束循环
            statements = self._loop_flags_init(context)
            loop = Statement(type=BlockType.REPEAT_UNTIL,
                             condition=make_variable(context['break']))
            failed = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.NOT, right=condition))
            failed.body = [Statement(type=BlockType.SET_VARIABLE,
                                     extra={'name': context['break']},
                                     value=make_number(1))]
            guarded = Statement(type=BlockType.IF,
                                condition=self._loop_guard(context))
            guarded.body = body
            loop.body = list(condition_stmts) + [
                failed, guarded,
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': context['continue']},
                          value=make_number(0)),
            ]
            statements.append(loop)
            return self._chain_list(statements)

        if context['used']:
            if condition is None:
                loop_condition = make_variable(context['break'])
            else:
                loop_condition = Expr(
                    ExprType.OR,
                    left=Expr(ExprType.NOT, right=condition),
                    right=make_variable(context['break']))
            loop = Statement(type=BlockType.REPEAT_UNTIL,
                             condition=loop_condition)
            body.append(Statement(type=BlockType.SET_VARIABLE,
                                  extra={'name': context['continue']},
                                  value=make_number(0)))
            loop.body = body
            return self._chain_list(self._loop_flags_init(context) + [loop])

        stmt = Statement(type=BlockType.FOREVER) if is_forever else Statement(
            type=BlockType.REPEAT_UNTIL,
            condition=Expr(ExprType.NOT, right=condition))
        stmt.body = body
        return stmt

    def _parse_for_loop(self, node: ast.For) -> Optional[Statement]:
        if node.orelse:
            self.warn('循环 else')

        # for i, v in enumerate(...)：解构目标必须恰好两个名字
        enumerate_var: Optional[str] = None
        if isinstance(node.target, ast.Tuple):
            if len(node.target.elts) != 2 or not all(
                    isinstance(item, ast.Name) for item in node.target.elts):
                self.warn('for 解构赋值')
                return None
            enumerate_var = node.target.elts[0].id
            var = node.target.elts[1].id
        elif isinstance(node.target, ast.Name):
            var = node.target.id
        else:
            self.warn('for 解构赋值')
            return None

        iterable = node.iter

        # for a, b in zip(xs, ys)
        if enumerate_var is not None and isinstance(iterable, ast.Call) \
                and isinstance(iterable.func, ast.Name) \
                and iterable.func.id == 'zip':
            sources = []
            for argument in iterable.args:
                if not isinstance(argument, ast.Name):
                    self.warn('zip 参数')
                    return None
                sources.append(argument.id)
            if len(sources) != 2:
                self.warn('zip 参数数量')
                return None
            return self._parse_zip_loop(
                enumerate_var, var, sources, node.body)

        # for x in range(...)
        if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name) \
                and iterable.func.id == 'range':
            if enumerate_var is not None:
                self.warn('enumerate(range(...))')
                return None
            return self._parse_range_loop(var, iterable.args, node.body)

        # for i, v in enumerate(<列表/字符串/字面量>, start)
        if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name) \
                and iterable.func.id == 'enumerate':
            if enumerate_var is None:
                self.warn('for 元组目标 enumerate')
                return None
            if not 1 <= len(iterable.args) <= 2:
                self.warn('enumerate 参数数量')
                return None
            start = (self._parse_expr_to_ir(iterable.args[1])
                     if len(iterable.args) == 2 else None)
            inner = iterable.args[0]
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                return self._parse_string_loop(
                    var, make_string(inner.value), node.body, enumerate_var,
                    start)
            if isinstance(inner, ast.Name):
                if self._is_list(inner.id):
                    return self._parse_list_loop(
                        var, inner.id, node.body, enumerate_var, start)
                if inner.id in self._string_vars:
                    return self._parse_string_loop(
                        var, make_variable(inner.id), node.body, enumerate_var,
                        start)
                # 类型未知时沿用列表语义，避免把未知列表当字符串
                return self._parse_list_loop(
                    var, inner.id, node.body, enumerate_var, start)
            if isinstance(inner, ast.List):
                list_name = self._literal_list(inner)
                if list_name is None:
                    return None
                return self._parse_list_loop(
                    var, list_name, node.body, enumerate_var, start)
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) \
                    and inner.func.id in ('sorted', 'reversed'):
                list_name = self._prepare_sorted_iterable(inner)
                if list_name is None:
                    return None
                return self._parse_list_loop(
                    var, list_name, node.body, enumerate_var, start)
            if isinstance(inner, ast.Call) \
                    and isinstance(inner.func, ast.Attribute) \
                    and inner.func.attr == 'split':
                list_name = self._string_split_list(inner)
                if list_name is None:
                    return None
                return self._parse_list_loop(
                    var, list_name, node.body, enumerate_var, start)
            self.warn('enumerate 其它可迭代对象')
            return None

        if enumerate_var is not None:
            self.warn('for 元组目标')
            return None

        # for x in sorted(...) / reversed(...)
        if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name) \
                and iterable.func.id in ('sorted', 'reversed'):
            list_name = self._prepare_sorted_iterable(iterable)
            if list_name is None:
                return None
            return self._parse_list_loop(var, list_name, node.body)

        # for x in s.split(sep)
        if isinstance(iterable, ast.Call) \
                and isinstance(iterable.func, ast.Attribute) \
                and iterable.func.attr == 'split':
            list_name = self._string_split_list(iterable)
            if list_name is None:
                return None
            return self._parse_list_loop(var, list_name, node.body)

        # for x in <list_name> / for ch in <text>
        if isinstance(iterable, ast.Name):
            if self._is_list(iterable.id):
                return self._parse_list_loop(var, iterable.id, node.body)
            if iterable.id in self._string_vars:
                return self._parse_string_loop(var, make_variable(iterable.id),
                                               node.body)
            # 类型未知时沿用列表语义
            return self._parse_list_loop(var, iterable.id, node.body)

        # for x in "字符串字面量"
        if isinstance(iterable, ast.Constant) and isinstance(iterable.value, str):
            return self._parse_string_loop(var, make_string(iterable.value),
                                           node.body)

        # for x in [字面量列表]
        if isinstance(iterable, ast.List):
            list_name = self._literal_list(iterable)
            if list_name is None:
                return None
            return self._parse_list_loop(var, list_name, node.body)

        self.warn('for 其它可迭代对象')
        return None

    def _parse_range_loop(self, var: str, args: List[ast.expr],
                          body: List[ast.stmt]) -> Optional[Statement]:
        values = [self._const_int(arg) for arg in args]
        if len(args) == 1:
            start = make_number(0)
            step = make_number(1)
            if values[0] is None:
                count = self._parse_expr_to_ir(args[0])
            else:
                count = make_number(max(0, values[0]))
        elif len(args) == 2:
            start = self._parse_expr_to_ir(args[0])
            step = make_number(1)
            if values[0] is not None and values[1] is not None:
                count = make_number(max(0, values[1] - values[0]))
            else:
                count = make_binary_op('-', self._parse_expr_to_ir(args[1]), start)
        elif len(args) == 3:
            # 支持动态起止和步长：次数 = ceil((stop - start) / step)
            if values[2] == 0:
                self.warn('range 步长为0')
                return None
            start = self._parse_expr_to_ir(args[0])
            stop = self._parse_expr_to_ir(args[1])
            step = self._parse_expr_to_ir(args[2])
            count = Expr(
                ExprType.CEILING,
                right=make_binary_op(
                    '/', make_binary_op('-', stop, start), step))
        else:
            self.warn('range 参数数量')
            return None

        context = self._new_loop_context()
        parsed_body = self._parse_loop_body(body, context)
        if context['used']:
            counter = f'__py_i_{self._loop_serial}'
            self.sprite.variables[counter] = 0
            init = [Statement(type=BlockType.SET_VARIABLE,
                              extra={'name': var}, value=start),
                    Statement(type=BlockType.SET_VARIABLE,
                              extra={'name': counter}, value=make_number(0))]
            init.extend(self._loop_flags_init(context))
            loop = Statement(
                type=BlockType.REPEAT_UNTIL,
                condition=Expr(
                    ExprType.OR,
                    left=Expr(ExprType.NOT, right=Expr(
                        ExprType.LESS_THAN,
                        left=make_variable(counter), right=count)),
                    right=make_variable(context['break'])))
            parsed_body.append(Statement(
                type=BlockType.SET_VARIABLE,
                extra={'name': context['continue']}, value=make_number(0)))
            parsed_body.append(Statement(
                type=BlockType.CHANGE_VARIABLE,
                extra={'name': counter}, value=make_number(1)))
            parsed_body.append(Statement(
                type=BlockType.CHANGE_VARIABLE,
                extra={'name': var}, value=step))
            loop.body = parsed_body
            return self._chain_list(init + [loop])

        init = Statement(type=BlockType.SET_VARIABLE,
                         extra={'name': var}, value=start)
        loop = Statement(type=BlockType.REPEAT, value=count)
        loop.body = parsed_body
        loop.body.append(Statement(type=BlockType.CHANGE_VARIABLE,
                                   extra={'name': var}, value=step))
        init.next = loop
        return init

    def _parse_list_loop(self, var: str, list_name: str,
                         body: List[ast.stmt],
                         enumerate_var: Optional[str] = None,
                         enumerate_start: Optional[Expr] = None) -> Statement:
        context = self._new_loop_context()
        parsed_body = self._parse_loop_body(body, context)
        index_var = f'__py_idx_{self._loop_serial}'
        self.sprite.variables[index_var] = 0
        init = Statement(type=BlockType.SET_VARIABLE,
                         extra={'name': index_var}, value=make_number(0))
        prefix: List[Statement] = []
        if enumerate_var is not None:
            # Python 的 enumerate 下标从 0 开始，内部计数器正好也是 0 起始
            value: Expr = make_variable(index_var)
            if enumerate_start is not None:
                value = make_binary_op('+', value, enumerate_start)
            prefix.append(Statement(type=BlockType.SET_VARIABLE,
                                    extra={'name': enumerate_var},
                                    value=value))
        first = Statement(
            type=BlockType.SET_VARIABLE, extra={'name': var},
            value=make_list_access(
                list_name,
                make_binary_op('+', make_variable(index_var), make_number(1))))

        if context['used']:
            statements = [
                init,
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': context['break']}, value=make_number(0)),
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': context['continue']}, value=make_number(0)),
            ]
            loop = Statement(
                type=BlockType.REPEAT_UNTIL,
                condition=Expr(
                    ExprType.OR,
                    left=Expr(ExprType.NOT, right=Expr(
                        ExprType.LESS_THAN,
                        left=make_variable(index_var),
                        right=Expr(ExprType.LENGTH_OF_LIST, name=list_name))),
                    right=make_variable(context['break'])))
            loop.body = prefix + [first] + parsed_body
            loop.body.append(Statement(
                type=BlockType.SET_VARIABLE,
                extra={'name': context['continue']}, value=make_number(0)))
            loop.body.append(Statement(
                type=BlockType.CHANGE_VARIABLE,
                extra={'name': index_var}, value=make_number(1)))
            statements.append(loop)
            return self._chain_list(statements)

        loop = Statement(type=BlockType.REPEAT,
                         value=Expr(ExprType.LENGTH_OF_LIST, name=list_name))
        loop.body = prefix + [first] + parsed_body
        loop.body.append(Statement(type=BlockType.CHANGE_VARIABLE,
                                   extra={'name': index_var},
                                   value=make_number(1)))
        init.next = loop
        return init

    def _parse_string_loop(self, var: str, string_expr: Expr,
                           body: List[ast.stmt],
                           enumerate_var: Optional[str] = None,
                           enumerate_start: Optional[Expr] = None) -> Statement:
        """for ch in "abc"：用“第 n 个字符”积木按索引遍历字符串"""
        context = self._new_loop_context()
        parsed_body = self._parse_loop_body(body, context)
        self._string_vars.add(var)
        counter = f'__py_ci_{self._loop_serial}'
        self.sprite.variables[counter] = 0
        init = Statement(type=BlockType.SET_VARIABLE,
                         extra={'name': counter}, value=make_number(0))

        prefix: List[Statement] = []
        if enumerate_var is not None:
            value: Expr = make_variable(counter)
            if enumerate_start is not None:
                value = make_binary_op('+', value, enumerate_start)
            prefix.append(Statement(type=BlockType.SET_VARIABLE,
                                    extra={'name': enumerate_var},
                                    value=value))
        prefix.append(Statement(
            type=BlockType.SET_VARIABLE, extra={'name': var},
            value=Expr(ExprType.LETTER_OF,
                       left=make_binary_op('+', make_variable(counter),
                                           make_number(1)),
                       right=string_expr)))

        if context['used']:
            statements = self._loop_flags_init(context)
            statements.insert(0, init)
            loop = Statement(
                type=BlockType.REPEAT_UNTIL,
                condition=Expr(
                    ExprType.OR,
                    left=Expr(ExprType.NOT, right=Expr(
                        ExprType.LESS_THAN,
                        left=make_variable(counter),
                        right=Expr(ExprType.LENGTH_OF_STRING,
                                   right=string_expr))),
                    right=make_variable(context['break'])))
            loop.body = prefix + parsed_body
            loop.body.append(Statement(
                type=BlockType.SET_VARIABLE,
                extra={'name': context['continue']}, value=make_number(0)))
            loop.body.append(Statement(
                type=BlockType.CHANGE_VARIABLE,
                extra={'name': counter}, value=make_number(1)))
            statements.append(loop)
            return self._chain_list(statements)

        loop = Statement(
            type=BlockType.REPEAT,
            value=Expr(ExprType.LENGTH_OF_STRING, right=string_expr))
        loop.body = prefix + parsed_body
        loop.body.append(Statement(type=BlockType.CHANGE_VARIABLE,
                                   extra={'name': counter},
                                   value=make_number(1)))
        init.next = loop
        return init

    def _shuffle_list(self, list_name: str) -> Statement:
        """random.shuffle：倒序 Fisher-Yates，原地交换"""
        self._ensure_list(list_name)
        index = self._new_temp()
        other = self._new_temp()
        value = self._new_temp()
        length = Expr(ExprType.LENGTH_OF_LIST, name=list_name)
        loop = Statement(type=BlockType.REPEAT, value=length)
        loop.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': other},
                      value=make_random(make_number(1),
                                        make_binary_op('+', make_variable(index),
                                                       make_number(1)))),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': value},
                      value=make_list_access(
                          list_name,
                          make_binary_op('+', make_variable(index),
                                         make_number(1)))),
            Statement(type=BlockType.REPLACE_IN_LIST,
                      value=make_binary_op('+', make_variable(index),
                                           make_number(1)),
                      extra={'name': list_name, 'item': make_list_access(
                          list_name, make_variable(other))}),
            Statement(type=BlockType.REPLACE_IN_LIST,
                      value=make_variable(other),
                      extra={'name': list_name,
                             'item': make_variable(value)}),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': index}, value=make_number(-1)),
        ]
        return self._chain_list([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': index},
                      value=make_binary_op('-', length, make_number(1))),
            loop,
        ])

    def _parse_list_comp_assignment(self, target: str,
                                    node: ast.ListComp) -> Optional[Statement]:
        """nums2 = [表达式 for x in 列表/range(...) if 条件]"""
        if len(node.generators) != 1 or node.generators[0].is_async:
            self.warn('列表推导式多循环')
            return None
        generator = node.generators[0]
        if len(generator.ifs) > 1:
            self.warn('列表推导式多条件')
            return None
        if not isinstance(generator.target, ast.Name):
            self.warn('列表推导式解构目标')
            return None
        if self._is_string_expr(node.elt):
            self._string_vars.add(generator.target.id)
        hidden = f'__py_comp_{self._loop_serial + 1}'
        self.sprite.lists[hidden] = []
        self._list_vars.add(hidden)
        append = ast.Expr(value=ast.Call(
            func=ast.Attribute(value=ast.Name(id=hidden, ctx=ast.Load()),
                               attr='append', ctx=ast.Load()),
            args=[node.elt], keywords=[]))
        ast.copy_location(append, node)
        body: List[ast.stmt] = [append]
        if generator.ifs:
            branch = ast.If(test=generator.ifs[0], body=[append], orelse=[])
            ast.copy_location(branch, node)
            body = [branch]
        var = generator.target.id
        iterable = generator.iter
        if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name) \
                and iterable.func.id == 'range':
            loop = self._parse_range_loop(var, iterable.args, body)
        elif isinstance(iterable, ast.Name) and self._is_list(iterable.id):
            loop = self._parse_list_loop(var, iterable.id, body)
        elif isinstance(iterable, ast.List):
            source = self._literal_list(iterable)
            if source is None:
                return None
            loop = self._parse_list_loop(var, source, body)
        else:
            self.warn('列表推导式迭代对象')
            return None
        if loop is None:
            return None
        self.sprite.lists.setdefault(target, [])
        self._list_vars.add(target)
        # 用 _chain 串接：loop 可能是 init.next=loop 的链，直接改 next 会覆盖循环体
        return self._chain([
            Statement(type=BlockType.DELETE_ALL_FROM_LIST,
                      extra={'name': hidden}),
            loop,
            Statement(type=BlockType.DELETE_ALL_FROM_LIST,
                      extra={'name': target}),
        ] + self._copy_list_statements(hidden, target))

    def _parse_zip_loop(self, first_var: str, second_var: str,
                        sources: List[str],
                        body: List[ast.stmt]) -> Optional[Statement]:
        """for a, b in zip(xs, ys)：按最短列表逐项遍历"""
        for source in sources:
            if not self._is_list(source):
                self.warn('zip 非列表参数')
                return None
        context = self._new_loop_context()
        parsed_body = self._parse_loop_body(body, context)
        index_var = self._new_temp()
        length_temp = self._new_temp()
        prefix = [Statement(
            type=BlockType.SET_VARIABLE, extra={'name': length_temp},
            value=Expr(ExprType.LENGTH_OF_LIST, name=sources[0]))]
        for source in sources[1:]:
            shorter = Statement(
                type=BlockType.IF,
                condition=Expr(
                    ExprType.LESS_THAN,
                    left=Expr(ExprType.LENGTH_OF_LIST, name=source),
                    right=make_variable(length_temp)))
            shorter.body = [Statement(
                type=BlockType.SET_VARIABLE, extra={'name': length_temp},
                value=Expr(ExprType.LENGTH_OF_LIST, name=source))]
            prefix.append(shorter)
        assign = []
        for var, source in zip((first_var, second_var), sources[:2]):
            assign.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': var},
                value=make_list_access(source, make_binary_op(
                    '+', make_variable(index_var), make_number(1)))))
        init = [
            Statement(type=BlockType.SET_VARIABLE,
                      extra={'name': index_var}, value=make_number(0)),
        ] + prefix
        if context['used']:
            statements = self._loop_flags_init(context)
            statements = init + statements
            loop = Statement(
                type=BlockType.REPEAT_UNTIL,
                condition=Expr(
                    ExprType.OR,
                    left=Expr(ExprType.NOT, right=Expr(
                        ExprType.LESS_THAN, left=make_variable(index_var),
                        right=make_variable(length_temp))),
                    right=make_variable(context['break'])))
            loop.body = assign + parsed_body + [
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': context['continue']},
                          value=make_number(0)),
                Statement(type=BlockType.CHANGE_VARIABLE,
                          extra={'name': index_var}, value=make_number(1)),
            ]
            statements.append(loop)
            return self._chain_list(statements)
        loop = Statement(type=BlockType.REPEAT,
                         value=make_variable(length_temp))
        loop.body = assign + parsed_body + [
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': index_var}, value=make_number(1)),
        ]
        return self._chain_list(init + [loop])

# -*- coding: utf-8 -*-
"""列表运算：字面量/拷贝/切片/排序/列表方法"""


import ast
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class ListsMixin:

    def _ensure_list(self, name: str):
        self.sprite.lists.setdefault(name, [])
        self._list_vars.add(name)

    def _is_list(self, name: str) -> bool:
        return name in self._list_vars or name in self.sprite.lists

    def _literal_list(self, node: ast.List) -> Optional[str]:
        """把列表字面量落到一个隐藏的 Scratch 列表里，返回列表名"""
        values = self._const_values(node)
        if values is None:
            self.warn('for 动态列表字面量')
            return None
        self._loop_serial += 1
        list_name = f'__py_list_{self._loop_serial}'
        self.sprite.lists[list_name] = values
        self._list_vars.add(list_name)
        return list_name

    def _copy_list_statements(self, source: str, target: str) -> List[Statement]:
        """把 source 列表逐项复制到 target（target 先清空）"""
        self.sprite.lists.setdefault(target, [])
        self._list_vars.add(target)
        cursor = self._new_temp()
        loop = Statement(
            type=BlockType.REPEAT,
            value=Expr(ExprType.LENGTH_OF_LIST, name=source))
        loop.body = [
            Statement(type=BlockType.ADD_TO_LIST,
                      value=make_list_access(source, make_binary_op(
                          '+', make_variable(cursor), make_number(1))),
                      extra={'name': target}),
            Statement(type=BlockType.CHANGE_VARIABLE, extra={'name': cursor},
                      value=make_number(1)),
        ]
        return [
            Statement(type=BlockType.DELETE_ALL_FROM_LIST, extra={'name': target}),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=make_number(0)),
            loop,
        ]

    def _sorted_reverse(self, node: ast.Call) -> Optional[bool]:
        """读取 sorted(..., reverse=True/False)；不支持的参数返回 None"""
        reverse = False
        for keyword in node.keywords:
            if keyword.arg == 'reverse':
                if isinstance(keyword.value, ast.Constant):
                    reverse = bool(keyword.value.value)
                else:
                    return None
            else:
                self.warn(f'sorted 参数 {keyword.arg}')
                return None
        return reverse

    def _prepare_sorted_iterable(self, node: ast.Call) -> Optional[str]:
        """sorted(...)/reversed(...) -> 一个隐藏列表（副本已排序/反转）"""
        if not node.args:
            self.warn(f'内置函数 {node.func.id}')
            return None
        inner = node.args[0]
        if isinstance(inner, ast.Name) and self._is_list(inner.id):
            source = inner.id
        elif isinstance(inner, ast.List):
            source = self._literal_list(inner)
            if source is None:
                return None
        elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
            self._loop_serial += 1
            source = f'__py_iterlit_{self._loop_serial}'
            self.sprite.lists[source] = list(inner.value)
            self._list_vars.add(source)
        elif isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) \
                and inner.func.id in ('sorted', 'reversed'):
            source = self._prepare_sorted_iterable(inner)
            if source is None:
                return None
        else:
            self.warn(f'内置函数 {node.func.id}')
            return None

        self._loop_serial += 1
        target = f'__py_iter_{self._loop_serial}'
        self._pending.extend(self._copy_list_statements(source, target))

        if node.func.id == 'sorted':
            reverse = self._sorted_reverse(node)
            if reverse is None:
                self.warn('sorted reverse 参数')
                reverse = False
            method = 'sort'
        else:
            if len(node.args) > 1:
                self.warn('reversed 参数数量')
            method = 'reverse'
            reverse = False

        call = ast.Call(
            func=ast.Attribute(value=ast.Name(id=target), attr=method),
            args=[], keywords=[])
        ast.fix_missing_locations(call)
        self._parse_list_method(target, call, want_value=False)

        if reverse:
            flip = ast.Call(
                func=ast.Attribute(value=ast.Name(id=target), attr='reverse'),
                args=[], keywords=[])
            ast.fix_missing_locations(flip)
            self._parse_list_method(target, flip, want_value=False)
        return target

    def _list_slice_copy(self, source: str, target: str,
                         slice_node: ast.Slice) -> Optional[Statement]:
        """b = a[a:b]：把区间内的项复制到目标列表"""
        self._ensure_list(source)
        self.sprite.lists[target] = []
        self._list_vars.add(target)
        def length_expr() -> Expr:
            return Expr(ExprType.LENGTH_OF_LIST, name=source)

        start = self._new_temp()
        stop = self._new_temp()
        cursor = self._new_temp()
        statements = [
            Statement(type=BlockType.DELETE_ALL_FROM_LIST,
                      extra={'name': target}),
        ]
        if slice_node.lower is None:
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': start},
                value=make_number(0)))
        else:
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': start},
                value=self._parse_expr_to_ir(slice_node.lower)))
            negative = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.LESS_THAN,
                               left=make_variable(start),
                               right=make_number(0)))
            negative.body = [Statement(
                type=BlockType.SET_VARIABLE, extra={'name': start},
                value=make_binary_op('+', length_expr(),
                                     make_variable(start)))]
            statements.append(negative)
        if slice_node.upper is None:
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': stop},
                value=length_expr()))
        else:
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': stop},
                value=self._parse_expr_to_ir(slice_node.upper)))
            negative = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.LESS_THAN,
                               left=make_variable(stop),
                               right=make_number(0)))
            negative.body = [Statement(
                type=BlockType.SET_VARIABLE, extra={'name': stop},
                value=make_binary_op('+', length_expr(),
                                     make_variable(stop)))]
            statements.append(negative)
        for name in (start, stop):
            below = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.LESS_THAN,
                               left=make_variable(name),
                               right=make_number(0)))
            below.body = [Statement(type=BlockType.SET_VARIABLE,
                                    extra={'name': name}, value=make_number(0))]
            above = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.GREATER_THAN,
                               left=make_variable(name),
                               right=length_expr()))
            above.body = [Statement(type=BlockType.SET_VARIABLE,
                                    extra={'name': name},
                                    value=length_expr())]
            statements.extend([below, above])
        loop = Statement(type=BlockType.REPEAT, value=make_binary_op(
            '-', make_variable(stop), make_variable(start)))
        loop.body = [
            Statement(type=BlockType.ADD_TO_LIST, extra={'name': target},
                      value=make_list_access(source, make_binary_op(
                          '+', make_variable(cursor), make_number(1)))),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': cursor}, value=make_number(1)),
        ]
        statements.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=make_variable(start)),
            loop,
        ])
        return self._chain_list(statements)

    def _list_minmax(self, kind: str, list_name: str) -> Expr:
        """min(列表)/max(列表)：遍历列表，用 min/max 公式逐个归并"""
        result = self._new_temp()
        cursor = self._new_temp()
        loop = Statement(type=BlockType.REPEAT,
                         value=make_binary_op(
                             '-', Expr(ExprType.LENGTH_OF_LIST, name=list_name),
                             make_number(1)))
        loop.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=self._minmax_pair(
                          kind, make_variable(result),
                          make_list_access(list_name,
                                           make_variable(cursor)))),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': cursor}, value=make_number(1)),
        ]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_list_access(list_name, make_number(1))),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=make_number(2)),
            loop,
        ])
        return make_variable(result)

    def _join_list(self, separator: Expr, list_name: str) -> Expr:
        """sep.join(列表)：用连接积木拼接，列表元素自动转成字符串"""
        result = self._new_temp()
        cursor = self._new_temp()
        join = Statement(
            type=BlockType.SET_VARIABLE, extra={'name': result},
            value=Expr(ExprType.JOIN, left=Expr(
                ExprType.JOIN, left=make_variable(result), right=separator),
                right=make_list_access(list_name, make_variable(cursor))))
        loop = Statement(type=BlockType.REPEAT,
                         value=make_binary_op(
                             '-', Expr(ExprType.LENGTH_OF_LIST, name=list_name),
                             make_number(1)))
        loop.body = [join,
                     Statement(type=BlockType.CHANGE_VARIABLE,
                               extra={'name': cursor}, value=make_number(1))]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_list_access(list_name, make_number(1))),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=make_number(2)),
            loop,
        ])
        return make_variable(result)

    def _parse_list_method(self, list_name: str, call: ast.Call,
                           want_value: bool) -> Optional[Expr]:
        """表达式位置的列表方法，返回读取结果的表达式（操作语句进入 pending）"""
        method = call.func.attr
        statements: List[Statement] = []
        result: Optional[Expr] = None

        if method == 'pop':
            if call.args:
                const = self._const_int(call.args[0])
                if const is not None and const < 0:
                    index = make_binary_op(
                        '+', Expr(ExprType.LENGTH_OF_LIST, name=list_name),
                        make_number(const + 1))
                else:
                    index = self._py_index(
                        self._parse_expr_to_ir(call.args[0]))
            else:
                index = Expr(ExprType.LENGTH_OF_LIST, name=list_name)
            temp = self._new_temp()
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': temp},
                value=make_list_access(list_name, index)))
            statements.append(Statement(
                type=BlockType.DELETE_FROM_LIST, value=index,
                extra={'name': list_name}))
            result = make_variable(temp)

        elif method in ('index', 'count', 'remove'):
            item = self._parse_expr_to_ir(call.args[0]) \
                if call.args else make_string('')
            cursor = self._new_temp()
            position = make_binary_op('+', make_variable(cursor),
                                      make_number(1))
            current = make_list_access(list_name, position)
            length = Expr(ExprType.LENGTH_OF_LIST, name=list_name)
            found = Expr(
                ExprType.AND,
                left=Expr(ExprType.LESS_THAN,
                          left=make_variable(cursor), right=length),
                right=Expr(ExprType.EQUAL, left=current, right=item))
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': cursor},
                value=make_number(0)))

            if method == 'count':
                seen = self._new_temp()
                statements.append(Statement(
                    type=BlockType.SET_VARIABLE, extra={'name': seen},
                    value=make_number(0)))
                loop = Statement(
                    type=BlockType.REPEAT,
                    value=Expr(ExprType.LENGTH_OF_LIST, name=list_name))
                tally = Statement(
                    type=BlockType.IF,
                    condition=Expr(ExprType.EQUAL,
                                   left=make_list_access(
                                       list_name, position),
                                   right=item))
                tally.body = [Statement(type=BlockType.CHANGE_VARIABLE,
                                        extra={'name': seen},
                                        value=make_number(1))]
                loop.body = [tally, Statement(
                    type=BlockType.CHANGE_VARIABLE,
                    extra={'name': cursor}, value=make_number(1))]
                statements.append(loop)
                result = make_variable(seen)
            else:
                search = Statement(
                    type=BlockType.REPEAT_UNTIL,
                    condition=Expr(
                        ExprType.OR,
                        left=Expr(ExprType.NOT, right=Expr(
                            ExprType.LESS_THAN,
                            left=make_variable(cursor), right=length)),
                        right=Expr(ExprType.EQUAL,
                                   left=make_list_access(
                                       list_name, position),
                                   right=item)))
                search.body = [Statement(type=BlockType.CHANGE_VARIABLE,
                                         extra={'name': cursor},
                                         value=make_number(1))]
                statements.append(search)
                if method == 'index':
                    target = self._new_temp()
                    statements.append(Statement(
                        type=BlockType.SET_VARIABLE, extra={'name': target},
                        value=make_number(-1)))
                    hit = Statement(type=BlockType.IF, condition=found)
                    hit.body = [Statement(type=BlockType.SET_VARIABLE,
                                          extra={'name': target},
                                          value=make_variable(cursor))]
                    statements.append(hit)
                    result = make_variable(target)
                else:
                    # remove：找到后删除；没找到时 Python 会抛异常，这里保持静默
                    hit = Statement(type=BlockType.IF, condition=found)
                    hit.body = [Statement(type=BlockType.DELETE_FROM_LIST,
                                          value=make_binary_op(
                                              '+', make_variable(cursor),
                                              make_number(1)),
                                          extra={'name': list_name})]
                    statements.append(hit)
                    result = make_string('')

        elif method == 'reverse':
            cursor = self._new_temp()
            temp = self._new_temp()
            length = Expr(ExprType.LENGTH_OF_LIST, name=list_name)
            position = make_binary_op('+', make_variable(cursor),
                                      make_number(1))
            mirror = make_binary_op('-', length, make_variable(cursor))
            loop = Statement(
                type=BlockType.REPEAT,
                value=Expr(ExprType.FLOOR, right=make_binary_op(
                    '/', length, make_number(2))))
            loop.body = [
                Statement(type=BlockType.SET_VARIABLE, extra={'name': temp},
                          value=make_list_access(list_name, position)),
                Statement(type=BlockType.REPLACE_IN_LIST,
                          value=position,
                          extra={'name': list_name,
                                 'item': make_list_access(list_name, mirror)}),
                Statement(type=BlockType.REPLACE_IN_LIST,
                          value=mirror,
                          extra={'name': list_name,
                                 'item': make_variable(temp)}),
                Statement(type=BlockType.CHANGE_VARIABLE,
                          extra={'name': cursor}, value=make_number(1)),
            ]
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': cursor},
                value=make_number(0)))
            statements.append(loop)
            result = make_string('')

        elif method == 'sort':
            outer = self._new_temp()
            inner = self._new_temp()
            temp = self._new_temp()
            length = Expr(ExprType.LENGTH_OF_LIST, name=list_name)

            def left_item() -> Expr:
                return make_list_access(list_name, make_binary_op(
                    '+', make_variable(inner), make_number(1)))

            def right_item() -> Expr:
                return make_list_access(list_name, make_binary_op(
                    '+', make_variable(inner), make_number(2)))

            swap = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.GREATER_THAN,
                               left=left_item(), right=right_item()))
            swap.body = [
                Statement(type=BlockType.SET_VARIABLE, extra={'name': temp},
                          value=left_item()),
                Statement(type=BlockType.REPLACE_IN_LIST,
                          value=make_binary_op('+', make_variable(inner),
                                               make_number(1)),
                          extra={'name': list_name,
                                 'item': right_item()}),
                Statement(type=BlockType.REPLACE_IN_LIST,
                          value=make_binary_op('+', make_variable(inner),
                                               make_number(2)),
                          extra={'name': list_name,
                                 'item': make_variable(temp)}),
            ]
            inner_loop = Statement(
                type=BlockType.REPEAT,
                value=make_binary_op(
                    '-', Expr(ExprType.LENGTH_OF_LIST, name=list_name),
                    make_binary_op('+', make_variable(outer),
                                   make_number(1))))
            inner_loop.body = [
                Statement(type=BlockType.SET_VARIABLE, extra={'name': inner},
                          value=make_number(0)),
                swap,
                Statement(type=BlockType.CHANGE_VARIABLE,
                          extra={'name': inner}, value=make_number(1)),
            ]
            outer_loop = Statement(
                type=BlockType.REPEAT,
                value=make_binary_op('-', length, make_number(1)))
            outer_loop.body = [
                inner_loop,
                Statement(type=BlockType.CHANGE_VARIABLE,
                          extra={'name': outer}, value=make_number(1)),
            ]
            statements.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': outer},
                value=make_number(0)))
            statements.append(outer_loop)
            result = make_string('')

        else:
            return None

        self._pending.extend(statements)
        if want_value and result is not None:
            return result
        return make_string('')

# -*- coding: utf-8 -*-
"""递归帧栈：每调用一帧的局部变量入栈/出栈"""


import ast
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class FramesMixin:

    @staticmethod
    def _detect_recursive_functions(functions: List[ast.FunctionDef]) -> set:
        """找出直接或互相递归的函数名（能沿调用图回到自身）"""
        names = {node.name for node in functions}
        graph: Dict[str, set] = {}
        for node in functions:
            called = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                        and sub.func.id in names:
                    called.add(sub.func.id)
            graph[node.name] = called
        recursive = set()
        for name in names:
            pending = list(graph.get(name, ()))
            seen = set()
            while pending:
                current = pending.pop()
                if current == name:
                    recursive.add(name)
                    break
                if current in seen:
                    continue
                seen.add(current)
                pending.extend(graph.get(current, ()))
        return recursive

    @staticmethod
    def _assigned_names(body: List[Statement]) -> set:
        """收集语句树里所有被赋值的目标变量名"""
        names = set()
        seen = set()

        def scan(stmt: Optional[Statement]):
            if stmt is None or id(stmt) in seen:
                return
            seen.add(id(stmt))
            if stmt.type in (BlockType.SET_VARIABLE, BlockType.CHANGE_VARIABLE):
                target = stmt.extra.get('name') or stmt.extra.get('attr')
                if target:
                    names.add(str(target))
            for child in stmt.body:
                scan(child)
            for child in stmt.else_body:
                scan(child)
            scan(stmt.next)

        for statement in body:
            scan(statement)
        return names

    @staticmethod
    def _flatten_chain(statements: List[Statement]) -> List[Statement]:
        """把 next 链展开成平铺列表，便于插入入栈/出栈语句"""
        result: List[Statement] = []
        for head in statements:
            stmt = head
            while stmt is not None:
                following = stmt.next
                stmt.next = None
                result.append(stmt)
                stmt = following
        return result

    @staticmethod
    def _frame_read(stack: str) -> Expr:
        """读取帧栈顶（Scratch: 列表最后一项）"""
        return Expr(ExprType.ITEM_OF_LIST, name=stack,
                    left=Expr(ExprType.LENGTH_OF_LIST, name=stack))

    def _frame_pops(self, frames: Dict[str, str]) -> List[Statement]:
        pops = []
        for stack in frames.values():
            pops.append(Statement(
                type=BlockType.DELETE_FROM_LIST,
                value=Expr(ExprType.LENGTH_OF_LIST, name=stack),
                extra={'name': stack}))
        return pops

    def _isolate_function_variables(self, name: str, stmt: Statement,
                                    args: List[str], global_names: set):
        """为递归函数生成每调用一帧的局部变量栈

        Scratch 自制积木的参数本身是每次调用独立的，但普通变量是角色级
        共享的；递归调用会互相覆盖局部变量与结果临时变量。这里把递归函数
        的参数和所有赋值目标都改成“列表栈的栈顶”，进入函数时压栈、
        返回/结束时出栈，克隆体与多层递归因此互不干扰。
        """
        assigned = self._assigned_names(stmt.body)
        shadow_args = {}
        if name not in self._recursive_functions:
            # 非递归函数里被重新赋值的参数：用一个隐藏变量承接，
            # 避免写入角色变量而读取仍拿到参数报告值
            for arg in args:
                if arg in assigned:
                    hidden = f'__py_arg_{name}_{arg}'
                    self.sprite.variables[hidden] = 0
                    shadow_args[arg] = hidden
            if shadow_args:
                self._rewrite_shadow_args(stmt, shadow_args, args)
            return

        frames: Dict[str, str] = {}
        candidates = list(args) + [item for item in sorted(assigned)
                                   if item not in args]
        for item in candidates:
            if item in global_names or item.startswith('__py_ret_'):
                continue
            if item in self._list_vars:
                # 列表在 Scratch 里本身就是共享的，递归帧不支持整表快照
                self.warn('递归函数内的列表局部变量')
                continue
            stack = f'__py_frame_{name}_{item}'
            if stack in self.sprite.lists:
                continue
            self.sprite.lists[stack] = []
            frames[item] = stack
        if not frames:
            return
        self._frame_vars[name] = frames

        body = self._transform_frame_body(stmt.body, frames)
        entry: List[Statement] = []
        for arg_name, stack in frames.items():
            if arg_name in args:
                value: Expr = Expr(ExprType.ARGUMENT, name=arg_name)
            else:
                value = make_number(0)
            entry.append(Statement(type=BlockType.ADD_TO_LIST,
                                   value=value, extra={'name': stack}))
        exit_statements = [Statement(
            type=BlockType.SET_VARIABLE,
            extra={'name': self._result_vars[name]},
            value=make_string(''))] + self._frame_pops(frames)
        stmt.body = entry + body + exit_statements

    def _transform_frame_body(self, statements: List[Statement],
                              frames: Dict[str, str]) -> List[Statement]:
        result: List[Statement] = []
        for stmt in self._flatten_chain(statements):
            stmt = self._rewrite_frame_stmt(stmt, frames)
            if stmt.type == BlockType.STOP \
                    and str(stmt.extra.get('option', '')) == 'this script':
                result.extend(self._frame_pops(frames))
            result.append(stmt)
        return result

    def _rewrite_frame_expr(self, expr: Optional[Expr],
                            frames: Dict[str, str]) -> Optional[Expr]:
        if expr is None:
            return None
        if expr.type == ExprType.VARIABLE and str(expr.name) in frames:
            return self._frame_read(frames[str(expr.name)])
        if expr.type == ExprType.ARGUMENT and str(expr.name) in frames:
            return self._frame_read(frames[str(expr.name)])
        expr.left = self._rewrite_frame_expr(expr.left, frames)
        expr.right = self._rewrite_frame_expr(expr.right, frames)
        expr.children = [self._rewrite_frame_expr(item, frames)
                         for item in expr.children]
        expr.args = [self._rewrite_frame_expr(item, frames)
                     for item in expr.args]
        for key, value in list((expr.extra or {}).items()):
            expr.extra[key] = self._rewrite_frame_value(value, frames)
        return expr

    def _rewrite_frame_value(self, value: Any,
                             frames: Dict[str, str]) -> Any:
        if isinstance(value, Expr):
            return self._rewrite_frame_expr(value, frames)
        if isinstance(value, list):
            return [self._rewrite_frame_value(item, frames) for item in value]
        if isinstance(value, tuple):
            return tuple(self._rewrite_frame_value(item, frames)
                         for item in value)
        return value

    def _rewrite_frame_stmt(self, stmt: Statement,
                            frames: Dict[str, str]) -> Statement:
        target = stmt.extra.get('name') or stmt.extra.get('attr') \
            if stmt.type in (BlockType.SET_VARIABLE, BlockType.CHANGE_VARIABLE) \
            else None
        if target is not None and str(target) in frames:
            stack = frames[str(target)]
            value = self._rewrite_frame_expr(stmt.value, frames)
            if stmt.type == BlockType.CHANGE_VARIABLE:
                value = make_binary_op('+', self._frame_read(stack),
                                       value or make_number(1))
            return Statement(
                type=BlockType.REPLACE_IN_LIST,
                value=Expr(ExprType.LENGTH_OF_LIST, name=stack),
                extra={'name': stack, 'item': value or make_number(0)})
        stmt.value = self._rewrite_frame_expr(stmt.value, frames)
        stmt.condition = self._rewrite_frame_expr(stmt.condition, frames)
        for key, value in list((stmt.extra or {}).items()):
            stmt.extra[key] = self._rewrite_frame_value(value, frames)
        stmt.body = self._transform_frame_body(stmt.body, frames)
        stmt.else_body = self._transform_frame_body(stmt.else_body, frames)
        return stmt

    def _rewrite_shadow_args(self, stmt: Statement,
                             shadow_args: Dict[str, str], args: List[str]):
        """非递归函数：把被重新赋值的参数重定向到隐藏变量"""
        entry = [
            Statement(type=BlockType.SET_VARIABLE,
                      extra={'name': hidden},
                      value=Expr(ExprType.ARGUMENT, name=arg))
            for arg, hidden in shadow_args.items()
        ]

        def rewrite_expr(expr: Optional[Expr]) -> Optional[Expr]:
            if expr is None:
                return None
            if expr.type == ExprType.ARGUMENT \
                    and str(expr.name) in shadow_args:
                return make_variable(shadow_args[str(expr.name)])
            expr.left = rewrite_expr(expr.left)
            expr.right = rewrite_expr(expr.right)
            expr.children = [rewrite_expr(item) for item in expr.children]
            expr.args = [rewrite_expr(item) for item in expr.args]
            for key, value in list((expr.extra or {}).items()):
                expr.extra[key] = rewrite_value(value)
            return expr

        def rewrite_value(value: Any) -> Any:
            if isinstance(value, Expr):
                return rewrite_expr(value)
            if isinstance(value, list):
                return [rewrite_value(item) for item in value]
            if isinstance(value, tuple):
                return tuple(rewrite_value(item) for item in value)
            return value

        def rewrite_stmt(current: Statement) -> Statement:
            if current.type in (BlockType.SET_VARIABLE,
                                BlockType.CHANGE_VARIABLE):
                target = current.extra.get('name') or current.extra.get('attr')
                if target in shadow_args:
                    current.extra['name'] = shadow_args[str(target)]
            current.value = rewrite_expr(current.value)
            current.condition = rewrite_expr(current.condition)
            for key, value in list((current.extra or {}).items()):
                current.extra[key] = rewrite_value(value)
            current.body = [rewrite_stmt(item)
                            for item in self._flatten_chain(current.body)]
            current.else_body = [rewrite_stmt(item)
                                 for item in self._flatten_chain(current.else_body)]
            return current

        stmt.body = entry + [rewrite_stmt(item)
                             for item in self._flatten_chain(stmt.body)]

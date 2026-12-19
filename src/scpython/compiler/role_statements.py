# -*- coding: utf-8 -*-
"""角色编译：语句级编译（控制流、赋值、调用、扩展）"""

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
from .helpers import (
    _binary, _chain, _constant, _contains_break_continue, _literal_expr,
    _with_call)
from .model import FunctionInfo, LoopContext
from .rules import _LIST_METHODS, _LIST_STATEMENT_FUNCTIONS


class RoleStatementsMixin:

    def _compile_function(self, info: FunctionInfo) -> Statement:
        stmt = Statement(BlockType.PROCEDURE_DEFINE)
        stmt.extra.update({
            'name': info.name,
            'proccode': info.proccode,
            'args': [param.name for param in info.params],
            'arg_types': [param.type for param in info.params],
            'argumentids': info.argumentids,
            'argumentdefaults': info.argumentdefaults,
            'warp': info.warp,
            'returns': info.name in self.reporter_functions,
        })
        old_function = self.current_function
        self.current_function = info
        self.param_stack.append(
            {param.name: param for param in info.params})
        try:
            stmt.body = self._compile_sequence(info.node.body)
        finally:
            self.param_stack.pop()
            self.current_function = old_function
        return stmt

    def _compile_hat(self, node: ast.With) -> Statement:
        call = _with_call(node)
        args = list(call.args)
        kwargs = list(call.keywords)
        name = ast.literal_eval(args[0]) if args else ''
        if not isinstance(name, str):
            raise ScPythonError("when 头缺少事件名",
                                path=self.module.path, line=node.lineno)
        rest = args[1:]

        hat: Statement
        if name in ('green_flag', 'greenflag'):
            hat = Statement(BlockType.WHEN_FLAG_CLICKED)
        elif name in ('clicked', 'stage_clicked', 'this_sprite_clicked'):
            hat = Statement(BlockType.WHEN_THIS_SPRITE_CLICKED)
        elif name == 'clone_start':
            hat = Statement(BlockType.START_AS_CLONE)
        elif name == 'key_pressed':
            key = self._const_arg(rest, 0, 'key_pressed')
            hat = Statement(BlockType.WHEN_KEY_PRESSED)
            hat.extra['key'] = str(key)
        elif name == 'broadcast':
            message = self._const_arg(rest, 0, 'broadcast')
            hat = Statement(BlockType.WHEN_BROADCAST_RECEIVED)
            hat.value = make_string(str(message))
            if str(message) not in self.sprite.broadcasts:
                self.sprite.broadcasts.append(str(message))
        elif name == 'backdrop_switches_to':
            backdrop = self._const_arg(rest, 0, 'backdrop_switches_to')
            hat = Statement(BlockType.WHEN_BACKDROP_SWITCHES)
            hat.extra['backdrop'] = str(backdrop)
        elif name in ('timer', 'loudness'):
            if len(rest) != 2:
                raise ScPythonError(
                    f"when {name} 需要比较符和阈值",
                    path=self.module.path, line=node.lineno)
            operator = ast.literal_eval(rest[0])
            value = self._expr(rest[1])
            # Scratch 的「当计时器 >」只有大于；其他比较取反后无法直接表达，
            # 因此这里只允许 >，其余报错以免语义错误。
            if operator != '>':
                raise ScPythonError(
                    f"when {name} 只支持 '>' 比较", path=self.module.path,
                    line=node.lineno)
            hat = Statement(BlockType.WHEN_GREATER_THAN)
            hat.extra['menu'] = 'TIMER' if name == 'timer' else 'LOUDNESS'
            hat.value = value
        elif name == 'extension' or '.' in name:
            hat = self._extension_hat(name, rest, kwargs, node)
        else:
            raise ScPythonError(f"未知事件头: {name}",
                                path=self.module.path, line=node.lineno)

        body = self._compile_sequence(node.body)
        hat.next = _chain(body)
        return hat

    def _extension_hat(self, name: str, args: List[ast.AST],
                       kwargs: List[ast.keyword],
                       node: ast.With) -> Statement:
        if name == 'extension':
            if len(args) < 2:
                raise ScPythonError(
                    "extension 帽子需要 namespace 和 opcode",
                    path=self.module.path, line=node.lineno)
            namespace = str(ast.literal_eval(args[0]))
            opcode = str(ast.literal_eval(args[1]))
            rest = args[2:]
            spec = ExtensionBlock(namespace, opcode, opcode, [], {})
        else:
            namespace, block_name = name.rsplit('.', 1)
            spec = self.compiler.extensions.resolve(namespace, block_name)
            if spec is None:
                raise ScPythonError(
                    f"extensions.json 中没有 {name}", path=self.module.path,
                    line=node.lineno)
            namespace, opcode = spec.namespace, spec.opcode
            rest = args
        inputs, fields = bind_extension_args(
            spec, rest, kwargs, self._expr, self._const_node,
            self.module.path)
        hat = Statement(BlockType.EXTENSION_HAT)
        hat.extra.update({
            'namespace': namespace,
            'opcode': opcode,
            'inputs': inputs,
            'fields': fields,
        })
        self.used_extensions.add(namespace)
        return hat

    def _compile_sequence(self, body: List[ast.stmt]) -> List[Statement]:
        result = []
        for node in body:
            statements = self._compile_statement(node)
            if not statements:
                continue
            for stmt in statements:
                stmt.extra.setdefault('source_path', self.module.rel_path)
                stmt.extra.setdefault('source_line', node.lineno)
                stmt.extra.setdefault('source_column', node.col_offset + 1)
                # 合成的守卫不映射；条件为假时不应命中被它跳过的源码。
                loop = self.loop_stack[-1] if self.loop_stack else None
                if loop is not None and loop.guarded:
                    guard = Statement(BlockType.IF)
                    guard.condition = self._guard_condition(loop)
                    guard.body = [stmt]
                    stmt = guard
                result.append(stmt)
        return result

    def _compile_statement(self, node: ast.stmt) -> List[Statement]:
        if isinstance(node, ast.Pass):
            return []
        if isinstance(node, ast.If):
            return [self._compile_if(node)]
        if isinstance(node, ast.While):
            return self._compile_while(node)
        if isinstance(node, ast.For):
            return self._compile_for(node)
        if isinstance(node, ast.Break):
            return [self._compile_break(node)]
        if isinstance(node, ast.Continue):
            return [self._compile_continue(node)]
        if isinstance(node, ast.Return):
            return [self._compile_return(node)]
        if isinstance(node, ast.Assign):
            return [self._compile_assign(node)]
        if isinstance(node, ast.AugAssign):
            return [self._compile_aug_assign(node)]
        if isinstance(node, ast.Delete):
            return [self._compile_delete(node)]
        if isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Constant) and \
                    isinstance(node.value.value, str):
                return []
            if isinstance(node.value, ast.Call):
                # 带返回值的自制积木在 TurboWarp 里是运算块，不能当堆叠块；
                # 语句位置调用时把返回值丢进隐藏变量，保证块形状合法。
                function = None
                if isinstance(node.value.func, ast.Name):
                    function = self.module.functions.get(node.value.func.id)
                if function is not None and \
                        function.name in self.reporter_functions:
                    discard = self._hidden('discard')
                    produced = [self._set_var(
                        discard,
                        self._procedure_call_expr(function, node.value))]
                    if self.pending_debug:
                        produced.extend(self.pending_debug)
                        self.pending_debug = []
                    return produced
                stmt = self._compile_call_statement(node.value)
                produced: List[Statement] = []
                if stmt is not None:
                    produced.extend(
                        self._wrap_recursive_call(node.value, stmt))
                if self.pending_debug:
                    produced.extend(self.pending_debug)
                    self.pending_debug = []
                return produced
            raise ScPythonError(
                "表达式语句只能是函数调用",
                path=self.module.path, line=node.lineno)
        raise ScPythonError(
            f"不支持的语句: {type(node).__name__}",
            path=self.module.path, line=getattr(node, 'lineno', None))

    def _compile_if(self, node: ast.If) -> Statement:
        stmt = Statement(
            BlockType.IF_ELSE if node.orelse else BlockType.IF)
        stmt.condition = self._expr(node.test)
        stmt.body = self._compile_sequence(node.body)
        if node.orelse:
            stmt.else_body = self._compile_sequence(node.orelse)
        return stmt

    def _compile_while(self, node: ast.While) -> List[Statement]:
        has_flags = _contains_break_continue(node.body)
        guard = self._while_guard_names(node.test, node.body)
        if has_flags:
            break_var = self._hidden('break')
            continue_var = self._hidden('continue')
            loop = LoopContext(break_var, continue_var)
            self.loop_stack.append(loop)
            self.loop_guard_names.append(guard)
            try:
                body = [self._set_var(continue_var, make_number(0))]
                body.extend(self._compile_sequence(node.body))
            finally:
                self.loop_guard_names.pop()
                self.loop_stack.pop()
            stop = self._or(
                self._eq_one(break_var),
                self._negate(node.test))
            stmt = Statement(BlockType.REPEAT_UNTIL)
            stmt.condition = stop
            stmt.body = body
            return [
                self._set_var(break_var, make_number(0)),
                self._set_var(continue_var, make_number(0)),
                stmt,
                # 旗标是角色级变量，递归重入时内层 break/continue 若不清零，
                # 返回外层后会误当成外层的 break/continue；出口恢复为 0。
                self._set_var(break_var, make_number(0)),
                self._set_var(continue_var, make_number(0)),
            ]

        self.loop_guard_names.append(guard)
        try:
            body = self._compile_sequence(node.body)
        finally:
            self.loop_guard_names.pop()
        if isinstance(node.test, ast.Constant) and node.test.value is True:
            stmt = Statement(BlockType.FOREVER)
            stmt.body = body
            return [stmt]
        stmt = Statement(BlockType.REPEAT_UNTIL)
        stmt.condition = self._negate(node.test)
        stmt.body = body
        return [stmt]

    def _while_guard_names(self, test: ast.AST,
                           body: List[ast.stmt]) -> Set[str]:
        """递归函数里由 while 条件读取、循环体内赋值的角色级变量。

        这些变量在递归重入时会被内层调用覆盖，但按 Python 语义它们应
        属于每次调用；记录后在递归调用前后压栈保存/恢复。
        只保护循环体自己会改写的变量，避免破坏有意的跨调用共享状态。
        """
        if not self._loop_needs_stack():
            return set()
        params = {param.name for param in self.current_function.params}
        assigned: Set[str] = set()
        for sub in ast.walk(ast.Module(body=body, type_ignores=[])):
            if isinstance(sub, ast.Assign):
                for target in sub.targets:
                    if isinstance(target, ast.Name):
                        assigned.add(target.id)
            elif isinstance(sub, ast.AugAssign) and isinstance(
                    sub.target, ast.Name):
                assigned.add(sub.target.id)
            elif isinstance(sub, ast.For) and isinstance(
                    sub.target, ast.Name):
                assigned.add(sub.target.id)
        return {
            sub.id for sub in ast.walk(test)
            if isinstance(sub, ast.Name)
            and isinstance(sub.ctx, ast.Load)
            and sub.id in assigned
            and sub.id not in params
        }

    def _wrap_recursive_call(self, call: ast.Call,
                             stmt: Statement) -> List[Statement]:
        """在递归调用前后保存/恢复活动的 while 条件变量。"""
        if not isinstance(call.func, ast.Name) or \
                call.func.id not in self.recursive_functions:
            return [stmt]
        names: Set[str] = set()
        for group in self.loop_guard_names:
            names |= group
        if not names:
            return [stmt]
        ordered = sorted(names)
        stack = self._hidden_list('guard')
        result = [self._stack_push(stack, self._var_expr(name))
                  for name in ordered]
        result.append(stmt)
        for name in reversed(ordered):
            result.extend(self._stack_pop(stack, name))
        return result

    def _compile_for(self, node: ast.For) -> List[Statement]:
        if node.orelse:
            raise ScPythonError("不支持 for...else",
                                path=self.module.path, line=node.lineno)
        if not isinstance(node.target, ast.Name):
            raise ScPythonError(
                "for 循环变量必须是单个名字", path=self.module.path,
                line=node.lineno)
        target = node.target.id
        if target != '_':
            self._check_not_param(target, node.lineno)
            if target in self.module.declared_lists or \
                    self._is_list_name(target):
                raise ScPythonError(
                    f"for 循环变量 {target} 是列表，不能作为循环变量",
                    path=self.module.path, line=node.lineno)

        if isinstance(node.iter, ast.Call) and isinstance(
                node.iter.func, ast.Name) and \
                node.iter.func.id in ('range', 'xrange'):
            return self._compile_for_range(node, target)
        if isinstance(node.iter, ast.Name):
            return self._compile_for_list(node, target, node.iter.id)
        raise ScPythonError(
            "for 只能遍历 range(...) 或列表变量",
            path=self.module.path, line=node.lineno)

    @staticmethod
    def _name_used(body: List[ast.stmt], name: str) -> bool:
        return any(
            isinstance(sub, ast.Name) and sub.id == name
            for stmt in body for sub in ast.walk(stmt))

    def _compile_for_range(self, node: ast.For,
                           target: str) -> List[Statement]:
        call = node.iter
        args = list(call.args)
        if call.keywords:
            raise ScPythonError("range 不支持关键字参数",
                                path=self.module.path, line=node.lineno)
        if len(args) == 1:
            start_node, stop_node, step = ast.Constant(0), args[0], 1
        elif len(args) == 2:
            start_node, stop_node, step = args[0], args[1], 1
        elif len(args) == 3:
            start_node, stop_node = args[0], args[1]
            step_value = _constant(args[2], self.module.path, 'range 步长')
            if not isinstance(step_value, (int, float)) or step_value == 0:
                raise ScPythonError(
                    "range 步长必须是非零常量数字",
                    path=self.module.path, line=node.lineno)
            step = step_value
        else:
            raise ScPythonError("range 参数数量应为 1-3",
                                path=self.module.path, line=node.lineno)

        # 循环变量未使用且无 break/continue 时，直接还原成 Scratch 的
        # “重复 N 次”，避免被拆成计数器 + 重复执行直到（步骤数会变多）。
        target_used = target != '_' and self._name_used(node.body, target)
        if step == 1 and isinstance(start_node, ast.Constant) \
                and start_node.value == 0 \
                and not _contains_break_continue(node.body) \
                and not target_used:
            stmt = Statement(BlockType.REPEAT)
            stmt.value = self._expr(stop_node)
            stmt.body = self._compile_sequence(node.body)
            return [stmt]

        counter = self._hidden('i')
        limit = self._hidden('stop')
        has_flags = _contains_break_continue(node.body)
        break_var = continue_var = ''
        if has_flags:
            break_var = self._hidden('break')
            continue_var = self._hidden('continue')
            loop = LoopContext(break_var, continue_var)
        else:
            loop = None

        prefix: List[Statement] = []
        # 递归函数里的循环控制变量是角色级变量，递归重入会覆盖外层状态，
        # 因此进入循环时把旧值压栈、退出时弹回（调用是严格 LIFO）。
        state_stack = self._hidden_list('loop') \
            if self._loop_needs_stack() else None
        if state_stack is not None:
            prefix.append(self._stack_push(
                state_stack, self._var_expr(counter)))
            prefix.append(self._stack_push(
                state_stack, self._var_expr(limit)))
            if has_flags:
                prefix.append(self._stack_push(
                    state_stack, self._var_expr(break_var)))
                prefix.append(self._stack_push(
                    state_stack, self._var_expr(continue_var)))
        prefix.append(self._set_var(counter, self._expr(start_node)))
        prefix.append(self._set_var(limit, self._expr(stop_node)))
        if has_flags:
            prefix.append(self._set_var(break_var, make_number(0)))
            prefix.append(self._set_var(continue_var, make_number(0)))

        body: List[Statement] = []
        if loop is not None:
            body.append(self._set_var(continue_var, make_number(0)))
        if target_used:
            body.append(self._set_var(target, self._var_expr(counter)))
        if loop is not None:
            self.loop_stack.append(loop)
        try:
            body.extend(self._compile_sequence(node.body))
        finally:
            if loop is not None:
                self.loop_stack.pop()
        body.append(self._change_var(counter, make_number(step)))

        comparison = self._ge if step > 0 else self._le
        termination = comparison(self._var_expr(counter), self._var_expr(limit))
        if break_var:
            termination = self._or(self._eq_one(break_var), termination)
        stmt = Statement(BlockType.REPEAT_UNTIL)
        stmt.condition = termination
        stmt.body = body
        result = prefix + [stmt]
        if state_stack is not None:
            if break_var:
                result.extend(self._stack_pop(state_stack, continue_var))
                result.extend(self._stack_pop(state_stack, break_var))
            result.extend(self._stack_pop(state_stack, limit))
            result.extend(self._stack_pop(state_stack, counter))
        elif break_var:
            # 递归重入时清掉内层遗留的旗标，避免外层提前退出
            result.append(self._set_var(break_var, make_number(0)))
            result.append(self._set_var(continue_var, make_number(0)))
        return result

    def _compile_for_list(self, node: ast.For, target: str,
                          list_name: str) -> List[Statement]:
        list_name, list_id = self.ensure_list(list_name)
        index = self._hidden('idx')
        has_flags = _contains_break_continue(node.body)
        break_var = continue_var = ''
        if has_flags:
            break_var = self._hidden('break')
            continue_var = self._hidden('continue')
            loop = LoopContext(break_var, continue_var)
        else:
            loop = None

        prefix: List[Statement] = []
        state_stack = self._hidden_list('loop') \
            if self._loop_needs_stack() else None
        if state_stack is not None:
            prefix.append(self._stack_push(
                state_stack, self._var_expr(index)))
            if has_flags:
                prefix.append(self._stack_push(
                    state_stack, self._var_expr(break_var)))
                prefix.append(self._stack_push(
                    state_stack, self._var_expr(continue_var)))
        prefix.append(self._set_var(index, make_number(1)))
        if has_flags:
            prefix.append(self._set_var(break_var, make_number(0)))
            prefix.append(self._set_var(continue_var, make_number(0)))

        body: List[Statement] = []
        if loop is not None:
            body.append(self._set_var(continue_var, make_number(0)))
        if target != '_' and self._name_used(node.body, target):
            body.append(self._set_var(
                target, self._list_expr(ExprType.ITEM_OF_LIST, list_name,
                                        list_id, self._var_expr(index))))
        if loop is not None:
            self.loop_stack.append(loop)
        try:
            body.extend(self._compile_sequence(node.body))
        finally:
            if loop is not None:
                self.loop_stack.pop()
        body.append(self._change_var(index, make_number(1)))

        length = self._list_expr(ExprType.LENGTH_OF_LIST, list_name, list_id)
        termination = self._gt(self._var_expr(index), length)
        if break_var:
            termination = self._or(self._eq_one(break_var), termination)
        stmt = Statement(BlockType.REPEAT_UNTIL)
        stmt.condition = termination
        stmt.body = body
        result = prefix + [stmt]
        if state_stack is not None:
            if break_var:
                result.extend(self._stack_pop(state_stack, continue_var))
                result.extend(self._stack_pop(state_stack, break_var))
            result.extend(self._stack_pop(state_stack, index))
        elif break_var:
            # 递归重入时清掉内层遗留的旗标，避免外层提前退出
            result.append(self._set_var(break_var, make_number(0)))
            result.append(self._set_var(continue_var, make_number(0)))
        return result

    def _compile_break(self, node: ast.Break) -> Statement:
        if not self.loop_stack:
            raise ScPythonError("break 只能出现在循环内",
                                path=self.module.path, line=node.lineno)
        loop = self.loop_stack[-1]
        return self._set_var(loop.break_var, make_number(1))

    def _compile_continue(self, node: ast.Continue) -> Statement:
        if not self.loop_stack:
            raise ScPythonError("continue 只能出现在循环内",
                                path=self.module.path, line=node.lineno)
        loop = self.loop_stack[-1]
        return self._set_var(loop.continue_var, make_number(1))

    def _compile_return(self, node: ast.Return) -> Statement:
        if self.current_function is None:
            raise ScPythonError("return 只能出现在自定义积木内",
                                path=self.module.path, line=node.lineno)
        stmt = Statement(BlockType.PROCEDURE_RETURN)
        if node.value is not None:
            stmt.value = self._expr(node.value)
        # procedures_return 是 TurboWarp VM 的内建积木：工程里出现 return 块
        # 或带 return 的调用，编辑器就会自动开启 Custom Reporters。
        # 不要把 procedures_enable_return 写进 project.extensions —— 它只是
        # 编辑器扩展库里的伪扩展 ID，不是真实的 VM 扩展，声明它没有作用。
        return stmt

    def _compile_assign(self, node: ast.Assign) -> Statement:
        if len(node.targets) != 1:
            raise ScPythonError("不支持链式赋值",
                                path=self.module.path, line=node.lineno)
        target = node.targets[0]
        if isinstance(target, ast.Name):
            if self._is_list_name(target.id):
                raise ScPythonError(
                    "列表不能整体赋值；请使用 append/insert/clear 或下标",
                    path=self.module.path, line=node.lineno)
            self._check_not_param(target.id, node.lineno)
            value_node = node.value
            if isinstance(value_node, ast.Call) and isinstance(
                    value_node.func, ast.Name):
                if value_node.func.id == '__list__':
                    raise ScPythonError(
                        "list 声明只能出现在 init 块或文件顶层",
                        path=self.module.path, line=node.lineno)
                if value_node.func.id == '__var__':
                    if len(value_node.args) != 1:
                        raise ScPythonError(
                            "var 声明需要一个初始值",
                            path=self.module.path, line=node.lineno)
                    value_node = value_node.args[0]
            return self._set_var(target.id, self._expr(value_node))
        if isinstance(target, ast.Subscript):
            list_name = self._list_name(target.value, node.lineno)
            index = self._expr(target.slice)
            value = self._expr(node.value)
            list_name, list_id = self.ensure_list(list_name)
            stmt = Statement(BlockType.REPLACE_IN_LIST)
            stmt.extra.update({'name': list_name, 'id': list_id,
                               'item': value})
            stmt.value = index
            return stmt
        raise ScPythonError("赋值目标只能是变量名或列表下标",
                            path=self.module.path, line=node.lineno)

    def _compile_aug_assign(self, node: ast.AugAssign) -> Statement:
        operator = {
            ast.Add: '+', ast.Sub: '-', ast.Mult: '*',
            ast.Div: '/', ast.Mod: '%',
        }.get(type(node.op))
        if operator is None:
            raise ScPythonError(
                "只支持 += -= *= /= %= 增量赋值",
                path=self.module.path, line=node.lineno)
        value = self._expr(node.value)
        if isinstance(node.target, ast.Name):
            self._check_not_param(node.target.id, node.lineno)
            if operator == '+':
                return self._change_var(node.target.id, value)
            current = self._var_expr(node.target.id)
            return self._set_var(
                node.target.id, _binary(operator, current, value))
        if isinstance(node.target, ast.Subscript):
            list_name = self._list_name(node.target.value, node.lineno)
            list_name, list_id = self.ensure_list(list_name)
            index = self._expr(node.target.slice)
            current = self._list_expr(
                ExprType.ITEM_OF_LIST, list_name, list_id, index)
            stmt = Statement(BlockType.REPLACE_IN_LIST)
            stmt.extra.update({
                'name': list_name, 'id': list_id,
                'item': _binary(operator, current, value)})
            stmt.value = index
            return stmt
        raise ScPythonError("增量赋值目标只能是变量或列表下标",
                            path=self.module.path, line=node.lineno)

    def _compile_delete(self, node: ast.Delete) -> Statement:
        if len(node.targets) != 1 or not isinstance(
                node.targets[0], ast.Subscript):
            raise ScPythonError("只支持 del 列表[下标]",
                                path=self.module.path, line=node.lineno)
        target = node.targets[0]
        list_name = self._list_name(target.value, node.lineno)
        list_name, list_id = self.ensure_list(list_name)
        if isinstance(target.slice, ast.Slice):
            if target.slice.lower is not None or target.slice.upper is not None:
                raise ScPythonError("只支持 del 列表[:] 清空",
                                    path=self.module.path, line=node.lineno)
            stmt = Statement(BlockType.DELETE_ALL_FROM_LIST)
            stmt.extra.update({'name': list_name, 'id': list_id})
            return stmt
        stmt = Statement(BlockType.DELETE_FROM_LIST)
        stmt.extra.update({'name': list_name, 'id': list_id})
        stmt.value = self._expr(target.slice)
        return stmt

    def _set_var(self, name: str, value: Expr) -> Statement:
        name, var_id = self.ensure_var(name)
        stmt = Statement(BlockType.SET_VARIABLE)
        stmt.extra.update({'name': name, 'id': var_id})
        stmt.value = value
        return stmt

    def _change_var(self, name: str, value: Expr) -> Statement:
        name, var_id = self.ensure_var(name)
        stmt = Statement(BlockType.CHANGE_VARIABLE)
        stmt.extra.update({'name': name, 'id': var_id})
        stmt.value = value
        return stmt

    def _var_expr(self, name: str) -> Expr:
        name, var_id = self.ensure_var(name)
        expr = make_variable(name)
        expr.extra['id'] = var_id
        expr.extra['attr'] = sanitize_name(name, 'var')
        return expr

    def _list_expr(self, kind: ExprType, name: str, list_id: str,
                   left: Optional[Expr] = None) -> Expr:
        expr = Expr(kind, name=name, left=left)
        expr.extra['id'] = list_id
        return expr

    def _eq_one(self, name: str) -> Expr:
        return Expr(ExprType.EQUAL, left=self._var_expr(name),
                    right=make_number(1))

    def _guard_condition(self, loop: LoopContext) -> Expr:
        # 只有 break/continue 都未设置时才执行剩余语句
        return Expr(
            ExprType.AND,
            left=Expr(ExprType.NOT, right=self._eq_one(loop.break_var)),
            right=Expr(ExprType.NOT, right=self._eq_one(loop.continue_var)))

    @staticmethod
    def _not(expr: Expr) -> Expr:
        return Expr(ExprType.NOT, right=expr)

    def _negate(self, node: ast.AST) -> Expr:
        """对条件取反；``not x`` 再取反时直接折叠，避免双 not 膨胀"""
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self._expr(node.operand)
        return self._not(self._expr(node))

    @staticmethod
    def _or(left: Expr, right: Expr) -> Expr:
        return Expr(ExprType.OR, left=left, right=right)

    @staticmethod
    def _gt(left: Expr, right: Expr) -> Expr:
        return Expr(ExprType.GREATER_THAN, left=left, right=right)

    @staticmethod
    def _ge(left: Expr, right: Expr) -> Expr:
        return Expr(ExprType.NOT, right=Expr(
            ExprType.LESS_THAN, left=left, right=right))

    @staticmethod
    def _le(left: Expr, right: Expr) -> Expr:
        return Expr(ExprType.NOT, right=Expr(
            ExprType.GREATER_THAN, left=left, right=right))

    def _check_not_param(self, name: str, lineno: int) -> None:
        if self.param_stack and name in self.param_stack[-1]:
            raise ScPythonError(
                f"不能给自制积木参数 {name} 赋值；先赋给普通变量",
                path=self.module.path, line=lineno)

    def _list_name(self, node: ast.AST, lineno: int) -> str:
        if isinstance(node, ast.Name):
            name = node.id
            if self._is_list_name(name):
                return name
            if name in self.local_vars or name in self.module.declared_vars:
                raise ScPythonError(
                    f"{name} 是变量，不是列表", path=self.module.path,
                    line=lineno)
            return name
        raise ScPythonError("列表下标必须是变量名",
                            path=self.module.path, line=lineno)

    def _const_arg(self, args: List[ast.AST], index: int,
                   what: str) -> Any:
        if index >= len(args):
            raise ScPythonError(f"{what} 缺少参数",
                                path=self.module.path)
        return _constant(args[index], self.module.path, what)

    def _const_node(self, node: ast.AST) -> Any:
        return _constant(node, self.module.path, '扩展字段')

    def _compile_call_statement(self, call: ast.Call
                                ) -> Optional[Statement]:
        if isinstance(call.func, ast.Attribute) \
                and isinstance(call.func.value, ast.Name) \
                and call.func.value.id == 'debug':
            return self._compile_debug_statement(call.func.attr, call)
        if isinstance(call.func, ast.Name):
            name = call.func.id
            if name == 'ext':
                return self._generic_extension_statement(call)
            builtin = self._builtin_statement(name, call)
            if builtin is not None:
                return builtin
            function = self.module.functions.get(name)
            if function is not None:
                return self._procedure_call_statement(function, call)
            if name in _LIST_STATEMENT_FUNCTIONS:
                return self._list_statement(name, call)
            raise ScPythonError(
                f"未知函数 {name}；宏/自定义积木需要先定义",
                path=self.module.path, line=call.lineno)
        if isinstance(call.func, ast.Attribute):
            value = call.func.value
            if isinstance(value, ast.Name):
                if call.func.attr in _LIST_METHODS:
                    return self._list_method_statement(
                        value.id, call.func.attr, call)
                spec = self.compiler.extensions.resolve(
                    value.id, call.func.attr)
                if spec is not None:
                    return self._extension_statement(spec, call)
            raise ScPythonError(
                f"不支持的方法调用 {ast.unparse(call.func)}",
                path=self.module.path, line=call.lineno)
        raise ScPythonError("不支持的调用形式",
                            path=self.module.path, line=call.lineno)

    def _debug_target(self, node: ast.AST, action: str) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return node.id
        raise ScPythonError(
            f"debug.{action} 的目标必须是变量名或字符串字面量",
            path=self.module.path, line=getattr(node, 'lineno', None))

    def _debug_default(self, name: str, action: str,
                       lineno: int) -> Any:
        """查找变量/列表在 init 中声明的默认值"""
        if name in self.module.variables:
            return self.module.variables[name]
        if name in self.module.lists:
            return list(self.module.lists[name])
        if not self.module.is_stage and name in self.compiler.stage_vars:
            return self.compiler.stage_vars[name]
        if not self.module.is_stage and name in self.compiler.stage_lists:
            return list(self.compiler.stage_lists[name])
        if name in self.local_vars:
            return self.local_vars[name]
        if name in self.local_lists:
            return list(self.local_lists[name])
        raise ScPythonError(
            f"debug.{action}: 找不到 {name} 的默认值；"
            "请先在 init 中用 var/list 声明",
            path=self.module.path, line=lineno)

    def _reset_statements(self, name: str, lineno: int) -> List[Statement]:
        if self._is_list_name(name):
            default = self._debug_default(name, 'reset', lineno)
            name, list_id = self.ensure_list(name)
            clear = Statement(BlockType.DELETE_ALL_FROM_LIST)
            clear.extra.update({'name': name, 'id': list_id})
            result = [clear]
            for item in default:
                add = Statement(BlockType.ADD_TO_LIST)
                add.extra.update({'name': name, 'id': list_id})
                add.value = _literal_expr(item)
                result.append(add)
            return result
        default = self._debug_default(name, 'reset', lineno)
        if isinstance(default, list):
            raise ScPythonError(
                f"{name} 是列表，不能按变量重置",
                path=self.module.path, line=lineno)
        return [self._set_var(name, _literal_expr(default))]

    def _compile_debug_statement(self, action: str, call: ast.Call
                                 ) -> Optional[Statement]:
        if call.keywords:
            raise ScPythonError(
                "debug 指令不支持关键字参数",
                path=self.module.path, line=call.lineno)
        args = list(call.args)
        lineno = call.lineno

        if action in ('set_var', 'set_value'):
            if len(args) != 2:
                raise ScPythonError(
                    "debug.set_var(变量, 值) 需要两个参数",
                    path=self.module.path, line=lineno)
            name = self._debug_target(args[0], action)
            if self._is_list_name(name):
                raise ScPythonError(
                    f"{name} 是列表；请使用 debug.reset({name!r})",
                    path=self.module.path, line=lineno)
            return self._set_var(name, self._expr(args[1]))

        if action == 'reset':
            names = [self._debug_target(arg, action) for arg in args]
            if not names:
                names = sorted(self.module.explicit_vars
                               | self.module.explicit_lists)
            for name in names:
                self.pending_debug.extend(
                    self._reset_statements(name, lineno))
            return None

        if action in ('print', 'trace', 'watch', 'log', 'assert'):
            # 编译期调试指令：不生成 Scratch 块，只在导出时提示
            self.compiler.warnings.append(
                f"[{self.module.name}] debug.{action}: {ast.unparse(call)}")
            return None

        raise ScPythonError(
            f"未知 debug 指令: {action}；支持 set_var / reset / "
            "print / trace / watch / assert",
            path=self.module.path, line=lineno)

    def _procedure_call_statement(self, function: FunctionInfo,
                                  call: ast.Call) -> Statement:
        args = self._call_args(call)
        if len(args) > len(function.params):
            raise ScPythonError(
                f"{function.name} 最多接受 {len(function.params)} 个参数",
                path=self.module.path, line=call.lineno)
        stmt = Statement(BlockType.PROCEDURE_CALL)
        stmt.extra.update({
            'name': function.name,
            'proccode': function.proccode,
            'args': [self._expr(arg) for arg in args],
            'arg_types': [param.type for param in function.params[:len(args)]],
            'argumentids': function.argumentids[:len(args)],
            'warp': function.warp,
        })
        return stmt

    def _call_args(self, call: ast.Call) -> List[ast.AST]:
        if call.keywords:
            raise ScPythonError(
                "自定义积木/内置积木不支持关键字参数",
                path=self.module.path, line=call.lineno)
        return list(call.args)

    def _list_statement(self, name: str, call: ast.Call) -> Statement:
        args = self._call_args(call)
        list_name = self._list_arg(args, 0, name)
        list_name, list_id = self.ensure_list(list_name)
        if name == 'add_to_list':
            self._require_args(args, 2, name)
            stmt = Statement(BlockType.ADD_TO_LIST)
            stmt.value = self._expr(args[1])
        elif name in ('delete_of_list', 'delete_item'):
            self._require_args(args, 2, name)
            stmt = Statement(BlockType.DELETE_FROM_LIST)
            stmt.value = self._expr(args[1])
        elif name == 'delete_all_of_list':
            self._require_args(args, 1, name)
            stmt = Statement(BlockType.DELETE_ALL_FROM_LIST)
        elif name == 'insert_in_list':
            self._require_args(args, 3, name)
            stmt = Statement(BlockType.INSERT_IN_LIST)
            stmt.value = self._expr(args[1])
            stmt.extra['item'] = self._expr(args[2])
        elif name == 'replace_in_list':
            self._require_args(args, 3, name)
            stmt = Statement(BlockType.REPLACE_IN_LIST)
            stmt.value = self._expr(args[1])
            stmt.extra['item'] = self._expr(args[2])
        else:
            raise ScPythonError(f"未知列表函数 {name}",
                                path=self.module.path, line=call.lineno)
        stmt.extra.update({'name': list_name, 'id': list_id})
        return stmt

    def _list_method_statement(self, list_name: str, method: str,
                               call: ast.Call) -> Statement:
        if (list_name in self.local_vars
                or (list_name in self.module.declared_vars
                    and not self._is_list_name(list_name))):
            raise ScPythonError(
                f"{list_name} 是变量，不能调用列表方法",
                path=self.module.path, line=call.lineno)
        list_name, list_id = self.ensure_list(list_name)
        args = self._call_args(call)
        if method == 'append':
            self._require_args(args, 1, 'append')
            stmt = Statement(BlockType.ADD_TO_LIST)
            stmt.value = self._expr(args[0])
        elif method == 'insert':
            self._require_args(args, 2, 'insert')
            stmt = Statement(BlockType.INSERT_IN_LIST)
            stmt.value = self._expr(args[0])
            stmt.extra['item'] = self._expr(args[1])
        elif method == 'clear':
            self._require_args(args, 0, 'clear')
            stmt = Statement(BlockType.DELETE_ALL_FROM_LIST)
        else:
            raise ScPythonError(
                f"列表方法 {method} 不能作为语句；仅支持 append/insert/clear",
                path=self.module.path, line=call.lineno)
        stmt.extra.update({'name': list_name, 'id': list_id})
        return stmt

    def _generic_extension_statement(self, call: ast.Call):
        if not isinstance(call.func, ast.Name) or call.func.id != 'ext':
            return None
        args = list(call.args)
        if len(args) < 2:
            raise ScPythonError("ext 需要 namespace 和 opcode",
                                path=self.module.path, line=call.lineno)
        namespace = str(self._const_node(args[0]))
        opcode = str(self._const_node(args[1]))
        inputs, fields = self._extension_kwargs(call)
        stmt = Statement(BlockType.EXTENSION)
        stmt.extra.update({
            'namespace': namespace,
            'opcode': opcode,
            'inputs': inputs,
            'fields': fields,
        })
        self.used_extensions.add(namespace)
        return stmt

    def _extension_kwargs(self, call: ast.Call):
        """解析 ext(...) 关键字。

        - ``_fields=[...]`` 中的名字按字段写入
        - ``_inputs=[[名字, 值], ...]`` 用于 Python 关键字/非法标识符的输入槽
        - ``_field_values=[[名字, 常量], ...]`` 用于非法的字段名
        """
        markers = None
        raw_pairs = []
        special_inputs = []
        special_fields = {}
        for keyword in call.keywords:
            if keyword.arg is None:
                raise ScPythonError("ext 不支持 **kwargs",
                                    path=self.module.path, line=call.lineno)
            if keyword.arg == '_fields':
                value = self._const_node(keyword.value)
                if not isinstance(value, list) or any(
                        not isinstance(item, str) for item in value):
                    raise ScPythonError(
                        "ext 的 _fields 必须是字符串列表",
                        path=self.module.path, line=call.lineno)
                markers = list(value)
            elif keyword.arg == '_inputs':
                for name, node in self._extension_pairs(keyword.value,
                                                        '_inputs'):
                    special_inputs.append((name, self._expr(node)))
            elif keyword.arg == '_field_values':
                for name, node in self._extension_pairs(keyword.value,
                                                        '_field_values'):
                    special_fields[name] = self._const_node(node)
            else:
                raw_pairs.append((keyword.arg, keyword.value))
        field_names = set(markers or ())
        inputs = list(special_inputs)
        fields = dict(special_fields)
        for name, node in raw_pairs:
            if name in field_names:
                fields[name] = self._const_node(node)
            else:
                inputs.append((name, self._expr(node)))
        return inputs, fields

    def _extension_pairs(self, node: ast.AST, key: str):
        if not isinstance(node, ast.List):
            raise ScPythonError(
                f"ext 的 {key} 必须是 [[名字, 值], ...]",
                path=self.module.path, line=getattr(node, 'lineno', None))
        result = []
        for element in node.elts:
            if not isinstance(element, ast.List) or len(element.elts) != 2:
                raise ScPythonError(
                    f"ext 的 {key} 每项必须是 [名字, 值]",
                    path=self.module.path,
                    line=getattr(element, 'lineno', None))
            name = _constant(element.elts[0], self.module.path, key)
            if not isinstance(name, str):
                raise ScPythonError(
                    f"ext 的 {key} 名字必须是字符串",
                    path=self.module.path,
                    line=getattr(element.elts[0], 'lineno', None))
            result.append((name, element.elts[1]))
        return result

    def _extension_statement(self, spec: ExtensionBlock,
                             call: ast.Call) -> Statement:
        inputs, fields = bind_extension_args(
            spec, call.args, call.keywords, self._expr, self._const_node,
            self.module.path)
        stmt = Statement(BlockType.EXTENSION)
        stmt.extra.update({
            'namespace': spec.namespace,
            'opcode': spec.opcode,
            'inputs': inputs,
            'fields': fields,
        })
        self.used_extensions.add(spec.namespace)
        return stmt

    def _builtin_statement(self, name: str,
                           call: ast.Call) -> Optional[Statement]:
        if name in ('pen_clear', 'pen_down', 'pen_up', 'pen_stamp',
                    'set_pen_color', 'set_pen_size', 'change_pen_size',
                    'set_pen_param', 'change_pen_param',
                    'play_note', 'play_drum', 'set_tempo', 'rest',
                    'set_instrument'):
            spec = builtin_extension(name)
            if spec is None:
                return None
            namespace, opcode, slots = spec
            args = self._call_args(call)
            if len(args) != len(slots):
                raise ScPythonError(
                    f"{name} 需要 {len(slots)} 个参数",
                    path=self.module.path, line=call.lineno)
            stmt = Statement(BlockType.EXTENSION)
            stmt.extra.update({
                'namespace': namespace,
                'opcode': opcode,
                'inputs': [(slot, self._expr(arg))
                           for slot, arg in zip(slots, args)],
                'fields': {},
            })
            self.used_extensions.add(namespace)
            return stmt

        args = self._call_args(call)
        stmt: Optional[Statement] = None
        if name == 'move':
            stmt = Statement(BlockType.MOVE_STEPS)
            stmt.value = self._arg_or(args, 0, make_number(10))
        elif name == 'turn_right':
            stmt = Statement(BlockType.TURN_RIGHT)
            stmt.value = self._arg_or(args, 0, make_number(15))
        elif name == 'turn_left':
            stmt = Statement(BlockType.TURN_LEFT)
            stmt.value = self._arg_or(args, 0, make_number(15))
        elif name == 'goto':
            self._require_args(args, 2, name)
            stmt = Statement(BlockType.GO_TO_XY)
            stmt.extra['x'] = self._expr(args[0])
            stmt.extra['y'] = self._expr(args[1])
        elif name == 'goto_random':
            stmt = Statement(BlockType.GO_TO_RANDOM)
            stmt.extra['target'] = '_random_'
        elif name == 'goto_target':
            self._require_args(args, 1, name)
            stmt = Statement(BlockType.GO_TO_RANDOM)
            stmt.extra['target'] = str(
                self._const_node(self._need(args, 0, name)))
        elif name in ('glide', 'glide_to'):
            self._require_args(args, 3, name)
            stmt = Statement(BlockType.GLIDE_SECS_TO)
            stmt.value = self._expr(args[0])
            stmt.extra['x'] = self._expr(args[1])
            stmt.extra['y'] = self._expr(args[2])
        elif name == 'glide_to_target':
            self._require_args(args, 2, name)
            stmt = Statement(BlockType.GLIDE_TO)
            stmt.value = self._expr(args[0])
            stmt.extra['target'] = str(
                self._const_node(self._need(args, 1, name)))
        elif name == 'point_in_direction':
            stmt = Statement(BlockType.POINT_IN_DIRECTION)
            stmt.value = self._arg_or(args, 0, make_number(90))
        elif name == 'point_towards':
            stmt = Statement(BlockType.POINT_TOWARDS)
            stmt.extra['target'] = str(
                self._const_node(self._need(args, 0, name)))
        elif name == 'set_rotation_style':
            stmt = Statement(BlockType.SET_ROTATION_STYLE)
            stmt.extra['style'] = str(
                self._const_node(self._need(args, 0, name)))
        elif name == 'change_x':
            stmt = Statement(BlockType.CHANGE_X)
            stmt.value = self._arg_or(args, 0, make_number(10))
        elif name == 'set_x':
            stmt = Statement(BlockType.SET_X)
            stmt.value = self._arg_or(args, 0, make_number(0))
        elif name == 'change_y':
            stmt = Statement(BlockType.CHANGE_Y)
            stmt.value = self._arg_or(args, 0, make_number(10))
        elif name == 'set_y':
            stmt = Statement(BlockType.SET_Y)
            stmt.value = self._arg_or(args, 0, make_number(0))
        elif name == 'if_on_edge_bounce':
            stmt = Statement(BlockType.IF_ON_EDGE_BOUNCE)
        elif name == 'say':
            stmt = Statement(BlockType.SAY)
            stmt.value = self._arg_or(args, 0, make_string(''))
        elif name == 'say_for':
            self._require_args(args, 2, name)
            stmt = Statement(BlockType.SAY_FOR_SECS)
            stmt.extra['message'] = self._expr(args[0])
            stmt.value = self._expr(args[1])
        elif name == 'think':
            stmt = Statement(BlockType.THINK)
            stmt.value = self._arg_or(args, 0, make_string(''))
        elif name == 'think_for':
            self._require_args(args, 2, name)
            stmt = Statement(BlockType.THINK_FOR_SECS)
            stmt.extra['message'] = self._expr(args[0])
            stmt.value = self._expr(args[1])
        elif name == 'show':
            stmt = Statement(BlockType.SHOW)
        elif name == 'hide':
            stmt = Statement(BlockType.HIDE)
        elif name == 'switch_costume':
            stmt = Statement(BlockType.SWITCH_COSTUME)
            stmt.value = self._arg_or(args, 0, make_string('costume1'))
        elif name == 'next_costume':
            stmt = Statement(BlockType.NEXT_COSTUME)
        elif name == 'switch_backdrop':
            stmt = Statement(BlockType.SWITCH_BACKDROP)
            stmt.value = self._arg_or(args, 0, make_string('backdrop1'))
        elif name == 'next_backdrop':
            stmt = Statement(BlockType.NEXT_BACKDROP)
        elif name == 'set_size':
            stmt = Statement(BlockType.SET_SIZE)
            stmt.value = self._arg_or(args, 0, make_number(100))
        elif name == 'change_size':
            stmt = Statement(BlockType.CHANGE_SIZE)
            stmt.value = self._arg_or(args, 0, make_number(10))
        elif name in ('set_effect', 'change_effect'):
            self._require_args(args, 2, name)
            stmt = Statement(
                BlockType.SET_EFFECT if name == 'set_effect'
                else BlockType.CHANGE_EFFECT)
            stmt.extra['effect'] = str(self._const_node(args[0]))
            stmt.value = self._expr(args[1])
        elif name == 'clear_effects':
            stmt = Statement(BlockType.CLEAR_EFFECTS)
        elif name in ('go_to_front', 'go_to_back'):
            stmt = Statement(
                BlockType.GO_TO_FRONT if name == 'go_to_front'
                else BlockType.GO_TO_BACK)
            stmt.extra['where'] = 'front' if name == 'go_to_front' else 'back'
        elif name in ('go_forward', 'go_backward'):
            stmt = Statement(
                BlockType.GO_FORWARD_LAYERS if name == 'go_forward'
                else BlockType.GO_BACKWARD_LAYERS)
            stmt.extra['direction'] = (
                'forward' if name == 'go_forward' else 'backward')
            stmt.value = self._arg_or(args, 0, make_number(1))
        elif name == 'play_sound':
            stmt = Statement(BlockType.PLAY_SOUND)
            stmt.value = self._arg_or(args, 0, make_string('sound1'))
        elif name == 'play_sound_until_done':
            stmt = Statement(BlockType.PLAY_SOUND_UNTIL_DONE)
            stmt.value = self._arg_or(args, 0, make_string('sound1'))
        elif name == 'stop_all_sounds':
            stmt = Statement(BlockType.STOP_ALL_SOUNDS)
        elif name == 'set_volume':
            stmt = Statement(BlockType.SET_VOLUME)
            stmt.value = self._arg_or(args, 0, make_number(100))
        elif name == 'change_volume':
            stmt = Statement(BlockType.CHANGE_VOLUME)
            stmt.value = self._arg_or(args, 0, make_number(10))
        elif name == 'wait':
            stmt = Statement(BlockType.WAIT)
            stmt.value = self._arg_or(args, 0, make_number(1))
        elif name == 'wait_until':
            stmt = Statement(BlockType.WAIT_UNTIL)
            stmt.condition = self._arg_or(args, 0, make_boolean(True))
        elif name in ('broadcast', 'broadcast_and_wait'):
            value = self._expr(self._need(args, 0, name))
            stmt = Statement(
                BlockType.BROADCAST if name == 'broadcast'
                else BlockType.BROADCAST_AND_WAIT)
            stmt.value = value
            if value.type == ExprType.STRING:
                message = str(value.value)
                if message not in self.sprite.broadcasts:
                    self.sprite.broadcasts.append(message)
        elif name == 'create_clone':
            stmt = Statement(BlockType.CREATE_CLONE_OF)
            target = '_myself_'
            if args:
                target = str(self._const_node(args[0]))
            stmt.value = make_string(target)
        elif name == 'delete_this_clone':
            stmt = Statement(BlockType.DELETE_THIS_CLONE)
        elif name == 'stop_all':
            stmt = Statement(BlockType.STOP)
            stmt.extra['option'] = 'all'
        elif name == 'stop_this_script':
            stmt = Statement(BlockType.STOP)
            stmt.extra['option'] = 'this script'
        elif name == 'stop_other_scripts':
            stmt = Statement(BlockType.STOP)
            stmt.extra['option'] = 'other scripts in sprite'
        elif name == 'reset_timer':
            stmt = Statement(BlockType.RESET_TIMER)
        elif name in ('ask_and_wait', 'ask'):
            stmt = Statement(BlockType.ASK_AND_WAIT)
            stmt.value = self._arg_or(args, 0, make_string(''))
        elif name == 'set_drag_mode':
            stmt = Statement(BlockType.SET_DRAG_MODE)
            stmt.extra['mode'] = str(
                self._const_node(self._need(args, 0, name)))
        elif name == 'show_variable':
            var_name = str(self._const_node(self._need(args, 0, name)))
            _, var_id = self.ensure_var(var_name)
            stmt = Statement(BlockType.SHOW_VARIABLE)
            stmt.extra.update({'name': var_name, 'id': var_id})
        elif name == 'hide_variable':
            var_name = str(self._const_node(self._need(args, 0, name)))
            _, var_id = self.ensure_var(var_name)
            stmt = Statement(BlockType.HIDE_VARIABLE)
            stmt.extra.update({'name': var_name, 'id': var_id})
        elif name == 'show_list':
            list_name = str(self._const_node(self._need(args, 0, name)))
            _, list_id = self.ensure_list(list_name)
            stmt = Statement(BlockType.SHOW_LIST)
            stmt.extra.update({'name': list_name, 'id': list_id})
        elif name == 'hide_list':
            list_name = str(self._const_node(self._need(args, 0, name)))
            _, list_id = self.ensure_list(list_name)
            stmt = Statement(BlockType.HIDE_LIST)
            stmt.extra.update({'name': list_name, 'id': list_id})
        elif name == 'incr_counter':
            stmt = Statement(BlockType.INCR_COUNTER)
        elif name == 'clear_counter':
            stmt = Statement(BlockType.CLEAR_COUNTER)
        return stmt

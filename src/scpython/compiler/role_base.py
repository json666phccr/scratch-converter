# -*- coding: utf-8 -*-
"""角色编译：符号表、资产、事件头与递归/循环栈保护"""

from __future__ import annotations


import ast
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from ir import (
    BlockType, Expr, ExprType, ProjectIR, SpriteIR, Statement,
    make_boolean, make_number, make_string, make_variable,
    sanitize_name,
)
from ..errors import ScPythonError, ScPythonSyntaxError
from .helpers import _number
from .model import FunctionInfo, LoopContext, ModuleInfo, Param


class RoleBaseMixin:

    def __init__(self, module: ModuleInfo, index: int, compiler):
        self.module = module
        self.index = index
        self.compiler = compiler
        self.sprite = SpriteIR(
            name=module.name, is_stage=module.is_stage)
        self.local_vars: Dict[str, Any] = {}
        self.local_lists: Dict[str, List[Any]] = {}
        self.variable_ids: Dict[str, str] = {}
        self.list_ids: Dict[str, str] = {}
        self.used_extensions: set = set()
        self.loop_stack: List[LoopContext] = []
        self.loop_guard_names: List[Set[str]] = []
        self.param_stack: List[Dict[str, Param]] = []
        self.hidden_counter = 0
        self.id_counter = 0
        self.current_function: Optional[FunctionInfo] = None
        self.recursive_functions: set = set()
        self.reporter_functions: set = set()
        self.used_macros: set = set()
        # debug.reset() 一次可能要重置多个变量/列表，这里暂存多条语句
        self.pending_debug: List[Statement] = []
        # 标识符 -> 原始 Scratch 名称（变量/列表名含非法字符时使用）
        self.var_alias: Dict[str, str] = dict(
            module.meta.get('variable_aliases') or {})
        self.list_alias: Dict[str, str] = dict(
            module.meta.get('list_aliases') or {})

    def build(self) -> SpriteIR:
        self._apply_meta()
        self._init_symbols()
        self.recursive_functions = self._find_recursive_functions()
        self.reporter_functions = self._find_reporter_functions()

        for kind, obj in self.module.source_order:
            if kind == 'def':
                self.sprite.statements.append(self._compile_function(obj))
            elif kind == 'hat':
                self.sprite.statements.append(self._compile_hat(obj))

        self._finish_symbols()
        for note in self.module.meta.get('debug_notes', []):
            self.compiler.warnings.append(f"[{self.module.name}] {note}")
        if self.module.is_stage:
            # 舞台脚本里自动创建的变量也属于全局，必须在本角色编译完成后
            # 再同步给后续角色使用
            self.compiler.stage_vars = dict(self.local_vars)
            self.compiler.stage_var_ids = dict(self.variable_ids)
            self.compiler.stage_lists = dict(self.local_lists)
            self.compiler.stage_list_ids = dict(self.list_ids)
            self.compiler.stage_var_alias = dict(self.var_alias)
            self.compiler.stage_list_alias = dict(self.list_alias)
        self.sprite.costumes = self._load_costumes()
        self.sprite.sounds = self._load_sounds()
        return self.sprite

    def _find_recursive_functions(self) -> set:
        """找出处于调用环中的自制积木（直接/间接递归）。

        环里的循环控制变量是角色级变量，递归重入会互相覆盖，
        只有对这些循环做入栈/出栈保护。
        """
        names = set(self.module.functions)
        graph: Dict[str, set] = {}
        for name, info in self.module.functions.items():
            calls = set()
            for sub in ast.walk(info.node):
                if isinstance(sub, ast.Call) and isinstance(
                        sub.func, ast.Name) and sub.func.id in names:
                    calls.add(sub.func.id)
            graph[name] = calls
        recursive: set = set()
        state: Dict[str, int] = {}
        path: List[str] = []

        def visit(node: str) -> None:
            state[node] = 1
            path.append(node)
            for nxt in graph.get(node, ()):
                if state.get(nxt) == 1:
                    recursive.update(path[path.index(nxt):])
                elif state.get(nxt, 0) == 0:
                    visit(nxt)
            path.pop()
            state[node] = 2

        for name in names:
            if state.get(name, 0) == 0:
                visit(name)
        return recursive

    def _find_reporter_functions(self) -> set:
        """找出带 ``return 值`` 的自制积木（TurboWarp 自定义 reporter）。

        这类积木的调用块在 TurboWarp 里是运算块形状，不能当堆叠块连接。
        """
        result: set = set()
        for name, info in self.module.functions.items():
            for sub in ast.walk(info.node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    result.add(name)
                    break
        return result

    def _loop_needs_stack(self) -> bool:
        return (self.current_function is not None
                and self.current_function.name in self.recursive_functions)

    def _hidden_list(self, hint: str) -> Tuple[str, str]:
        self.hidden_counter += 1
        return self.ensure_list(f"__scpy_{hint}_{self.hidden_counter}")

    def _stack_push(self, list_info: Tuple[str, str],
                    value: Expr) -> Statement:
        name, list_id = list_info
        stmt = Statement(BlockType.ADD_TO_LIST)
        stmt.extra.update({'name': name, 'id': list_id})
        stmt.value = value
        return stmt

    def _stack_pop(self, list_info: Tuple[str, str],
                   target: str) -> List[Statement]:
        name, list_id = list_info
        length = self._list_expr(
            ExprType.LENGTH_OF_LIST, name, list_id)
        assign = self._set_var(target, self._list_expr(
            ExprType.ITEM_OF_LIST, name, list_id, length))
        delete = Statement(BlockType.DELETE_FROM_LIST)
        delete.extra.update({'name': name, 'id': list_id})
        delete.value = length
        return [assign, delete]

    def _apply_meta(self) -> None:
        meta = self.module.meta
        self.sprite.name = self.module.name
        self.sprite.x = _number(meta.get('x', 0))
        self.sprite.y = _number(meta.get('y', 0))
        self.sprite.direction = _number(meta.get('direction', 90))
        self.sprite.visible = bool(meta.get('visible', True))
        self.sprite.size = _number(meta.get('size', 100))
        self.sprite.draggable = bool(meta.get('draggable', False))
        style = str(meta.get('rotation_style', 'all around'))
        if style not in ('all around', 'left-right', "don't rotate"):
            raise ScPythonError(
                "rotation_style 只能是 'all around' / 'left-right' / "
                "\"don't rotate\"", path=self.module.path)
        self.sprite.rotation_style = style
        self.sprite.current_costume = int(
            meta.get('current_costume', 0) or 0)
        self.sprite.layer_order = int(meta.get('layer_order', 1) or 1)
        if self.module.is_stage:
            self.sprite.is_stage = True

    def _init_symbols(self) -> None:
        if self.module.is_stage:
            # 舞台上显式声明和脚本中出现的变量/列表都属于全局
            var_names = set(self.module.declared_vars)
            list_names = set(self.module.declared_lists)
        else:
            # 角色只把显式声明视为本地；脚本里推断出的名字可能引用全局
            var_names = set(self.module.explicit_vars)
            list_names = set(self.module.explicit_lists)
        self.local_vars = {
            self.var_alias.get(name, name): self.module.variables.get(name, 0)
            for name in var_names
        }
        self.local_lists = {
            self.list_alias.get(name, name): list(self.module.lists.get(name, []))
            for name in list_names
        }
        for name in self.local_vars:
            self.variable_ids[name] = self._new_id('var')
        for name in self.local_lists:
            self.list_ids[name] = self._new_id('list')

    def _finish_symbols(self) -> None:
        self.sprite.variables = dict(self.local_vars)
        self.sprite.lists = {name: list(items)
                             for name, items in self.local_lists.items()}
        self.sprite.variable_ids = dict(self.variable_ids)
        self.sprite.list_ids = dict(self.list_ids)
        self.sprite.variable_attrs = {
            name: sanitize_name(name, 'var') for name in self.local_vars}
        self.sprite.list_attrs = {
            name: sanitize_name(name, 'lst') for name in self.local_lists}
        if not self.module.is_stage:
            self.sprite.global_variable_names = {
                name for name in self.compiler.stage_vars
                if name not in self.local_vars}
            self.sprite.global_list_names = {
                name for name in self.compiler.stage_lists
                if name not in self.local_lists}

    def _new_id(self, prefix: str) -> str:
        self.id_counter += 1
        if self.module.is_stage:
            return f"{prefix}_g_{self.id_counter}"
        return f"{prefix}_s{self.index}_{self.id_counter}"

    def _is_list_name(self, name: str) -> bool:
        raw = name
        name = self.list_alias.get(raw, raw)
        return (name in self.local_lists
                or raw in self.module.declared_lists
                or name in self.compiler.stage_lists)

    def ensure_var(self, name: str) -> Tuple[str, str]:
        """返回 (存储名, ID)；无法解析时创建本地变量（舞台则全局）"""
        raw = name
        name = self.var_alias.get(raw, raw)
        if not self.module.is_stage and raw not in self.var_alias:
            mapped = self.compiler.stage_var_alias.get(raw)
            if mapped:
                name = mapped
        if name in self.local_vars:
            if name not in self.variable_ids:
                self.variable_ids[name] = self._new_id('var')
            return name, self.variable_ids[name]
        if self._is_list_name(raw):
            raise ScPythonError(
                f"{name} 是列表，不能当变量使用", path=self.module.path)
        if not self.module.is_stage and name in self.compiler.stage_vars:
            return name, self.compiler.stage_var_ids[name]
        self.local_vars[name] = 0
        self.variable_ids[name] = self._new_id('var')
        return name, self.variable_ids[name]

    def ensure_list(self, name: str) -> Tuple[str, str]:
        raw = name
        name = self.list_alias.get(raw, raw)
        if not self.module.is_stage and raw not in self.list_alias:
            mapped = self.compiler.stage_list_alias.get(raw)
            if mapped:
                name = mapped
        if name in self.local_lists:
            if name not in self.list_ids:
                self.list_ids[name] = self._new_id('list')
            return name, self.list_ids[name]
        if raw in self.local_vars or (
                raw in self.module.declared_vars
                and raw not in self.module.declared_lists):
            raise ScPythonError(
                f"{name} 是变量，不是列表", path=self.module.path)
        if not self.module.is_stage and name in self.compiler.stage_lists:
            return name, self.compiler.stage_list_ids[name]
        self.local_lists[name] = []
        self.list_ids[name] = self._new_id('list')
        return name, self.list_ids[name]

    def _hidden(self, hint: str) -> str:
        self.hidden_counter += 1
        name = f"__scpy_{hint}_{self.hidden_counter}"
        self.ensure_var(name)
        return name

    def _load_costumes(self) -> List[dict]:
        costumes = []
        names = set()
        explicit = self._explicit_asset_names('costume_names',
                                              len(self.module.costumes))
        for index, reference in enumerate(self.module.costumes):
            costume = self.compiler.asset_library.costume(
                reference, self.module.path,
                name=explicit[index] if explicit else None)
            if explicit:
                # 导入工程需要原样保留造型名（脚本按名字切换造型）
                costumes.append(costume)
                continue
            base = costume['name']
            name = base
            suffix = 2
            while name in names:
                name = f"{base}_{suffix}"
                suffix += 1
            names.add(name)
            costume['name'] = name
            costumes.append(costume)
        return costumes

    def _load_sounds(self) -> List[dict]:
        sounds = []
        names = set()
        explicit = self._explicit_asset_names('sound_names',
                                              len(self.module.sounds))
        for index, reference in enumerate(self.module.sounds):
            sound = self.compiler.asset_library.sound(
                reference, self.module.path,
                name=explicit[index] if explicit else None)
            if explicit:
                sounds.append(sound)
                continue
            base = sound['name']
            name = base
            suffix = 2
            while name in names:
                name = f"{base}_{suffix}"
                suffix += 1
            names.add(name)
            sound['name'] = name
            sounds.append(sound)
        return sounds

    def _explicit_asset_names(self, key: str,
                              count: int) -> Optional[List[str]]:
        names = self.module.meta.get(key)
        if not names:
            return None
        if len(names) != count:
            raise ScPythonError(
                f"{key} 有 {len(names)} 项，但共有 {count} 个资源",
                path=self.module.path)
        return [str(name) for name in names]

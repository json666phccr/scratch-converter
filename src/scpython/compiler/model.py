# -*- coding: utf-8 -*-
"""编译期数据结构：参数、函数信息、模块信息、循环上下文"""

from __future__ import annotations


import ast
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from ir import (
    BlockType, Expr, ExprType, ProjectIR, SpriteIR, Statement,
    make_boolean, make_number, make_string, make_variable,
    sanitize_name,
)


@dataclass
class Param:
    name: str
    type: str = 's'
    default: Any = ''
    has_default: bool = False


@dataclass
class FunctionInfo:
    name: str
    node: ast.FunctionDef
    params: List[Param]
    proccode: str
    warp: bool = False
    path: str = ''
    is_macro: bool = False

    @property
    def argumentids(self) -> List[str]:
        used = set()
        result = []
        for index, param in enumerate(self.params):
            base = f"arg_{sanitize_name(param.name, 'arg')}"
            candidate = base
            suffix = 2
            while candidate in used:
                candidate = f"{base}_{suffix}"
                suffix += 1
            used.add(candidate)
            result.append(candidate)
        return result

    @property
    def argumentdefaults(self) -> List[Any]:
        return [param.default for param in self.params]


@dataclass
class ModuleInfo:
    path: str
    rel_path: str
    name: str
    is_stage: bool
    tree: ast.Module
    variables: Dict[str, Any] = field(default_factory=dict)
    lists: Dict[str, List[Any]] = field(default_factory=dict)
    declared_vars: set = field(default_factory=set)
    declared_lists: set = field(default_factory=set)
    explicit_vars: set = field(default_factory=set)
    explicit_lists: set = field(default_factory=set)
    costumes: List[str] = field(default_factory=list)
    sounds: List[str] = field(default_factory=list)
    extensions: List[str] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)
    functions: Dict[str, FunctionInfo] = field(default_factory=dict)
    scripts: List[ast.With] = field(default_factory=list)
    source_order: List[Tuple[str, Any]] = field(default_factory=list)


@dataclass
class LoopContext:
    break_var: str
    continue_var: str
    guarded: bool = True

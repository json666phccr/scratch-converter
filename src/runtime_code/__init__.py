# -*- coding: utf-8 -*-
"""生成脚本使用的运行时模板。

拆分成多个模块，避免 python_generator.py 单文件过大；
这些都只是字符串模板，生成时原样写入输出脚本。

同时从模板静态推导生成代码的命名约束（SPRITE_METHOD_NAMES /
SPRITE_INSTANCE_ATTRS / safe_procedure_method）：变量属性、自制积木
方法名都必须避开这些名字，否则实例属性会遮蔽运行时方法（如
``self.链接测试 = 1`` 覆盖 ``def 链接测试`` 后调用报
'int' object is not callable）。
"""

import ast
from typing import List, Set

from .helpers import HELPERS as RUNTIME_HELPERS
from .extensions import EXTENSIONS as RUNTIME_EXTENSIONS
from .ext_assembly import (
    assemble_extensions,
    extension_registrations_source,
)
from .runtime_class import RUNTIME_CLASS
from .sprite_base import SPRITE_BASE

# 事件处理方法名前缀（python_generator._event_info 生成），
# 以及不带这些前缀的扩展帽子方法名
EVENT_METHOD_PREFIXES = ('when_', 'while_', 'every_')
EVENT_METHOD_NAMES = {
    'before_project_saves', 'after_project_saves',
}


def _sprite_surface_names() -> tuple:
    """从 SPRITE_BASE 模板推导 (方法名, 实例属性名) 集合"""
    methods: Set[str] = set()
    instance_attrs: Set[str] = set()
    try:
        tree = ast.parse(SPRITE_BASE)
    except SyntaxError:  # pragma: no cover - 模板本身保证可解析
        return frozenset(), frozenset()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods.add(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                targets: List = []
                if isinstance(item, ast.Assign):
                    targets = item.targets
                elif isinstance(item, ast.AnnAssign) and item.target:
                    targets = [item.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        instance_attrs.add(target.id)
        elif isinstance(node, ast.Assign):
            # 方法体内的 self.x = ... 实例属性写入
            for target in node.targets:
                if isinstance(target, ast.Attribute) \
                        and isinstance(target.value, ast.Name) \
                        and target.value.id == 'self':
                    instance_attrs.add(target.attr)
    return frozenset(methods), frozenset(instance_attrs)


SPRITE_METHOD_NAMES, SPRITE_INSTANCE_ATTRS = _sprite_surface_names()


def safe_procedure_method(base: str) -> str:
    """自制积木方法名的防御性改名。

    与运行时方法/实例属性/事件处理方法重名时加 ``proc_`` 前缀，
    避免生成的类里出现重复 def 或实例属性遮蔽方法；反向解析按
    方法名分类，``proc_`` 前缀不会被误判为事件处理方法。
    """
    if base == 'run' or base.startswith(EVENT_METHOD_PREFIXES) \
            or base in EVENT_METHOD_NAMES \
            or base in SPRITE_METHOD_NAMES \
            or base in SPRITE_INSTANCE_ATTRS:
        return 'proc_' + base
    return base


__all__ = [
    "RUNTIME_HELPERS",
    "RUNTIME_EXTENSIONS",
    "RUNTIME_CLASS",
    "SPRITE_BASE",
    "assemble_extensions",
    "extension_registrations_source",
    "SPRITE_METHOD_NAMES",
    "SPRITE_INSTANCE_ATTRS",
    "EVENT_METHOD_PREFIXES",
    "EVENT_METHOD_NAMES",
    "safe_procedure_method",
]

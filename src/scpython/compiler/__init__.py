# -*- coding: utf-8 -*-
"""ScPython -> Scratch IR 编译器。

模块划分：

- ``rules``：语法规则表与内置函数/属性映射
- ``model``：编译期数据结构
- ``helpers``：AST/IR 辅助函数
- ``analyzer``：模块分析（语法限制、顶层结构、变量/列表推断）
- ``role`` + ``role_base`` / ``role_statements`` / ``role_exprs``：
  角色编译（按职责拆分的 mixin）
- ``project``：工程编译与导出校验

对外入口保持不变：``from .compiler import ProjectCompiler`` 等。
"""

from __future__ import annotations

from .analyzer import ModuleAnalyzer, analyze_macros
from .model import FunctionInfo, LoopContext, ModuleInfo, Param
from .project import ProjectCompiler, validate_sb3_json
from .role import RoleBuilder

__all__ = [
    "Param",
    "FunctionInfo",
    "ModuleInfo",
    "LoopContext",
    "ModuleAnalyzer",
    "analyze_macros",
    "RoleBuilder",
    "ProjectCompiler",
    "validate_sb3_json",
]

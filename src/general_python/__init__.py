# -*- coding: utf-8 -*-
"""通用 Python -> Scratch IR 解析器（实验性）。

与 ``python_parser.PythonParser`` 不同：后者专门解析本转换器生成的
Scratch DSL（``ScratchSprite`` 类、``when_green_flag``、``self.move()`` 等），
准确率最高；本包尝试把**普通 Python 脚本**翻译成 Scratch 3 积木。

模块划分：

- ``parser``：解析器主体（类属性、初始化、整体流程）
- ``statements`` / ``loops`` / ``frames`` / ``functions`` / ``strings``
  / ``lists`` / ``exprs``：按职责拆分的 mixin
- ``assets``：默认造型与背景资源

对外入口保持不变：``from general_python import parse_general_project``。
"""


from .assets import default_backdrop, default_costume
from .parser import GeneralPythonParser, parse_general_project

__all__ = [
    "GeneralPythonParser",
    "parse_general_project",
    "default_costume",
    "default_backdrop",
]

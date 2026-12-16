# -*- coding: utf-8 -*-
"""ScPython 语法规则表：禁用节点、内置函数映射、属性名映射"""

from __future__ import annotations


import ast
from ir import (
    BlockType, Expr, ExprType, ProjectIR, SpriteIR, Statement,
    make_boolean, make_number, make_string, make_variable,
    sanitize_name,
)


_FORBIDDEN_NODES = (
    ast.ClassDef, ast.AsyncFunctionDef, ast.Lambda, ast.ListComp,
    ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Try, ast.Raise,
    ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Yield,
    ast.YieldFrom, ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Match,
    ast.Set, ast.Dict, ast.JoinedStr, ast.FormattedValue, ast.NamedExpr,
    ast.Starred, ast.AnnAssign,
)


_LIST_METHODS = {'append', 'insert', 'clear', 'index'}


_LIST_STATEMENT_FUNCTIONS = {
    'add_to_list', 'delete_of_list', 'delete_item', 'delete_all_of_list',
    'insert_in_list', 'replace_in_list',
}


_LIST_EXPR_FUNCTIONS = {
    'item_of', 'item_number_of', 'length_of', 'contains_item',
    'list_contents',
}


_LIST_FUNCTIONS = _LIST_STATEMENT_FUNCTIONS | _LIST_EXPR_FUNCTIONS


_META_KEYS = {
    'name', 'costumes', 'sounds', 'extensions', 'x', 'y', 'direction',
    'visible', 'size', 'rotation_style', 'draggable', 'current_costume',
}


_PROPERTY_KEYS = {
    'x', 'y', 'direction', 'visible', 'size', 'rotation_style',
    'draggable', 'current_costume', 'layer_order',
}


_MATH_FUNCTIONS = {
    'sqrt': ExprType.SQRT, 'floor': ExprType.FLOOR,
    'ceiling': ExprType.CEILING, 'sin': ExprType.SIN,
    'cos': ExprType.COS, 'tan': ExprType.TAN,
    'asin': ExprType.ASIN, 'acos': ExprType.ACOS,
    'atan': ExprType.ATAN, 'ln': ExprType.LN, 'log': ExprType.LOG,
    'exp': ExprType.EXP, 'pow10': ExprType.POW10,
}


_SENSING_FUNCTIONS = {
    'answer': ExprType.ANSWER,
    'timer': ExprType.TIMER,
    'mouse_x': ExprType.MOUSE_X,
    'mouse_y': ExprType.MOUSE_Y,
    'mouse_down': ExprType.MOUSE_DOWN,
    'loudness': ExprType.LOUDNESS,
    'days_since_2000': ExprType.DAYS_SINCE_2000,
}


_PROPERTY_FUNCTIONS = {
    'x_position': 'x position',
    'y_position': 'y position',
    'direction_of_sprite': 'direction',
    'costume_number': 'costume #',
    'costume_name': 'costume name',
    'backdrop_number': 'backdrop #',
    'backdrop_name': 'backdrop name',
    'size_of_sprite': 'size',
    'volume': 'volume',
}

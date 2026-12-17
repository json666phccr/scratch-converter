# -*- coding: utf-8 -*-
"""通用 Python 解析器主体：按职责组合各 mixin。"""


import ast
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)
from python_parser import PythonParser
from runtime_code import SPRITE_METHOD_NAMES

from .assets import default_backdrop, default_costume
from .statements import StatementsMixin
from .loops import LoopsMixin
from .frames import FramesMixin
from .functions import FunctionsMixin
from .strings import StringsMixin
from .lists import ListsMixin
from .exprs import ExprsMixin


class GeneralPythonParser(StatementsMixin, LoopsMixin, FramesMixin, FunctionsMixin, StringsMixin, ListsMixin, ExprsMixin, PythonParser):
    """把普通 Python 脚本解析为 Scratch IR

    各 mixin 只包含同一职责的方法，组合顺序保证 mixin 中的 super()
    最终落到 PythonParser 的 DSL 解析实现上。
    """

    def __init__(self):
        super().__init__()
        self.warnings: Dict[str, int] = {}
        self._pending: List[Statement] = []
        self._user_functions: Dict[str, Dict[str, Any]] = {}
        self._result_vars: Dict[str, str] = {}
        self._list_vars: set = set()
        self._current_function: Optional[str] = None
        self._loop_serial = 0
        self._loop_stack: List[Dict[str, Any]] = []
        self._temp_serial = 0
        self._string_vars: set = set()
        # 返回字符串的函数（用于把 f(...)[0]、f(...) + "x" 按字符串处理）
        self._string_functions: set = set()
        # 递归函数集合与每个函数的“每调用一帧”变量表
        self._recursive_functions: set = set()
        self._frame_vars: Dict[str, Dict[str, str]] = {}
        # 每个函数的附加信息：返回值个数、列表参数名
        self._function_meta: Dict[str, Dict[str, Any]] = {}

    def warn(self, feature: str):
        self.warnings[feature] = self.warnings.get(feature, 0) + 1

    def _new_temp(self, prefix: str = '__py_tmp') -> str:
        """分配一个临时变量（Scratch 里没有局部临时变量，统一放到角色变量）"""
        self._temp_serial += 1
        name = f'{prefix}_{self._temp_serial}'
        self.sprite.variables[name] = 0
        return name

    def _py_index(self, index: Expr) -> Expr:
        """Python 0 起始下标 -> Scratch 1 起始下标"""
        if isinstance(index, Expr) and index.type == ExprType.NUMBER:
            return make_number(index.value + 1)
        return make_binary_op('+', index, make_number(1))

    def _is_string_expr(self, node: ast.AST) -> bool:
        """粗略判断表达式是不是字符串，用于决定 + 用连接还是数值加法"""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return True
        if isinstance(node, ast.JoinedStr):
            return True
        if isinstance(node, ast.Name):
            return node.id in self._string_vars
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
            return self._is_string_expr(node.left) \
                or self._is_string_expr(node.right)
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                return func.id in ('str', 'input') \
                    or func.id in self._string_functions
            if isinstance(func, ast.Attribute):
                return func.attr in ('join', 'format', 'upper', 'lower',
                                     'strip', 'lstrip', 'rstrip', 'replace')
        return False

    @staticmethod
    def _const_int(node: ast.AST) -> Optional[int]:
        if isinstance(node, ast.Constant) and isinstance(node.value, int) \
                and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            value = GeneralPythonParser._const_int(node.operand)
            return -value if value is not None else None
        return None

    @staticmethod
    def _const_values(node: ast.List) -> Optional[List[Any]]:
        values: List[Any] = []
        for item in node.elts:
            if isinstance(item, ast.Constant) and isinstance(
                    item.value, (int, float, str, bool)):
                values.append(item.value)
            elif isinstance(item, ast.UnaryOp) and isinstance(item.op, ast.USub):
                value = GeneralPythonParser._const_int(item)
                if value is None:
                    return None
                values.append(value)
            else:
                return None
        return values

    def parse_code(self, code: str, sprite_name: str = 'Python'):
        self.sprite_name = sprite_name
        self.sprite = SpriteIR(name=sprite_name)
        self.local_vars = {}
        self._procedure_meta = {}
        self._pending = []
        self._user_functions = {}
        self._result_vars = {}
        self._list_vars = set()
        self._loop_serial = 0
        self._loop_stack = []
        self._temp_serial = 0
        self._string_vars = set()
        self._string_functions = set()
        self._current_function = None
        self.warnings = {}
        self._recursive_functions = set()
        self._frame_vars = {}
        self._function_meta = {}

        try:
            tree = ast.parse(code)
        except SyntaxError as error:
            self.warn(f'语法错误: {error.msg}')
            return self.sprite

        top_level: List[ast.stmt] = []
        functions: List[ast.FunctionDef] = []
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                for name in names:
                    if name.split('.')[0] not in ('math', 'random', 'time'):
                        self.warn(f'import {name}')
            elif isinstance(node, ast.FunctionDef):
                functions.append(node)
            elif isinstance(node, ast.AsyncFunctionDef):
                self.warn('async def')
            elif isinstance(node, ast.ClassDef):
                self.warn('class')
            elif isinstance(node, (ast.With, ast.Try, ast.Raise)):
                self.warn(type(node).__name__)
            else:
                top_level.append(node)

        # 预先识别列表变量，便于后续 len()/下标/for 使用
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name) \
                    and isinstance(node.value, ast.List):
                self._list_vars.add(node.targets[0].id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Name) \
                    and node.func.attr in ('append', 'insert', 'pop', 'remove',
                                           'clear', 'sort', 'reverse', 'index',
                                           'count', 'extend', 'copy'):
                self._list_vars.add(node.func.value.id)
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                target = node.targets[0].id
                value = node.value
                if isinstance(value, ast.Call) \
                        and isinstance(value.func, ast.Attribute) \
                        and value.func.attr in ('copy', 'extend') \
                        and isinstance(value.func.value, ast.Name):
                    self._list_vars.add(target)
                    self._list_vars.add(value.func.value.id)
                elif isinstance(value, ast.Call) \
                        and isinstance(value.func, ast.Name) \
                        and value.func.id in ('sorted', 'reversed') \
                        and value.args and isinstance(value.args[0], ast.Name):
                    self._list_vars.add(target)
                    self._list_vars.add(value.args[0].id)
                elif isinstance(value, ast.ListComp) \
                        and value.generators \
                        and isinstance(value.generators[0].target, ast.Name):
                    self._list_vars.add(target)
                elif isinstance(value, ast.Subscript) \
                        and isinstance(value.slice, ast.Slice) \
                        and isinstance(value.value, ast.Name):
                    self._list_vars.add(target)
            # 注意：不能因为 for x in name 就把 name 当成列表，
            # 它也可能是字符串（for ch in text）。具体类型在解析循环时判断。

        # 预扫描字符串变量：函数体先于顶层语句解析，提前记录字面量字符串，
        # 避免函数里把全局字符串当成列表做下标
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) \
                    else [node.target]
                value = node.value
                if len(targets) == 1 and isinstance(targets[0], ast.Name) \
                        and value is not None:
                    if isinstance(value, ast.Constant) \
                            and isinstance(value.value, str):
                        self._string_vars.add(targets[0].id)
                    elif isinstance(value, ast.JoinedStr):
                        self._string_vars.add(targets[0].id)
                    elif isinstance(value, ast.Call) \
                            and isinstance(value.func, ast.Name) \
                            and value.func.id in ('str', 'input'):
                        self._string_vars.add(targets[0].id)

        # 先登记所有函数（含返回变量），再解析函数体：这样前向调用与
        # 互相递归（如 is_even/is_odd）都能找到目标
        self._recursive_functions = self._detect_recursive_functions(functions)
        for node in functions:
            self._register_general_function(node)
        self._infer_string_functions(functions)
        for node in functions:
            self._parse_general_function(node)

        if top_level:
            body = self._parse_stmt_list(top_level)
            if body:
                hat = Statement(type=BlockType.WHEN_FLAG_CLICKED)
                hat.next = self._chain(body)
                self.sprite.statements.insert(0, hat)

        self._remap_reserved_names()
        return self.sprite

    def _reserved_attr(self, name: str, is_list: bool = False) -> str:
        attr = ('lst_' if is_list else 'var_') + name
        if is_list:
            self.sprite.list_attrs[name] = attr
        else:
            self.sprite.variable_attrs[name] = attr
        return attr

    def _remap_reserved_names(self):
        """把与 ScratchSprite 属性/方法重名的变量改成隐藏属性名

        例如用户脚本里的 ``answer`` 会被运行时的询问结果覆盖，
        ``x``/``size`` 会直接改变角色位置或大小。Scratch 侧变量名保持不变，
        只调整生成 Python 的属性名，并在 __init__ 里正常初始化。
        """
        names = self._RESERVED_VARS | self._RESERVED_METHODS

        def remap_value(value):
            if isinstance(value, Expr):
                remap_expr(value)
            elif isinstance(value, list):
                return [remap_value(item) for item in value]
            elif isinstance(value, tuple):
                return tuple(remap_value(item) for item in value)
            return value

        def remap_expr(expr: Optional[Expr]):
            if expr is None:
                return
            if expr.type == ExprType.VARIABLE and str(expr.name) in names:
                expr.extra.setdefault('attr', self._reserved_attr(
                    str(expr.name)))
            elif expr.type in self._LIST_EXPRESSIONS \
                    and str(expr.name) in names:
                expr.extra.setdefault('attr', self._reserved_attr(
                    str(expr.name), True))
            remap_expr(expr.left)
            remap_expr(expr.right)
            for item in expr.children:
                remap_expr(item)
            for item in expr.args:
                remap_expr(item)
            for key, value in list((expr.extra or {}).items()):
                if key == 'attr':
                    continue
                expr.extra[key] = remap_value(value)

        def remap_stmt(stmt: Optional[Statement]):
            if stmt is None:
                return
            if stmt.type in self._VAR_STATEMENTS:
                name = stmt.extra.get('name')
                if name in names:
                    stmt.extra.setdefault('attr', self._reserved_attr(name))
            elif stmt.type in self._LIST_STATEMENTS:
                name = stmt.extra.get('name')
                if name in names:
                    stmt.extra.setdefault('attr',
                                          self._reserved_attr(name, True))
            remap_expr(stmt.value)
            remap_expr(stmt.condition)
            for key, value in list((stmt.extra or {}).items()):
                if key in ('name', 'attr'):
                    continue
                stmt.extra[key] = remap_value(value)
            for child in stmt.body:
                remap_stmt(child)
            for child in stmt.else_body:
                remap_stmt(child)
            remap_stmt(stmt.next)

        for statement in self.sprite.statements:
            remap_stmt(statement)

    """把普通 Python 脚本解析为 Scratch IR"""

    # 列表方法与字符串方法：用于判断参数在函数体里被当作什么使用
    _LIST_METHOD_NAMES = (
        'append', 'insert', 'pop', 'remove', 'clear', 'sort', 'reverse',
        'index', 'count', 'extend', 'copy',
    )

    _STRING_METHOD_NAMES = (
        'upper', 'lower', 'strip', 'lstrip', 'rstrip', 'replace', 'split',
        'find', 'startswith', 'endswith', 'join', 'format',
    )

    # 这些名字与运行时角色属性/方法冲突（如 answer 每帧会被询问结果覆盖），
    # 普通脚本里的同名变量改用 var_/lst_ 前缀存到角色属性，Scratch 变量名不变
    # 只避开运行时每帧回写/会遮蔽方法的属性；x/y/size 等仍按原样映射，
    # 保持与旧项目“变量名即角色属性”的行为一致
    _RESERVED_VARS = {
        'answer', 'mouse_x', 'mouse_y', 'mouse_down', 'timer', 'loudness',
        'days_since_2000', 'ext_legacy_vars', 'ext_runtime_vars',
    }

    _RESERVED_METHODS = {
        'move', 'turn_right', 'turn_left', 'goto_xy', 'goto_random',
        'glide_to', 'glide_secs_to', 'point_in_direction', 'point_towards',
        'change_x', 'change_y', 'set_x', 'set_y', 'if_on_edge_bounce',
        'say', 'say_for', 'think', 'think_for', 'show', 'hide',
        'switch_costume', 'next_costume', 'switch_backdrop', 'change_size',
        'set_size', 'change_effect', 'set_effect', 'clear_effects',
        'go_to_front', 'go_to_back', 'play_sound', 'stop_all_sounds',
        'wait', 'wait_until', 'stop', 'stop_all', 'stop_other_scripts',
        'create_clone', 'delete_this_clone', 'ask_and_wait', 'reset_timer',
        'broadcast', 'broadcast_and_wait', 'extension', 'run',
    } | SPRITE_METHOD_NAMES

    _VAR_STATEMENTS = {
        BlockType.SET_VARIABLE, BlockType.CHANGE_VARIABLE,
        BlockType.SHOW_VARIABLE, BlockType.HIDE_VARIABLE,
    }

    _LIST_STATEMENTS = {
        BlockType.ADD_TO_LIST, BlockType.DELETE_FROM_LIST,
        BlockType.DELETE_ALL_FROM_LIST, BlockType.INSERT_IN_LIST,
        BlockType.REPLACE_IN_LIST, BlockType.SHOW_LIST, BlockType.HIDE_LIST,
    }

    _LIST_EXPRESSIONS = {
        ExprType.LIST_ACCESS, ExprType.ITEM_OF_LIST, ExprType.ITEM_NUMBER_OF_LIST,
        ExprType.LENGTH_OF_LIST, ExprType.LIST_CONTAINS,
    }

    # 这些调用可以交给父类的DSL表达式解析器（math/类型转换等）
    PASSTHROUGH_CALLS = {
        'abs', 'round', 'str', 'int', 'float',
        'floor', 'ceiling', 'sqrt', 'sin', 'cos', 'tan', 'asin', 'acos',
        'atan', 'log', 'ln', 'randint', 'random',
    }

    _WHITESPACE = ' \t\n\r\x0b\x0c'


def parse_general_project(code: str, sprite_name: str = 'Python'):
    """把普通 Python 源码解析为带默认造型/背景的 ProjectIR"""
    parser = GeneralPythonParser()
    sprite = parser.parse_code(code, sprite_name)
    costume, assets = default_costume()
    sprite.costumes = [costume]
    sprite.sounds = []

    backdrop, backdrop_assets = default_backdrop()
    stage = SpriteIR(name='Stage', is_stage=True)
    stage.costumes = [backdrop]
    stage.sounds = []
    assets.update(backdrop_assets)

    project = ProjectIR()
    project.add_sprite(stage)
    project.add_sprite(sprite)
    project.assets = assets
    project.warnings = dict(parser.warnings)
    return project

# -*- coding: utf-8 -*-
"""生成 Python 的 AST 级混淆 v2。

变换管线（顺序敏感）：

1. 删除 docstring；
2. 重命名模块级函数/类；
3. 重命名类方法（黑名单 + 外来属性收集，避免破坏 threading/os 等同名方法）；
4. 属性访问派发表：Load -> ``getattr(obj, key)``，Store/Delete 语句 ->
   ``setattr``/``delattr``——把 Scratch 方法名从 ``co_names`` 中清除；
5. 全部字符串常量进入链式加密表（含派发表 key）；
6. 注入垃圾函数与死分支；
7. 顶层 ``def`` 拆分为函数簇（懒加载 trampoline）；
8. 抹平所有 AST 行号。

处理后的 AST 由 payload 模块编译、加密并嵌入加载器。
"""

from __future__ import annotations

import ast
import copy
import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

# loader 会在 exec(stage1) 前注入这些模块绑定
LOADER_MODULES = (
    'math', 'time', 'random', 're', 'array', 'decimal', 'os', 'io',
    'base64', 'argparse', 'threading', 'json', 'functools', 'heapq',
    '_thread', 'pygame',
)

# 与外部对象（threading/lock/io/str/os/pygame 等）可能撞名的方法名一律不重命名
_METHOD_BLACKLIST = {
    'join', 'start', 'run', 'is_alive', 'acquire', 'release', 'wait',
    'notify', 'notify_all', 'set', 'get', 'items', 'keys', 'values',
    'append', 'insert', 'pop', 'remove', 'clear', 'index', 'count',
    'sort', 'reverse', 'extend', 'copy', 'update', 'split', 'rsplit',
    'strip', 'lstrip', 'rstrip', 'replace', 'encode', 'decode', 'read',
    'readline', 'readlines', 'write', 'writelines', 'close', 'seek',
    'tell', 'flush', 'fileno', 'readable', 'writable', 'seekable',
    'format', 'upper', 'lower', 'title', 'capitalize', 'casefold',
    'center', 'ljust', 'rjust', 'zfill', 'isdigit', 'isalpha',
    'isalnum', 'isspace', 'islower', 'isupper', 'istitle',
    'startswith', 'endswith', 'find', 'rfind', 'partition',
    'rpartition', 'splitlines', 'expandtabs', 'swapcase',
    'group', 'groups', 'groupdict', 'sub', 'subn', 'search', 'match',
    'fromkeys', 'popitem', 'setdefault', 'connect', 'send', 'recv',
    'bind', 'listen', 'accept', 'sleep', 'groupby', 'reduce',
    'cancel', 'result', 'exception', 'running', 'done',
    # pygame Rect / Surface / 显示与事件 API
    'move', 'move_ip', 'inflate', 'inflate_ip', 'clamp', 'clamp_ip',
    'clip', 'union', 'union_ip', 'unionall', 'unionall_ip', 'fit',
    'normalize', 'contains', 'collidepoint', 'colliderect',
    'collidelist', 'collidelistall', 'collidedict', 'collidedictall',
    'blit', 'fill', 'get_at', 'set_at', 'get_at_mapped', 'set_at_mapped',
    'get_palette', 'set_palette', 'set_palette_at', 'map_rgb', 'unmap_rgb',
    'set_colorkey', 'get_colorkey', 'set_alpha', 'get_alpha',
    'get_shifts', 'set_shifts', 'get_masks', 'set_masks', 'get_losses',
    'get_bounding_rect', 'get_flags', 'get_pitch', 'get_bitsize',
    'get_views', 'get_buffer', 'get_offset', 'get_parent', 'premul_alpha',
    'subsurface', 'convert', 'convert_alpha', 'get_size', 'get_width',
    'get_height', 'get_rect', 'get_frect', 'scroll',
    'set_mode', 'set_caption', 'get_caption', 'get_surface', 'flip',
    'set_icon', 'iconify', 'toggle_fullscreen', 'get_driver', 'info',
    'get_wm_info', 'set_gamma', 'set_gamma_ramp', 'set_allow_screen_saver',
    'get_allow_screen_saver', 'get_num_displays', 'get_window_size',
    'get_desktop_sizes', 'is_fullscreen', 'get_desktops',
    'poll', 'peek', 'post', 'pump', 'set_blocked', 'set_allowed',
    'get_blocked', 'set_grab', 'get_grab', 'set_text_input_rect',
    'start_text_input', 'stop_text_input', 'set_locale',
    'get_pressed', 'get_mods', 'set_mods', 'get_mods', 'get_focused',
    'set_visible', 'get_visible', 'get_rel', 'set_pos', 'set_cursor',
    'get_cursor', 'has_screen_keyboard_support',
    'delay', 'set_timer', 'get_ticks',
    'render', 'metrics', 'get_ascent', 'get_descent', 'get_linesize',
    'set_bold', 'get_bold', 'set_italic', 'get_italic', 'set_underline',
    'get_underline', 'set_point_size', 'get_point_size',
    'play', 'fadeout', 'get_volume', 'set_volume', 'get_busy',
    'get_length', 'get_raw', 'get_init', 'get_num_channels',
    'set_num_channels', 'set_reserved', 'find_channel', 'get_busy',
    'get_sdl_mixer_version', 'get_default_volume', 'set_check_volume',
    'music_load', 'playto',
    'smoothscale', 'scale', 'scale_by', 'rotate', 'rotozoom',
    'get_smoothscale_backend', 'set_smoothscale_backend',
    'get_extended', 'tobytes', 'frombytes', 'frombuffer',
    'aaline', 'aalines', 'arc', 'circle', 'ellipse', 'line', 'lines',
    'polygon', 'rect_draw',
    'tick', 'get_fps', 'get_rawtime', 'tick_busy_loop',
    'pause', 'unpause', 'music', 'Sound', 'init', 'quit', 'pre_init',
    'set_pos', 'get_pos', 'get_count', 'get_sdl_device_index',
}

# 字符串表语义诱饵词表：与真实 Scratch 词汇同形的假条目
_DECOY_OPS = ('motion_movesteps', 'looks_say', 'sound_play', 'sound_stopall',
              'data_setvariableto', 'data_listcontents', 'event_broadcast',
              'event_whenbroadcastreceived', 'control_forever',
              'control_ifelse', 'control_wait', 'sensing_timer',
              'sensing_touchingobject', 'operator_random',
              'operator_mathop', 'motion_turnright', 'motion_glideto',
              'looks_nextcostume', 'looks_switchbackdrop',
              'event_whenflagclicked', 'event_whenkeypressed',
              'procedures_definition', 'pen_penDown', 'music_playDrum')
_DECOY_VARS = ('score', 'lives', 'speed', 'timer', 'answer', 'level',
               'player_x', 'player_y', 'gravity', 'health', 'ammo',
               'inventory', 'checkpoint', 'highscore', 'difficulty')


@dataclass
class ObfResult:
    """混淆结果：stage1 AST、字符串表、函数簇、注入名"""
    tree: ast.Module
    main_name: str
    strtable_name: str
    str_entries: List[str] = field(default_factory=list)
    # D6：逐调用点令牌 (索引, 令牌)，同一字符串的每次出现各自一条
    str_tokens: List[Tuple[int, int]] = field(default_factory=list)
    cluster_helper: str = ''
    clusters: List[str] = field(default_factory=list)  # index = cluster id
    decoy_count: int = 0                                # 已混入 clusters
    decoy_entries: List[Tuple[str, int]] = field(default_factory=list)
    # 诱饵入口名与簇下标


def _random_name(rng: random.Random, used: Set[str]) -> str:
    while True:
        name = f"_q{rng.randrange(16 ** 8):08x}"
        if name not in used:
            used.add(name)
            return name


def _n(name: str, ctx=ast.Load()) -> ast.Name:
    return ast.Name(id=name, ctx=ctx)


# ===================== 基础变换 =====================

def _remove_docstrings(tree: ast.Module) -> None:
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(
                first.value, ast.Constant) and isinstance(
                    first.value.value, str):
            body.pop(0)
            if not body:
                body.append(ast.Pass())


def _collect_function_bound_names(tree: ast.Module) -> Set[str]:
    bound = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.Lambda)):
            continue
        args = node.args
        for arg in (list(args.posonlyargs) + list(args.args)
                    + list(args.kwonlyargs)):
            bound.add(arg.arg)
        if args.vararg:
            bound.add(args.vararg.arg)
        if args.kwarg:
            bound.add(args.kwarg.arg)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(
                    sub.ctx, (ast.Store, ast.Del)):
                bound.add(sub.id)
    return bound


class _TopLevelRenamer(ast.NodeTransformer):
    def __init__(self, mapping: Dict[str, str], bound: Set[str]):
        self.mapping = mapping
        self.bound = bound

    def visit_Name(self, node: ast.Name):
        if node.id in self.mapping and node.id not in self.bound:
            node.id = self.mapping[node.id]
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef):
        if node.name in self.mapping:
            node.name = self.mapping[node.name]
        self.generic_visit(node)
        return node

    def visit_ClassDef(self, node: ast.ClassDef):
        if node.name in self.mapping:
            node.name = self.mapping[node.name]
        self.generic_visit(node)
        return node

    def visit_Global(self, node: ast.Global):
        node.names = [self.mapping.get(name, name) for name in node.names]
        return node

    def visit_Nonlocal(self, node: ast.Nonlocal):
        node.names = [self.mapping.get(name, name) for name in node.names]
        return node


def _rename_top_level(tree: ast.Module, rng: random.Random) -> Dict[str, str]:
    bound = _collect_function_bound_names(tree)
    names = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            if not node.name.startswith('__') and node.name not in bound:
                names.append(node.name)
    used: Set[str] = set()
    mapping = {name: _random_name(rng, used) for name in names}
    if mapping:
        _TopLevelRenamer(mapping, bound).visit(tree)
    return mapping


# ===================== import 隐藏 =====================

def _hide_imports(tree: ast.Module) -> None:
    """删除 import 语句（模块由 loader 注入），包括 pygame 的 try 块"""
    body = []
    for node in tree.body:
        if isinstance(node, ast.Import) and all(
                alias.name in LOADER_MODULES for alias in node.names):
            continue
        if isinstance(node, ast.ImportFrom) and node.module in LOADER_MODULES:
            continue
        if isinstance(node, ast.Try) and len(node.body) == 1 \
                and isinstance(node.body[0], ast.Import) \
                and node.body[0].names \
                and node.body[0].names[0].name == 'pygame' \
                and not node.orelse:
            # try: import pygame / except ImportError: pygame = None
            handlers_ok = all(
                len(handler.body) == 1
                and isinstance(handler.body[0], ast.Assign)
                and isinstance(handler.body[0].value, ast.Constant)
                for handler in node.handlers)
            if handlers_ok:
                continue
        body.append(node)
    tree.body = body


# ===================== 类方法重命名 =====================

def _collect_foreign_attr_names(tree: ast.Module) -> Set[str]:
    """收集以 import 绑定为根的属性名（os.path.join 等），禁止重命名"""
    foreign: Set[str] = set()
    roots = set(LOADER_MODULES) | {'super', 'object', 'type', 'self._runtime'}
    for node in ast.walk(tree):
        cur = node
        while isinstance(cur, ast.Attribute):
            if isinstance(cur.value, ast.Name) and cur.value.id in roots:
                foreign.add(cur.attr)
            cur = cur.value
    return foreign


def _rename_methods(tree: ast.Module, rng: random.Random,
                    used: Set[str], foreign_names: Optional[Set[str]] = None
                    ) -> Dict[str, str]:
    blacklist = set(_METHOD_BLACKLIST) | _collect_foreign_attr_names(tree)
    if foreign_names:
        blacklist |= set(foreign_names)
    mapping: Dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for child in node.body:
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            name = child.name
            if name.startswith('__') and name.endswith('__'):
                continue
            if name in blacklist or name in mapping:
                continue
            mapping[name] = _random_name(rng, used)
    if not mapping:
        return mapping

    def rename_class_local_names(cls) -> None:
        """同步类体中对类局部名字的直接引用（如 @_running.setter）。

        只遍历类体的直接子节点与非方法体部分，避免误改方法内的
        全局/参数同名名字。
        """

        def visit_shallow(node) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for decorator in child.decorator_list:
                        visit_shallow(decorator)
                    for default in list(child.args.defaults) + list(
                            child.args.kw_defaults):
                        if default is not None:
                            visit_shallow(default)
                    continue
                if isinstance(child, ast.Name) and isinstance(
                        child.ctx, ast.Load) and child.id in mapping:
                    child.id = mapping[child.id]
                    continue
                visit_shallow(child)

        visit_shallow(cls)

    class _M(ast.NodeTransformer):
        def visit_FunctionDef(self, node):
            self.generic_visit(node)
            if node.name in mapping:
                node.name = mapping[node.name]
            return node

        def visit_Attribute(self, node):
            self.generic_visit(node)
            if node.attr in mapping:
                node.attr = mapping[node.attr]
            return node

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            rename_class_local_names(node)
    _M().visit(tree)
    return mapping


# ===================== 属性派发表 =====================

class _DispatchLoadTransformer(ast.NodeTransformer):
    """Load 上下文的属性访问 -> getattr(obj, key)；跳过 dunder"""

    def visit_Attribute(self, node: ast.Attribute):
        self.generic_visit(node)
        if node.attr.startswith('__') and node.attr.endswith('__'):
            return node
        if isinstance(node.ctx, ast.Load):
            return ast.copy_location(ast.Call(
                func=_n('getattr'),
                args=[node.value, ast.Constant(value=node.attr)],
                keywords=[]), node)
        return node


def _rewrite_attr_statements(tree: ast.Module, rng: random.Random) -> None:
    """Assign/AugAssign/Delete 的属性目标 -> setattr/delattr 语句"""
    counter = [0]

    def tmp_name() -> str:
        counter[0] += 1
        return f"_w{counter[0]:x}{rng.randrange(16 ** 4):04x}"

    def call(func: str, args: list) -> ast.Expr:
        return ast.copy_location(ast.Expr(ast.Call(
            func=_n(func), args=args, keywords=[])), _placeholder[0])

    def emit_target(target, valnode, out):
        if isinstance(target, ast.Attribute):
            out.append(call('setattr', [
                target.value, ast.Constant(value=target.attr), valnode]))
        elif isinstance(target, ast.Name):
            out.append(ast.copy_location(ast.Assign(
                targets=[ast.Name(id=target.id, ctx=ast.Store())],
                value=valnode), _placeholder[0]))
        elif isinstance(target, (ast.Tuple, ast.List)):
            for i, elt in enumerate(target.elts):
                emit_target(elt, ast.Subscript(
                    value=valnode, slice=ast.Constant(value=i),
                    ctx=ast.Load()), out)
        # Starred/下标目标等保持原样（由调用方回退）

    def rewrite_stmt(stmt):
        _placeholder[0] = stmt
        if isinstance(stmt, ast.Assign):
            attrs = any(_has_attr_target(t) for t in stmt.targets)
            if not attrs:
                return [stmt]
            if len(stmt.targets) == 1 and isinstance(
                    stmt.targets[0], ast.Attribute):
                target = stmt.targets[0]
                return [call('setattr', [
                    target.value, ast.Constant(value=target.attr),
                    stmt.value])]
            # 复杂目标：先存临时变量再逐个赋值，保证 value 只求值一次；
            # 仅当 value 是等长的元组字面量时才按下标分解，否则保持原样
            if not isinstance(stmt.value, ast.Tuple) or len(
                    stmt.value.elts) != _target_arity(stmt.targets[0]):
                return [stmt]
            tmp = tmp_name()
            out = [ast.copy_location(ast.Assign(
                targets=[_n(tmp, ast.Store())], value=stmt.value), stmt)]
            for target in stmt.targets:
                emit_target(
                    target, ast.copy_location(_n(tmp), stmt), out)
            return out
        if isinstance(stmt, ast.AugAssign) and isinstance(
                stmt.target, ast.Attribute):
            target = stmt.target
            current = ast.Call(func=_n('getattr'), args=[
                copy.deepcopy(target.value),
                ast.Constant(value=target.attr)], keywords=[])
            value = ast.BinOp(left=current, op=stmt.op, right=stmt.value)
            return [call('setattr', [
                copy.deepcopy(target.value),
                ast.Constant(value=target.attr), value])]
        if isinstance(stmt, ast.Delete) and any(
                isinstance(t, ast.Attribute) for t in stmt.targets):
            out = []
            for target in stmt.targets:
                if isinstance(target, ast.Attribute):
                    out.append(call('delattr', [
                        target.value, ast.Constant(value=target.attr)]))
                else:
                    out.append(ast.Delete(targets=[target]))
            return out
        return [stmt]

    _placeholder = [None]
    for holder in list(ast.walk(tree)):
        for fld in ('body', 'orelse', 'finalbody'):
            lst = getattr(holder, fld, None)
            if not isinstance(lst, list) or not lst or not isinstance(
                    lst[0], ast.stmt):
                continue
            new: List[ast.stmt] = []
            for stmt in lst:
                new.extend(rewrite_stmt(stmt))
            setattr(holder, fld, new)


def _has_attr_target(node) -> bool:
    if isinstance(node, ast.Attribute):
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        return any(_has_attr_target(elt) for elt in node.elts)
    return False


def _target_arity(node) -> int:
    if isinstance(node, (ast.Tuple, ast.List)):
        return len(node.elts)
    return 1


# ===================== 链式字符串表 =====================

class _StringTable:
    """字符串表 + 逐调用点令牌（D6）。

    同一字符串在源码中每次出现都会分配一个独立令牌；AST 下标写成
    ``table[(idx, token)]``。加载器按 ``kroot + idx + token`` 逐条派生
    密钥流，因此找到字符串表密文后也没法用一把密钥循环解出全部明文。
    """

    def __init__(self, rng: random.Random):
        self.entries: List[str] = []
        self.index: Dict[str, int] = {}
        self.tokens: List[Tuple[int, int]] = []
        self._rng = rng
        self._used: Set[Tuple[int, int]] = set()

    def idx(self, value: str) -> int:
        if value not in self.index:
            self.index[value] = len(self.entries)
            self.entries.append(value)
        return self.index[value]

    def token(self, index: int) -> int:
        while True:
            token = self._rng.getrandbits(
                self._rng.choice((12, 13, 14, 15, 16)))
            key = (index, token)
            if key not in self._used:
                self._used.add(key)
                self.tokens.append(key)
                return token


class _StrEncodeTransformer(ast.NodeTransformer):
    def __init__(self, table: _StringTable, table_name: str):
        self.table = table
        self.table_name = table_name

    def visit_Constant(self, node: ast.Constant):
        if not isinstance(node.value, str):
            return node
        if node.value == '__main__':
            return node
        index = self.table.idx(node.value)
        token = self.table.token(index)
        return ast.copy_location(ast.Subscript(
            value=_n(self.table_name),
            slice=ast.Tuple(
                elts=[ast.Constant(value=index),
                      ast.Constant(value=token)],
                ctx=ast.Load()),
            ctx=ast.Load()), node)

    def visit_JoinedStr(self, node: ast.JoinedStr):
        # f-string 字面量部分不能替换成下标（unparse 不支持），
        # 只编码插值表达式内部的字符串常量；format_spec 保持原样
        for value in node.values:
            if isinstance(value, ast.FormattedValue):
                self.visit(value.value)
        return node


def _encode_strings(tree: ast.Module, table: _StringTable,
                    table_name: str) -> None:
    _StrEncodeTransformer(table, table_name).visit(tree)


# ===================== 垃圾代码 =====================

def _inject_junk(tree: ast.Module, rng: random.Random, used: Set[str]) -> None:
    names = [_random_name(rng, used) for _ in range(3)]
    source = (
        f"def {names[0]}(a, b):\n"
        f"    if a == 0x{rng.randrange(0x10000, 0xFFFFF):X}:\n"
        f"        return b * 0x{rng.randrange(0x1000, 0xFFFF):X}\n"
        f"    return a ^ b\n"
        f"def {names[1]}(a, b):\n"
        f"    c = a + b\n"
        f"    return (c << 1) ^ (a - b)\n"
        f"def {names[2]}(a):\n"
        f"    return ((a * 0x{rng.randrange(0x100, 0xFFFF):X}) "
        f"+ 0x{rng.randrange(0x100, 0xFFFF):X}) & 0xFFFFFFFF\n"
        f"if {names[0]}({rng.randrange(1, 100)}, "
        f"{rng.randrange(1, 100)}) == 0x7FFFFFFF:\n"
        f"    {names[1]}({rng.randrange(1, 100)}, "
        f"{rng.randrange(1, 100)})\n"
    )
    tree.body[0:0] = ast.parse(source).body


# ===================== 函数簇拆分 =====================

_PAD_CHARS = 'abcdefghijklmnopqrstuvwxyz0123456789'


def _pad_expr(rng: random.Random) -> str:
    """随机、恒可求值、无副作用的死代码表达式。

    不编码序号/顺序（v2.8 的 serial 位模式曾被 A12b 直接解码）；每次
    调用独立随机，真簇与诱饵同分布，pad 本身不构成诱饵特征。
    """
    lit = ''.join(rng.choice(_PAD_CHARS)
                  for _ in range(rng.randrange(4, 13)))
    expr = f"len({lit!r})"
    for _ in range(rng.randrange(1, 6)):
        op = rng.choice(('+', '-', '^', '|', '&', '*'))
        expr += f" {op} {rng.randrange(0, 97)}"
    return expr


def _perturb_nested(tree: ast.Module, rng: random.Random) -> None:
    """扰变嵌套代码对象（lambda / 推导式 / 生成器）。

    A12 复测发现：函数体本身被 pad 后，函数内嵌套的 lambda 与
    listcomp/genexpr/dictcomp 仍是原字节码——克隆函数会把这些嵌套
    code object 原样带过去，结构指纹仍可凑出 60% 重叠。这里用随机
    恒真条件改写它们：语义不变，co_code/常量池形态改变。
    """
    nodes = [n for n in ast.walk(tree)
             if isinstance(n, (ast.Lambda, ast.ListComp, ast.SetComp,
                               ast.GeneratorExp, ast.DictComp))]
    for node in nodes:
        if isinstance(node, ast.Lambda):
            # (原返回值, pad)[0]：原表达式只求值一次，类型不变
            pad = ast.parse(_pad_expr(rng), mode='eval').body
            node.body = ast.Subscript(
                value=ast.Tuple(elts=[node.body, pad], ctx=ast.Load()),
                slice=ast.Constant(value=0), ctx=ast.Load())
        else:
            # 恒真过滤条件：abs(len(str) + 大常数 + 随机运算链) >= 0
            test = ast.parse(
                f"abs({_pad_expr(rng)} + 1048576) >= 0",
                mode='eval').body
            node.generators[0].ifs.append(test)
    ast.fix_missing_locations(tree)


def _inject_pads(tree: ast.Module, rng: random.Random,
                 used: Set[str]) -> None:
    """给每个函数体插入一条随机位置、随机形态的死赋值。

    A12：标识符重命名不改变 co_code，深拷贝簇可被结构指纹锁定。死代码
    改变 co_code / co_consts / co_nlocals；真簇与诱饵同样注入，且形态
    独立随机（无 serial 可解码）。
    """
    for func in [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        name = _random_name(rng, used)
        stmt = ast.parse(f"{name} = {_pad_expr(rng)}").body[0]
        # 只能插在首个顶层 return/raise 之前：CPython 不发射 return 之后
        # 的语句，插在末尾会让 pad 从 co_code 里消失（A12 复测发现）
        limit = len(func.body)
        for index, item in enumerate(func.body):
            if isinstance(item, (ast.Return, ast.Raise)):
                limit = index
                break
        func.body.insert(rng.randrange(limit + 1), stmt)
    _perturb_nested(tree, rng)
    ast.fix_missing_locations(tree)


def _mutate_decoy(tree: ast.Module, rng: random.Random) -> None:
    """对**永不执行**的诱饵函数做结构突变（无需保持语义）。

    A12b 用"pad 剥离 + 函数指纹覆盖率"识别克隆簇。随机死块/循环/推导
    改变 co_code 与常量池，且不属于 pad 形态；即使剥离 pad，诱饵也不再
    与任何真簇构成克隆对。
    """
    for func in [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        limit = len(func.body)
        for index, item in enumerate(func.body):
            if isinstance(item, (ast.Return, ast.Raise)):
                limit = index
                break
        for _ in range(rng.randrange(1, 4)):
            kind = rng.randrange(4)
            lit = ''.join(rng.choice(_PAD_CHARS)
                          for _ in range(rng.randrange(4, 12)))
            tag = rng.randrange(10 ** 6)
            if kind == 0:
                src = (f"for _m{tag} in ({rng.randrange(2, 9)},):\n"
                       "    pass")
            elif kind == 1:
                src = "try:\n    pass\nexcept Exception:\n    pass"
            elif kind == 2:
                src = f"if len({lit!r}) > 0:\n    pass"
            else:
                src = (f"_m{tag} = [{rng.randrange(99)} "
                       f"for _i in range({rng.randrange(1, 4)})]")
            func.body.insert(rng.randrange(limit + 1),
                             ast.parse(src).body[0])
    ast.fix_missing_locations(tree)


def _pad_cluster_sources(sources: List[str], rng: random.Random,
                         used: Set[str]) -> List[str]:
    """对真簇源码做与诱饵相同的 pad/嵌套扰变。"""
    out: List[str] = []
    for source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            out.append(source)
            continue
        _inject_pads(tree, rng, used)
        out.append("\n\n".join(ast.unparse(item) for item in tree.body))
    return out


def _make_decoy_clusters(clusters: List[str], rng: random.Random,
                         used: Set[str]) -> Tuple[List[Tuple[str, str]], Set[str]]:
    """从**多个真实簇**拼接诱饵，返回 ([(源码, 入口函数名)], 需要的顶层名)。

    v2.10（A12b）：不再深拷贝单一真簇——

    - 从 2~3 个真簇各取等量成员拼接；
    - 每个函数注入随机 pad（真簇同样注入，无 serial 可解码）；
    - 追加随机死块/循环/推导突变（诱饵永不执行，无需保语义），
      即使攻击者剥离 pad，也不再与真簇构成克隆对；
    - 入口函数名作为 stage1 trampoline 名；簇位置随机交织。

    D5：返回的顶层名集合由调用方在 stage1 补充哑定义，使诱饵簇
    可以真正 exec（“加载即报 NameError”这一判据失效）。
    """
    import copy as _copy

    pools: List[List[ast.stmt]] = []
    for source in clusters:
        try:
            parsed = ast.parse(source)
        except SyntaxError:
            continue
        items = [n for n in parsed.body
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef))]
        if items:
            pools.append(items)
    if not pools:
        return [], set()

    decoys: List[Tuple[str, str]] = []
    needed: Set[str] = set()
    for offset in range(rng.randrange(1, 3)):
        source_count = min(len(pools), rng.choice((2, 2, 3)))
        chosen = rng.sample(pools, source_count)
        # 各源取等量顶层成员，避免某个较小真簇贡献占比过高
        take = min(rng.randrange(1, 4), min(len(items) for items in chosen))
        parts: List[ast.stmt] = []
        for items in chosen:
            parts.extend(_copy.deepcopy(n)
                         for n in rng.sample(items, take))
        if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   for n in parts):
            funcs = [n for n in rng.choice(pools)
                     if isinstance(n, (ast.FunctionDef,
                                       ast.AsyncFunctionDef))]
            if not funcs:
                continue
            parts.append(_copy.deepcopy(rng.choice(funcs)))
        rng.shuffle(parts)
        clone = ast.Module(body=parts, type_ignores=[])

        ids: Set[str] = set()
        for n in ast.walk(clone):
            if isinstance(n, ast.Name):
                ids.add(n.id)
            elif isinstance(n, ast.arg):
                ids.add(n.arg)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                ast.ClassDef)):
                ids.add(n.name)
        mapping = {name: _random_name(rng, used)
                   for name in ids if not name.startswith('__')}

        for n in ast.walk(clone):
            if isinstance(n, ast.Name) and n.id in mapping:
                n.id = mapping[n.id]
            elif isinstance(n, ast.arg) and n.arg in mapping:
                n.arg = mapping[n.arg]
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                ast.ClassDef)) and n.name in mapping:
                n.name = mapping[n.name]
            elif isinstance(n, (ast.Global, ast.Nonlocal)):
                n.names = [mapping.get(x, x) for x in n.names]

        _inject_pads(clone, rng, used)
        _mutate_decoy(clone, rng)
        needed.update(mapping.values())

        entry = next(
            (n.name for n in clone.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
        if entry is None:
            continue
        decoys.append(("\n\n".join(ast.unparse(item) for item in clone.body),
                       entry))
    return decoys, needed


def _shuffle_string_table(tree: ast.Module, table: _StringTable,
                          strtable_name: str, rng: random.Random
                          ) -> None:
    """语义诱饵均匀混入 + 全表随机置换，重写代码中的引用下标。"""
    real = list(table.entries)
    existing = set(real)
    decoys: List[str] = []
    for _ in range(rng.randrange(25, 51)):
        kind = rng.randrange(4)
        if kind == 0:
            cand = rng.choice(_DECOY_OPS)
        elif kind == 1:
            cand = rng.choice(_DECOY_VARS)
        elif kind == 2:
            cand = f"{rng.choice(_DECOY_VARS)}_{rng.randrange(99)}"
        else:
            cand = _random_name(rng, set())
        if cand not in existing:
            existing.add(cand)
            decoys.append(cand)

    final = real + decoys
    rng.shuffle(final)
    mapping = {}
    for index, value in enumerate(real):
        mapping[index] = final.index(value)

    # 与引用收集完全相同的 ast.walk 遍历重写（避免 NodeTransformer
    # 与 walk 的访问差异导致漏改）。D6 下标是 (idx, token) 元组，
    # 只置换元组首项，令牌保持不变。
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Subscript)
                and isinstance(n.value, ast.Name)
                and n.value.id == strtable_name):
            continue
        slice_node = n.slice
        if (isinstance(slice_node, ast.Tuple)
                and len(slice_node.elts) == 2
                and isinstance(slice_node.elts[0], ast.Constant)
                and isinstance(slice_node.elts[0].value, int)):
            slice_node.elts[0].value = mapping[slice_node.elts[0].value]
    table.entries = final
    # 调用点令牌跟随条目下标一起置换（否则 Vault 键与代码下标不一致）
    table.tokens = [(mapping[index], token)
                    for index, token in table.tokens]
    ast.fix_missing_locations(tree)


def _split_clusters(tree: ast.Module, rng: random.Random,
                    helper: str, main_name: str, max_size: int = 6
                    ) -> List[str]:
    """把顶层 def 替换为懒加载 trampoline，返回各簇源码（index=cid）。

    所有 ClassDef 与 main 移入同一个末簇：模块体 stage1 只剩
    trampoline 与常量，hook 一次 exec 拿不到类骨架。main 首次被调用时
    末簇整体解密执行（类定义先于 main 体绑定）。
    """
    clusters: List[str] = []
    body = tree.body

    # 收集类与 main，移到末尾形成连续段
    tail = [node for node in body
            if isinstance(node, ast.ClassDef)
            or (isinstance(node, ast.FunctionDef)
                and node.name == main_name and not node.decorator_list)]
    for node in tail:
        body.remove(node)
    body.extend(tail)

    i = 0
    cid = 0
    while i < len(body):
        node = body[i]
        if isinstance(node, ast.ClassDef):
            # 末簇：吞掉从这里到结尾的全部类与 main
            group = []
            j = i
            while j < len(body) and isinstance(
                    body[j], (ast.ClassDef, ast.FunctionDef)):
                group.append(body[j])
                j += 1
        elif (isinstance(node, ast.FunctionDef) and not node.decorator_list
              and node.name != main_name):
            group = [node]
            j = i + 1
            while (j < len(body) and len(group) < max_size
                   and isinstance(body[j], ast.FunctionDef)
                   and not body[j].decorator_list
                   and body[j].name != main_name):
                group.append(body[j])
                j += 1
        else:
            i += 1
            continue

        sources = [ast.unparse(item) for item in group]
        for func in group:
            if not isinstance(func, ast.FunctionDef) or \
                    func.name != main_name:
                continue
            tramp = ast.parse(
                f"def {func.name}(*_a, **_k):\n"
                f"    {helper}({cid}, globals())\n"
                f"    return {func.name}(*_a, **_k)\n").body[0]
            ast.copy_location(tramp, func)
            body[body.index(func)] = tramp
        clusters.append("\n\n".join(sources))
        cid += 1
        i = j
    return clusters


# ===================== 位置抹平 =====================

def _flatten_locations(tree: ast.Module) -> None:
    for node in ast.walk(tree):
        if hasattr(node, 'lineno'):
            node.lineno = 1
        if hasattr(node, 'col_offset'):
            node.col_offset = 0
        if hasattr(node, 'end_lineno'):
            node.end_lineno = 1
        if hasattr(node, 'end_col_offset'):
            node.end_col_offset = 0


# ===================== 入口 =====================

def obfuscate_module(tree: ast.Module,
                     seed: Optional[int] = None,
                     foreign_names: Optional[Set[str]] = None) -> ObfResult:
    rng = random.Random(seed)
    tree = ast.fix_missing_locations(tree)
    _remove_docstrings(tree)
    _hide_imports(tree)

    mapping = _rename_top_level(tree, rng)
    used = set(mapping.values())
    _rename_methods(tree, rng, used, foreign_names)
    _inject_junk(tree, rng, used)

    strtable_name = _random_name(rng, used)
    cluster_helper = _random_name(rng, used)

    _DispatchLoadTransformer().visit(tree)
    ast.fix_missing_locations(tree)
    _rewrite_attr_statements(tree, rng)
    ast.fix_missing_locations(tree)

    table = _StringTable(rng)
    _encode_strings(tree, table, strtable_name)

    # 字符串表定稿：语义诱饵均匀混入 + 全表随机置换（引用下标重写，
    # "诱饵全部连续位于尾部"的边界判据失效）
    _shuffle_string_table(tree, table, strtable_name, rng)

    clusters = _split_clusters(
        tree, rng, cluster_helper, mapping.get('main', 'main'))

    # 诱饵：多簇拼接 + 结构扰变（真簇同样扰变，消除"带 pad"特征）
    decoy_pairs, decoy_needed = _make_decoy_clusters(clusters, rng, used)
    clusters = _pad_cluster_sources(clusters, rng, used)

    # D5：为诱饵引用的顶层名补哑定义（空类）。诱饵因此可以真正被
    # exec，不再以 NameError 暴露“不可加载”的判据。
    for hidden_name in sorted(decoy_needed):
        tree.body.append(ast.parse(
            f"class {hidden_name}:\n    pass\n").body[0])

    # 真假簇随机交织：发射下标不再"真簇在前、诱饵连续在后"（攻击方
    # 的"下标较大者为诱饵"判据失效）
    combined = list(clusters) + [src for src, _entry in decoy_pairs]
    order = list(range(len(combined)))
    rng.shuffle(order)
    pos_of = {old: new for new, old in enumerate(order)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == cluster_helper
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, int)
                and node.args[0].value in pos_of):
            node.args[0].value = pos_of[node.args[0].value]

    # 诱饵 trampoline 插到随机真实 trampoline 之后（不集中在模块尾部）
    tramp_positions = [
        index for index, node in enumerate(tree.body)
        if isinstance(node, ast.FunctionDef)
        and any(isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == cluster_helper
                for call in ast.walk(node))]
    base = len(clusters)
    decoy_slots: List[Tuple[str, int]] = []
    for offset, (_src, entry) in enumerate(decoy_pairs):
        slot = pos_of[base + offset]
        decoy_slots.append((entry, slot))
        tramp = ast.parse(
            f"def {entry}(*_a, **_k):\n"
            f"    {cluster_helper}({slot}, globals())\n"
            f"    return {entry}(*_a, **_k)\n").body[0]
        at = (rng.choice(tramp_positions) + 1
              if tramp_positions else len(tree.body))
        tree.body.insert(at, tramp)

    _flatten_locations(tree)
    tree = ast.fix_missing_locations(tree)
    return ObfResult(
        tree=tree,
        main_name=mapping.get('main', 'main'),
        strtable_name=strtable_name,
        str_entries=table.entries,
        str_tokens=table.tokens,
        cluster_helper=cluster_helper,
        clusters=[combined[i] for i in order],
        decoy_count=len(decoy_pairs),
        decoy_entries=decoy_slots,
    )

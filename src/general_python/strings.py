# -*- coding: utf-8 -*-
"""字符串运算：下标/切片/重复与 upper/lower/strip/replace/find/split"""


import ast
import re
import string
from typing import Any, Dict, List, Optional, Tuple
from ir import (
    BlockType, ExprType, Expr, Statement, ProjectIR, SpriteIR,
    make_number, make_string, make_boolean, make_variable,
    make_binary_op, make_list_access, make_random,

)


class StringsMixin:

    def _string_repeat(self, text_node: ast.expr, count_node: ast.expr) -> Expr:
        """字符串 * 次数：常量直接折叠，动态次数用循环重复连接"""
        fixed = self._const_int(count_node)
        text_value = None
        if isinstance(text_node, ast.Constant) and isinstance(text_node.value, str):
            text_value = text_node.value
        if fixed is not None and text_value is not None:
            if fixed <= 0:
                return make_string('')
            if len(text_value) * fixed <= 4096:
                return make_string(text_value * fixed)
            self.warn('字符串重复过长')
            return make_string('')
        result = self._new_temp()
        text_temp = self._new_temp()
        self._string_vars.add(result)
        loop = Statement(type=BlockType.REPEAT, value=(
            make_number(fixed) if fixed is not None
            else self._parse_expr_to_ir(count_node)))
        loop.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=Expr(ExprType.JOIN, left=make_variable(result),
                                 right=make_variable(text_temp))),
        ]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_string('')),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': text_temp},
                      value=self._parse_expr_to_ir(text_node)),
            loop,
        ])
        return make_variable(result)

    def _string_index_expr(self, text_node: ast.expr,
                           index_node: ast.expr) -> Expr:
        """s[i]：Python 0 起下标 / 负数从末尾 -> Scratch 第 n 个字符"""
        fixed = self._const_int(index_node)
        text = self._parse_expr_to_ir(text_node)
        if fixed is not None:
            if fixed >= 0:
                return Expr(ExprType.LETTER_OF, left=make_number(fixed + 1),
                            right=text)
            return Expr(
                ExprType.LETTER_OF,
                left=make_binary_op(
                    '+', Expr(ExprType.LENGTH_OF_STRING, right=text),
                    make_number(fixed + 1)),
                right=text)
        text_temp = self._new_temp()
        index_temp = self._new_temp()
        pos_temp = self._new_temp()
        self._string_vars.add(text_temp)
        negative = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.LESS_THAN, left=make_variable(index_temp),
                           right=make_number(0)))
        negative.body = [Statement(
            type=BlockType.SET_VARIABLE, extra={'name': pos_temp},
            value=make_binary_op(
                '+', Expr(ExprType.LENGTH_OF_STRING,
                          right=make_variable(text_temp)),
                make_binary_op('+', make_variable(index_temp),
                               make_number(1))))]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': text_temp},
                      value=text),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': index_temp},
                      value=self._parse_expr_to_ir(index_node)),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': pos_temp},
                      value=make_binary_op('+', make_variable(index_temp),
                                           make_number(1))),
            negative,
        ])
        return Expr(ExprType.LETTER_OF, left=make_variable(pos_temp),
                    right=make_variable(text_temp))

    def _clamp_slice_index(self, value_node: Optional[ast.expr],
                           length_var: str, default: str) -> Expr:
        """把切片下标规范到 [0, len]：负数表示从末尾，并夹紧越界"""
        temp = self._new_temp()
        if value_node is None:
            self._pending.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': temp},
                value=(make_variable(length_var) if default == 'length'
                       else make_number(0))))
        else:
            self._pending.append(Statement(
                type=BlockType.SET_VARIABLE, extra={'name': temp},
                value=self._parse_expr_to_ir(value_node)))
        length = Expr(ExprType.LENGTH_OF_STRING, right=make_variable(length_var))
        negative = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.LESS_THAN, left=make_variable(temp),
                           right=make_number(0)))
        negative.body = [Statement(
            type=BlockType.SET_VARIABLE, extra={'name': temp},
            value=make_binary_op('+', length, make_variable(temp)))]
        below = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.LESS_THAN, left=make_variable(temp),
                           right=make_number(0)))
        below.body = [Statement(type=BlockType.SET_VARIABLE,
                                extra={'name': temp}, value=make_number(0))]
        above = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.GREATER_THAN, left=make_variable(temp),
                           right=length))
        above.body = [Statement(type=BlockType.SET_VARIABLE,
                                extra={'name': temp},
                                value=length)]
        self._pending.extend([negative, below, above])
        return make_variable(temp)

    def _string_slice_expr(self, text_node: ast.expr,
                           slice_node: ast.Slice) -> Expr:
        """s[a:b]：先缓存文本与起止下标，再逐字符拼接"""
        text_temp = self._new_temp()
        self._string_vars.add(text_temp)
        self._pending.append(Statement(
            type=BlockType.SET_VARIABLE, extra={'name': text_temp},
            value=self._parse_expr_to_ir(text_node)))
        start = self._clamp_slice_index(slice_node.lower, text_temp, 'zero')
        stop = self._clamp_slice_index(slice_node.upper, text_temp, 'length')
        result = self._new_temp()
        cursor = self._new_temp()
        self._string_vars.add(result)
        loop = Statement(type=BlockType.REPEAT, value=make_binary_op(
            '-', stop, start))
        loop.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=Expr(ExprType.JOIN, left=make_variable(result),
                                 right=Expr(
                                     ExprType.LETTER_OF,
                                     left=make_binary_op(
                                         '+', make_variable(cursor),
                                         make_number(1)),
                                     right=make_variable(text_temp)))),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': cursor}, value=make_number(1)),
        ]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_string('')),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=start),
            loop,
        ])
        return make_variable(result)

    def _new_temp_list(self, prefix: str = '__py_list') -> str:
        """分配一个隐藏列表（Scratch 没有局部列表，统一放到角色列表）"""
        self._temp_serial += 1
        name = f'{prefix}_{self._temp_serial}'
        self.sprite.lists[name] = []
        self._list_vars.add(name)
        return name

    def _capture_pending(self, fn, *args):
        """执行 fn 并把它追加到 self._pending 的语句收集成独立列表"""
        saved = self._pending
        self._pending = []
        try:
            result = fn(*args)
            captured = self._pending
        finally:
            self._pending = saved
        return result, captured

    def _letter_table(self, upper: bool) -> str:
        """大小写字母查找表（隐藏列表，26 项）"""
        name = '__py_upper_letters' if upper else '__py_lower_letters'
        if name not in self.sprite.lists:
            letters = string.ascii_uppercase if upper else string.ascii_lowercase
            self.sprite.lists[name] = list(letters)
            self._list_vars.add(name)
        return name

    def _substring_expr(self, text: Expr, start: Expr, length: Expr) -> Expr:
        """text[start:start+length]（0 起始）；越界部分按 Scratch 语义取空"""
        text_var = self._new_temp('__py_txt')
        start_var = self._new_temp('__py_pos')
        length_var = self._new_temp('__py_len')
        result = self._new_temp('__py_sub')
        self._string_vars.add(text_var)
        self._string_vars.add(result)
        loop = Statement(type=BlockType.REPEAT, value=make_variable(length_var))
        loop.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=Expr(ExprType.JOIN, left=make_variable(result),
                                 right=self._letter_at(text_var, start_var))),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': start_var}, value=make_number(1)),
        ]
        guard = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.GREATER_THAN,
                           left=make_variable(length_var),
                           right=make_number(0)))
        guard.body = [loop]
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': text_var},
                      value=text),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': start_var},
                      value=start),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': length_var},
                      value=length),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_string('')),
            guard,
        ])
        return make_variable(result)

    @staticmethod
    def _letter_at(text_var: str, cursor: str) -> Expr:
        """第 cursor+1 个字符（cursor 为 0 起始游标变量名）"""
        return Expr(ExprType.LETTER_OF,
                    left=make_binary_op('+', make_variable(cursor),
                                        make_number(1)),
                    right=make_variable(text_var))

    def _text_scan_loop(self, text: Expr) -> Tuple[str, str, Statement]:
        """缓存文本并生成「游标 < 文本长度」的扫描循环骨架

        返回 (文本变量, 游标变量, 循环语句)。文本/游标初始化语句已追加到
        self._pending；循环语句由调用方填充循环体后自行追加（可能需要先
        包一层条件保护）。
        """
        text_var = self._new_temp('__py_txt')
        cursor = self._new_temp('__py_idx')
        self._string_vars.add(text_var)
        loop = Statement(
            type=BlockType.REPEAT_UNTIL,
            condition=Expr(ExprType.GREATER_THAN,
                           left=make_variable(cursor),
                           right=Expr(ExprType.LENGTH_OF_STRING,
                                      right=make_variable(text_var))))
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': text_var},
                      value=text),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': cursor},
                      value=make_number(0)),
        ])
        return text_var, cursor, loop

    def _string_case_expr(self, text: Expr, upper: bool) -> Expr:
        """s.upper()/s.lower()：ASCII 字母查表替换，其余字符原样保留

        字母下标同时查大小写两张表取较大值：Scratch 的字符串比较不区分
        大小写，只查单表在区分大小写的运行时里会漏掉已是目标大小写的字符。
        """
        result = self._new_temp('__py_case')
        self._string_vars.add(result)
        self._pending.append(Statement(
            type=BlockType.SET_VARIABLE, extra={'name': result},
            value=make_string('')))
        lower_table = self._letter_table(False)
        upper_table = self._letter_table(True)
        target = upper_table if upper else lower_table
        text_var, cursor, loop = self._text_scan_loop(text)
        char = self._letter_at(text_var, cursor)
        position = self._minmax_pair(
            'max',
            Expr(ExprType.ITEM_NUMBER_OF_LIST, name=lower_table, left=char),
            Expr(ExprType.ITEM_NUMBER_OF_LIST, name=upper_table, left=char))
        mapped = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.GREATER_THAN, left=position,
                           right=make_number(0)))
        mapped.body = [Statement(
            type=BlockType.SET_VARIABLE, extra={'name': result},
            value=Expr(ExprType.JOIN, left=make_variable(result),
                       right=Expr(ExprType.ITEM_OF_LIST, name=target,
                                  left=position)))]
        keep = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.EQUAL, left=position,
                           right=make_number(0)))
        keep.body = [Statement(
            type=BlockType.SET_VARIABLE, extra={'name': result},
            value=Expr(ExprType.JOIN, left=make_variable(result),
                       right=self._letter_at(text_var, cursor)))]
        loop.body = [mapped, keep,
                     Statement(type=BlockType.CHANGE_VARIABLE,
                               extra={'name': cursor}, value=make_number(1))]
        self._pending.append(loop)
        return make_variable(result)

    def _string_strip_expr(self, text: Expr, mode: str = 'strip') -> Expr:
        """s.strip()/lstrip()/rstrip()：按空白字符逐端裁剪"""
        result = self._new_temp('__py_trim')
        self._string_vars.add(result)
        self._pending.append(Statement(
            type=BlockType.SET_VARIABLE, extra={'name': result}, value=text))

        def trim(first: bool) -> Statement:
            index = (make_number(1) if first else
                     Expr(ExprType.LENGTH_OF_STRING,
                          right=make_variable(result)))
            char = Expr(ExprType.LETTER_OF, left=index,
                        right=make_variable(result))
            blank = Expr(ExprType.CONTAINS_STRING,
                         left=make_string(self._WHITESPACE), right=char)
            loop = Statement(
                type=BlockType.REPEAT_UNTIL,
                condition=Expr(
                    ExprType.OR,
                    left=Expr(ExprType.EQUAL, left=make_variable(result),
                              right=make_string('')),
                    right=Expr(ExprType.NOT, right=blank)))
            length = Expr(ExprType.LENGTH_OF_STRING,
                          right=make_variable(result))
            if first:
                sub, stmts = self._capture_pending(
                    self._substring_expr, make_variable(result),
                    make_number(1), make_binary_op('-', length, make_number(1)))
            else:
                sub, stmts = self._capture_pending(
                    self._substring_expr, make_variable(result),
                    make_number(0), make_binary_op('-', length, make_number(1)))
            loop.body = stmts + [
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': result}, value=sub)]
            return loop

        if mode in ('strip', 'lstrip'):
            self._pending.append(trim(True))
        if mode in ('strip', 'rstrip'):
            self._pending.append(trim(False))
        return make_variable(result)

    def _string_replace_expr(self, text: Expr, old: Expr, new: Expr) -> Expr:
        """s.replace(old, new)：逐位扫描，匹配到 old 就整体替换"""
        old_var = self._new_temp('__py_old')
        new_var = self._new_temp('__py_new')
        old_len = self._new_temp('__py_oldlen')
        result = self._new_temp('__py_rep')
        for name in (old_var, new_var, result):
            self._string_vars.add(name)
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': old_var},
                      value=old),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': new_var},
                      value=new),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': old_len},
                      value=Expr(ExprType.LENGTH_OF_STRING,
                                 right=make_variable(old_var))),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_string('')),
        ])
        text_var, cursor, loop = self._text_scan_loop(text)
        sub, sub_stmts = self._capture_pending(
            self._substring_expr, make_variable(text_var),
            make_variable(cursor), make_variable(old_len))
        same = Expr(ExprType.EQUAL, left=sub, right=make_variable(old_var))
        matched = Statement(type=BlockType.IF, condition=same)
        matched.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=Expr(ExprType.JOIN, left=make_variable(result),
                                 right=make_variable(new_var))),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': cursor}, value=make_variable(old_len)),
        ]
        plain = Statement(type=BlockType.IF,
                          condition=Expr(ExprType.NOT, right=same))
        plain.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=Expr(ExprType.JOIN, left=make_variable(result),
                                 right=self._letter_at(text_var, cursor))),
            Statement(type=BlockType.CHANGE_VARIABLE,
                      extra={'name': cursor}, value=make_number(1)),
        ]
        loop.body = sub_stmts + [matched, plain]
        # old 为空串时 Python 会在每个字符间插入 new；这里不支持，避免死循环
        guard = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.GREATER_THAN,
                           left=make_variable(old_len), right=make_number(0)))
        guard.body = [loop]
        self._pending.append(guard)
        return make_variable(result)

    def _string_find_expr(self, text: Expr, needle: Expr) -> Expr:
        """s.find(sub)：返回首个匹配下标，找不到返回 -1"""
        needle_var = self._new_temp('__py_needle')
        needle_len = self._new_temp('__py_needlelen')
        result = self._new_temp('__py_find')
        self._string_vars.add(needle_var)
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': needle_var},
                      value=needle),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': needle_len},
                      value=Expr(ExprType.LENGTH_OF_STRING,
                                 right=make_variable(needle_var))),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': result},
                      value=make_number(-1)),
        ])
        text_var, cursor, loop = self._text_scan_loop(text)
        sub, sub_stmts = self._capture_pending(
            self._substring_expr, make_variable(text_var),
            make_variable(cursor), make_variable(needle_len))
        matched = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.EQUAL, left=sub,
                           right=make_variable(needle_var)))
        matched.body = [Statement(type=BlockType.SET_VARIABLE,
                                  extra={'name': result},
                                  value=make_variable(cursor))]
        plain = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.NOT,
                           right=Expr(ExprType.EQUAL, left=sub,
                                      right=make_variable(needle_var))))
        plain.body = [Statement(type=BlockType.CHANGE_VARIABLE,
                                extra={'name': cursor}, value=make_number(1))]
        loop.body = sub_stmts + [matched, plain]
        # 命中后立即结束扫描
        loop.condition = Expr(
            ExprType.OR, left=loop.condition,
            right=Expr(ExprType.GREATER_THAN, left=make_variable(result),
                       right=make_number(-1)))
        self._pending.append(loop)
        return make_variable(result)

    def _string_affix_expr(self, text: Expr, affix: Expr,
                           prefix: bool) -> Expr:
        """s.startswith(x)/s.endswith(x)：截取等长首尾片段比较"""
        affix_var = self._new_temp('__py_affix')
        self._string_vars.add(affix_var)
        self._pending.append(Statement(
            type=BlockType.SET_VARIABLE, extra={'name': affix_var},
            value=affix))
        length = Expr(ExprType.LENGTH_OF_STRING, right=make_variable(affix_var))
        if prefix:
            start: Expr = make_number(0)
        else:
            start_var = self._new_temp('__py_start')
            self._pending.extend([
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': start_var},
                          value=make_binary_op(
                              '-', Expr(ExprType.LENGTH_OF_STRING, right=text),
                              length)),
                Statement(type=BlockType.IF,
                          condition=Expr(ExprType.LESS_THAN,
                                         left=make_variable(start_var),
                                         right=make_number(0)),
                          body=[]),
            ])
            self._pending[-1].body = [Statement(
                type=BlockType.SET_VARIABLE, extra={'name': start_var},
                value=make_number(0))]
            start = make_variable(start_var)
        sub = self._substring_expr(text, start, length)
        return Expr(ExprType.EQUAL, left=sub, right=make_variable(affix_var))

    def _string_split_list(self, call: ast.Call,
                           target: Optional[str] = None) -> Optional[str]:
        """s.split(sep) -> 列表名；sep 省略时按空白切分

        target 省略时写入隐藏列表。切分语句追加到 self._pending。
        """
        func = call.func
        if not isinstance(func, ast.Attribute) or func.attr != 'split':
            return None
        if len(call.args) > 1 or call.keywords:
            self.warn('split 参数')
            return None
        text = self._parse_expr_to_ir(func.value)
        parts = target or self._new_temp_list('__py_split')
        if target:
            self.sprite.lists[target] = []
            self._list_vars.add(target)
        current = self._new_temp('__py_part')
        self._string_vars.add(current)
        self._pending.extend([
            Statement(type=BlockType.DELETE_ALL_FROM_LIST,
                      extra={'name': parts}),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': current},
                      value=make_string('')),
        ])
        text_var, cursor, loop = self._text_scan_loop(text)
        char = self._letter_at(text_var, cursor)
        advance = Statement(type=BlockType.CHANGE_VARIABLE,
                            extra={'name': cursor}, value=make_number(1))
        if not call.args or (isinstance(call.args[0], ast.Constant)
                             and call.args[0].value is None):
            # 空白切分：连续空白折叠，且不产生空段
            blank = Expr(ExprType.CONTAINS_STRING,
                         left=make_string(self._WHITESPACE), right=char)
            flush = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.NOT,
                               right=Expr(ExprType.EQUAL,
                                          left=make_variable(current),
                                          right=make_string(''))))
            flush.body = [
                Statement(type=BlockType.ADD_TO_LIST,
                          value=make_variable(current),
                          extra={'name': parts}),
                Statement(type=BlockType.SET_VARIABLE,
                          extra={'name': current}, value=make_string('')),
            ]
            space = Statement(type=BlockType.IF, condition=blank)
            space.body = [flush]
            word = Statement(type=BlockType.IF,
                             condition=Expr(ExprType.NOT, right=blank))
            word.body = [Statement(
                type=BlockType.SET_VARIABLE, extra={'name': current},
                value=Expr(ExprType.JOIN, left=make_variable(current),
                           right=char))]
            loop.body = [space, word, advance]
            tail = Statement(
                type=BlockType.IF,
                condition=Expr(ExprType.NOT,
                               right=Expr(ExprType.EQUAL,
                                          left=make_variable(current),
                                          right=make_string(''))))
            tail.body = [Statement(type=BlockType.ADD_TO_LIST,
                                   value=make_variable(current),
                                   extra={'name': parts})]
            self._pending.extend([loop, tail])
            return parts

        if isinstance(call.args[0], ast.Constant) \
                and call.args[0].value == '':
            self.warn('split 空分隔符')
            return None
        sep = self._parse_expr_to_ir(call.args[0])
        sep_var = self._new_temp('__py_sep')
        sep_len = self._new_temp('__py_seplen')
        self._string_vars.add(sep_var)
        self._pending.extend([
            Statement(type=BlockType.SET_VARIABLE, extra={'name': sep_var},
                      value=sep),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': sep_len},
                      value=Expr(ExprType.LENGTH_OF_STRING,
                                 right=make_variable(sep_var))),
        ])
        sub, sub_stmts = self._capture_pending(
            self._substring_expr, make_variable(text_var),
            make_variable(cursor), make_variable(sep_len))
        same = Expr(ExprType.EQUAL, left=sub, right=make_variable(sep_var))
        matched = Statement(type=BlockType.IF, condition=same)
        matched.body = [
            Statement(type=BlockType.ADD_TO_LIST, value=make_variable(current),
                      extra={'name': parts}),
            Statement(type=BlockType.SET_VARIABLE, extra={'name': current},
                      value=make_string('')),
            Statement(type=BlockType.CHANGE_VARIABLE, extra={'name': cursor},
                      value=make_variable(sep_len)),
        ]
        plain = Statement(type=BlockType.IF,
                          condition=Expr(ExprType.NOT, right=same))
        plain.body = [
            Statement(type=BlockType.SET_VARIABLE, extra={'name': current},
                      value=Expr(ExprType.JOIN, left=make_variable(current),
                                 right=char)),
            advance,
        ]
        loop.body = sub_stmts + [matched, plain]
        # 分隔符为空时无法推进游标，直接跳过循环（结果为单段空串）
        guard = Statement(
            type=BlockType.IF,
            condition=Expr(ExprType.GREATER_THAN,
                           left=make_variable(sep_len), right=make_number(0)))
        guard.body = [loop]
        self._pending.extend([
            guard,
            Statement(type=BlockType.ADD_TO_LIST, value=make_variable(current),
                      extra={'name': parts}),
        ])
        return parts

    def _string_method_expr(self, call: ast.Call) -> Optional[Expr]:
        """把字符串方法调用转成 IR 表达式（语句追加到 self._pending）"""
        func = call.func
        if not isinstance(func, ast.Attribute):
            return None
        method = func.attr
        if method not in ('upper', 'lower', 'strip', 'lstrip', 'rstrip',
                          'replace', 'find', 'startswith', 'endswith'):
            return None
        if call.keywords:
            self.warn(f'字符串方法 {method} 关键字参数')
            return make_string('')
        text = self._parse_expr_to_ir(func.value)
        if method in ('upper', 'lower'):
            if call.args:
                self.warn(f'字符串方法 {method} 参数')
                return text
            return self._string_case_expr(text, method == 'upper')
        if method in ('strip', 'lstrip', 'rstrip'):
            if call.args:
                self.warn(f'字符串方法 {method} 参数')
                return text
            return self._string_strip_expr(text, method)
        if method == 'replace':
            if len(call.args) != 2:
                self.warn('字符串方法 replace 参数')
                return text
            old = self._parse_expr_to_ir(call.args[0])
            new = self._parse_expr_to_ir(call.args[1])
            return self._string_replace_expr(text, old, new)
        if method == 'find':
            if not call.args:
                self.warn('字符串方法 find 参数')
                return make_number(-1)
            needle = self._parse_expr_to_ir(call.args[0])
            return self._string_find_expr(text, needle)
        if not call.args:
            self.warn(f'字符串方法 {method} 参数')
            return make_boolean(False)
        affix = self._parse_expr_to_ir(call.args[0])
        return self._string_affix_expr(text, affix, method == 'startswith')

    def _joined_str(self, node: ast.JoinedStr) -> Expr:
        """f-string -> 连接积木（支持 .Nf 格式说明）"""
        parts: List[Expr] = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(make_string(str(value.value)))
            elif isinstance(value, ast.FormattedValue):
                expr = self._parse_expr_to_ir(value.value)
                if value.format_spec is not None:
                    formatted = self._format_expr(expr, value.format_spec)
                    if formatted is None:
                        self.warn('f-string 格式说明')
                    else:
                        expr = formatted
                parts.append(expr)
            else:
                self.warn('f-string')
        if not parts:
            return make_string('')
        result = parts[0]
        for part in parts[1:]:
            result = Expr(ExprType.JOIN, left=result, right=part)
        return result

    def _format_expr(self, expr: Expr, spec_node: ast.AST) -> Optional[Expr]:
        """f-string 格式说明 -> Scratch 表达式

        只支持 ``:.Nf``：四舍五入到 N 位小数（Scratch 会省略末尾的 0）。
        """
        spec = ''
        if isinstance(spec_node, ast.JoinedStr) \
                and all(isinstance(item, ast.Constant) for item in spec_node.values):
            spec = ''.join(str(item.value) for item in spec_node.values)
        matched = re.fullmatch(r'\.(\d+)f', spec)
        if matched:
            factor = 10 ** int(matched.group(1))
            return make_binary_op(
                '/', Expr(ExprType.ROUND,
                          right=make_binary_op('*', expr,
                                               make_number(factor))),
                make_number(factor))
        if spec in ('', 'd', 's'):
            return expr
        return None

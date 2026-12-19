# -*- coding: utf-8 -*-
"""命令行调试器的控制核心。

解释器在每个语句执行前调用 :meth:`DebugController.before_statement`，
调试器负责：

- 统计与 trace 环形缓冲；
- 断点判断（opcode / 角色 / block id / 条件）；
- 暂停、继续、单步积木、单帧；
- 线程、调用栈、变量、watch、执行统计与错误上下文。

暂停通过独立的 ``threading.Condition`` 实现，不修改运行时的调度逻辑：
被暂停的脚本线程仍然持有执行权，其他脚本无法继续，但 pygame 主循环
照常渲染与响应窗口事件。
"""

from __future__ import annotations

import ast
import collections
import posixpath
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ir import Statement, sanitize_name


def describe_statement(stmt: Optional[Statement]) -> str:
    """把语句转成便于阅读的一行描述"""
    if stmt is None:
        return "?"
    opcode = str(stmt.extra.get("opcode") or "")
    label = opcode or stmt.type.name.lower()
    detail = ""
    for key in ("proccode", "name", "message", "attr"):
        value = stmt.extra.get(key)
        if value:
            detail = f" {value}"
            break
    return f"{label}{detail}"


def statement_opcode(stmt: Optional[Statement]) -> str:
    if stmt is None:
        return ""
    return str(stmt.extra.get("opcode") or stmt.type.name.lower())


def statement_block_id(stmt: Optional[Statement]) -> str:
    if stmt is None:
        return ""
    return str(stmt.extra.get("block_id") or "")


def _normalize_source_path(path: str) -> str:
    # 仅规范化显示和匹配用的标签，不访问文件系统。
    return posixpath.normpath(path.replace("\\", "/"))


def _parse_source_breakpoint(value: str) -> Tuple[str, int]:
    path, sep, line = value.rpartition(":")
    path = path.strip()
    try:
        line_number = int(line)
    except ValueError:
        line_number = 0
    if not sep or not path or line_number < 1:
        raise ValueError("源码断点格式应为 FILE:LINE（行号必须为正整数）")
    return _normalize_source_path(path), line_number


class DebugController:
    """调试控制核心（线程安全）"""

    def __init__(self, interpreter, runtime, project,
                 trace_size: int = 2000, trace_print: bool = False, *,
                 source_map: Optional[dict] = None,
                 source_texts: Optional[dict] = None, error_output=None):
        self.error_output = error_output
        self._source_map = {
            block_id: (_normalize_source_path(path), line, column)
            for block_id, (path, line, column) in (source_map or {}).items()
        }
        self._source_lines = {
            _normalize_source_path(path): text.splitlines()
            for path, text in (source_texts or {}).items()
        }
        self.interpreter = interpreter
        self.runtime = runtime
        self.project = project
        self.trace_print = trace_print
        # 交互模式下断点会暂停等待命令；非交互模式只报告一次并继续
        self.interactive = True

        self.cond = threading.Condition()
        self.paused = False
        self.mode = "run"
        self.step_tid: Optional[int] = None
        self.step_depth = 0
        self.stopped = False
        self.frame_target: Optional[int] = None
        self._stop = False

        self.breakpoints: List[dict] = []
        self.trace = collections.deque(maxlen=max(16, int(trace_size)))
        self.watches: List[str] = []
        self.stats = collections.Counter()
        self.sprite_stats = collections.Counter()
        self.errors = collections.deque(maxlen=50)
        self.threads: Dict[int, Any] = {}
        self.last_state = None
        self.last_stmt: Optional[Statement] = None
        self._seq = 0
        self._print_lock = threading.Lock()
        self._pause_reported = False

    # ===================== 生命周期 =====================

    def thread_started(self, state) -> None:
        with self.cond:
            self.threads[state.tid] = state

    def thread_finished(self, state) -> None:
        with self.cond:
            if self.threads.get(state.tid) is state:
                self.threads.pop(state.tid, None)
            if self.step_tid == state.tid:
                self.step_tid = None
                self.paused = True
                self.mode = "pause"

    def shutdown(self) -> None:
        """释放所有暂停中的线程；CLI 退出时必须先调用"""
        with self.cond:
            self._stop = True
            self.paused = self.stopped = False
            self.step_tid = self.frame_target = None
            self.mode = "run"
            self.cond.notify_all()

    # ===================== 语句钩子 =====================

    def before_statement(self, state, stmt: Statement) -> None:
        """每个语句执行前调用；可能阻塞在暂停状态"""
        opcode = statement_opcode(stmt)
        sprite_name = getattr(state.sprite, "name", "?")
        self.stats[opcode] += 1
        self.sprite_stats[sprite_name] += 1

        self._seq += 1
        record = (
            self._seq,
            time.time(),
            state.tid,
            self.runtime.frame,
            f"{sprite_name}#clone" if getattr(state.sprite, "_is_clone", False)
            else sprite_name,
            opcode,
            statement_block_id(stmt),
            describe_statement(stmt),
            state.script_title,
            self._statement_source(stmt),
        )
        self.trace.append(record)
        if self.trace_print:
            source = f" source={record[9]}" if record[9] else ""
            self._emit(
                f"[trace] f{record[3]} {record[4]} {record[5]} "
                f"({record[6] or '-'}){source}")

        with self.cond:
            if self._stop:
                return
            self.last_state = state
            self.last_stmt = stmt
            hit = self._match_breakpoints(state, stmt)
            depth = len(state.frames)
            reason = None
            if hit is not None:
                if self.interactive:
                    reason = hit
                else:
                    self._emit(f"[vm] 断点命中（非交互模式，继续）: {hit}")
            if self.step_tid == state.tid and (
                self.mode == "step" or
                (self.mode == "next" and depth <= self.step_depth) or
                (self.mode == "out" and depth < self.step_depth)
            ):
                reason = reason or self.mode
            if reason is not None or self.paused or (
                self.frame_target is not None and self.runtime.frame >= self.frame_target
            ):
                self.mode = "pause"
                self.step_tid = None
                self.frame_target = None
                self.stopped = True
                self.paused = True
                self._pause_reported = False
                self._report_pause(state, stmt, reason=reason or "暂停")
                self.cond.notify_all()
                while self.stopped and not self._stop:
                    self.cond.wait()

    # ===================== 断点 =====================

    def add_breakpoint(self, kind: str, value: Any, *, once: bool = False,
                       ignore: int = 0) -> dict:
        kind = str(kind).lower()
        if kind not in ("opcode", "sprite", "block", "cond", "source"):
            raise ValueError(f"未知断点类型: {kind}")
        entry = {
            "kind": kind,
            "value": value,
            "enabled": True,
            "hits": 0,
            "label": f"{kind}: {value}",
            "once": bool(once),
            "ignore": max(0, int(ignore)),
        }
        if kind == "cond":
            entry["code"] = self._compile_expression(str(value))
        elif kind == "source":
            entry["source"] = _parse_source_breakpoint(str(value))
            if not self._source_map:
                raise ValueError("当前会话没有 ScPython 源码映射")
        with self.cond:
            self.breakpoints.append(entry)
        return entry

    def set_breakpoint_enabled(self, index: Any, enabled: bool) -> bool:
        try:
            position = int(index) - 1
        except (TypeError, ValueError):
            return False
        if not 0 <= position < len(self.breakpoints):
            return False
        self.breakpoints[position]["enabled"] = bool(enabled)
        return True

    def delete_breakpoint(self, index: Any) -> bool:
        """index 为 1 起始编号；'all' 清空"""
        if isinstance(index, str) and index.lower() in ("all", "*"):
            self.breakpoints.clear()
            return True
        try:
            position = int(index) - 1
        except (TypeError, ValueError):
            return False
        if 0 <= position < len(self.breakpoints):
            self.breakpoints.pop(position)
            return True
        return False

    def _match_breakpoints(self, state, stmt: Statement) -> Optional[str]:
        if not self.breakpoints:
            return None
        opcode = statement_opcode(stmt).lower()
        block_id = statement_block_id(stmt)
        sprite_name = getattr(state.sprite, "name", "")
        is_clone = bool(getattr(state.sprite, "_is_clone", False))
        sprite_key = f"{sprite_name}#clone" if is_clone else sprite_name
        for entry in self.breakpoints:
            if not entry["enabled"]:
                continue
            kind = entry["kind"]
            value = entry["value"]
            matched = False
            if kind == "opcode":
                wanted = {item.strip().lower()
                          for item in str(value).split(",") if item.strip()}
                matched = opcode in wanted
            elif kind == "sprite":
                matched = sprite_key == str(value) or sprite_name == str(value)
            elif kind == "block":
                matched = block_id == str(value)
            elif kind == "source":
                location = self._source_map.get(block_id)
                matched = location is not None and location[:2] == entry["source"]
            elif kind == "cond":
                matched = self._eval_condition(entry["code"], state, stmt)
            if matched:
                entry["hits"] += 1
                if entry["hits"] <= entry["ignore"]:
                    continue
                if entry["once"]:
                    entry["enabled"] = False
                return entry["label"]
        return None

    @staticmethod
    def _compile_expression(expression: str):
        if len(expression) > 1024:
            raise ValueError("调试表达式过长")
        tree = ast.parse(expression, mode="eval")
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if (not isinstance(node.func, ast.Name)
                        or node.func.id not in ("var", "lst", "len")
                        or node.keywords or len(node.args) != 1):
                    raise ValueError("只允许 var(name)、lst(name) 和 len(value)")
            elif not isinstance(node, (
                    ast.Expression, ast.Constant, ast.Name, ast.Load,
                    ast.Subscript, ast.BoolOp, ast.And, ast.Or,
                    ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
                    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt,
                    ast.GtE, ast.In, ast.NotIn)):
                raise ValueError(f"不支持的调试表达式语法: {type(node).__name__}")
        return compile(tree, "<scratch-watch>", "eval")

    def _eval_condition(self, code, state, stmt: Statement) -> bool:
        env = self._base_env(state.sprite, state, stmt)
        try:
            return bool(eval(code, {"__builtins__": {}}, env))
        except Exception as error:
            self._emit(f"[debug] 条件断点求值失败: {error}")
            return False

    # ===================== 控制命令 =====================

    def pause(self) -> None:
        with self.cond:
            if self.paused:
                return
            self.paused = True
            self.mode = "pause"
            self.step_tid = self.frame_target = None
            self._pause_reported = False
            self.cond.notify_all()
        self._emit("[debug] 已请求暂停，等待下一个积木边界")

    def resume(self) -> None:
        with self.cond:
            self.paused = self.stopped = False
            self.mode = "run"
            self.step_tid = None
            self.frame_target = None
            self.cond.notify_all()
        self._emit("[debug] 继续运行")

    def step_block(self, mode: str = "step") -> bool:
        if mode not in ("step", "next", "out"):
            raise ValueError(f"未知步进模式: {mode}")
        with self.cond:
            if not self.stopped:
                self._emit("[debug] 需要先停在积木边界")
                return False
            depth = len(self.last_state.frames)
            if mode == "out" and depth <= 1:
                self._emit("[debug] 当前不在自制积木内")
                return False
            self.step_tid = self.last_state.tid
            self.step_depth = depth
            self.mode = mode
            self.paused = self.stopped = False
            self.cond.notify_all()
            return True

    def step_frame(self) -> None:
        """放行脚本，到目标帧的首个可用积木边界停下。"""
        with self.cond:
            self.mode = "step_frame"
            self.frame_target = self.runtime.frame + 1
            self.step_tid = None
            self.paused = self.stopped = False
            self.cond.notify_all()

    def location(self) -> dict:
        with self.cond:
            mode = "stopped" if self.stopped else (
                "pause_requested" if self.paused else self.mode)
            result = {"status": mode, "frame": self.runtime.frame}
            if self.stopped:
                result.update(thread=self.last_state.tid,
                              sprite=self.last_state.sprite.name,
                              block_id=statement_block_id(self.last_stmt),
                              opcode=statement_opcode(self.last_stmt),
                              depth=len(self.last_state.frames),
                              source=self._statement_source(self.last_stmt),
                              source_column=self._source_map.get(
                                  statement_block_id(self.last_stmt), ("", 0, 0))[2],
                              source_context=self._source_context(self.last_stmt))
            return result

    # ===================== 查询 =====================

    def _statement_source(self, stmt: Optional[Statement]) -> str:
        location = self._source_map.get(statement_block_id(stmt))
        return f"{location[0]}:{location[1]}" if location else ""

    def _source_context(self, stmt: Optional[Statement], radius: int = 2) -> List[str]:
        location = self._source_map.get(statement_block_id(stmt))
        if location is None:
            return []
        path, line, _ = location
        lines = self._source_lines.get(path, ())
        start = max(1, line - radius)
        end = min(len(lines), line + radius)
        return [f"{number}: {lines[number - 1]}" for number in range(start, end + 1)]

    def _report_pause(self, state, stmt, reason: str = "") -> None:
        with self.cond:
            if self._pause_reported:
                return
            self._pause_reported = True
        opcode = statement_opcode(stmt)
        block_id = statement_block_id(stmt)
        sprite_name = getattr(state.sprite, "name", "?")
        if getattr(state.sprite, "_is_clone", False):
            sprite_name += "#clone"
        suffix = f" [{reason}]" if reason else ""
        source = self._statement_source(stmt)
        location = f", source={source}" if source else ""
        self._emit(
            f"[vm] 暂停{suffix}: {sprite_name} {describe_statement(stmt)} "
            f"(block={block_id or '-'}, frame={self.runtime.frame}, "
            f"thread={state.tid}{location})")

    def active_states(self) -> List[Any]:
        with self.cond:
            return list(self.threads.values())

    def call_stacks(self) -> Dict[int, List[str]]:
        result = {}
        for state in self.active_states():
            result[state.tid] = [frame.title for frame in state.frames]
        return result

    def thread_list(self) -> List[dict]:
        now = time.time()
        threads = []
        for state in self.active_states():
            threads.append({
                "tid": state.tid,
                "sprite": getattr(state.sprite, "name", "?"),
                "is_clone": bool(getattr(state.sprite, "_is_clone", False)),
                "script": state.script_title,
                "block": describe_statement(state.block),
                "steps": state.steps,
                "depth": len(state.frames),
                "elapsed": max(0.0, now - state.started),
            })
        return threads

    def recent_trace(self, count: int = 20) -> List[dict]:
        items = list(self.trace)[-max(1, int(count)):]
        return [
            {
                "seq": item[0],
                "time": item[1],
                "tid": item[2],
                "frame": item[3],
                "sprite": item[4],
                "opcode": item[5],
                "block_id": item[6],
                "block": item[7],
                "script": item[8],
                "source": item[9],
            }
            for item in items
        ]

    def stats_report(self) -> dict:
        return {
            "total_steps": sum(self.stats.values()),
            "opcodes": dict(self.stats.most_common()),
            "sprites": dict(self.sprite_stats.most_common()),
            "frames": self.runtime.frame,
            "elapsed": self.runtime.elapsed(),
            "threads": len(self.threads),
            "clones": sum(1 for sprite in self.runtime.sprites
                          if getattr(sprite, "_is_clone", False)),
            "errors": len(self.errors),
        }

    # ===================== 变量 / watch =====================

    def dump_variables(self, sprite_name: Optional[str] = None) -> List[dict]:
        result = []
        for sprite_ir, sprite in self.interpreter.iter_sprites():
            name = getattr(sprite, "name", "?")
            if sprite_name and name != sprite_name:
                continue
            entry = {
                "name": name,
                "is_clone": bool(getattr(sprite, "_is_clone", False)),
                "variables": {},
                "lists": {},
            }
            for var_name, attr in sprite_ir.variable_attrs.items():
                try:
                    entry["variables"][var_name] = getattr(sprite, attr)
                except Exception as error:
                    entry["variables"][var_name] = f"<error: {error}>"
            for list_name, attr in sprite_ir.list_attrs.items():
                try:
                    entry["lists"][list_name] = list(getattr(sprite, attr))
                except Exception as error:
                    entry["lists"][list_name] = f"<error: {error}>"
            result.append(entry)
        return result

    def add_watch(self, expression: str) -> None:
        self.watches.append(expression)

    def eval_watches(self) -> List[Tuple[str, Any]]:
        results = []
        with self.cond:
            state = self.last_state if self.stopped else None
            stmt = self.last_stmt if state is not None else None
            sprite = state.sprite if state is not None else self._default_sprite()
        for expression in self.watches:
            try:
                code = self._compile_expression(expression)
                env = self._base_env(sprite, state, stmt)
                value = eval(code, {"__builtins__": {}}, env)
            except Exception as error:
                value = f"<error: {error}>"
            results.append((expression, value))
        return results

    def _default_sprite(self):
        sprites = list(getattr(self.runtime, "sprites", ()))
        for sprite in sprites:
            if not getattr(sprite, "is_stage", False):
                return sprite
        return sprites[0] if sprites else None

    def _base_env(self, sprite, state, stmt) -> dict:
        env = {
            "sprite": getattr(sprite, "name", ""),
            "frame": self.runtime.frame,
            "opcode": statement_opcode(stmt),
            "block_id": statement_block_id(stmt),
            "var": lambda name: self._read_var(sprite, name),
            "lst": lambda name: self._read_list(sprite, name),
            "len": len,
        }
        if state is not None:
            env["thread"] = state.tid
        return env

    def _read_var(self, sprite, name: str) -> Any:
        if sprite is None:
            return 0
        targets = [sprite]
        stage = getattr(self.runtime, "stage_sprite", None)
        if stage is not None and stage is not sprite:
            targets.append(stage)
        for target in targets:
            sprite_ir = getattr(type(target), "VM_IR", None)
            attr = sprite_ir.variable_attrs.get(str(name)) \
                if sprite_ir is not None else None
            if attr is not None:
                return getattr(target, attr, 0)
        return getattr(sprite, sanitize_name(str(name), "var"), 0)

    def _read_list(self, sprite, name: str) -> list:
        if sprite is None:
            return []
        targets = [sprite]
        stage = getattr(self.runtime, "stage_sprite", None)
        if stage is not None and stage is not sprite:
            targets.append(stage)
        for target in targets:
            sprite_ir = getattr(type(target), "VM_IR", None)
            attr = sprite_ir.list_attrs.get(str(name)) \
                if sprite_ir is not None else None
            if attr is not None:
                try:
                    return list(getattr(target, attr))
                except Exception:
                    return []
        try:
            return list(getattr(sprite, sanitize_name(str(name), "lst")))
        except Exception:
            return []

    # ===================== 错误 =====================

    def record_error(self, state, stmt: Optional[Statement],
                     error: BaseException) -> None:
        sprite_name = getattr(getattr(state, "sprite", None), "name", "?")
        record = {
            "time": time.time(),
            "sprite": sprite_name,
            "opcode": statement_opcode(stmt),
            "block_id": statement_block_id(stmt),
            "message": f"{type(error).__name__}: {error}",
            "block": describe_statement(stmt),
            "source": self._statement_source(stmt),
        }
        self.errors.append(record)
        source = f", source={record['source']}" if record['source'] else ""
        self._emit(
            f"[vm] 执行错误: {record['sprite']} {record['block']} "
            f"(block={record['block_id'] or '-'}{source}): {record['message']}",
            file=self.error_output)

    # ===================== 输出 =====================

    def _emit(self, message: str, *, file=None) -> None:
        with self._print_lock:
            print(message, file=file, flush=True)

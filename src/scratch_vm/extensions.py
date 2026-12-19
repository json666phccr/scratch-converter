"""显式加载用户信任的同进程 Python 扩展，不提供沙箱。"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4


class ExtensionLoadError(Exception):
    """本地扩展文件读取、执行或注册失败。"""

    def __init__(self, path, message):
        self.path = path
        super().__init__(f"{path}: {message}")


class ExtensionRegistry:
    """逐 VM、按完整且区分大小写的 opcode 注册回调。"""

    def __init__(self):
        self._callbacks = {}

    def register(self, opcode, callback):
        """注册 ``callback(inputs, fields)``；重复的 opcode 抛出 ValueError。"""
        if not isinstance(opcode, str):
            raise TypeError("扩展 opcode 必须是字符串")
        prefix, _, name = opcode.partition("_")
        if not prefix or not name or any(char.isspace() for char in opcode):
            raise ValueError(f"需要完整扩展 opcode: {opcode!r}")
        if opcode in self._callbacks:
            raise ValueError(f"重复注册扩展 opcode: {opcode}")
        if not callable(callback):
            raise TypeError(f"扩展 {opcode} 的回调必须可调用")
        self._callbacks[opcode] = callback

    def get(self, opcode):
        return self._callbacks.get(opcode)

    def load(self, path):
        """执行显式指定的本地 .py 文件，再调用其中的 register(registry)。"""
        module_name = f"_scratch_vm_extension_{uuid4().hex}"
        try:
            file = Path(path)
            path_text = str(path)
            if "://" in path_text or path_text.startswith(("\\\\", "//")) \
                    or file.suffix.lower() != ".py":
                raise ValueError("扩展必须是本地 .py 文件")
            file = file.resolve(strict=True)
            if str(file).startswith(("\\\\", "//")) or not file.is_file():
                raise ValueError("扩展必须是本地 .py 文件")
            loader = SourceFileLoader(module_name, str(file))
            spec = spec_from_file_location(module_name, file, loader=loader)
            module = module_from_spec(spec)
            sys.modules[module_name] = module
            loader.exec_module(module)
            register = getattr(module, "register", None)
            if not callable(register):
                raise TypeError("扩展文件必须定义 register(registry)")
            # 只在文件的注册入口成功返回后提交，失败不会留下部分回调。
            staged = ExtensionRegistry()
            staged._callbacks.update(self._callbacks)
            register(staged)
            self._callbacks.update(staged._callbacks)
        except (Exception, SystemExit) as error:
            sys.modules.pop(module_name, None)
            raise ExtensionLoadError(path, f"{type(error).__name__}: {error}") from error

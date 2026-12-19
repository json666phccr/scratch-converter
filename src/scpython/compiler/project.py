# -*- coding: utf-8 -*-
"""工程编译：角色发现、宏合并、资产/扩展/注释加载与导出校验"""

from __future__ import annotations


import ast
import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from ir import (
    BlockType, Expr, ExprType, ProjectIR, SpriteIR, Statement,
    make_boolean, make_number, make_string, make_variable,
    sanitize_name,
)
from ..assets import AssetLibrary
from ..errors import ScPythonError, ScPythonSyntaxError
from ..extensions import (
    ExtensionBlock, ExtensionRegistry, bind_extension_args,
    builtin_extension,
)
from .analyzer import ModuleAnalyzer, analyze_macros
from .model import FunctionInfo, ModuleInfo
from .role import RoleBuilder


class ProjectCompiler:
    """扫描工程目录并编译为 ProjectIR"""

    def __init__(self, project_root: str, verbose: bool = False):
        self.project_root = os.path.abspath(project_root)
        self.verbose = verbose
        self.warnings: List[str] = []
        self.assets: Dict[str, bytes] = {}
        self.costume_meta = self._load_costume_meta()
        self.asset_library = AssetLibrary(
            self.project_root, self.assets, costume_meta=self.costume_meta)
        self.extensions = ExtensionRegistry(self.project_root)
        self.stage_vars: Dict[str, Any] = {}
        self.stage_var_ids: Dict[str, str] = {}
        self.stage_lists: Dict[str, List[Any]] = {}
        self.stage_list_ids: Dict[str, str] = {}
        self.stage_var_alias: Dict[str, str] = {}
        self.stage_list_alias: Dict[str, str] = {}
        self.declared_extensions: set = set()
        self.used_extensions: set = set()
        self.last_project: Optional[ProjectIR] = None
        self.source_texts: Dict[str, str] = {}

    # ---------- 扫描 ----------

    def find_stage(self) -> str:
        candidates = []
        for entry in os.listdir(self.project_root):
            path = os.path.join(self.project_root, entry)
            if not os.path.isfile(path) or not entry.lower().endswith(
                    '.scpy'):
                continue
            if os.path.splitext(entry)[0].lower() == 'stage':
                candidates.append(path)
        if not candidates:
            raise ScPythonError(
                "工程根目录缺少舞台文件 stage.scpy", path=self.project_root)
        if len(candidates) > 1:
            raise ScPythonError(
                "工程根目录只能有一个舞台文件 stage.scpy",
                path=self.project_root)
        return candidates[0]

    def find_macros(self) -> str:
        path = os.path.join(self.project_root, 'macros.scpy')
        return path if os.path.isfile(path) else ''

    def _load_costume_meta(self) -> Dict[str, dict]:
        """读取 costume_meta.json：md5ext -> 旋转中心/分辨率"""
        path = os.path.join(self.project_root, 'costume_meta.json')
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError) as error:
            raise ScPythonError(
                f"costume_meta.json 解析失败: {error}", path=path) from error
        if not isinstance(data, dict):
            raise ScPythonError(
                "costume_meta.json 必须是 {md5ext: 元数据} 对象", path=path)
        return {str(name): value for name, value in data.items()
                if isinstance(value, dict)}

    def _load_extension_urls(self) -> Dict[str, str]:
        """读取 TurboWarp 第三方扩展 URL（extension_urls.json）"""
        path = os.path.join(self.project_root, 'extension_urls.json')
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError) as error:
            raise ScPythonError(
                f"extension_urls.json 解析失败: {error}", path=path) from error
        if not isinstance(data, dict):
            raise ScPythonError(
                "extension_urls.json 必须是 {扩展ID: URL} 对象", path=path)
        return {str(name): str(url) for name, url in data.items() if url}

    def _load_comments(self) -> Dict[str, List[dict]]:
        """读取 comments.json：角色/舞台名 -> 注释记录"""
        path = os.path.join(self.project_root, 'comments.json')
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError) as error:
            raise ScPythonError(
                f"comments.json 解析失败: {error}", path=path) from error
        if not isinstance(data, dict):
            raise ScPythonError(
                "comments.json 必须是 {角色名: [注释, ...]} 对象", path=path)
        result: Dict[str, List[dict]] = {}
        for target, records in data.items():
            if not isinstance(records, list):
                continue
            clean = [record for record in records
                     if isinstance(record, dict) and record.get('text')]
            if clean:
                result[str(target)] = clean
        return result

    def find_roles(self, stage_path: str) -> List[Tuple[str, str]]:
        roles = []
        stage_abs = os.path.abspath(stage_path)
        macros_abs = os.path.abspath(self.find_macros()) \
            if self.find_macros() else ''
        for root, dirs, files in os.walk(self.project_root):
            dirs[:] = sorted(
                name for name in dirs
                if name not in ('assets', '__pycache__')
                and not name.startswith('.'))
            for filename in sorted(files):
                if not filename.lower().endswith('.scpy'):
                    continue
                path = os.path.abspath(os.path.join(root, filename))
                if path == stage_abs or path == macros_abs:
                    continue
                stem = os.path.splitext(filename)[0].lower()
                if stem == 'macros':
                    self.warnings.append(
                        f"忽略子目录中的宏文件: {path}")
                    continue
                if stem == 'stage':
                    raise ScPythonError(
                        "舞台文件 stage.scpy 只能放在工程根目录",
                        path=path)
                rel = os.path.relpath(path, self.project_root)
                rel_no_ext = os.path.splitext(rel)[0]
                parts = rel_no_ext.replace('\\', '/').split('/')
                name = '//'.join(parts)
                roles.append((path, name))
        return roles

    # ---------- 宏 ----------

    def merge_macros(self, module: ModuleInfo,
                     macros: Dict[str, FunctionInfo]) -> None:
        if not macros:
            return
        # init 中 macros = [...] 强制保留（导入工程的未调用积木）
        used = set(module.meta.get('force_macros') or ())

        def scan(node):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(
                        sub.func, ast.Name) and sub.func.id in macros:
                    used.add(sub.func.id)

        scan(module.tree)
        changed = True
        while changed:
            changed = False
            for name in list(used):
                info = macros[name]
                before = len(used)
                scan(info.node)
                if len(used) != before:
                    changed = True

        for name in sorted(used):
            if name in module.functions:
                continue
            info = macros[name]
            module.functions[name] = info
            module.source_order.insert(0, ('def', info))
            self._infer_macro_symbols(module, info.node)

    def _infer_macro_symbols(self, module: ModuleInfo,
                             node: ast.FunctionDef) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign):
                for target in sub.targets:
                    if isinstance(target, ast.Name):
                        module.declared_vars.add(target.id)
                        module.variables.setdefault(target.id, 0)
                    elif isinstance(target, ast.Subscript) and isinstance(
                            target.value, ast.Name):
                        module.declared_lists.add(target.value.id)
            elif isinstance(sub, ast.For) and isinstance(
                    sub.iter, ast.Name):
                module.declared_lists.add(sub.iter.id)

    # ---------- 编译 ----------

    def compile(self) -> ProjectIR:
        if self.last_project is not None:
            return self.last_project
        if not os.path.isdir(self.project_root):
            raise ScPythonError(
                f"工程目录不存在: {self.project_root}",
                path=self.project_root)
        stage_path = self.find_stage()
        macros_path = self.find_macros()
        macros = analyze_macros(macros_path) if macros_path else {}

        stage_module = ModuleAnalyzer(
            stage_path, 'stage.scpy', True).analyze(self.source_texts)
        self.merge_macros(stage_module, macros)
        self.declared_extensions.update(stage_module.extensions)

        project = ProjectIR()
        project.extensions = set()
        project.extension_urls = self._load_extension_urls()
        project.comments = self._load_comments()
        project.meta = {
            'semver': '3.0.0',
            # 必须是 x.y.z 或 x.y.z-suffix；TurboWarp 会按该正则校验
            'vm': '0.11.0',
            'agent': 'ScPython exporter',
        }

        stage_builder = RoleBuilder(stage_module, 0, self)
        stage_sprite = stage_builder.build()
        project.add_sprite(stage_sprite)
        self.used_extensions.update(stage_builder.used_extensions)

        role_specs = self.find_roles(stage_path)
        for index, (path, name) in enumerate(role_specs, 1):
            rel_path = os.path.relpath(path, self.project_root)
            module = ModuleAnalyzer(path, rel_path, False).analyze(self.source_texts)
            # init 中显式写的 name 优先于文件名
            module.name = module.meta.get('name') or name
            self.merge_macros(module, macros)
            self.declared_extensions.update(module.extensions)
            builder = RoleBuilder(module, index, self)
            sprite = builder.build()
            self.used_extensions.update(builder.used_extensions)
            project.add_sprite(sprite)

        project.assets = self.assets
        project.extensions = self.declared_extensions | self.used_extensions
        project.warnings = {}
        self.last_project = project
        return project

    def export(self, output_path: str, *, source_map=None) -> str:
        from scratch_writer import write_scratch_project

        project = self.compile()
        data = write_scratch_project(project, source_map=source_map)
        validate_sb3_json(data, output_path)
        # 舞台背景/角色资源已经由 write_project 写入 costumes/sounds；
        # 这里只负责把资源字节写入 sb3。
        output_path = os.path.abspath(output_path)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        if output_path.lower().endswith('.json'):
            with open(output_path, 'w', encoding='utf-8') as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False)
            return output_path

        import zipfile
        with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                'project.json',
                json.dumps(data, ensure_ascii=False))
            for name, content in self.assets.items():
                archive.writestr(name, content)
        return output_path


_SB3_VERSION_RE = re.compile(r'^(\d+\.\d+\.\d+)(-.+)?$')


def validate_sb3_json(data: dict, path: str = '') -> None:
    """校验 Scratch/TurboWarp 加载 sb3 时会检查的关键结构。

    主要防止 ``meta.vm`` 之类的小问题导致整个项目无法打开。
    不追求完整 JSON Schema，只覆盖必需字段与类型。
    """
    if not isinstance(data, dict):
        raise ScPythonError("project.json 顶层必须是对象", path=path)
    meta = data.get('meta')
    if not isinstance(meta, dict):
        raise ScPythonError("project.json 缺少 meta", path=path)
    vm = meta.get('vm')
    if not isinstance(vm, str) or not _SB3_VERSION_RE.match(vm):
        raise ScPythonError(
            f"meta.vm 必须是 x.y.z（可带 -suffix），当前为 {vm!r}",
            path=path)
    semver = meta.get('semver')
    if not isinstance(semver, str) or not _SB3_VERSION_RE.match(semver):
        raise ScPythonError(
            f"meta.semver 必须是 x.y.z（可带 -suffix），当前为 {semver!r}",
            path=path)

    targets = data.get('targets')
    if not isinstance(targets, list) or not targets:
        raise ScPythonError("targets 必须是非空数组", path=path)
    if not targets[0].get('isStage'):
        raise ScPythonError("targets[0] 必须是舞台", path=path)

    common = ('isStage', 'name', 'variables', 'lists', 'broadcasts',
              'blocks', 'comments', 'currentCostume', 'costumes',
              'sounds', 'volume', 'layerOrder')
    stage_keys = ('tempo', 'videoTransparency', 'videoState',
                  'textToSpeechLanguage')
    sprite_keys = ('visible', 'x', 'y', 'size', 'direction', 'draggable',
                   'rotationStyle')
    for index, target in enumerate(targets):
        if not isinstance(target, dict):
            raise ScPythonError(f"targets[{index}] 必须是对象", path=path)
        missing = [key for key in common if key not in target]
        if missing:
            raise ScPythonError(
                f"target {target.get('name', index)!r} 缺少字段: "
                f"{', '.join(missing)}", path=path)
        required = stage_keys if target.get('isStage') else sprite_keys
        missing = [key for key in required if key not in target]
        if missing:
            raise ScPythonError(
                f"target {target.get('name', index)!r} 缺少字段: "
                f"{', '.join(missing)}", path=path)
        for key in ('variables', 'lists', 'broadcasts', 'blocks', 'comments'):
            if not isinstance(target.get(key), dict):
                raise ScPythonError(
                    f"target {target.get('name', index)!r} 的 {key} 必须是对象",
                    path=path)
        if not isinstance(target.get('costumes'), list):
            raise ScPythonError(
                f"target {target.get('name', index)!r} 的 costumes 必须是数组",
                path=path)
        for costume in target['costumes']:
            for key in ('name', 'assetId', 'md5ext', 'dataFormat',
                        'rotationCenterX', 'rotationCenterY'):
                if key not in costume:
                    raise ScPythonError(
                        f"造型缺少字段 {key}: {costume!r}", path=path)
        if not isinstance(target.get('sounds'), list):
            raise ScPythonError(
                f"target {target.get('name', index)!r} 的 sounds 必须是数组",
                path=path)
        for sound in target['sounds']:
            for key in ('name', 'assetId', 'md5ext', 'dataFormat'):
                if key not in sound:
                    raise ScPythonError(
                        f"声音缺少字段 {key}: {sound!r}", path=path)

    extensions = data.get('extensions')
    if not isinstance(extensions, list) or any(
            not isinstance(item, str) for item in extensions):
        raise ScPythonError("extensions 必须是字符串数组", path=path)
    if not isinstance(data.get('monitors'), list):
        raise ScPythonError("monitors 必须是数组", path=path)

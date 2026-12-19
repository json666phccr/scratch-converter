#!/usr/bin/env python3
"""
Scratch 3.0 <-> 高级语言 双向转换器

支持：
1. Scratch (.sb3) -> Python (.py)
2. Python (.py) -> Scratch (.sb3)
3. Scratch JSON -> IR -> Python
4. Python -> IR -> Scratch JSON

用法:
    python converter.py scratch2py input.sb3 output.py
    python converter.py py2scratch input.py output.sb3
    python converter.py demo
"""

import json
import math
import os
import zipfile
import tempfile
import warnings
from typing import Optional

from ir import Expr, ProjectIR, SpriteIR, Statement
from scratch_parser import (
    ScratchBudgetError, ScratchParser, load_bounded_json, load_scratch_file,
    parse_scratch_project,
)
from scratch_writer import write_scratch_project, save_scratch_file
from python_generator import generate_python, save_python, generate_modules
from python_parser import (parse_python_code, parse_python_file,
                           python_to_project, PythonParser)
from general_python import parse_general_project
from convert_log import LOG

__version__ = "0.16.0"


def _count_statements(project: ProjectIR) -> int:
    """统计 IR 中的语句总数（含嵌套子栈），用于日志中的中间状态"""
    total = 0
    stack = []
    for sprite in project.sprites:
        stack.extend(sprite.statements)
    while stack:
        stmt = stack.pop()
        total += 1
        stack.extend(stmt.body)
        stack.extend(stmt.else_body)
        if stmt.next is not None:
            stack.append(stmt.next)
    return total


def _log_project(project: ProjectIR):
    """输出项目 IR 的摘要，便于定位转换中间状态"""
    LOG.debug('精灵: %d 个（舞台: %s）'
              % (len(project.sprites),
                 project.stage.name if project.stage else '无'))
    LOG.debug('语句: %d 条，转换告警: %d 种，监视器: %d 个'
              % (_count_statements(project), len(project.warnings),
                 len(project.monitors)))
    if project.extensions:
        LOG.debug('扩展: %s' % ', '.join(sorted(project.extensions)))
    for sprite in project.sprites:
        LOG.debug('  - %s: 变量 %d，列表 %d，顶层脚本 %d'
                  % (sprite.name, len(sprite.variables), len(sprite.lists),
                     len(sprite.statements)))



class ScratchConverter:
    """Scratch 3.0 双向转换器"""

    @staticmethod
    def conversion_report(stage, code, message):
        return {
            'schema_version': 1, 'status': 'failure', 'stage': stage,
            'code': code, 'message': message, 'published': False,
            'checks': {
                'syntax': 'not_checked',
                'assets': {'status': 'not_checked', 'present_count': None,
                           'missing_count': None},
                'unsupported': {'status': 'not_checked', 'count': None, 'by_target': [],
                                'scope': 'parser_detected'},
                'runtime_comparison': 'not_run',
            },
        }

    def scratch_to_python(self, sb3_path: str, py_path: Optional[str] = None,
                          split: bool = False, bundle: bool = False,
                          compatibility: bool = False, strict: bool = False,
                          max_entries: int = 10000,
                          max_asset_bytes: int = 64 * 1024 * 1024,
                          max_total_bytes: int = 256 * 1024 * 1024,
                          max_json_depth: int = 64, max_json_nodes: int = 500000,
                          max_ir_depth: int = 80, max_ir_nodes: int = 100000,
                          max_blocks: int = 50000) -> str:
        """生成并静态检查 Python；每次调用重置诊断，失败时保留阶段并原样抛出异常。"""
        report = self.last_report = self.conversion_report(
            'arguments', 'invalid_arguments', '转换参数无效')
        self.last_status = report['status']

        def stage(name, code, message, label):
            report.update(stage=name, code=code, message=message)
            LOG.debug('开始: ' + label)

        try:
            for limit in (max_entries, max_asset_bytes, max_total_bytes, max_json_depth,
                          max_json_nodes, max_ir_depth, max_ir_nodes, max_blocks):
                if type(limit) is not int or limit < 0:
                    raise ValueError('预算必须为非负整数')
            output_path = os.fspath(py_path) if py_path is not None else None
            project_dir = None
            if output_path and bundle:
                project_dir, output_path = self._bundle_paths(output_path)
            stage('input', 'invalid_input', '无法读取项目或项目结构无效', '读取项目')
            project_data, assets, missing_assets = self._read_conversion_input(
                os.fspath(sb3_path), compatibility and not strict, max_entries,
                max_asset_bytes, max_total_bytes, max_json_depth, max_json_nodes, max_blocks)
            report['checks']['assets'].update(
                status='missing' if missing_assets else 'complete',
                present_count=len(assets), missing_count=len(missing_assets))
            if missing_assets and (strict or not compatibility):
                stage('assets', 'missing_assets', '缺少引用素材', '检查素材')
                raise ValueError(report['message'])

            stage('parse', 'invalid_project', '无法解析项目积木', '解析为 IR')
            parser = ScratchParser(max_ir_depth=min(max_ir_depth, 80),
                                   max_ir_nodes=max_ir_nodes,
                                   max_json_depth=max_json_depth,
                                   max_json_nodes=max_json_nodes,
                                   bundled_extensions_only=True)
            ir = parser.parse_project(project_data)
            skipped_counts = {}
            for index, _, _, count in parser.unsupported_by_target:
                skipped_counts[index] = skipped_counts.get(index, 0) + count
            skipped = [dict(target_index=index, count=count, semantic_effect='unknown',
                            role='stage' if project_data['targets'][index].get('isStage') else 'sprite')
                       for index, count in sorted(skipped_counts.items())]
            report['checks']['unsupported'].update(
                status='present' if skipped else 'none',
                count=sum(skipped_counts.values()), by_target=skipped)
            if skipped and strict:
                stage('unsupported', 'unsupported_blocks', '严格模式拒绝存在未支持积木的项目',
                      '检查未支持积木')
                raise ValueError(report['message'])
            stage('ir', 'invalid_ir', '中间表示校验失败', '校验 IR')
            self._validate_ir_budget(ir, max_ir_depth, max_ir_nodes)
            if LOG.debug_enabled:
                _log_project(ir)

            stage('generate', 'generation_failed', '无法生成 Python 源码', '生成 Python')
            stem = os.path.splitext(os.path.basename(output_path))[0] if output_path else 'scratch'
            if split:
                python_code, extra_files = generate_modules(ir, stem)
            else:
                python_code, extra_files = generate_python(ir), {}

            stage('syntax', 'invalid_generated_syntax', '生成源码未通过 Python 编译检查',
                  '静态检查 Python')
            report['checks']['syntax'] = 'failed'
            with warnings.catch_warnings():
                if not LOG.debug_enabled:
                    warnings.simplefilter('ignore', SyntaxWarning)
                    warnings.simplefilter('ignore', DeprecationWarning)
                for index, code in enumerate((python_code, *extra_files.values())):
                    compile(code, '<generated:%d>' % index, 'exec', dont_inherit=True)
            report['checks']['syntax'] = 'passed'
            if output_path:
                stage('publish', 'publish_failed', '未完成产物发布', '写入输出')
                output_path = os.path.abspath(output_path)
                parent = os.path.dirname(output_path)
                sources = {output_path: python_code}
                used_names = {os.path.basename(output_path).casefold()}
                for name, code in extra_files.items():
                    if not self._safe_leaf(name) or name.casefold() in used_names:
                        raise FileExistsError('模块输出名称冲突或无效')
                    used_names.add(name.casefold())
                    sources[os.path.join(parent, name)] = code
                self._publish_conversion(output_path, project_dir, split, sources, assets)
                report['published'] = True
        except ScratchBudgetError:
            report.update(code='budget_exceeded', message='项目超出转换预算')
            raise
        except FileExistsError:
            if report['stage'] == 'publish':
                report.update(code='output_conflict', message='输出路径已存在或名称冲突')
            raise
        self.last_status = 'partial' if (missing_assets or skipped) else 'success'
        report.update(status=self.last_status, stage='complete',
                      code=self.last_status,
                      message='转换部分完成' if self.last_status == 'partial' else '转换完成')
        return python_code

    @staticmethod
    def _validate_ir_budget(project, max_depth, max_nodes):
        stack = [(stmt, 1, 1) for sprite in project.sprites for stmt in sprite.statements]
        count = 0
        while stack:
            obj, depth, generator_depth = stack.pop()
            count += 1
            # Extension collection still walks next links recursively in the generator.
            if count > max_nodes or depth > min(max_depth, 80) or generator_depth > 400:
                raise ScratchBudgetError('IR 超出预算')
            fields = vars(obj) if isinstance(obj, (Expr, Statement)) else obj
            if isinstance(fields, dict):
                for key, value in fields.items():
                    if isinstance(value, (Expr, Statement, dict, list, tuple)):
                        if isinstance(obj, Statement) and key == 'next':
                            stack.append((value, depth, generator_depth + 1))
                        else:
                            stack.append((value, depth + 1, generator_depth + 1))
            elif isinstance(fields, (list, tuple)):
                stack.extend((value, depth + 1, generator_depth + 1) for value in fields
                             if isinstance(value, (Expr, Statement, dict, list, tuple)))

    @staticmethod
    def _bundle_paths(py_path: str):
        """返回 (项目文件夹, 入口脚本路径)

        例如 out/game.py -> out/game/game.py；
        如果输出已经在 out/game/game.py，则沿用该文件夹，避免重复嵌套。
        """
        parent = os.path.dirname(os.path.abspath(py_path))
        stem = os.path.splitext(os.path.basename(py_path))[0] or 'scratch'
        if os.path.basename(parent) == stem:
            project_dir = parent
        else:
            project_dir = os.path.join(parent, stem)
        return project_dir, os.path.join(project_dir, stem + '.py')

    @staticmethod
    def _parse_dsl_project(code: str):
        """DSL 模式：解析文件中所有 ScratchSprite 子类，保留多精灵项目"""
        import ast as _ast
        class_names = []
        try:
            tree = _ast.parse(code)
            for node in tree.body:
                if isinstance(node, _ast.ClassDef) and any(
                        isinstance(base, _ast.Name) and base.id == 'ScratchSprite'
                        for base in node.bases):
                    class_names.append(node.name)
        except SyntaxError:
            class_names = []

        project = ProjectIR()
        if not class_names:
            project.add_sprite(parse_python_code(code, 'Sprite'))
            return project
        for name in class_names:
            parser = PythonParser()
            sprite = parser.parse_code(code, name)
            if name == 'Stage':
                sprite.is_stage = True
                sprite.variables.pop('is_stage', None)
                # 舞台全局变量/列表只在模块级 GLOBALS 中出现，
                # 这里把它们补回舞台，角色侧只保留引用关系。
                for global_name, global_value in sprite.global_values.items():
                    if isinstance(global_value, list):
                        sprite.lists.setdefault(
                            global_name, list(global_value))
                    else:
                        sprite.variables.setdefault(
                            global_name, global_value)
            project.add_sprite(sprite)
        return project

    @staticmethod
    def _detect_python_mode(code: str) -> str:
        """判断输入是转换器DSL还是普通Python脚本"""
        markers = ('ScratchSprite', '@_as_procedure', 'when_green_flag',
                   'when_clicked', 'when_clone_starts', 'def when_')
        if any(marker in code for marker in markers):
            return 'dsl'
        return 'general'

    def python_to_scratch(self, py_path: str, sb3_path: Optional[str] = None,
                          mode: str = 'auto') -> dict:
        """
        将Python代码转换为Scratch项目

        Args:
            py_path: .py文件路径
            sb3_path: 输出.sb3文件路径(可选)
            mode: 'auto' | 'dsl' | 'general'
                - dsl: 本转换器生成的Scratch DSL（默认自动识别，准确率最高）
                - general: 通用Python脚本（支持常见语法，复杂特性会记录到转换报告）

        Returns:
            Scratch项目JSON字典
        """
        print(f"[Python -> Scratch] 正在转换: {py_path}")
        LOG.debug('输入文件: %s' % os.path.abspath(py_path))

        with LOG.stage('读取 Python'):
            with open(py_path, 'r', encoding='utf-8') as f:
                code = f.read()
        if mode == 'auto':
            mode = self._detect_python_mode(code)
        if mode not in ('dsl', 'general'):
            raise ValueError(f"未知转换模式: {mode}")
        LOG.debug('输入 %d 行，模式: %s' % (len(code.splitlines()), mode))

        # 1. 解析Python代码为IR
        with LOG.stage('解析 Python'):
            if mode == 'general':
                sprite_name = os.path.splitext(os.path.basename(py_path))[0] or 'Python'
                project = parse_general_project(code, sprite_name)
                print(f"  解析模式: 通用Python（实验性）")
            else:
                project = self._parse_dsl_project(code)
                print(f"  解析模式: Scratch DSL")
            _log_project(project)
        sprite = next((item for item in project.sprites if not item.is_stage),
                      project.sprites[0])
        print(f"  解析完成: 精灵 '{sprite.name}'")
        if project.warnings:
            summary = ', '.join(f"{name}×{count}"
                                for name, count in project.warnings.items())
            print(f"  转换报告（以下特性未完整支持）: {summary}")

        # 2. 转换为Scratch JSON
        with LOG.stage('生成 Scratch 项目'):
            scratch_json = write_scratch_project(project)
        LOG.debug('targets=%d, blocks=%d'
                  % (len(scratch_json.get('targets') or []),
                     sum(len(target.get('blocks') or {})
                         for target in scratch_json.get('targets') or [])))

        # 3. 保存到文件
        if sb3_path:
            with LOG.stage('写入 sb3'):
                self._write_sb3(scratch_json, sb3_path, project.assets)
            print(f"  Scratch项目已保存: {sb3_path}")

        print(f"[转换完成] Scratch项目（{mode} 模式）")
        return scratch_json

    def scratch_json_to_python(self, json_data: dict) -> str:
        """从Scratch JSON字典生成Python代码"""
        ir = parse_scratch_project(json_data)
        return generate_python(ir)

    def python_code_to_scratch_json(self, code: str, sprite_name: str = "Sprite",
                                    mode: str = 'auto') -> dict:
        """从Python代码字符串生成Scratch JSON"""
        if mode == 'auto':
            mode = self._detect_python_mode(code)
        if mode == 'general':
            project = parse_general_project(code, sprite_name)
        else:
            project = self._parse_dsl_project(code)
        return write_scratch_project(project)

    def _read_sb3_assets(self, sb3_path: str) -> dict:
        """读取 .sb3 里的造型/声音资源（roundtrip 需原样带入产物）"""
        if not sb3_path.endswith('.sb3'):
            return {}
        assets = {}
        try:
            with zipfile.ZipFile(sb3_path, 'r') as zf:
                for name in zf.namelist():
                    if name.endswith('/') or name == 'project.json':
                        continue
                    assets[os.path.basename(name)] = zf.read(name)
        except (OSError, zipfile.BadZipFile) as error:
            print(f"  [警告] 资源读取失败: {error}")
        return assets

    def roundtrip_scratch(self, sb3_path: str, output_sb3_path: str) -> dict:
        """
        Scratch -> Python -> Scratch 往返转换
        用于验证转换的保真度
        """
        print(f"[往返测试] {sb3_path}")

        # 读取原始项目
        original_data = self._read_sb3(sb3_path)
        original_ir = parse_scratch_project(original_data)

        # 生成Python
        python_code = generate_python(original_ir)

        # 从Python恢复IR
        restored_sprites = []
        for sprite in original_ir.sprites:
            if sprite.is_stage:
                continue
            restored = parse_python_code(python_code, sprite.name)
            restored_sprites.append(restored)

        # 创建恢复的项目（舞台不参与Python生成，但必须原样保留）
        restored_project = ProjectIR()
        restored_project.extensions = set(original_ir.extensions or ())
        restored_project.extension_urls = dict(
            getattr(original_ir, 'extension_urls', {}) or {})
        if original_ir.stage is not None:
            restored_project.add_sprite(original_ir.stage)
        for s in restored_sprites:
            restored_project.add_sprite(s)

        # 转换回Scratch JSON
        restored_json = write_scratch_project(restored_project)

        # 保存（资产从原 sb3 原样带入，否则产物里造型引用悬空）
        if output_sb3_path:
            self._write_sb3(restored_json, output_sb3_path,
                            assets=self._read_sb3_assets(sb3_path))
            print(f"  往返转换完成: {output_sb3_path}")

        return restored_json

    def roundtrip_python(self, py_path: str, output_py_path: str):
        """
        Python -> Scratch -> Python 往返转换
        用于验证转换的保真度
        """
        print(f"[往返测试] {py_path}")

        # 解析原始Python
        sprite = parse_python_file(py_path)

        # 转换为Scratch JSON
        project = python_to_project(sprite)
        scratch_json = write_scratch_project(project)

        # 从Scratch JSON恢复IR
        restored_ir = parse_scratch_project(scratch_json)

        # 生成Python
        restored_python = generate_python(restored_ir)

        # 保存
        if output_py_path:
            with open(output_py_path, 'w', encoding='utf-8') as f:
                f.write(restored_python)
            print(f"  往返转换完成: {output_py_path}")

        return restored_python

    @staticmethod
    def _validate_project_structure(data, max_blocks):
        if not isinstance(data, dict) or not isinstance(data.get('targets'), list):
            raise ValueError('项目结构无效: targets 必须为数组')
        if len(data['targets']) > 10000:
            raise ScratchBudgetError('角色数量超限')
        for field, kind in (('monitors', list), ('extensions', list),
                            ('meta', dict), ('extensionURLs', dict)):
            if not isinstance(data.get(field, kind()), kind):
                raise ValueError('无效项目字段: ' + field)
        if any(not isinstance(item, str) for item in data.get('extensions', [])):
            raise ValueError('无效扩展声明')
        if any(not isinstance(item, dict) for item in data.get('monitors', [])):
            raise ValueError('无效监视器')
        block_count = 0
        for target in data['targets']:
            if (not isinstance(target, dict) or not isinstance(target.get('name', ''), str)
                    or not isinstance(target.get('isStage', False), bool)):
                raise ValueError('无效角色')
            for field, kind in (('blocks', dict), ('variables', dict), ('lists', dict),
                                ('broadcasts', dict), ('comments', dict),
                                ('costumes', list), ('sounds', list)):
                value = target.get(field, kind())
                if not isinstance(value, kind):
                    raise ValueError('无效角色字段: ' + field)
                if len(value) > 100000:
                    raise ScratchBudgetError('角色字段条目数量超限')
            for field in ('variables', 'lists'):
                for value in target.get(field, {}).values():
                    if (not isinstance(value, list) or len(value) < 2
                            or not isinstance(value[0], str)
                            or (field == 'lists' and not isinstance(value[1], list))):
                        raise ValueError('无效变量或列表')
            for comment in target.get('comments', {}).values():
                if not isinstance(comment, dict) or not isinstance(comment.get('text', ''), str):
                    raise ValueError('无效注释')
            blocks = target.get('blocks', {})
            block_count += len(blocks)
            if block_count > max_blocks:
                raise ScratchBudgetError('项目积木总数超出预算')
            for block in blocks.values():
                if (isinstance(block, list) and len(block) in (3, 5)
                        and type(block[0]) is int and block[0] in (12, 13)
                        and isinstance(block[1], str) and isinstance(block[2], str)):
                    continue  # Scratch 的游离变量和列表积木使用紧凑数组。
                if (not isinstance(block, dict) or not isinstance(block.get('opcode'), str)
                        or not block['opcode']):
                    raise ValueError('无效积木')
                for field in ('inputs', 'fields', 'mutation'):
                    if not isinstance(block.get(field, {}), dict):
                        raise ValueError('无效积木字段: ' + field)
                for slot in block.get('inputs', {}).values():
                    # 保留简化字面量、缺省槽值和旧的两项 [3, blockId] 格式。
                    if (not isinstance(slot, list) or len(slot) > 3
                            or (slot and (type(slot[0]) is not int or slot[0] not in (1, 2, 3)))
                            or any(isinstance(item, dict) for item in slot[1:])):
                        raise ValueError('无效积木输入槽')
                for value in block.get('fields', {}).values():
                    if not isinstance(value, list) or any(isinstance(item, (dict, list)) for item in value):
                        raise ValueError('无效积木字段值')
                mutation = block.get('mutation', {})
                if 'proccode' in mutation and not isinstance(mutation['proccode'], str):
                    raise ValueError('无效自制积木签名')
                for field in ('next', 'parent'):
                    if block.get(field) is not None and not isinstance(block[field], str):
                        raise ValueError('无效积木引用')
                for field in ('shadow', 'topLevel'):
                    if field in block and type(block[field]) is not bool:
                        raise ValueError('无效积木标志')
                for field in ('x', 'y'):
                    value = block.get(field)
                    if (value is not None and type(value) not in (int, float)
                            or isinstance(value, float) and not math.isfinite(value)):
                        raise ValueError('无效积木坐标')

    @staticmethod
    def _safe_leaf(name):
        if (not isinstance(name, str) or not name or name in ('.', '..')
                or name.endswith((' ', '.')) or any(
                    char in '/\\:<>"|?*' or ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF
                    for char in name)):
            return False
        device = name.split('.', 1)[0].rstrip().upper()
        return device not in {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'} and not (
            len(device) == 4 and device[:3] in ('COM', 'LPT')
            and device[3] in '0123456789¹²³')

    @staticmethod
    def _asset_references(data):
        names = {}
        for target in data.get('targets', []):
            for field in ('costumes', 'sounds'):
                for item in target.get(field, []):
                    if not isinstance(item, dict) or any(
                            not isinstance(item.get(key, ''), str)
                            for key in ('md5ext', 'assetId', 'dataFormat')):
                        raise ValueError('无效素材引用')
                    name = item.get('md5ext')
                    if not name and item.get('assetId') and item.get('dataFormat'):
                        name = item['assetId'] + '.' + item['dataFormat']
                    if name:
                        if not ScratchConverter._safe_leaf(name) or name.casefold() == 'project.json':
                            raise ValueError('无效素材名称')
                        if names.setdefault(name.casefold(), name) != name:
                            raise ValueError('素材名称冲突')
        return set(names.values())

    def _read_conversion_input(self, path, compatibility, max_entries,
                               max_asset_bytes, max_total_bytes,
                               max_json_depth, max_json_nodes, max_blocks):
        def decode(payload):
            data = load_bounded_json(payload.decode('utf-8'), max_json_depth, max_json_nodes)
            self._validate_project_structure(data, max_blocks)
            return data

        def read_bounded(handle, limit):
            payload = bytearray()
            while True:
                chunk = handle.read(min(65536, limit - len(payload) + 1))
                if not chunk:
                    return payload
                payload.extend(chunk)
                if len(payload) > limit:
                    raise ScratchBudgetError('输入超出字节预算')

        if path.lower().endswith('.json'):
            with open(path, 'rb') as handle:
                data = decode(read_bounded(handle, min(max_asset_bytes, max_total_bytes)))
            return data, {}, sorted(self._asset_references(data))
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > max_entries:
                raise ScratchBudgetError('归档条目数超出预算')
            if len({item.filename for item in infos}) != len(infos):
                raise ValueError('归档包含重复条目')
            project_infos = [item for item in infos if item.filename == 'project.json']
            if not project_infos and compatibility:
                project_infos = [item for item in infos
                                 if item.filename.endswith('.json')]
            if len(project_infos) != 1:
                raise ValueError('必须包含唯一根级 project.json')
            files = {info.filename: info for info in infos if not info.is_dir()}
            if any(info.file_size > max_asset_bytes for info in files.values()):
                raise ScratchBudgetError('归档单项超出读取预算')
            if sum(info.file_size for info in files.values()) > max_total_bytes:
                raise ScratchBudgetError('归档累计读取预算超限')
            remaining = max_total_bytes

            def read_entry(info):
                nonlocal remaining
                with archive.open(info) as handle:
                    payload = read_bounded(handle, min(info.file_size, remaining, max_asset_bytes))
                if len(payload) != info.file_size:
                    raise ValueError('归档读取大小与声明不符')
                remaining -= len(payload)
                return payload

            manifest = project_infos[0]
            data = decode(read_entry(manifest))
            refs = self._asset_references(data)
            assets = {}
            for name, info in files.items():
                if info is manifest:
                    continue
                payload = read_entry(info)
                if name in refs:
                    assets[name] = payload
            return data, assets, sorted(refs - assets.keys())

    @staticmethod
    def _publish_conversion(output_path, project_dir, split, sources, assets):
        import shutil
        root = (os.path.dirname(os.path.abspath(project_dir)) if project_dir
                else os.path.dirname(os.path.abspath(output_path)))
        target = os.path.abspath(project_dir) if project_dir else root
        entries = {}
        entry_names = {'assets'} if assets else set()
        for filename, code in sources.items():
            parent, name = os.path.split(os.path.abspath(filename))
            if (os.path.normcase(parent) != os.path.normcase(target)
                    or not ScratchConverter._safe_leaf(name)
                    or name.casefold() in entry_names):
                raise FileExistsError('输出文件名称冲突或无效')
            entry_names.add(name.casefold())
            entries[name] = code
        if project_dir and os.path.lexists(target):
            raise FileExistsError('输出路径已存在')
        os.makedirs(root, exist_ok=True)
        names = list(entries) + (['assets'] if assets else [])
        if not project_dir and any(os.path.lexists(os.path.join(root, name)) for name in names):
            raise FileExistsError('输出文件冲突')

        stage = tempfile.mkdtemp(prefix='.scratch-convert-', dir=root)
        try:
            for name, code in entries.items():
                with open(os.path.join(stage, name), 'x', encoding='utf-8') as handle:
                    handle.write(code)
            if assets:
                asset_dir = os.path.join(stage, 'assets')
                os.mkdir(asset_dir)
                for name, content in assets.items():
                    with open(os.path.join(asset_dir, name), 'xb') as handle:
                        handle.write(content)
            if project_dir and os.name == 'nt':
                os.rename(stage, target)  # Windows rename never replaces an existing target.
                return

            # Reserve directories and install files without overwriting any destination.
            # Publish the entry script last, after dependencies and assets are in place.
            journal = []

            def mkdir(path):
                os.mkdir(path)
                journal.append((os.rmdir, path, os.lstat(path)))

            def install(relative):
                source = os.path.join(stage, relative)
                final = os.path.join(target, relative)
                identity = os.lstat(source)
                try:
                    os.link(source, final)
                except FileExistsError:
                    raise
                except OSError as error:
                    # Some Windows filesystems report a generic error for an existing link target.
                    if os.path.lexists(final):
                        raise FileExistsError('输出文件冲突') from error
                    raise
                journal.append((os.unlink, final, identity))

            try:
                if project_dir:
                    mkdir(target)
                if assets:
                    mkdir(os.path.join(target, 'assets'))
                    for name in sorted(assets):
                        install(os.path.join('assets', name))
                entry_point = os.path.basename(output_path)
                for name in entries:
                    if name != entry_point:
                        install(name)
                install(entry_point)
            except BaseException:
                for undo, path, identity in reversed(journal):
                    try:
                        # Never remove a known replacement; rmdir also preserves nonempty dirs.
                        if identity.st_ino and os.path.samestat(identity, os.lstat(path)):
                            undo(path)
                    except OSError:
                        # A missing path or failed cleanup must not stop other undo steps.
                        continue
                raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _extract_assets(self, sb3_path: str, py_path: str):
        """把.sb3里的造型/声音资源解压到Python脚本旁的assets目录"""
        if not sb3_path.lower().endswith('.sb3'):
            return
        try:
            assets_dir = os.path.join(os.path.dirname(os.path.abspath(py_path)), 'assets')
            os.makedirs(assets_dir, exist_ok=True)
            with zipfile.ZipFile(sb3_path, 'r') as zf:
                for name in zf.namelist():
                    if name.endswith('/') or name == 'project.json':
                        continue
                    filename = os.path.basename(name)
                    if not filename:
                        continue
                    with open(os.path.join(assets_dir, filename), 'wb') as f:
                        f.write(zf.read(name))
            print(f"  资源已导出到: {assets_dir}")
        except (OSError, zipfile.BadZipFile) as error:
            print(f"  [警告] 资源提取失败: {error}")

    def _read_sb3(self, sb3_path: str) -> dict:
        """读取.sb3文件（ZIP格式，内含project.json）"""
        if sb3_path.endswith('.json'):
            with open(sb3_path, 'r', encoding='utf-8') as f:
                return json.load(f)

        with zipfile.ZipFile(sb3_path, 'r') as zf:
            if 'project.json' in zf.namelist():
                with zf.open('project.json') as f:
                    return json.load(f)
            else:
                # 尝试找任何.json文件
                for name in zf.namelist():
                    if name.endswith('.json'):
                        with zf.open(name) as f:
                            return json.load(f)
                raise ValueError(f"在 {sb3_path} 中找不到 project.json")

    def _write_sb3(self, scratch_json: dict, sb3_path: str, assets=None):
        """写入.sb3文件（JSON 输出无法携带资源，仅写 project.json）"""
        if sb3_path.endswith('.json'):
            with open(sb3_path, 'w', encoding='utf-8') as f:
                json.dump(scratch_json, f, indent=2, ensure_ascii=False)
            if assets:
                print("  [提示] .json 输出不包含造型资源，请改用 .sb3")
            return

        with zipfile.ZipFile(sb3_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('project.json', json.dumps(scratch_json, ensure_ascii=False))
            for name, data in (assets or {}).items():
                zf.writestr(name, data)


if __name__ == '__main__':
    from converter_cli import main

    main()

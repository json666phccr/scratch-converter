# -*- coding: utf-8 -*-
"""SB3 -> 混淆 Python 单向转换测试。"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _support import *  # noqa: F401,F403

_SRC_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'src'))

from ir import BlockType, ExprType
from obfuscator import obfuscate_sb3
from obfuscator.folding import fold_expression, fold_project

_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="80">'
    '<circle cx="50" cy="40" r="30" fill="#fc9"/></svg>'
)


def _stage_target():
    return {
        "isStage": True,
        "name": "Stage",
        "variables": {},
        "lists": {},
        "broadcasts": {},
        "blocks": {},
        "comments": {},
        "currentCostume": 0,
        "costumes": [],
        "sounds": [],
        "volume": 100,
        "layerOrder": 0,
        "tempo": 60,
        "videoTransparency": 50,
        "videoState": "on",
        "textToSpeechLanguage": None,
    }


def _write_sb3(folder, project_json, assets=None):
    path = os.path.join(folder, "input.sb3")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "project.json", json.dumps(project_json, ensure_ascii=False))
        for name, content in (assets or {}).items():
            archive.writestr(name, content)
    return path


def _fold_project():
    blocks = {
        "hat": block("event_whenflagclicked", "set", None, top_level=True),
        "set": block("data_setvariableto", "if1", "hat",
                     {"VALUE": [3, "add", [10, ""]]},
                     {"VARIABLE": ["result", "v1"]}),
        "add": block("operator_add", None, "set", {
            "NUM1": [1, [4, "20"]], "NUM2": [1, [4, "22"]]}),
        "if1": block("control_if", "if2", "set",
                     {"CONDITION": [2, "eq1"], "SUBSTACK": [2, "change1"]}),
        "eq1": block("operator_equals", None, "if1", {
            "OPERAND1": [1, [4, "1"]], "OPERAND2": [1, [4, "1"]]}),
        "change1": block("data_changevariableby", None, "if1",
                         {"VALUE": [1, [4, "5"]]},
                         {"VARIABLE": ["result", "v1"]}),
        "if2": block("control_if", "repeat0", "if1",
                     {"CONDITION": [2, "eq2"], "SUBSTACK": [2, "change2"]}),
        "eq2": block("operator_equals", None, "if2", {
            "OPERAND1": [1, [4, "1"]], "OPERAND2": [1, [4, "2"]]}),
        "change2": block("data_changevariableby", None, "if2",
                         {"VALUE": [1, [4, "100"]]},
                         {"VARIABLE": ["result", "v1"]}),
        "repeat0": block("control_repeat", "say", "if2",
                         {"TIMES": [1, [4, "0"]],
                          "SUBSTACK": [2, "change3"]}),
        "change3": block("data_changevariableby", None, "repeat0",
                         {"VALUE": [1, [4, "1000"]]},
                         {"VARIABLE": ["result", "v1"]}),
        "say": block("looks_say", None, "repeat0",
                     {"MESSAGE": [3, "var", [10, ""]]}),
        "var": block("data_variable", None, "say", {},
                     {"VARIABLE": ["result", "v1"]}),
    }
    project_json = make_project(blocks, name="Secret")
    project_json["targets"][0]["variables"] = {"v1": ["result", 0]}
    project_json["targets"].insert(0, _stage_target())
    project = parse_scratch_project(project_json)
    fold_project(project)
    return project


def _walk_chain(stmt):
    seen = set()
    while stmt is not None and id(stmt) not in seen:
        seen.add(id(stmt))
        yield stmt
        stmt = stmt.next


def _all_statements(project):
    for sprite in project.sprites:
        stack = list(sprite.statements)
        seen = set()
        while stack:
            stmt = stack.pop()
            if stmt is None or id(stmt) in seen:
                continue
            seen.add(id(stmt))
            yield stmt
            stack.extend(stmt.body)
            stack.extend(stmt.else_body)
            if stmt.next is not None:
                stack.append(stmt.next)


def test_obfuscator_constant_folding():
    """OBF-1 常量表达式、恒定 if、0 次循环被简化"""
    print("[测试104] 混淆器常量折叠")

    project = _fold_project()
    statements = list(_all_statements(project))
    assert not [stmt for stmt in statements if stmt.type == BlockType.IF], \
        "恒定条件 if 应被简化"
    assert not [stmt for stmt in statements if stmt.type == BlockType.REPEAT], \
        "0 次循环应被删除"

    sets = [stmt for stmt in statements
            if stmt.type == BlockType.SET_VARIABLE]
    assert sets and sets[0].value.type == ExprType.NUMBER
    assert sets[0].value.value == 42

    expr = fold_expression(Expr(ExprType.JOIN, left=make_string("a"),
                                right=make_number(5)))
    assert expr.type == ExprType.STRING and expr.value == "a5"

    print("  [PASS] 常量折叠通过")
    return True


def test_obfuscator_end_to_end():
    """OBF-2 混淆导出、资产内嵌、源码信息不泄露且可运行"""
    print("[测试105] 混淆器端到端")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", "set", None, top_level=True),
            "set": block("data_setvariableto", "say", "hat",
                         {"VALUE": [3, "add", [10, ""]]},
                         {"VARIABLE": ["secret_value", "v1"]}),
            "add": block("operator_add", None, "set", {
                "NUM1": [1, [4, "20"]], "NUM2": [1, [4, "22"]]}),
            "say": block("looks_say", None, "set",
                         {"MESSAGE": [1, [10, "hello secret"]]}),
        }, name="SecretSprite")
        project_json["targets"][0]["variables"] = {
            "v1": ["secret_value", 0]}
        digest = hashlib.md5(_SVG.encode('utf-8')).hexdigest()
        md5ext = digest + ".svg"
        project_json["targets"][0]["costumes"] = [{
            "name": "cat",
            "assetId": digest,
            "md5ext": md5ext,
            "dataFormat": "svg",
            "rotationCenterX": 50,
            "rotationCenterY": 40,
        }]
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json, {md5ext: _SVG})
        output = os.path.join(folder, "protected.py")

        result = obfuscate_sb3(sb3, output, embed_assets=True, seed=7)
        assert os.path.exists(result.output)
        assert result.embedded_assets is True
        assert result.asset_count == 1
        assert result.clusters > 0
        assert not os.path.exists(os.path.join(folder, "protected_assets"))

        source = open(output, encoding="utf-8").read()
        for text in ("ScratchRuntime", "ScratchSprite", "motion_movesteps",
                     "event_whenflagclicked", "secret_value",
                     "hello secret", "SecretSprite", "import pygame",
                     "import marshal", "import zlib"):
            assert text not in source, text

        proc = subprocess.run(
            [sys.executable, output, "--headless", "--frames", "30",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr
        assert "Traceback" not in proc.stderr

    print("  [PASS] 混淆器端到端通过")
    return True


def _dump_code_names(obf_path: str, names_path: str) -> None:
    """在子进程里运行混淆产物，dump 所有 code object 的名字集合。

    通过包装 marshal.loads 拦截解密结果；v3.1 起载荷不压缩，没有
    zlib/bz2/lzma 调用点。类型探针不再检查 marshal.loads（宿主可合法
    包装，F-20）。
    """
    wrapper = os.path.join(os.path.dirname(obf_path), "_dump_wrapper.py")
    with open(wrapper, "w", encoding="utf-8") as handle:
        handle.write(
            "import marshal, sys, runpy, zlib, bz2, lzma\n"
            "path = sys.argv[1]\n"
            "out = sys.argv[2]\n"
            "# 让混淆产物以正确的 argv 运行（main 才会触发簇懒加载）\n"
            "sys.argv = [path] + sys.argv[3:]\n"
            "names = set()\n"
            "seen = set()\n"
            "def walk(code):\n"
            "    if id(code) in seen: return\n"
            "    seen.add(id(code))\n"
            "    names.update(code.co_names)\n"
            "    names.update(code.co_varnames)\n"
            "    for c in code.co_consts:\n"
            "        if hasattr(c, 'co_code'):\n"
            "            walk(c)\n"
            "def inspect_plain(plain):\n"
            "    if hasattr(plain, 'co_code') or hasattr(plain, 'get'):\n"
            "        obj = plain\n"
            "    else:\n"
            "        try:\n"
            "            obj = real_loads(plain)\n"
            "        except Exception:\n"
            "            return\n"
            "    if hasattr(obj, 'co_code'):\n"
            "        if obj.co_filename.startswith('<'):\n"
            "            walk(obj)\n"
            "    elif hasattr(obj, 'get'):\n"
            "        c = obj.get('c')\n"
            "        if c is not None and hasattr(c, 'co_code')\\\n"
            "                and c.co_filename.startswith('<'):\n"
            "            walk(c)\n"
            "def wrap(mod):\n"
            "    real = mod.decompress\n"
            "    def d(data, *a, **k):\n"
            "        r = real(data, *a, **k)\n"
            "        inspect_plain(r)\n"
            "        return r\n"
            "    mod.decompress = d\n"
            "real_loads = marshal.loads\n"
            "def inspect_loads(data, *a, **k):\n"
            "    r = real_loads(data, *a, **k)\n"
            "    inspect_plain(r)\n"
            "    return r\n"
            "marshal.loads = inspect_loads\n"
            "try:\n"
            "    runpy.run_path(path, run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "with open(out, 'w', encoding='utf-8') as f:\n"
            "    f.write('\\n'.join(sorted(names)))\n"
        )
    result = subprocess.run(
        [sys.executable, wrapper, obf_path, names_path, "--headless",
         "--frames", "10", "--no-audio"],
        capture_output=True, text=True, timeout=90,
        stdin=subprocess.DEVNULL)
    assert os.path.exists(names_path), result.stderr
    # 至少要扫到一些 code object 名字，否则 wrapper 没有生效
    assert open(names_path, encoding="utf-8").read().strip(), result.stderr


def test_obfuscator_no_source_leak_in_bytecode():
    """OBF-2b 字节码 co_names/co_varnames 不含 Scratch 积木与原始标识"""
    print("[测试105b] 混淆器字节码名字扫描")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", "set", None, top_level=True),
            "set": block("motion_movesteps", "say", "hat",
                         {"STEPS": [1, [4, "10"]]}),
            "say": block("looks_say", None, "set",
                         {"MESSAGE": [1, [10, "top secret words"]]}),
        }, name="LeakSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=5)

        names_path = os.path.join(folder, "names.txt")
        _dump_code_names(output, names_path)
        names = open(names_path, encoding="utf-8").read().splitlines()
        leaked = [n for n in (
            "motion_movesteps", "event_whenflagclicked", "looks_say",
            "ScratchRuntime", "ScratchSprite", "LeakSprite", "main",
            "when_green_flag") if n in names]
        assert not leaked, leaked

    print("  [PASS] 字节码名字扫描通过")
    return True


def test_obfuscator_tamper_detected():
    """OBF-2c 篡改载荷后 Silent Corrupt：非零退出且无明文校验提示"""
    print("[测试105c] 混淆器防篡改")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="TamperSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=3)

        source = open(output, encoding="utf-8").read()
        # 定位一个段表数据行（密文块），翻转其中间一个字符
        lines = source.splitlines()
        target = None
        for index, line in enumerate(lines):
            if len(line) > 500 and " = '" in line:
                target = index
                break
        assert target is not None, "未找到密文数据行"
        line = lines[target]
        middle = len(line) // 2
        original = line[middle]
        replacement = 'A' if original != 'A' else 'B'
        lines[target] = line[:middle] + replacement + line[middle + 1:]
        tampered = os.path.join(folder, "tampered.py")
        with open(tampered, "w", encoding="utf-8", newline='\n') as handle:
            handle.write("\n".join(lines) + "\n")

        proc = subprocess.run(
            [sys.executable, tampered, "--headless", "--frames", "10",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode != 0, "篡改后应非零退出"
        combined = (proc.stdout or '') + (proc.stderr or '')
        assert 'integrity' not in combined.lower()
        assert '校验' not in combined

    print("  [PASS] 防篡改通过")
    return True


def test_obfuscator_antidebug_detected():
    """OBF-2d 挂 sys.settrace 运行混淆产物应 Silent Corrupt"""
    print("[测试105d] 混淆器反调试")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="TraceSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=11)

        wrapper = os.path.join(folder, "_trace_wrapper.py")
        with open(wrapper, "w", encoding="utf-8") as handle:
            handle.write(
                "import sys\n"
                "sys.settrace(lambda frame, event, arg: None)\n"
                "import runpy\n"
                "try:\n"
                "    runpy.run_path(sys.argv[1], run_name='__main__')\n"
                "except SystemExit as e:\n"
                "    sys.exit(e.code if isinstance(e.code, int) else 0)\n"
            )
        proc = subprocess.run(
            [sys.executable, wrapper, output, "--headless", "--frames", "10",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode != 0, "调试器环境下应 Silent Corrupt"
        combined = (proc.stdout or '') + (proc.stderr or '')
        assert 'debugger' not in combined.lower()

        # 对照：不挂 trace 时正常
        proc = subprocess.run(
            [sys.executable, output, "--headless", "--frames", "10",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr

    print("  [PASS] 反调试通过")
    return True


def test_obfuscator_external_assets():
    """OBF-3 关闭内嵌资产时导出独立资产目录并可运行"""
    print("[测试106] 混淆器外部资产")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="AssetSprite")
        digest = hashlib.md5(_SVG.encode('utf-8')).hexdigest()
        md5ext = digest + ".svg"
        project_json["targets"][0]["costumes"] = [{
            "name": "cat",
            "assetId": digest,
            "md5ext": md5ext,
            "dataFormat": "svg",
            "rotationCenterX": 50,
            "rotationCenterY": 40,
        }]
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json, {md5ext: _SVG})
        output = os.path.join(folder, "protected.py")

        result = obfuscate_sb3(sb3, output, embed_assets=False, seed=3)
        assert result.embedded_assets is False
        asset_dir = os.path.join(folder, "protected_assets")
        assert os.path.isfile(os.path.join(asset_dir, md5ext))

        proc = subprocess.run(
            [sys.executable, output, "--headless", "--frames", "20",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr

    print("  [PASS] 混淆器外部资产通过")
    return True


def test_obfuscator_no_static_anchors():
    """OBF-2e 通用静态解包依赖的结构特征不复存在：
    无固定 sid 锚点、含算术派生片段、含 builtins 完整性探针"""
    print("[测试105e] 静态结构锚点清除")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="AnchorSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=13)

        source = open(output, encoding="utf-8").read()
        # 固定段标识锚点（'str'/'main' 的 hex）必须不存在
        assert "'737472'" not in source, "存在 'str' 锚点"
        assert "'6d61696e'" not in source, "存在 'main' 锚点"
        # 片段/分段表以不透明 blob 存在：无 8 整数元组锚点、无行列表、
        # 无逐片段算术派生；A11b 的整数扫描/表 literal_eval 失效
        assert "for t in (" not in source, "存在片段元组锚点"
        assert "& 0xFFFFFFFFFFFFFFFF" not in source, "存在逐片段派生常量"
        assert "bytes(64)" in source, "缺少片段 blob"
        # builtins/哈希/sys.exit 完整性探针存在
        assert "is not type(" in source, "缺少完整性探针"

    print("  [PASS] 静态结构锚点清除通过")
    return True


def test_obfuscator_resists_exec_hook():
    """OBF-2f 纯 Python 替换 builtins.exec 截获 code object 的手法
    应被 builtins 完整性探针识别并 Silent Corrupt"""
    print("[测试105f] exec hook 抵抗")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", "set", None,
                         top_level=True),
            "set": block("looks_say", None, "hat",
                         {"MESSAGE": [1, [10, "hook bait"]]}),
        }, name="HookSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=17)

        wrapper = os.path.join(folder, "_exec_hook.py")
        with open(wrapper, "w", encoding="utf-8") as handle:
            handle.write(
                "import builtins, runpy, sys, types\n"
                "captured = []\n"
                "orig = builtins.exec\n"
                "def hook(obj, gl=None, loc=None):\n"
                "    if (isinstance(obj, types.CodeType)\n"
                "            and obj.co_filename.startswith('<')\n"
                "            and not obj.co_filename.startswith('<frozen ')):\n"
                "        captured.append(1)\n"
                "        raise SystemExit(0x51B3)\n"
                "    return orig(obj, gl, loc)\n"
                "builtins.exec = hook\n"
                "try:\n"
                "    runpy.run_path(sys.argv[1], run_name='__main__')\n"
                "except SystemExit as e:\n"
                "    if e.code == 0x51B3:\n"
                "        sys.stderr.write('SENTINEL-CAPTURED\\n')\n"
                "finally:\n"
                "    builtins.exec = orig\n"
            )
        proc = subprocess.run(
            [sys.executable, wrapper, output],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert "SENTINEL-CAPTURED" not in proc.stderr, \
            "exec hook 成功截获 code object（探针未生效）"
        assert proc.returncode != 0, "hook 环境下应 Silent Corrupt 非零退出"

        # 对照：不挂 hook 时正常
        proc = subprocess.run(
            [sys.executable, output, "--headless", "--frames", "10",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr

    print("  [PASS] exec hook 抵抗通过")
    return True


def test_license_binding():
    """OBF-T2a Ed25519 许可证参与密钥派生（指纹不进入分发物）：
    本机指纹构建可运行；错误指纹 Silent Corrupt；指纹哈希两端一致
    （多 seed 回归，覆盖随机配方与 sha256 指纹的组合）"""
    print("[测试T2a] 许可证绑定")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", "set", None,
                         top_level=True),
            "set": block("looks_say", None, "hat",
                         {"MESSAGE": [1, [10, "licensed"]]}),
        }, name="LicSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)

        env = {**os.environ, "PYTHONPATH": _SRC_DIR}
        pub_path = os.path.join(folder, "public.key")
        priv_path = os.path.join(folder, "private.key")
        proc = subprocess.run(
            [sys.executable, "-m", "obfuscator.license", "keygen",
             "--out-dir", folder],
            capture_output=True, text=True, timeout=120, env=env,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr
        pub = open(pub_path, encoding="ascii").read().strip()

        lic_path = os.path.join(folder, "license.dat")
        proc = subprocess.run(
            [sys.executable, "-m", "obfuscator.license", "issue",
             "--priv", priv_path, "--product", "test-game",
             "--days", "30", "--out", lic_path],
            capture_output=True, text=True, timeout=120, env=env,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr

        proc = subprocess.run(
            [sys.executable, "-m", "obfuscator.license", "fingerprint"],
            capture_output=True, text=True, timeout=120, env=env,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr
        real_fp = proc.stdout.strip().splitlines()[-1].strip()

        # 许可证文件与产物均不含指纹（离线复算 K' 不可行的前提）
        lic_text = open(lic_path, encoding="ascii").read()
        assert real_fp not in lic_text and 'machine_fp' not in lic_text

        # F1 回归：6 个随机 seed（不同配方）+ 本机指纹 -> 全部可运行
        # （0.13.3 曾因指纹哈希两端不一致 5/6 概率自砖）
        for seed in (2, 3, 5, 8, 13, 21):
            output = os.path.join(folder, f"protected_s{seed}.py")
            proc = subprocess.run(
                [sys.executable, "-m", "obfuscator", sb3, output,
                 "--license-pubkey", pub, "--license-file", lic_path,
                 "--license-fp", real_fp, "--seed", str(seed)],
                capture_output=True, text=True, timeout=300, env=env,
                stdin=subprocess.DEVNULL)
            assert proc.returncode == 0, proc.stderr
            proc = subprocess.run(
                [sys.executable, output, "--headless", "--frames", "15",
                 "--no-audio"],
                capture_output=True, text=True, timeout=90,
                stdin=subprocess.DEVNULL)
            assert proc.returncode == 0, \
                f"seed={seed} 许可证产物应可运行: {proc.stderr[-400:]}"
            src = open(output, encoding="utf-8").read()
            assert real_fp not in src

        # 错误指纹 -> Silent Corrupt（非零退出且无明文提示）
        output_bad = os.path.join(folder, "protected_bad.py")
        proc = subprocess.run(
            [sys.executable, "-m", "obfuscator", sb3, output_bad,
             "--license-pubkey", pub, "--license-file", lic_path,
             "--license-fp", "ab" * 32, "--seed", "19"],
            capture_output=True, text=True, timeout=300, env=env,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr
        proc = subprocess.run(
            [sys.executable, output_bad, "--headless", "--frames", "15",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode != 0, "错误指纹应 Silent Corrupt"
        combined = (proc.stdout or '') + (proc.stderr or '')
        assert 'license' not in combined.lower()

        # SCRATCH_OBF_DEBUG=1 时输出诊断（区分工具故障与静默腐蚀）
        proc = subprocess.run(
            [sys.executable, output_bad, "--headless", "--frames", "15",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL,
            env={**env, "SCRATCH_OBF_DEBUG": "1"})
        assert 'integrity' in (proc.stderr or '')

        # 篡改许可证签名 -> 生成端清晰报错
        bad_sig = open(lic_path, encoding="ascii").read().rstrip()
        tampered = lic_path + ".tampered"
        with open(tampered, "w", encoding="ascii") as handle:
            handle.write(bad_sig[:-4] + "AAAA\n")
        proc = subprocess.run(
            [sys.executable, "-m", "obfuscator", sb3, output,
             "--license-pubkey", pub, "--license-file", tampered,
             "--license-fp", real_fp],
            capture_output=True, text=True, timeout=120, env=env,
            stdin=subprocess.DEVNULL)
        assert proc.returncode != 0
        assert "许可证无效" in (proc.stderr or '')

    print("  [PASS] 许可证绑定通过")
    return True


def _has_native_compiler() -> bool:
    import shutil
    return shutil.which('gcc') is not None or shutil.which('cl') is not None


def test_native_publication(tmp_path, monkeypatch):
    import pytest
    from importlib.machinery import EXTENSION_SUFFIXES
    from pathlib import Path
    from obfuscator import native

    monkeypatch.setitem(sys.modules, 'Cython', object())
    monkeypatch.setattr(native, '_pick_compiler', lambda: [])
    monkeypatch.setattr(native.shutil, 'which', lambda _: None)
    for scenario in ('missing', 'conflict', 'success'):
        def build(cmd, cwd, **kwargs):
            for module in ('core', 'game'):
                if scenario == 'missing' and module == 'game':
                    continue
                (Path(cwd) / (module + EXTENSION_SUFFIXES[0])).write_bytes(b'module')
            if scenario == 'conflict':
                (output / 'main.py').write_bytes(b'existing')
            return subprocess.CompletedProcess(cmd, 0)

        output = tmp_path / scenario
        monkeypatch.setattr(native.subprocess, 'run', build)
        if scenario == 'success':
            native.build_native('', str(output), game_source='')
            assert len(list(output.iterdir())) == 3
        else:
            with pytest.raises(native.ObfuscationError):
                native.build_native('', str(output), game_source='')
            if scenario == 'missing':
                assert not list(output.iterdir())
            else:
                assert list(output.iterdir()) == [output / 'main.py']
                assert (output / 'main.py').read_bytes() == b'existing'


def test_native_build():
    """OBF-T2b Tier 2 原生编译：loader 编译为 .pyd，产物可运行且
    目录中不含解密器 Python 源码（无编译器时跳过）"""
    print("[测试T2b] native 原生编译")

    import unittest
    if not _has_native_compiler():
        if os.environ.get('REQUIRE_NATIVE') == '1':
            raise AssertionError('原生构建必须提供 gcc 或 cl')
        raise unittest.SkipTest('未找到 gcc 或 cl')
    try:
        import Cython  # noqa: F401
    except ImportError:
        if os.environ.get('REQUIRE_NATIVE') == '1':
            raise
        raise unittest.SkipTest('未安装 Cython')

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", "set", None,
                         top_level=True),
            "set": block("looks_say", None, "hat",
                         {"MESSAGE": [1, [10, "native"]]}),
        }, name="NatSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)

        env = {**os.environ, "PYTHONPATH": _SRC_DIR}
        out_dir = os.path.join(folder, "protected_native")
        proc = subprocess.run(
            [sys.executable, "-m", "obfuscator", sb3, out_dir,
             "--native", "--seed", "23"],
            capture_output=True, text=True, timeout=1500, env=env,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr
        entries = os.listdir(out_dir)
        assert any(e.startswith('core.') and e.endswith(
            ('.pyd', '.so')) for e in entries), entries
        # D4：stage1 + 真实 main 编译进 game 扩展，不再有独立字节码段
        assert any(e.startswith('game.') and e.endswith(
            ('.pyd', '.so')) for e in entries), entries
        assert 'main.py' in entries
        # 解密器必须是原生扩展：目录里没有含分段表的 Python 源码
        loader_like = [e for e in entries if e.endswith('.py')
                       and e != 'main.py']
        assert not loader_like, loader_like

        proc = subprocess.run(
            [sys.executable, os.path.join(out_dir, 'main.py'),
             "--headless", "--frames", "15", "--no-audio"],
            capture_output=True, text=True, timeout=120,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr

    print("  [PASS] native 原生编译通过")
    return True


def test_obfuscator_tail_patch_resisted():
    """OBF-2g 源码完整性覆盖 EOF：尾部追加 / 删行 / 改行均应 Silent
    Corrupt（v2.5 曾只覆盖前缀，追加 164 字节静默通过）"""
    print("[测试105g] 尾部 patch 抵抗")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="PatchSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=29)

        # 对照：不 patch 正常
        proc = subprocess.run(
            [sys.executable, output, "--headless", "--frames", "10",
             "--no-audio"],
            capture_output=True, text=True, timeout=90,
            stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stderr

        source = open(output, encoding="utf-8").read()
        lines = source.splitlines()

        variants = {
            "tail-append": source + "\nprint('INJECTED-OK')\n",
            "tail-delete": "\n".join(lines[:-1]) + "\n",
            # 行内加注释：保持缩进与语法合法，只改内容——自校验应察觉。
            # （v2.9 起加载器整体缩进在入口函数内，不能再插模块级 def）
            "line-edit": source.replace(
                "    return False", "    return False  # mutated", 1),
        }
        for name, mutated in variants.items():
            path = os.path.join(folder, f"p_{name}.py")
            with open(path, "w", encoding="utf-8", newline='\n') as handle:
                handle.write(mutated)
            proc = subprocess.run(
                [sys.executable, path, "--headless", "--frames", "10",
                 "--no-audio"],
                capture_output=True, text=True, timeout=90,
                stdin=subprocess.DEVNULL)
            assert proc.returncode != 0, f"{name} 应 Silent Corrupt"
            combined = (proc.stdout or '') + (proc.stderr or '')
            assert 'INJECTED-OK' not in combined, name

            # DEBUG 诊断可见
            proc = subprocess.run(
                [sys.executable, path, "--headless", "--frames", "10",
                 "--no-audio"],
                capture_output=True, text=True, timeout=90,
                stdin=subprocess.DEVNULL,
                env={**os.environ, "SCRATCH_OBF_DEBUG": "1"})
            # tail-delete 会删掉 finally 的必填语句 -> 模块语法错误，
            # 在自校验运行前就失败；其余变体应命中 integrity 诊断
            if name != "tail-delete":
                assert 'integrity' in (proc.stderr or ''), name

    print("  [PASS] 尾部 patch 抵抗通过")
    return True


def test_recipe_derivation_order():
    """OBF-2h D10 回归：派生片段必须按 index 升序计算（父先于子），
    否则加载器按序发射时两端 K_root 分歧 -> 产物自砖（约 12.8% 种子）"""
    print("[测试105h] 派生片段顺序")

    import random as _random
    from obfuscator.payload import make_recipe

    for seed in range(2000):
        rec = make_recipe(_random.Random(seed), 5, ['a.svg'])
        frags = list(rec.fragments)
        sim = []
        for idx in range(8):
            hit = [d for d in rec.derived if d[0] == idx]
            if not hit:
                sim.append(frags[idx])
                continue
            _, parent, mult, addend, xor_c, form = hit[0]
            base = (sim[parent] ^ xor_c) if form else sim[parent]
            sim.append((base * mult + addend) & 0xFFFFFFFFFFFFFFFF)
        assert sim == frags, f"seed={seed} 派生顺序不一致"

    print("  [PASS] 派生片段顺序通过")
    return True


def test_dec_caller_identity():
    """OBF-2i 回归：dec 只接受 _boot/_clh/_alh 的 code object 身份，
    外部代码（含截断重编译的 '<module>' 帧）调用即 Silent Corrupt"""
    print("[测试105i] dec 调用方身份")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="CallerSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=10)

        probe = os.path.join(folder, "probe.py")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write('''import sys, os
os.environ['SDL_VIDEODRIVER'] = 'dummy'
sys.argv = ['probe', '--headless', '--frames', '2', '--no-audio']
real_exit = sys.exit
class Stop(Exception):
    pass
def fake_exit(code=0):
    raise Stop()
sys.exit = fake_exit
src = open(%r, encoding='utf-8').read()
ns = {'__name__': 'probe', '__file__': %r}
try:
    exec(compile(src, %r, 'exec'), ns)
except Stop:
    pass
finally:
    sys.exit = real_exit
# 加载器已整体收进入口函数，dec 不再是模块属性——从活动对象里找。
import gc
dec = None
for obj in gc.get_objects():
    code = getattr(obj, '__code__', None)
    if code is not None and '_getframe' in code.co_names \\
            and 'from_bytes' in code.co_names:
        dec = obj
        break
assert dec is not None
try:
    dec('00', b'')
except Exception:
    pass
''' % (output, output, output))
        proc = subprocess.run(
            [sys.executable, probe], capture_output=True, text=True,
            timeout=180, stdin=subprocess.DEVNULL,
            env={**os.environ, "SCRATCH_OBF_DEBUG": "1"})
        assert 'integrity' in (proc.stderr or ''), proc.stderr[-400:]

    print("  [PASS] dec 调用方身份通过")
    return True


def test_loader_namespace_minimized():
    """OBF-2k A13 回归：加载器整体收进入口函数后，import/exec 完成时
    模块命名空间不再暴露 8 片段整数串、分段表、明文字符串表"""
    print("[测试105k] 加载器命名空间最小化")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="NsSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=17)

        probe = os.path.join(folder, "probe.py")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write('''import os, re, sys, types
os.environ['SDL_VIDEODRIVER'] = 'dummy'
os.environ['SDL_AUDIODRIVER'] = 'dummy'
sys.argv = ['probe', '--headless', '--frames', '1', '--no-audio']
src = open(%r, encoding='utf-8').read()
ns = {'__name__': 'probe', '__file__': %r}
try:
    exec(compile(src, %r, 'exec'), ns)
except SystemExit:
    pass                            # 入口先擦除，再 sys.exit

funcs = [v for v in ns.values() if isinstance(v, types.FunctionType)]
assert not funcs, f'入口函数未从命名空间移除: {len(funcs)}'

runs, run = [], []
for value in ns.values():
    if isinstance(value, int) and not isinstance(value, bool):
        run.append(value)
    else:
        if len(run) >= 8:
            runs.append(run)
        run = []
assert not runs, '命名空间仍存在 8 片段整数串'

for value in ns.values():
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        rows = [r for r in value[:3]
                if isinstance(r, (list, tuple)) and len(r) == 4
                and isinstance(r[0], str)
                and re.fullmatch(r'[0-9a-f]{16,64}', r[0] or 'x')
                and isinstance(r[1], (bytes, bytearray))
                and isinstance(r[2], (bytes, bytearray))]
        assert len(rows) < 3, '命名空间仍存在分段表'

long_strs = [v for v in ns.values()
             if isinstance(v, (list, tuple)) and len(v) > 100
             and all(isinstance(x, str) for x in v)]
assert not long_strs, '命名空间仍存在明文字符串表'
''' % (output, output, output))
        proc = subprocess.run(
            [sys.executable, probe], capture_output=True, text=True,
            timeout=180, stdin=subprocess.DEVNULL,
            env={**os.environ, "SDL_VIDEODRIVER": "dummy"})
        assert proc.returncode == 0, (proc.stdout or '') + (proc.stderr or '')

    print("  [PASS] 加载器命名空间最小化通过")
    return True


def test_loader_antihook():
    """OBF-2l F-16 回归：Python 层包装 hmac / zlib / base64 后，
    产物仍能运行且解密路径不调用这些钩子"""
    print("[测试105l] 加载器反插桩")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="HookSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=31)

        probe = os.path.join(folder, "probe.py")
        hook_flag = os.path.join(folder, "hook.txt")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write('''import base64, hmac, os, sys, zlib
os.environ['SDL_VIDEODRIVER'] = 'dummy'
os.environ['SDL_AUDIODRIVER'] = 'dummy'
sys.argv = ['probe', '--headless', '--frames', '1', '--no-audio']
def _mark():
    open(%r, 'wb').write(b'HOOK')
    raise SystemExit(1)
hmac.new = lambda *a, **k: _mark()
zlib.decompress = lambda *a, **k: _mark()
base64.b64decode = lambda *a, **k: _mark()
base64.b85decode = lambda *a, **k: _mark()
src = open(%r, encoding='utf-8').read()
try:
    exec(compile(src, %r, 'exec'),
         {'__name__': 'probe', '__file__': %r})
except SystemExit:
    raise
except Exception:
    pass
''' % (hook_flag, output, output, output))
        proc = subprocess.run(
            [sys.executable, probe], capture_output=True, text=True,
            timeout=180, stdin=subprocess.DEVNULL,
            env={**os.environ, "SDL_VIDEODRIVER": "dummy"})
        assert not os.path.exists(hook_flag), (
            "钩子被执行：加载器未识别插桩\n"
            + (proc.stdout or '') + (proc.stderr or ''))

    print("  [PASS] 加载器反插桩通过")
    return True


def test_vault_no_plaintext_window():
    """OBF-2m F-22 回归：启动期 2ms GC 轮询抓不到 list[str] 明文表
    （字符串逐条直接加密进 Vault，没有 list[str] 明文窗口）"""
    print("[测试105m] Vault 启动明文窗口")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", "say", None,
                         top_level=True),
            "say": block("looks_say", None, "hat",
                         {"MESSAGE": [1, [10, "TOP SECRET UNIQUE"]]}),
        }, name="VaultSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=41)

        probe = os.path.join(folder, "probe.py")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write('''import gc, os, sys, threading, time
os.environ['SDL_VIDEODRIVER'] = 'dummy'
os.environ['SDL_AUDIODRIVER'] = 'dummy'
sys.argv = ['probe', '--headless', '--frames', '30', '--no-audio']
# CPython 3.11 已知竞争：gc.get_objects() 会给正在由生成器构建的
# tuple 增加引用，使 PyTuple_SetItem 的 refcount==1 检查失败并抛
# SystemError(tupleobject.c)。这里先导入 pygame，避免轮询线程运行
# 期间首次导入 pkg_resources/typing 触发该竞争；测试目标仍是加载器
# 启动期是否出现 list[str] 明文窗口。
import pygame
marker = 'TOP SECRET UNIQUE'
plain = []
stop = False

def poll():
    while not stop:
        for obj in gc.get_objects():
            try:
                if isinstance(obj, (list, tuple)) and len(obj) > 100 \\
                        and all(isinstance(x, str) for x in obj):
                    if any(marker in x for x in obj):
                        plain.append(len(obj))
            except Exception:
                pass
        time.sleep(0.002)

thread = threading.Thread(target=poll, daemon=True)
thread.start()
src = open(%r, encoding='utf-8').read()
try:
    exec(compile(src, %r, 'exec'),
         {'__name__': 'probe', '__file__': %r})
except SystemExit:
    pass
finally:
    stop = True
    thread.join(0.3)
print('F22', plain[:3])
''' % (output, output, output))
        proc = subprocess.run(
            [sys.executable, probe], capture_output=True, text=True,
            timeout=180, stdin=subprocess.DEVNULL,
            env={**os.environ, "SDL_VIDEODRIVER": "dummy"})
        assert 'F22 []' in (proc.stdout or ''), proc.stdout + proc.stderr

    print("  [PASS] Vault 启动明文窗口通过")
    return True


def test_decoy_structure_perturbed():
    """OBF-2j A12 回归：诱饵簇与真簇不得构成结构克隆对

    复刻攻击方判据：co_code + 参数形状 + 常量类型结构（忽略标识符）
    的多重集重叠率 >=55% 即克隆对。诱饵从多个真簇拼接；真/假函数
    注入互不重叠的簇序 pad，嵌套推导式/lambda 同步扰变；簇序随机交织。
    """
    print("[测试105j] 诱饵结构扰变")

    import ast
    import hashlib
    from collections import Counter
    from obfuscator.ast_obf import obfuscate_module

    def code_fp(code):
        consts = []
        for const in code.co_consts:
            if isinstance(const, type(code)):
                consts.append(('code', code_fp(const)))
            else:
                consts.append((type(const).__name__,))
        return (code.co_argcount, code.co_posonlyargcount,
                code.co_kwonlyargcount, code.co_nlocals, code.co_flags,
                code.co_code, tuple(consts))

    def all_codes(code):
        out = [code]
        for const in code.co_consts:
            if isinstance(const, type(code)):
                out.extend(all_codes(const))
        return out

    def multiset(code):
        return Counter(
            hashlib.sha256(repr(code_fp(f)).encode()).hexdigest()
            for f in all_codes(code)[1:])

    source = (
        "class Base:\n"
        "    def step(self, x):\n"
        "        return x + 1\n"
        "def g(xs):\n"
        "    ys = [x * 2 for x in xs if x > 0]\n"
        "    zs = {x: x + 1 for x in xs}\n"
        "    f = lambda v: v + 1\n"
        "    return sum(f(v) for v in ys) + len(zs)\n"
        + "".join(
            f"def f{i}(x):\n"
            f"    if x > {i}:\n"
            f"        return x * {i}\n"
            f"    return x + {i}\n"
            for i in range(10))
        + "def main():\n"
          "    return 1\n")

    for seed in range(12):
        tree = ast.parse(source)
        result = obfuscate_module(tree, seed)
        assert result.decoy_count >= 1, f"seed={seed} 未生成诱饵"
        fps = [multiset(compile(src, '<c>', 'exec'))
               for src in result.clusters]
        for a in range(len(fps)):
            for b in range(a + 1, len(fps)):
                common = sum((fps[a] & fps[b]).values())
                smaller = min(sum(fps[a].values()), sum(fps[b].values()))
                assert not (smaller and common / smaller >= 0.55), (
                    f"seed={seed} cluster {a}/{b} 结构克隆 "
                    f"{common}/{smaller}")

    print("  [PASS] 诱饵结构扰变通过")
    return True


def test_memory_code_tamper_detected():
    """OBF-2n 报告攻击 B：保留原文件、只在内存改写入口函数 -> Silent Corrupt

    磁盘自校验看不到内存改写；新增的 code object 摘要必须命中。
    """
    print("[测试105n] 内存代码篡改检测")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="MemSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=47)

        source = open(output, encoding="utf-8").read()
        lines = source.splitlines()
        index = next(i for i, line in enumerate(lines)
                     if re.match(r'^def _\w+\(\):$', line))
        lines.insert(index + 1, '    pass')
        mutated = "\n".join(lines) + "\n"
        mutated_path = os.path.join(folder, "mutated.py")
        with open(mutated_path, "w", encoding="utf-8",
                  newline='\n') as handle:
            handle.write(mutated)

        probe = os.path.join(folder, "probe.py")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write(
                "import os, sys\n"
                "os.environ['SDL_VIDEODRIVER'] = 'dummy'\n"
                "os.environ['SDL_AUDIODRIVER'] = 'dummy'\n"
                "path, mutated = sys.argv[1], sys.argv[2]\n"
                "sys.argv = [path, '--headless', '--frames', '5', "
                "'--no-audio']\n"
                "src = open(mutated, encoding='utf-8').read()\n"
                "rc = 0\n"
                "try:\n"
                "    exec(compile(src, path, 'exec'),\n"
                "         {'__name__': '__main__', '__file__': path})\n"
                "except SystemExit as exc:\n"
                "    rc = exc.code if isinstance(exc.code, int) else 0\n"
                "except BaseException:\n"
                "    rc = 1\n"
                "sys.exit(rc)\n"
            )
        proc = subprocess.run(
            [sys.executable, probe, output, mutated_path],
            capture_output=True, text=True, timeout=180,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "SCRATCH_OBF_DEBUG": "1"})
        assert 'integrity' in (proc.stderr or ''), proc.stderr[-500:]
        assert proc.returncode != 0, "内存改写后应 Silent Corrupt"

    print("  [PASS] 内存代码篡改检测通过")
    return True


def test_audit_hook_guard():
    """OBF-2o 报告 D1：运行期新增审计钩子应命中守卫（Silent Corrupt）"""
    print("[测试105o] 审计钩子守卫")

    with tempfile.TemporaryDirectory() as folder:
        project_json = make_project({
            "hat": block("event_whenflagclicked", None, None, top_level=True),
        }, name="AuditSprite")
        project_json["targets"].insert(0, _stage_target())
        sb3 = _write_sb3(folder, project_json)
        output = os.path.join(folder, "protected.py")
        obfuscate_sb3(sb3, output, embed_assets=True, seed=53)

        probe = os.path.join(folder, "probe.py")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write(
                "import os, sys\n"
                "os.environ['SDL_VIDEODRIVER'] = 'dummy'\n"
                "os.environ['SDL_AUDIODRIVER'] = 'dummy'\n"
                "path = sys.argv[1]\n"
                "sys.argv = [path, '--headless', '--frames', '1', "
                "'--no-audio']\n"
                "real_exit = sys.exit\n"
                "class Stop(Exception):\n"
                "    pass\n"
                "def fake_exit(code=0):\n"
                "    raise Stop()\n"
                "sys.exit = fake_exit\n"
                "src = open(path, encoding='utf-8').read()\n"
                "try:\n"
                "    exec(compile(src, path, 'exec'),\n"
                "         {'__name__': '__main__', '__file__': path})\n"
                "except Stop:\n"
                "    pass\n"
                "finally:\n"
                "    sys.exit = real_exit\n"
                "sys.addaudithook(lambda *a: None)\n"
            )
        proc = subprocess.run(
            [sys.executable, probe, output],
            capture_output=True, text=True, timeout=180,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "SCRATCH_OBF_DEBUG": "1"})
        assert 'integrity' in (proc.stderr or ''), proc.stderr[-500:]

    print("  [PASS] 审计钩子守卫通过")
    return True


def test_decoy_clusters_loadable():
    """OBF-2p 报告 D5：诱饵簇引用的顶层名有哑定义，诱饵可真正加载"""
    print("[测试105p] 诱饵簇可加载")

    import random as _random
    from obfuscator.ast_obf import _make_decoy_clusters

    clusters = [
        "def a(x):\n    return x + 1\ndef b(y):\n    return a(y) * 2\n",
        "class K:\n    def m(self, z):\n        return z - 1\n"
        "def make(z):\n    return K().m(z)\n",
    ]
    decoys, needed = _make_decoy_clusters(clusters, _random.Random(5), set())
    assert decoys, "未生成诱饵"
    assert needed, "未返回需要的顶层名"

    namespace = {name: type(name, (), {}) for name in needed}
    for source, entry in decoys:
        exec(compile(source, "<decoy>", "exec"), namespace)
        assert entry in namespace

    print("  [PASS] 诱饵簇可加载通过")
    return True


def test_string_table_call_tokens():
    """OBF-2r 报告 D6：同一字符串的每个调用点使用独立令牌"""
    print("[测试105r] 字符串逐调用点令牌")

    import ast
    from obfuscator.ast_obf import obfuscate_module

    source = ("def a():\n    return 'dup'\n"
              "def b():\n    return 'dup'\n")
    result = obfuscate_module(ast.parse(source), 3)
    pairs = [(idx, token) for idx, token in result.str_tokens
             if result.str_entries[idx] == 'dup']
    assert len(pairs) >= 2, pairs
    assert len({token for _idx, token in pairs}) == len(pairs), pairs
    text = ast.unparse(result.tree)
    assert "'dup'" not in text
    # 引用形式必须是二元组下标，而不是裸索引
    assert "[(1" not in text and "[1]" not in text

    print("  [PASS] 字符串逐调用点令牌通过")
    return True


def test_sb3obf_rejects_unknown_flags():
    """OBF-2q 报告 D10：sb3obf 不再静默忽略 --native/--license-*"""
    print("[测试105q] sb3obf 未知参数")

    converter = os.path.join(_SRC_DIR, "converter.py")
    proc = subprocess.run(
        [sys.executable, converter, "sb3obf", "in.sb3", "out.py", "--native"],
        capture_output=True, text=True, timeout=120,
        stdin=subprocess.DEVNULL)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "未知参数" in (proc.stderr or ""), proc.stderr

    proc = subprocess.run(
        [sys.executable, converter, "sb3obf", "in.sb3", "out.py",
         "--license-file", "license.dat"],
        capture_output=True, text=True, timeout=120,
        stdin=subprocess.DEVNULL)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "未知参数" in (proc.stderr or ""), proc.stderr

    print("  [PASS] sb3obf 未知参数通过")
    return True


TESTS = [
    test_obfuscator_constant_folding,
    test_obfuscator_end_to_end,
    test_obfuscator_no_source_leak_in_bytecode,
    test_obfuscator_tamper_detected,
    test_obfuscator_antidebug_detected,
    test_obfuscator_external_assets,
    test_obfuscator_no_static_anchors,
    test_obfuscator_resists_exec_hook,
    test_license_binding,
    test_native_build,
    test_obfuscator_tail_patch_resisted,
    test_recipe_derivation_order,
    test_dec_caller_identity,
    test_decoy_structure_perturbed,
    test_loader_namespace_minimized,
    test_loader_antihook,
    test_vault_no_plaintext_window,
    test_memory_code_tamper_detected,
    test_audit_hook_guard,
    test_decoy_clusters_loadable,
    test_string_table_call_tokens,
    test_sb3obf_rejects_unknown_flags,
]

"""Scratch VM 显式可信 Python 扩展测试。"""

import json

import pytest

from _support import block, make_project, parse_scratch_project
from scratch_vm import DebugController, ExtensionLoadError, VMInterpreter, build_module, load_project


def make_vm(project, tmp_path, extensions=None):
    module = build_module(project, str(tmp_path))
    runtime = module.create_runtime(headless=True, audio=False, maximize=False)
    try:
        vm = VMInterpreter(project, module, runtime, extensions=extensions)
        sprite, = module.create_sprites(runtime)
    except Exception:
        runtime.shutdown()
        raise
    return vm, runtime, sprite


def test_explicit_files_command_and_nested_reporters(tmp_path):
    first = tmp_path / 'commands.py'
    first.write_text(
        'def register(registry):\n'
        '    registry.register("demo_check", check)\n'
        'def check(inputs, fields):\n'
        '    assert inputs == {"VALUE": 9, "TEXT": "hi"}\n'
        '    assert fields == {"CHOICE": "keep"}\n'
        '    return "ignored"\n', encoding='utf-8')
    second = tmp_path / 'reporters.py'
    second.write_text(
        'def register(registry):\n'
        '    registry.register("demo_twice", twice)\n'
        'def twice(inputs, fields):\n'
        '    return inputs["N"] * fields["FACTOR"]\n', encoding='utf-8')
    raw = make_project({
        'flag': block('event_whenflagclicked', 'cmd', top_level=True),
        'cmd': block('demo_check', 'set', 'flag',
                     inputs={'VALUE': [2, 'add'], 'TEXT': [1, [10, 'hi']]},
                     fields={'CHOICE': ['keep', 'field-id']}),
        'add': block('operator_add', parent='cmd',
                     inputs={'NUM1': [2, 'inner'], 'NUM2': [1, [4, '1']]}),
        'inner': block('demo_twice', parent='add', inputs={'N': [1, [4, '4']]},
                       fields={'FACTOR': [2, None]}),
        'set': block('data_setvariableto', parent='cmd',
                     inputs={'VALUE': [2, 'outer']}, fields={'VARIABLE': ['score', 'v']}),
        'outer': block('demo_twice', parent='set', inputs={'N': [2, 'nested']},
                       fields={'FACTOR': [3, None]}),
        'nested': block('demo_twice', parent='outer', inputs={'N': [1, [4, '5']]},
                        fields={'FACTOR': [2, None]}),
    })
    raw['targets'][0]['variables'] = {'v': ['score', 0]}
    raw['extensions'] = ['demo']
    project = parse_scratch_project(raw)
    cmd = project.sprites[0].statements[0].next
    assert cmd.extra['block_id'] == 'cmd'
    assert cmd.next.value.extra['block_id'] == 'outer'
    vm, runtime, sprite = make_vm(project, tmp_path, [first, second])
    try:
        vm.run_script(sprite, 0)
        assert sprite.score == 30
        assert cmd.next.value.to_python_source().startswith("self.extension('demo',")
    finally:
        runtime.shutdown()


def test_registration_is_vm_local_and_preserves_bundled_fallback(tmp_path):
    raw = make_project({
        'flag': block('event_whenflagclicked', 'text', top_level=True),
        'text': block('text_setText', parent='flag', inputs={'TEXT': [1, [10, 'stock']]}),
    })
    raw['extensions'] = ['text']
    project = parse_scratch_project(raw)
    vm, runtime, sprite = make_vm(project, tmp_path)
    try:
        seen = []
        vm.register_extension('text_setText', lambda inputs, fields: seen.append(inputs['TEXT']))
        with pytest.raises(ValueError, match='text_setText'):
            vm.register_extension('text_setText', lambda inputs, fields: None)
        vm.run_script(sprite, 0)
        assert seen == ['stock']
        assert not sprite._text_active()
    finally:
        runtime.shutdown()
    vm, runtime, sprite = make_vm(project, tmp_path)
    try:
        vm.run_script(sprite, 0)
        assert sprite._text_displayed() == 'stock'
        assert seen == ['stock']
    finally:
        runtime.shutdown()


def test_load_errors_are_reported_and_registration_is_atomic(tmp_path):
    project = parse_scratch_project(make_project({}))
    vm, runtime, _ = make_vm(project, tmp_path)
    try:
        vm.register_extension('demo_taken', lambda inputs, fields: None)
        plugin = tmp_path / 'duplicate.py'
        plugin.write_text(
            'def register(registry):\n'
            '    registry.register("demo_partial", lambda inputs, fields: None)\n'
            '    registry.register("demo_taken", lambda inputs, fields: None)\n',
            encoding='utf-8')
        with pytest.raises(ExtensionLoadError, match=r'duplicate\.py: .*demo_taken'):
            vm.load_extension(plugin)
        vm.register_extension('demo_partial', lambda inputs, fields: None)
        plugin = tmp_path / 'broken.py'
        plugin.write_text('def register(\n', encoding='utf-8')
        with pytest.raises(ExtensionLoadError, match=r'broken\.py: SyntaxError'):
            vm.load_extension(plugin)
        with pytest.raises(ExtensionLoadError, match='本地 .py'):
            vm.load_extension('https://example.invalid/extension.py')
    finally:
        runtime.shutdown()


@pytest.mark.parametrize('expr', [False, True])
def test_callback_errors_report_once_and_keep_source(tmp_path, expr):
    raw = make_project({
        'flag': block('event_whenflagclicked', 'cmd', top_level=True),
        'cmd': (block('motion_movesteps', parent='flag', inputs={'STEPS': [2, 'reporter']})
                if expr else block('demo_fail', parent='flag')),
        'reporter': block('demo_fail', parent='cmd'),
    })
    raw['extensions'] = ['demo']
    project = parse_scratch_project(raw)
    vm, runtime, sprite = make_vm(project, tmp_path)
    controller = DebugController(vm, runtime, project)
    vm.debug = controller

    def fail(inputs, fields):
        raise StopIteration('extension failed')

    try:
        vm.register_extension('demo_fail', fail)
        with pytest.raises(RuntimeError, match='extension failed'):
            vm.run_script(sprite, 0)
        error, = controller.errors
        assert error['block_id'] == 'cmd'
        assert f"block={'reporter' if expr else 'cmd'}" in error['message']
        assert 'demo_fail' in error['message']
    finally:
        controller.shutdown()
        runtime.shutdown()


def test_project_metadata_does_not_load_local_python(tmp_path):
    plugin = tmp_path / 'not_trusted.py'
    marker = tmp_path / 'executed'
    plugin.write_text(
        f'from pathlib import Path\nPath({str(marker)!r}).touch()\n'
        'def register(registry):\n'
        '    registry.register("demo_maybe", lambda inputs, fields: 42)\n',
        encoding='utf-8')
    raw = make_project({
        'flag': block('event_whenflagclicked', 'move', top_level=True),
        'move': block('motion_movesteps', parent='flag', inputs={'STEPS': [2, 'read']}),
        'read': block('demo_maybe', parent='move'),
    })
    raw['extensions'] = ['demo']
    raw['extensionURLs'] = {'demo': plugin.as_uri()}
    raw['meta']['extensions'] = [str(plugin)]
    path = tmp_path / 'project.json'
    path.write_text(json.dumps(raw), encoding='utf-8')
    with load_project(str(path)) as loaded:
        vm, runtime, sprite = make_vm(loaded.project, tmp_path)
        try:
            vm.run_script(sprite, 0)
            assert sprite.x == 0
            assert not marker.exists()
            vm.load_extension(plugin)
            vm.run_script(sprite, 0)
            assert sprite.x == 42
            assert marker.exists()
        finally:
            runtime.shutdown()

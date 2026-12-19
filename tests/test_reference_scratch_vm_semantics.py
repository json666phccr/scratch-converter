"""Compare observable semantics with the pinned official Scratch VM."""

import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

if not os.environ.get('SCRATCH_VM_PREFIX'):
    pytest.skip('SCRATCH_VM_PREFIX is not set; official VM comparison is CI-only',
                allow_module_level=True)

from _support import block
from converter import ScratchConverter


VM_VERSION = '5.0.300'


RUN_VM = r'''
const fs = require('node:fs');
const path = require('node:path');
const modulePath = path.join(process.env.SCRATCH_VM_PREFIX, 'node_modules', 'scratch-vm');
if (require(path.join(modulePath, 'package.json')).version !== process.argv[3]) throw new Error('wrong VM version');
const VM = require(modulePath);
const vm = new VM();
(async () => {
  try {
    await vm.loadProject(Uint8Array.from(fs.readFileSync(process.argv[2])).buffer);
    vm.runtime.currentStepTime = 1000 / 30;
    vm.greenFlag();
    for (let frame = 0; frame < 60 && vm.runtime.threads.length; frame++) vm.runtime._step();
    if (vm.runtime.threads.length) throw new Error('fixture did not finish');
    const stage = vm.runtime.getTargetForStage();
    const sprite = vm.runtime.targets.find(target => !target.isStage);
    console.log('SCRATCH_RESULT ' + JSON.stringify({
      count: stage.variables.stage_count.value,
      log: stage.variables.stage_log.value,
      spriteCount: sprite.variables.sprite_count.value,
      spriteLog: sprite.variables.sprite_log.value
    }));
  } finally { vm.quit(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''


RUN_PYTHON = r'''
import json
import runpy
import sys

project = runpy.run_path(sys.argv[1])
rt = project['ScratchRuntime'](headless=True, audio=False)
stage = project['Stage']()
sprite = project['Receiver']()
rt.add_sprite(stage)
rt.add_sprite(sprite)
try:
    rt.start(max_frames=300)
    print('SCRATCH_RESULT ' + json.dumps({
        'count': getattr(stage, stage.VAR_ATTRS['同名']),
        'log': getattr(stage, stage.LIST_ATTRS['日志😀']),
        'spriteCount': getattr(sprite, sprite.VAR_ATTRS['同名']),
        'spriteLog': getattr(sprite, sprite.LIST_ATTRS['日志😀']),
    }, ensure_ascii=False))
finally:
    rt.shutdown()
'''


def _fixture(path):
    stage_vars = {'stage_count': ['同名', 0]}
    stage_lists = {'stage_log': ['日志😀', []]}
    sprite_vars = {'sprite_count': ['同名', 0]}
    sprite_lists = {'sprite_log': ['日志😀', []]}
    stage = {
        'isStage': True, 'name': 'Stage', 'variables': stage_vars, 'lists': stage_lists,
        'broadcasts': {'记录': '记录'}, 'comments': {}, 'currentCostume': 0,
        'costumes': [], 'sounds': [], 'volume': 100, 'layerOrder': 0,
        'blocks': {
            'green': block('event_whenflagclicked', 'choose', top_level=True),
            # An absent Boolean input is an empty false value in Scratch VM.
            'choose': block('control_if_else', 'send', 'green', inputs={
                'SUBSTACK': [2, 'true_branch'], 'SUBSTACK2': [2, 'false_branch'],
            }),
            'true_branch': block('data_changevariableby', parent='choose', fields={'VARIABLE': ['同名', 'stage_count']},
                                 inputs={'VALUE': [1, [4, '99']]}),
            'false_branch': block('data_changevariableby', parent='choose', fields={'VARIABLE': ['同名', 'stage_count']},
                                  inputs={'VALUE': [1, [4, '2']]}),
            'send': block('event_broadcastandwait', 'after', 'choose', inputs={
                'BROADCAST_INPUT': [1, [11, '记录', '记录']],
            }),
            'after': block('data_addtolist', parent='send', fields={'LIST': ['日志😀', 'stage_log']},
                           inputs={'ITEM': [1, [10, '后😀']]}),
        },
    }
    sprite = {
        'isStage': False, 'name': 'Receiver', 'variables': sprite_vars, 'lists': sprite_lists,
        'broadcasts': {'记录': '记录'}, 'comments': {}, 'currentCostume': 0,
        'costumes': [], 'sounds': [], 'volume': 100, 'layerOrder': 1,
        'blocks': {
            'receive': block('event_whenbroadcastreceived', 'change', top_level=True,
                             fields={'BROADCAST_OPTION': ['记录', '记录']}),
            'change': block('data_changevariableby', 'append', 'receive',
                            fields={'VARIABLE': ['同名', 'sprite_count']},
                            inputs={'VALUE': [1, [4, '3']]}),
            'append': block('data_addtolist', parent='change',
                            fields={'LIST': ['日志😀', 'sprite_log']},
                            inputs={'ITEM': [1, [10, '前😀']]}),
        },
    }
    asset_id = 'e19717a5b5ee0a7ebbf8e40c5d68ccaa'
    costume = {'name': 'blank', 'assetId': asset_id, 'dataFormat': 'svg',
               'md5ext': f'{asset_id}.svg', 'rotationCenterX': 0, 'rotationCenterY': 0}
    stage['costumes'] = [costume]
    sprite['costumes'] = [costume]
    project = {
        'targets': [stage, sprite], 'monitors': [], 'extensions': [],
        'meta': {'semver': '3.0.0', 'vm': '0.2.0', 'agent': ''},
    }
    with ZipFile(path, 'w') as archive:
        archive.writestr('project.json', json.dumps(project, ensure_ascii=False))
        archive.writestr(costume['md5ext'], '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>')


def _run(command, cwd, env):
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True,
                            text=True, encoding='utf-8', timeout=60)
    assert result.returncode == 0, result.stdout + '\n' + result.stderr
    lines = [line.removeprefix('SCRATCH_RESULT ') for line in result.stdout.splitlines()
             if line.startswith('SCRATCH_RESULT ')]
    assert len(lines) == 1, result.stdout + '\n' + result.stderr
    return json.loads(lines[0])


@pytest.mark.parametrize('split', [False, True], ids=['single-file', 'split-files'])
def test_generated_python_matches_official_vm_for_independent_semantics(tmp_path, split):
    prefix = os.environ.get('SCRATCH_VM_PREFIX')
    assert prefix, f'Set SCRATCH_VM_PREFIX for scratch-vm@{VM_VERSION}'
    env = dict(os.environ, SCRATCH_VM_PREFIX=str(Path(prefix).resolve()),
               SDL_VIDEODRIVER='dummy', SDL_AUDIODRIVER='dummy', PYGAME_HIDE_SUPPORT_PROMPT='1')
    source = tmp_path / 'semantic.sb3'
    output = tmp_path / 'main.py'
    _fixture(source)

    runner = tmp_path / 'official.cjs'
    runner.write_text(RUN_VM, encoding='utf-8')
    reference = _run(['node', str(runner), str(source), VM_VERSION], tmp_path, env)
    assert reference == {
        'count': 2, 'log': ['后😀'], 'spriteCount': 3, 'spriteLog': ['前😀'],
    }

    converter = ScratchConverter()
    converter.scratch_to_python(source, output, split=split, strict=True)
    assert converter.last_status == 'success'
    generated = _run([sys.executable, '-c', RUN_PYTHON, str(output)], tmp_path, env)
    assert generated == reference
''
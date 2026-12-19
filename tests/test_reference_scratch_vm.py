"""Run one synthetic SB3 in official Scratch VM and in generated Python."""

import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

from _support import block, make_project
from converter import ScratchConverter


VM_VERSION = '5.0.300'


# Manually step the pinned official VM to quiescence; no renderer or project fetch.
RUN_OFFICIAL_VM = r'''
const fs = require('node:fs');
const path = require('node:path');
const modulePath = path.join(process.env.SCRATCH_VM_PREFIX, 'node_modules', 'scratch-vm');
const version = require(path.join(modulePath, 'package.json')).version;
if (version !== process.argv[3]) throw new Error(`Unexpected scratch-vm version: ${version}`);
const VM = require(modulePath);
const vm = new VM();
(async () => {
    try {
        await vm.loadProject(Uint8Array.from(fs.readFileSync(process.argv[2])).buffer);
        vm.runtime.currentStepTime = 1000 / 30;
        vm.greenFlag();
        for (let frame = 0; frame < 60 && vm.runtime.threads.length; frame++) {
            vm.runtime._step();
        }
        if (vm.runtime.threads.length) throw new Error('Synthetic project did not finish');
        const {variables} = vm.runtime.getTargetForStage();
        console.log('SCRATCH_RESULT ' + JSON.stringify({count: variables.counter.value, log: variables.log.value}));
    } finally {
        vm.quit();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
'''


RUN_GENERATED_PYTHON = r'''
import json
import runpy
import sys

project = runpy.run_path(sys.argv[1])
rt = project['ScratchRuntime'](headless=True, audio=False)
stage = project['Stage']()
rt.add_sprite(stage)
rt.add_sprite(project['Receiver']())
try:
    rt.start(max_frames=300)
    print('SCRATCH_RESULT ' + json.dumps({
        'count': getattr(stage, stage.VAR_ATTRS['count']),
        'log': getattr(stage, stage.LIST_ATTRS['log']),
    }))
finally:
    rt.shutdown()
'''


def _write_project(path):
    counter = {'VARIABLE': ['count', 'counter']}
    log = {'LIST': ['log', 'log']}
    project = make_project({
        'receive': block('event_whenbroadcastreceived', 'repeat', top_level=True,
                         fields={'BROADCAST_OPTION': ['record', 'record']}),
        'repeat': block('control_repeat', parent='receive', inputs={
            'TIMES': [1, [6, '2']], 'SUBSTACK': [2, 'append_count'],
        }),
        'append_count': block('data_addtolist', 'increment', 'repeat', fields=log,
                              inputs={'ITEM': [3, [12, 'count', 'counter'], [10, '']]}),
        'increment': block('data_changevariableby', parent='append_count', fields=counter,
                           inputs={'VALUE': [1, [4, '1']]}),
    }, name='Receiver')
    sprite = project['targets'][0]
    stage = {
        'isStage': True, 'name': 'Stage', 'variables': {'counter': ['count', 0]},
        'lists': {'log': ['log', []]}, 'broadcasts': {'record': 'record'},
        'comments': {}, 'currentCostume': 0, 'costumes': [], 'sounds': [],
        'volume': 100, 'layerOrder': 0, 'tempo': 60, 'videoTransparency': 50,
        'videoState': 'off', 'textToSpeechLanguage': None,
        'blocks': {
            'green': block('event_whenflagclicked', 'choose', top_level=True),
            # Deliberately omit CONDITION, as for an unfilled Boolean slot in SB3.
            'choose': block('control_if_else', 'send', 'green', inputs={
                'SUBSTACK': [2, 'true_branch'], 'SUBSTACK2': [2, 'false_branch'],
            }),
            'true_branch': block('data_changevariableby', parent='choose', fields=counter,
                                 inputs={'VALUE': [1, [4, '99']]}),
            'false_branch': block('data_changevariableby', parent='choose', fields=counter,
                                  inputs={'VALUE': [1, [4, '2']]}),
            'send': block('event_broadcastandwait', 'append_done', 'choose',
                          inputs={'BROADCAST_INPUT': [1, [11, 'record', 'record']]}),
            'append_done': block('data_addtolist', parent='send', fields=log,
                                 inputs={'ITEM': [1, [10, 'sender done']]}),
        },
    }
    asset_id = 'e19717a5b5ee0a7ebbf8e40c5d68ccaa'
    costume = {'name': 'blank', 'assetId': asset_id, 'dataFormat': 'svg',
               'md5ext': f'{asset_id}.svg', 'rotationCenterX': 0, 'rotationCenterY': 0}
    for target in (stage, sprite):
        target['costumes'] = [costume]
    project['targets'] = [stage, sprite]
    with ZipFile(path, 'w') as archive:
        archive.writestr('project.json', json.dumps(project))
        archive.writestr(costume['md5ext'], '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>')


def _run_json(command, cwd, env):
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True,
                            encoding='utf-8', errors='replace', timeout=60)
    diagnostics = f'{result.stdout}\n{result.stderr}'
    assert result.returncode == 0, diagnostics
    marker = 'SCRATCH_RESULT '
    lines = [line[len(marker):] for line in result.stdout.splitlines() if line.startswith(marker)]
    assert len(lines) == 1, diagnostics
    return json.loads(lines[0])


@pytest.mark.skipif(not os.environ.get('SCRATCH_VM_PREFIX'),
                    reason='未设置官方 Scratch VM 的安装目录 SCRATCH_VM_PREFIX')
def test_generated_python_matches_official_scratch_vm(tmp_path):
    assert os.environ.get('SCRATCH_VM_PREFIX'), (
        f'Set SCRATCH_VM_PREFIX to the temporary npm prefix for scratch-vm@{VM_VERSION}'
    )
    env = dict(os.environ, SCRATCH_VM_PREFIX=str(Path(os.environ['SCRATCH_VM_PREFIX']).resolve()),
               SDL_VIDEODRIVER='dummy', SDL_AUDIODRIVER='dummy', PYGAME_HIDE_SUPPORT_PROMPT='1')
    source, output = tmp_path / 'synthetic.sb3', tmp_path / 'generated.py'
    _write_project(source)

    runner = tmp_path / 'official.cjs'
    runner.write_text(RUN_OFFICIAL_VM, encoding='utf-8')
    reference = _run_json(['node', str(runner), str(source), VM_VERSION], tmp_path, env)
    # Sanity-check that the fixture reached the receiver and that the sender waited.
    assert reference == {'count': 4, 'log': [2, 3, 'sender done']}

    converter = ScratchConverter()
    converter.scratch_to_python(source, output, strict=True)
    assert converter.last_status == 'success'
    generated = _run_json([sys.executable, '-c', RUN_GENERATED_PYTHON, str(output)], tmp_path, env)
    assert generated == reference

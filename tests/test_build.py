"""Tests for the backend build engine."""

from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING
from typing import Any
import zipfile

import pytest
from rich.console import Console

from pyvista_build import BuildConfig
from pyvista_build import Builder
from pyvista_build import BuildError
from pyvista_build import ManifestError
from pyvista_build import __main__ as build_main
from pyvista_build import load_manifest
from pyvista_build import manylinux
from pyvista_build import phases
from pyvista_build import repair
from pyvista_build import tools
from pyvista_build.manifest import OS_NAMES
from pyvista_build.manifest import cmake_unset
from pyvista_build.manifest import parse_manifest
from pyvista_build.manifest import resolve_groups
from pyvista_build.manifest import resolve_options
from pyvista_build.registry import find_manifest
from tests.test_build_manifest import MINIMAL_MANIFEST

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture(autouse=True)
def _unknown_memory(mocker: MockerFixture):
    """Make the default job count one per core, whatever memory the test machine has."""
    mocker.patch.object(tools, 'physical_memory', return_value=None)


@pytest.fixture
def demo():
    return parse_manifest(MINIMAL_MANIFEST)


def _config(tmp_path: Path, **kwargs) -> BuildConfig:
    defaults: dict[str, Any] = {
        'backend': 'vtk',
        'build_dir': tmp_path / 'vtk-build',
        'dry_run': True,
        'os_name': 'linux',
    }
    defaults.update(kwargs)
    return BuildConfig(**defaults)


def _stamp_repair(wheel: Path) -> None:
    """Record a wheel as the repair result, as the container does."""
    record = {'fingerprint': 'abc', 'wheel': wheel.name}
    (wheel.parent / phases._REPAIR_STAMP).write_text(json.dumps(record), encoding='utf-8')


@pytest.fixture
def no_tools(mocker: MockerFixture):
    """Pretend every tool is present and pip is available."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(tools, 'command_succeeds', return_value=True)
    mocker.patch.object(tools, 'compiler_smoke_test', return_value=None)


@pytest.mark.usefixtures('no_tools')
@pytest.mark.parametrize('os_name', OS_NAMES)
def test_dry_run_commands(tmp_path: Path, os_name):
    console = Console(record=True, width=4000, force_terminal=False)
    cfg = _config(
        tmp_path,
        os_name=os_name,
        defines=['FOO=1', 'VTK_WRAP_PYTHON=OFF'],
        ref='v9.7.0',
        compiler_cache='auto',
        repair=True,
        verbose=True,
    )
    builder = Builder(cfg, console)
    assert builder.build() is None
    out = console.export_text()
    assert out.startswith('Building backend: vtk')
    assert 'git clone --progress --filter=blob:none https://gitlab.kitware.com/vtk/vtk.git' in out
    assert 'checkout v9.7.0' in out
    assert '-DFOO=1' in out
    assert '-DVTK_VERSION_SUFFIX= ' in out
    configure = next(line for line in out.splitlines() if ' -GNinja' in line)
    assert configure.index('-DVTK_WRAP_PYTHON=OFF') > configure.index('-DVTK_WRAP_PYTHON=ON')
    assert ('_PYTHON_HOST_PLATFORM=macosx-11.0-' in configure) == (os_name == 'macos')
    repairer = {
        'linux': 'auditwheel repair',
        'macos': 'delocate-wheel',
        'windows': 'delvewheel repair',
    }
    assert repairer[os_name] in out
    assert 'setup.py bdist_wheel' in out
    hint = next(line for line in out.splitlines() if '--force-reinstall' in line)
    assert str(cfg.wheelhouse) in hint
    assert out.splitlines()[1] == 'Dry run: every command is printed and nothing runs.'
    assert out.rstrip().endswith('Dry run: nothing was built.')
    assert 'incremental rebuild' not in out
    launcher = 'sccache' if os_name == 'windows' else 'ccache'
    assert f'-DCMAKE_CXX_COMPILER_LAUNCHER={launcher}' in out
    assert f'$ {launcher} --show-stats' in out


@pytest.mark.usefixtures('no_tools')
def test_dry_run_flags(tmp_path: Path):
    console = Console(record=True, width=4000, force_terminal=False)
    cfg = _config(
        tmp_path,
        minimal=True,
        build_type='Debug',
        jobs=3,
        ref='main',
        version_suffix='',
        options=['smp=TBB'],
        repair=False,
        compiler_cache='none',
    )
    Builder(cfg, console).build()
    out = console.export_text()
    assert 'Compiler cache: none' not in out.splitlines()
    assert 'COMPILER_LAUNCHER' not in out
    assert '-DCMAKE_BUILD_TYPE=Debug' in out
    assert '--parallel 3' in out
    assert '-DVTK_GROUP_ENABLE_Rendering=NO' in out
    assert '-DVTK_SMP_IMPLEMENTATION_TYPE=TBB' in out
    assert '-DVTK_VERSION_SUFFIX= ' in out
    assert 'Skipped (--no-repair).' in out
    hint = next(line for line in out.splitlines() if '--force-reinstall' in line)
    assert str(cfg.dist_dir) in hint


@pytest.mark.usefixtures('no_tools')
def test_dry_run_dev_suffix(tmp_path: Path):
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, ref='main'), console).build()
    assert '-DVTK_VERSION_SUFFIX=dev0+g<sha>' in console.export_text()


def test_unknown_backend(tmp_path: Path):
    with pytest.raises(BuildError, match='Unknown backend'):
        Builder(_config(tmp_path, backend='nope'), Console(quiet=True)).build()


def test_missing_git(tmp_path: Path, mocker: MockerFixture):
    """A missing git stops at the tools step, before anything is cloned."""
    mocker.patch.object(tools.shutil, 'which', return_value=None)
    builder = Builder(_config(tmp_path), Console(quiet=True))
    source = mocker.spy(builder, 'phase_source')
    with pytest.raises(BuildError, match='git: Install git'):
        builder.build()
    assert not source.called
    with pytest.raises(BuildError, match='git was not found'):
        builder.phase_source()


def test_blocking_tool(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(
        tools.shutil,
        'which',
        side_effect=lambda name, **_: (
            None if name in ('c++', 'clang++', 'g++') else f'/usr/bin/{name}'
        ),
    )
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    with pytest.raises(BuildError, match='build-essential'):
        Builder(_config(tmp_path), Console(quiet=True)).build()


def test_pip_tools_offered(tmp_path: Path, mocker: MockerFixture):
    missing = {'cmake', 'auditwheel'}
    mocker.patch.object(
        tools.shutil,
        'which',
        side_effect=lambda name, **_: None if name in missing else f'/usr/bin/{name}',
    )
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=['wheel'])
    mocker.patch.object(
        tools,
        'pip_install_command',
        side_effect=lambda *s, args=(), **_: ['pip', 'install', *args, *s],
    )
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, repair=True), console).build()
    out = console.export_text()
    bullets = [
        f'  • {spec} into {phases.short_path(sys.prefix)}'
        for spec in ('cmake>=3.22', 'auditwheel', 'wheel')
    ]
    assert '\n'.join(['The build installs:', *bullets]) in out
    assert re.search(r'wheel \(python\)\s+│ -\s+│ missing', out)
    assert re.search(r'setuptools \(python\)\s+│ .*│ ok', out)
    assert f'$ {phases._join(["pip", "install", "cmake>=3.22", "auditwheel", "wheel"])}' in out


def test_container_pip_installs_as_root(tmp_path: Path, mocker: MockerFixture):
    """Inside the container pip is told it runs as root, and the manifest line is the host's."""
    mocker.patch.object(
        tools.shutil, 'which', side_effect=lambda name, **_: None if name == 'cmake' else '/u/x'
    )
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(
        tools,
        'pip_install_command',
        side_effect=lambda *s, args=(), **_: ['pip', 'install', *args, *s],
    )
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, in_container=True), console).build()
    out = console.export_text()
    assert (
        f'$ {phases._join(["pip", "install", "--root-user-action=ignore", "cmake>=3.22"])}' in out
    )
    assert 'Manifest:' not in out


def test_too_old_tool(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'executable_version', return_value='3.10')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(
        tools, 'pip_install_command', side_effect=lambda *s, **_: ['pip', 'install', *s]
    )
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path), console).build()
    out = console.export_text()
    assert 'wrong version' in out
    assert f'$ {phases._join(["pip", "install", "cmake>=3.22"])}' in out


@pytest.mark.usefixtures('no_tools')
def test_explicit_cache_missing(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(tools, 'compiler_cache_tool', return_value=None)
    install = mocker.patch.object(tools, 'pip_install_command')
    with pytest.raises(BuildError, match='sccache: pip install sccache'):
        Builder(_config(tmp_path, compiler_cache='sccache'), Console(quiet=True)).build()
    assert not install.called


@pytest.mark.usefixtures('no_tools')
def test_hooks_and_init_cache(tmp_path: Path):
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    (src / 'pyvista-build.toml').write_text(
        'manifest_version = 1\n'
        '[backend]\nname = "demo"\ndefault_ref = "v1"\n'
        '[cmake]\ninit_cache = { linux = "ci/linux.cmake" }\n'
        '[hooks]\npost_build = ["{python} prune.py {build_dir}"]\n'
    )
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, backend='demo', source=src, version_suffix=''), console).build()
    out = console.export_text()
    assert f'-C {src / "ci" / "linux.cmake"}' in out
    assert f'prune.py {tmp_path / "vtk-build" / "build"} (in {src})' in out
    assert 'git clone' not in out


def _fake_git(head: str, status: str = ' M file.cxx'):
    """Return a ``subprocess.run`` stand-in for a checkout at ``head`` with ``status`` output."""

    def run(cmd, **_):
        out = {'status': status, 'rev-parse': head if cmd[-1] == 'HEAD' else 'b' * 40}
        return subprocess.CompletedProcess(cmd, 0, stdout=out.get(cmd[1], ''), stderr='')

    return run


def test_existing_checkout_dirty(tmp_path: Path, mocker: MockerFixture):
    src = tmp_path / 'vtk-build' / 'src'
    (src / '.git').mkdir(parents=True)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(subprocess, 'run', side_effect=_fake_git('a' * 40))
    with pytest.raises(BuildError, match='local changes'):
        Builder(_config(tmp_path, ref='v9.7.0'), Console(quiet=True)).build()


@pytest.mark.usefixtures('no_tools')
def test_existing_checkout_at_ref_keeps_edits(tmp_path: Path, mocker: MockerFixture):
    src = tmp_path / 'vtk-build' / 'src'
    (src / '.git').mkdir(parents=True)
    run = mocker.patch.object(subprocess, 'run', side_effect=_fake_git('b' * 40))
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, ref='v9.7.0'), console).build()
    assert not any(c.args[0][1] == 'status' for c in run.call_args_list)
    assert 'checkout v9.7.0' not in console.export_text()


def test_state_change_prompts_reconfigure(tmp_path: Path, mocker: MockerFixture):
    cmake_dir = tmp_path / 'vtk-build' / 'build'
    cmake_dir.mkdir(parents=True)
    (cmake_dir / 'CMakeCache.txt').write_text('')
    (cmake_dir / '.pyvista-build.json').write_text('{"groups": []}')
    src = tmp_path / 'vtk-build' / 'src'
    (src / '.git').mkdir(parents=True)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, version_suffix=''), console).build()
    assert 'differs from the one this tree was set up with' in console.export_text()


@pytest.mark.parametrize(
    ('choice', 'os_name', 'expected'),
    [
        ('auto', 'linux', 'ccache'),
        ('auto', 'windows', 'sccache'),
        ('sccache', 'macos', 'sccache'),
        ('none', 'linux', None),
    ],
)
def test_compiler_cache_tool(mocker: MockerFixture, choice, os_name, expected):
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    tool = tools.compiler_cache_tool(choice, os_name)
    assert (tool.name if tool else None) == expected


def test_env_options_and_version_command(tmp_path: Path, mocker: MockerFixture):
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    (src / 'pyvista-build.toml').write_text(
        'manifest_version = 1\n'
        '[backend]\nname = "demo"\ndefault_ref = "v1"\n'
        'version_command = "{python} version.py"\n'
        '[options.lto]\nhelp = "LTO"\ndefault = false\nenv = "DEMO_LTO"\n'
        '[options.abi3]\nhelp = "abi3"\ndefault = true\ncmake = "DEMO_ABI3={value}"\n'
        '[hooks]\npost_configure = ["{python} check.py"]\n'
    )
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    console = Console(record=True, width=4000, force_terminal=False)
    cfg = _config(tmp_path, backend='demo', source=src, options=['lto=1'], verbose=True)
    Builder(cfg, console).build()
    out = console.export_text()
    assert '$ DEMO_LTO=1 cmake' in out
    assert re.search(r'\$ DEMO_LTO=1 \S+ check\.py', out)
    assert '-DDEMO_ABI3=ON' in out
    assert '-DDEMO_LTO' not in out
    assert '-DVTK_VERSION_SUFFIX=<version_command>' in out


@pytest.mark.usefixtures('no_tools')
def test_dry_run_needs_checkout_without_shipped_manifest(tmp_path: Path):
    cfg = _config(tmp_path, backend='demo', url='https://example.invalid/demo.git')
    console = Console(record=True, width=4000, force_terminal=False)
    with pytest.raises(BuildError, match=re.escape('Pass --source <checkout> to dry-run it')):
        Builder(cfg, console).build()
    assert '1/8 Tools' not in console.export_text()


@pytest.mark.usefixtures('no_tools')
def test_cloned_tree_without_manifest(tmp_path: Path, mocker: MockerFixture):
    cfg = _config(tmp_path, backend='demo', url='https://example.invalid/demo.git', dry_run=False)
    builder = Builder(cfg, Console(quiet=True))
    mocker.patch.object(
        builder, 'git', side_effect=lambda *_a, **_k: cfg.src_dir.mkdir(parents=True)
    )
    with pytest.raises(BuildError, match=r'No pyvista-build\.toml'):
        builder.phase_source()


@pytest.mark.usefixtures('no_tools')
def test_clone_checks_out_the_cloned_default_ref(tmp_path: Path, mocker: MockerFixture):
    cfg = _config(tmp_path, backend='demo', url='https://example.invalid/demo.git', dry_run=False)
    builder = Builder(cfg, Console(quiet=True))

    def git(*args, **_):
        if args[0] == 'clone':
            cfg.src_dir.mkdir(parents=True)
            (cfg.src_dir / 'pyvista-build.toml').write_text(
                'manifest_version = 1\n[backend]\nname = "demo"\ndefault_ref = "v1"\n'
            )

    calls = mocker.patch.object(builder, 'git', side_effect=git)
    builder.phase_source()
    assert calls.call_args_list[-1].args == ('-c', 'advice.detachedHead=false', 'checkout', 'v1')


def _failing_clone(cfg: BuildConfig, failing_url: str, *, partial: bool = True):
    """Return a ``git`` stand-in whose clone of one URL fails, with or without a partial tree."""

    def git(*args, **_):
        if args[0] != 'clone':
            return
        assert not cfg.src_dir.exists()
        failing = args[-2] == failing_url
        if partial or not failing:
            cfg.src_dir.mkdir(parents=True)
            (cfg.src_dir / 'partial').write_text('')
        if failing:
            msg = 'Command failed'
            raise BuildError(msg)

    return git


@pytest.mark.usefixtures('no_tools')
@pytest.mark.parametrize('partial', [True, False])
def test_clone_falls_back_to_the_mirror(tmp_path: Path, mocker: MockerFixture, partial):
    manifest = find_manifest('vtk', None)
    cfg = _config(tmp_path, dry_run=False)
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(cfg, console)
    git = _failing_clone(cfg, manifest.url, partial=partial)
    calls = mocker.patch.object(builder, 'git', side_effect=git)
    builder.phase_source()
    cloned = [call.args[-2] for call in calls.call_args_list if call.args[0] == 'clone']
    assert cloned == [manifest.url, manifest.mirror_url]
    assert calls.call_args_list[-1].args[-2:] == ('checkout', manifest.default_ref)
    assert f'Cloning from {manifest.url} failed' in console.export_text()


@pytest.mark.usefixtures('no_tools')
def test_clone_of_a_url_has_no_mirror(tmp_path: Path, mocker: MockerFixture):
    url = 'https://example.invalid/vtk.git'
    cfg = _config(tmp_path, url=url, dry_run=False)
    builder = Builder(cfg, Console(quiet=True))
    calls = mocker.patch.object(builder, 'git', side_effect=_failing_clone(cfg, url))
    with pytest.raises(BuildError, match='Command failed'):
        builder.phase_source()
    assert calls.call_count == 1


def test_version_command_failure(tmp_path: Path, mocker: MockerFixture):
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    (src / 'pyvista-build.toml').write_text(
        'manifest_version = 1\n'
        '[backend]\nname = "demo"\ndefault_ref = "v1"\n'
        'version_command = "{python} version.py"\n'
    )
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    cfg = _config(tmp_path, backend='demo', source=src, dry_run=False)
    builder = Builder(cfg, Console(quiet=True))
    builder.phase_source()
    mocker.patch.object(
        subprocess, 'run', side_effect=subprocess.CalledProcessError(3, ['x'], stderr='boom')
    )
    with pytest.raises(BuildError, match='version_command failed with exit status 3: boom'):
        builder.version_suffix()


def test_hook_expansion_keeps_windows_paths(tmp_path: Path, mocker: MockerFixture, demo):
    mocker.patch.object(phases.sys, 'executable', 'C:\\Python\\python.exe')
    builder = Builder(_config(tmp_path, os_name='windows'), Console(quiet=True))
    builder._manifest = demo
    parts = builder._expand('{python} prune.py {build_dir}')
    assert parts == ['C:\\Python\\python.exe', 'prune.py', str(builder.config.cmake_dir)]


def test_tables_print_manifest_text_verbatim(tmp_path: Path, mocker: MockerFixture):
    """Brackets in a manifest's help text or an option value are printed, not parsed as markup."""
    builder = _builder(tmp_path, mocker)
    builder._manifest = parse_manifest(
        {
            'manifest_version': 1,
            'backend': {'name': 'demo', 'default_ref': 'v1'},
            'groups': {'g': {'help': 'Enables [experimental] and [/b] mode', 'cmake': ['G=ON']}},
            'options': {'o': {'help': 'O', 'default': '[red]x', 'cmake': 'O={value}'}},
        }
    )
    builder.groups = ['g']
    builder.option_values = {'o': '[red]x'}
    builder._print_selection()
    out = builder.console.export_text()
    assert 'Enables [experimental] and [/b] mode' in out
    assert '[red]x' in out


def test_msvc_environment(mocker: MockerFixture, tmp_path: Path):
    run = mocker.patch.object(
        tools.subprocess,
        'run',
        return_value=subprocess.CompletedProcess(
            '', 0, stdout='INCLUDE=C:\\inc\nPATH=C:\\vc;old\nUSER=Jürgen\n'.encode('utf-16-le')
        ),
    )
    vcvarsall = tmp_path / 'vcvarsall.bat'
    before = {'PATH': 'old', 'KEEP': '1'}
    env = tools.msvc_environment(vcvarsall, env=before)
    assert env == {'PATH': 'C:\\vc;old', 'KEEP': '1', 'INCLUDE': 'C:\\inc', 'USER': 'Jürgen'}
    assert before == {'PATH': 'old', 'KEEP': '1'}
    assert run.call_args.args[0] == f'cmd /u /c ""{vcvarsall}" x64 >nul && set"'


def test_msvc_failure_is_a_build_error(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(tools.shutil, 'which', return_value=None)
    mocker.patch.object(tools, 'find_vcvarsall', return_value=tmp_path / 'vcvarsall.bat')
    mocker.patch.object(
        tools, 'msvc_environment', side_effect=subprocess.CalledProcessError(2, 'cmd')
    )
    builder = _builder(tmp_path, mocker, os_name='windows', compiler_cache='none')
    with pytest.raises(BuildError, match=r'vcvarsall\.bat failed with exit status 2'):
        builder._activate_msvc(tools.required_tools('windows', {}, repair=False))


def _builder(tmp_path: Path, mocker: MockerFixture, **kwargs) -> Builder:
    """Return a builder on the shipped VTK manifest with the source phase done."""
    cfg = _config(tmp_path, dry_run=False, **kwargs)
    builder = Builder(cfg, Console(record=True, width=4000, force_terminal=False))
    builder._manifest = find_manifest('vtk', None)
    builder.groups = resolve_groups(builder.manifest, cfg.os_name)
    builder.option_values = resolve_options(builder.manifest, None)
    mocker.patch.object(builder, 'version_suffix', return_value=None)
    return builder


def test_remove_tree_clears_read_only_files(tmp_path: Path, mocker: MockerFixture):
    tree = tmp_path / 'src' / '.git' / 'objects'
    tree.mkdir(parents=True)
    (tree / 'pack').write_text('')
    (tree / 'pack').chmod(0o444)
    mocker.patch.object(phases.os, 'name', 'nt')
    phases._remove_tree(tmp_path / 'src')
    assert not (tmp_path / 'src').exists()


def test_manifest_before_source(tmp_path: Path):
    with pytest.raises(BuildError, match='only available after the source phase'):
        _ = Builder(_config(tmp_path), Console(quiet=True)).manifest


def test_run_executes_and_reports(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker)
    builder.env['DEMO'] = 'outer'
    cwd = tmp_path / 'made'
    check = 'import os, sys; sys.exit(os.environ["DEMO"] != "x")'
    builder.run([sys.executable, '-c', check], cwd=cwd, env={'DEMO': 'x'})
    assert cwd.is_dir()
    builder.run([sys.executable, '-c', 'raise SystemExit(3)'], fatal=False)
    with pytest.raises(BuildError, match='exit status 3'):
        builder.run([sys.executable, '-c', 'raise SystemExit(3)'])
    with pytest.raises(BuildError, match='Cannot run definitely-not-a-command'):
        builder.run(['definitely-not-a-command'])


def test_run_resolves_from_the_build_path(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker)
    assert builder.env['PATH'].startswith(tools.interpreter().scripts)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    exe = bin_dir / 'demo-tool.exe'
    exe.write_text('')
    exe.chmod(0o755)
    builder.env['PATH'] = str(bin_dir)
    builder.config.verbose = True
    spy = mocker.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))
    builder.run(['demo-tool.exe', '--flag'])
    assert spy.call_args.args[0] == [str(exe), '--flag']


def test_run_logged_filters_noise(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker)
    log = tmp_path / 'build.log'
    script = tmp_path / 'noisy.py'
    script.write_text(
        'print("ok line"); print("x.cxx(1): warning C4244: conversion"); '
        'print("x.cxx(2): error C2065: undeclared"); raise SystemExit(1)'
    )
    with pytest.raises(BuildError):
        builder.run([sys.executable, str(script)], log=log)
    out = builder.console.export_text()
    assert 'ok line' in out
    assert 'error C2065: undeclared' in out
    assert 'C4244' not in out
    assert 'C4244' in log.read_text()
    assert 'full log is in' in out
    builder.run([sys.executable, '-c', 'print("clean")'], log=log)
    assert log.read_text() == 'clean\n'
    crlf = (
        'import sys; sys.stdout.buffer.write(b"one\\r\\n"); sys.stderr.buffer.write(b"two\\r\\n")'
    )
    builder.run([sys.executable, '-c', crlf], log=log)
    assert sorted(log.read_bytes().decode().splitlines(keepends=True)) == [
        f'one{os.linesep}',
        f'two{os.linesep}',
    ]
    out = builder.console.export_text()
    assert 'two\n' in out
    assert '\r' not in out


def test_run_folds_output_into_a_status_line(tmp_path: Path, mocker: MockerFixture):
    """Standard output becomes one status line, stderr still prints, a failure shows the tail."""
    builder = _builder(tmp_path, mocker)
    builder.console = Console(record=True, width=4000, force_terminal=True)
    status = mocker.patch.object(builder.console, 'status')
    mocker.patch.object(phases, '_TICK_SECONDS', 0.01)
    script = tmp_path / 'chatty.py'
    script.write_text(
        'import sys, time\n'
        'time.sleep(0.2)\n'
        'sys.stderr.write("Updating files: 50%\\rUpdating files: 99%\\r")\n'
        'sys.stdout.write("Receiving 10%\\r")\n'
        'for i in range(50): print(f"step {i}")\n'
        'print("careful", file=sys.stderr)\n'
        'raise SystemExit(int(sys.argv[1]))\n'
    )
    builder.run([sys.executable, str(script), '0'])
    out = builder.console.export_text()
    assert 'careful' in out
    assert 'step 49' not in out
    assert 'Updating files' not in out
    assert re.search(r'Done in \d+s\n', out)
    update = status.return_value.__enter__.return_value.update
    shown = [c.args[0].split(' [dim]')[0] for c in update.call_args_list]
    assert shown[0] == phases._short_name([sys.executable])
    assert shown.count(shown[0]) > 1
    assert [s for s in shown if s.startswith('step')][-1] == 'step 49'
    assert {'Updating files: 99%', 'Receiving 10%'} <= set(shown)
    assert re.search(r' \[dim\]\d+s\[/dim\]$', update.call_args.args[0])
    with pytest.raises(BuildError, match='exit status 2'):
        builder.run([sys.executable, str(script), '2'])
    out = builder.console.export_text()
    assert 'step 49' in out
    assert 'step 9\n' not in out

    builder.config.verbose = True
    builder.run([sys.executable, str(script), '0'], log=tmp_path / 'build.log')
    assert 'step 0' in builder.console.export_text()
    assert 'careful' in (tmp_path / 'build.log').read_text()
    assert 'Updating files' not in (tmp_path / 'build.log').read_text()
    with pytest.raises(BuildError):
        builder.run([sys.executable, str(script), '1'], log=tmp_path / 'build.log')
    assert builder.console.export_text().count('step 49') == 1


def test_short_name():
    assert phases._short_name(['git', 'clone', 'https://x/y.git']) == 'git clone'
    assert phases._short_name(['/usr/bin/cmake', '-S', 'src']) == 'cmake'
    assert phases._short_name(['python', 'setup.py', 'bdist_wheel']) == 'python setup.py'
    assert phases._short_name(['python', '/a/b.py']) == 'python'


@pytest.mark.parametrize(('seconds', 'text'), [(4.6, '5s'), (64, '1m 04s'), (3725, '1h 02m')])
def test_duration(seconds, text):
    assert phases._duration(seconds) == text


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX sessions and signals')
def test_run_captured_in_own_session(tmp_path: Path, mocker: MockerFixture):
    """A folded command leaves the terminal alone, and Ctrl-C still reaches it."""
    builder = _builder(tmp_path, mocker)
    builder.console = Console(record=True, width=4000, force_terminal=True)
    builder.run([sys.executable, '-c', 'import os; print(os.getsid(0))'], log=tmp_path / 'a.log')
    assert int((tmp_path / 'a.log').read_text()) != os.getsid(0)

    status = mocker.patch.object(builder.console, 'status')

    def press_ctrl_c(text: str) -> None:
        if text.startswith('ready'):
            raise KeyboardInterrupt

    status.return_value.__enter__.return_value.update.side_effect = press_ctrl_c
    mocker.patch.object(phases, '_TICK_SECONDS', 60)
    marker = tmp_path / 'interrupted'
    script = tmp_path / 'wait.py'
    script.write_text(
        'import signal, sys, time\n'
        f'signal.signal(signal.SIGINT, lambda *_: open({str(marker)!r}, "w") and sys.exit(1))\n'
        'print("ready", flush=True)\n'
        'time.sleep(30)\n'
    )
    with pytest.raises(KeyboardInterrupt):
        builder.run([sys.executable, str(script)])
    assert marker.exists()


@pytest.mark.parametrize('verbose', [False, True])
def test_run_prints_the_environment_only_when_verbose(tmp_path: Path, verbose):
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(_config(tmp_path, verbose=verbose), console)
    builder.run(['cmake', '--build', 'b'], env={'ARCHFLAGS': '-arch arm64'})
    shown = "$ ARCHFLAGS='-arch arm64' cmake --build b" if verbose else '$ cmake --build b'
    assert console.export_text() == f'{shown}\n'


def test_run_passthrough(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker)
    spy = mocker.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))
    builder.run([sys.executable, '-V'], passthrough=True)
    assert spy.called


def test_source_not_a_checkout(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker, source=tmp_path / 'plain', yes=True)
    (tmp_path / 'plain').mkdir()
    first = mocker.patch.object(builder, 'phase_tools')
    with pytest.raises(BuildError, match='not a git checkout'):
        builder.build()
    first.assert_not_called()


def test_existing_checkout_update_and_ref(tmp_path: Path, mocker: MockerFixture):
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    builder = _builder(tmp_path, mocker, source=src, update=True)
    git = mocker.patch.object(builder, 'git', return_value='')
    builder._existing_checkout(src)
    calls = [c.args for c in git.call_args_list]
    assert ('fetch', '--progress', '--tags', 'origin') in calls
    tag = find_manifest('vtk', None).default_ref
    assert any('checkout' in c and f'origin/{tag}' in c for c in calls)
    builder = _builder(tmp_path, mocker, source=src, ref='main')
    git = mocker.patch.object(
        builder, 'git', side_effect=lambda *a, **_: a[-1] if a[0] == 'rev-parse' else ''
    )
    builder._existing_checkout(src)
    assert any('checkout' in c and 'main' in c for c in [c.args for c in git.call_args_list])
    git = mocker.patch.object(builder, 'git', side_effect=subprocess.CalledProcessError(128, 'g'))
    with pytest.raises(BuildError, match='git status failed'):
        builder._existing_checkout(src)
    git = mocker.patch.object(
        builder, 'git', side_effect=lambda *a, **_: a[-1] if a[0] == 'rev-parse' else ''
    )
    mocker.patch.object(builder, 'confirm', return_value=False)
    builder._existing_checkout(src)
    assert not any('checkout' in c.args for c in git.call_args_list)


def test_prompts_print_brackets_verbatim():
    assert phases.Prompt('Start? [y/n, or a number of jobs]').prompt.plain.startswith(
        'Start? [y/n, or a number of jobs]'
    )
    assert phases.Confirm('Use [bold]?').prompt.plain.startswith('Use [bold]?')


def test_tools_pip_paths(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(
        tools.shutil,
        'which',
        side_effect=lambda name, **_: None if name == 'ninja' else f'/usr/bin/{name}',
    )
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    builder = _builder(tmp_path, mocker)
    mocker.patch.object(tools, 'pip_install_command', return_value=None)
    with pytest.raises(BuildError, match='no pip or uv found'):
        builder.phase_tools()
    mocker.patch.object(tools, 'pip_install_command', return_value=['pip', 'install', 'ninja'])
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=False)
    with pytest.raises(BuildError, match='Pass --yes'):
        builder.phase_tools()
    builder.config.yes = True
    mocker.patch.object(builder, 'run')
    with pytest.raises(BuildError, match='Still not usable after install: ninja'):
        builder.phase_tools()
    builder = _builder(tmp_path, mocker, install=True, yes=True)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'pip_install_command', return_value=None)
    with pytest.raises(BuildError, match='--install needs pip or uv'):
        builder.phase_tools()


@pytest.mark.parametrize('repair', [True, False])
@pytest.mark.parametrize('install', [True, False])
@pytest.mark.parametrize('missing', [(), ('ninja', 'auditwheel')])
def test_install_list_follows_flags(
    tmp_path: Path, mocker: MockerFixture, repair, install, missing
):
    absent = set(missing)
    mocker.patch.object(
        tools.shutil,
        'which',
        side_effect=lambda name, **_: None if name in absent else f'/usr/bin/{name}',
    )
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(
        tools, 'pip_install_command', side_effect=lambda *s, **_: ['pip', 'install', *s]
    )
    builder = _builder(tmp_path, mocker, repair=repair, install=install, yes=True)
    run = mocker.patch.object(builder, 'run', side_effect=lambda *_a, **_k: absent.clear())
    builder.phase_tools()
    bullets = [
        line.removeprefix('  • ')
        for line in builder.console.export_text().splitlines()
        if line.startswith('  • ')
    ]
    specs = (['ninja>=1.11'] + (['auditwheel'] if repair else [])) if missing else []
    expected = [f'{spec} into {phases.short_path(sys.prefix)}' for spec in specs]
    if install:
        expected.append(f'the vtk wheel into {phases.short_path(sys.prefix)}, once it is built')
    assert bullets == expected
    assert run.called == bool(specs)
    if specs:
        assert run.call_args.args[0] == ['pip', 'install', *specs]


@pytest.mark.parametrize(
    ('kwargs', 'tty', 'answer', 'error'),
    [
        ({'yes': True}, False, None, None),
        ({'dry_run': True}, False, None, None),
        ({}, False, None, 'Pass --yes'),
        ({}, True, True, None),
        ({}, True, False, 'Nothing was installed'),
        ({'interactive': True}, True, True, None),
        ({'interactive': True, 'yes': True}, True, None, None),
    ],
)
def test_confirm_installs(tmp_path: Path, mocker: MockerFixture, kwargs, tty, answer, error):
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=tty)
    ask = mocker.patch.object(phases.Confirm, 'ask', return_value=answer)
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(_config(tmp_path, **{'dry_run': False, **kwargs}), console)
    builder.confirm_installs([])
    assert console.export_text() == ''
    if error:
        with pytest.raises(BuildError, match=error):
            builder.confirm_installs(['ninja into /env'])
    else:
        builder.confirm_installs(['ninja into /env'])
    assert ask.call_count == (answer is not None)
    assert console.export_text() == 'The build installs:\n  • ninja into /env\n'


def test_windows_msvc(tmp_path: Path, mocker: MockerFixture):
    present = {'git', 'cmake', 'ninja', 'delvewheel'}

    def which(name, path=None, **_):
        if name == 'cl':
            return 'C:/vs/cl' if path and 'C:/vs' in path else None
        return f'C:/t/{name}' if name in present else None

    mocker.patch.object(tools.shutil, 'which', side_effect=which)
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(tools, 'find_vcvarsall', return_value=None)
    builder = _builder(tmp_path, mocker, os_name='windows', compiler_cache='none')
    with pytest.raises(BuildError, match='msvc'):
        builder.phase_tools()
    vcvarsall = tmp_path / 'vcvarsall.bat'
    mocker.patch.object(tools, 'find_vcvarsall', return_value=vcvarsall)
    activated = mocker.patch.object(
        tools, 'msvc_environment', return_value={'PATH': 'C:/vs;C:/t', 'INCLUDE': 'x'}
    )
    mocker.patch.object(tools, 'msvc_arch', return_value='arm64')
    builder = _builder(tmp_path, mocker, os_name='windows', compiler_cache='none')
    builder.phase_tools()
    activated.assert_called_once()
    assert activated.call_args.args == (vcvarsall, 'arm64')
    assert tools.find_vcvarsall.call_args.args == ('arm64',)
    assert builder.env['INCLUDE'] == 'x'


def test_compiler_cache_auto_missing(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker, compiler_cache='auto')
    mocker.patch.object(tools, 'compiler_cache_tool', return_value=None)
    builder._activate_compiler_cache()
    assert 'No ccache/sccache on PATH' in builder.console.export_text()


def test_git_version_suffix(tmp_path: Path, mocker: MockerFixture):
    cfg = _config(tmp_path, dry_run=False)
    (cfg.src_dir / '.git').mkdir(parents=True)
    builder = Builder(cfg, Console(quiet=True))
    builder._manifest = find_manifest('vtk', None)
    mocker.patch.object(builder, 'git', return_value='v9.7.0')
    assert builder.version_suffix() is None
    err = subprocess.CalledProcessError(128, ['git'])

    def describe_fails(*args, **_):
        if 'describe' in args:
            raise err
        return 'abcdef12'

    mocker.patch.object(builder, 'git', side_effect=describe_fails)
    assert builder.version_suffix() == 'dev0+gabcdef12'
    mocker.patch.object(builder, 'git', side_effect=err)
    assert builder.version_suffix() is None


def test_configure_paths(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker, clean=True)
    cfg = builder.config
    cfg.cmake_dir.mkdir(parents=True)
    (cfg.cmake_dir / 'stale').write_text('')
    run = mocker.patch.object(builder, 'run')
    builder.phase_configure()
    assert not (cfg.cmake_dir / 'stale').exists()
    assert run.called
    assert (cfg.cmake_dir / phases.STATE_FILENAME).is_file()
    (cfg.cmake_dir / 'CMakeCache.txt').write_text('')
    builder = _builder(tmp_path, mocker)
    run = mocker.patch.object(builder, 'run')
    builder.phase_configure()
    assert not run.called
    assert 'already configured' in builder.console.export_text()
    builder = _builder(tmp_path, mocker, build_type='Debug')
    mocker.patch.object(
        builder, 'confirm', side_effect=lambda q, **_: not q.startswith('Reconfigure')
    )
    with pytest.raises(BuildError, match='keeps its earlier configuration'):
        builder.phase_configure()
    builder = _builder(tmp_path, mocker, reconfigure=True)
    mocker.patch.object(
        builder, 'confirm', side_effect=lambda q, **_: not q.startswith('Run cmake')
    )
    with pytest.raises(BuildError, match='Stopped before configure'):
        builder.phase_configure()


def test_configure_state(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker)
    cfg = builder.config
    run = mocker.patch.object(builder, 'run')
    builder.phase_configure()
    state_file = cfg.cmake_dir / phases.STATE_FILENAME
    stored = json.loads(state_file.read_text())
    assert stored == {'command': builder.configure_command(), 'env': {}}
    assert run.call_args.args[0] == stored['command']
    (cfg.cmake_dir / 'CMakeCache.txt').write_text('')
    mocker.patch.object(builder, 'version_suffix', return_value='dev0+gabcdef12')
    confirm = mocker.patch.object(builder, 'confirm', return_value=True)
    builder.phase_configure()
    assert 'new commit' in builder.console.export_text()
    assert [c.args[0] for c in confirm.call_args_list] == ['Run cmake with these? [y / n / flags]']
    assert '-DVTK_VERSION_SUFFIX=dev0+gabcdef12' in run.call_args.args[0]
    state_file.write_text('{')
    builder.phase_configure()
    assert 'no record of how this tree was configured' in builder.console.export_text()
    assert confirm.call_args_list[-2].args[0] == 'Reconfigure? (n stops)'
    state_file.write_text(json.dumps({'command': ['cmake'], 'env': {}}))
    confirm.reset_mock()
    builder.phase_configure()
    assert confirm.call_args_list[0].args[0] == 'Reconfigure? (n stops)'
    state = {'command': builder.configure_command(), 'env': {}}
    state_file.write_text(json.dumps(state))
    mocker.patch.object(builder, 'configure_env', return_value={'X': '1'})
    confirm.reset_mock()
    builder.phase_configure()
    assert confirm.call_args_list[0].args[0] == 'Reconfigure? (n stops)'


def test_clean_dry_run_keeps_tree(tmp_path: Path, mocker: MockerFixture):
    """``--clean --dry-run`` on a configured tree leaves it alone and shows the configure."""
    builder = _builder(tmp_path, mocker, clean=True)
    builder.config.dry_run = True
    cmake_dir = builder.config.cmake_dir
    cmake_dir.mkdir(parents=True)
    (cmake_dir / 'stale').write_text('')
    (cmake_dir / 'CMakeCache.txt').write_text('')
    state = json.dumps({'command': builder.configure_command(), 'env': builder.configure_env()})
    (cmake_dir / phases.STATE_FILENAME).write_text(state)
    builder.phase_configure()
    out = builder.console.export_text()
    assert '$ cmake -Wno-dev' in out
    assert 'already configured' not in out
    assert (cmake_dir / 'stale').exists()
    assert (cmake_dir / phases.STATE_FILENAME).read_text() == state


def test_disabled_groups_unset_their_keys(tmp_path: Path, mocker: MockerFixture, demo):
    assert cmake_unset(demo, 'linux', groups=['a', 'core']) == ['B', 'C']
    assert cmake_unset(demo, 'macos', groups=['b', 'core']) == []
    builder = _builder(tmp_path, mocker)
    cmd = builder.configure_command()
    unset = [a for a in cmd if a.startswith('-U')]
    assert unset == ['-UVTK_OPENGL_HAS_EGL', '-UVTK_USE_X']
    first_define = min(i for i, a in enumerate(cmd) if a.startswith(('-C', '-D')))
    assert all(cmd.index(a) < first_define for a in unset)
    builder.groups = [*builder.groups, 'headless']
    cmd = builder.configure_command()
    assert not any(a.startswith('-U') for a in cmd)


def _write_wheel(path: Path, data: bytes, year: int = 2020) -> None:
    """Write a one-file wheel whose file carries the given timestamp."""
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(zipfile.ZipInfo('vtkmodules/lib.so', (year, 1, 1, 0, 0, 0)), data)


def test_repair_skips_a_wheel_it_already_repaired(tmp_path: Path, mocker: MockerFixture):
    """Only a wheel with different contents, or a missing result, runs the repair again."""
    builder = _builder(tmp_path, mocker, repair=True)
    cfg = builder.config
    cfg.dist_dir.mkdir(parents=True)
    cfg.wheelhouse.mkdir(parents=True)
    built = cfg.dist_dir / 'vtk-9.7.0-cp314-cp314-linux_x86_64.whl'
    repaired = cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-manylinux_2_39_x86_64.whl'
    run = mocker.patch.object(
        builder, 'run', side_effect=lambda *_, **__: _write_wheel(repaired, b'x')
    )

    def repair(data: bytes, year: int = 2020) -> None:
        _write_wheel(built, data, year)
        builder.wheel = built
        builder.phase_repair()
        assert builder.wheel == repaired

    repair(b'one')
    repair(b'one', year=2021)
    assert run.call_count == 1
    assert 'was repaired from this same wheel' in builder.console.export_text()
    repair(b'two')
    assert run.call_count == 2
    repaired.unlink()
    repair(b'two')
    assert run.call_count == 3
    (cfg.wheelhouse / phases._REPAIR_STAMP).write_text('[]')
    repair(b'two')
    assert run.call_count == 4


def test_repair_runs_again_when_the_strip_flag_changes(tmp_path: Path, mocker: MockerFixture):
    """Toggling [repair] strip on macOS is a different repair of the same wheel."""
    builder = _builder(tmp_path, mocker, os_name='macos', repair=True)
    cfg = builder.config
    cfg.dist_dir.mkdir(parents=True)
    cfg.wheelhouse.mkdir(parents=True)
    built = cfg.dist_dir / 'vtk-9.7.0-cp314-cp314-macosx_11_0_arm64.whl'
    repaired = cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-macosx_11_0_arm64.whl'
    run = mocker.patch.object(
        builder, 'run', side_effect=lambda *_, **__: _write_wheel(repaired, b'x')
    )
    strip = mocker.patch.object(repair, 'strip_wheel', return_value=[])
    _write_wheel(built, b'one')
    for flag, runs in ((False, 1), (True, 2), (True, 2), (False, 3)):
        builder._manifest = replace(builder.manifest, repair_strip=flag)
        builder.wheel = built
        builder.phase_repair()
        assert run.call_count == runs
    assert strip.call_count == 1


def test_wheel_hides_only_the_known_setuptools_warnings(tmp_path: Path, mocker: MockerFixture):
    """The filters drop two exact warnings, keep any other, and step aside for --verbose."""
    builder = _builder(tmp_path, mocker)
    builder.env['PYTHONWARNINGS'] = 'error::ResourceWarning'
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, '_newest_wheel')
    builder.phase_wheel()
    filters = run.call_args.kwargs['env']['PYTHONWARNINGS']
    assert filters.split(',') == ['error::ResourceWarning', *phases._SETUPTOOLS_WARNINGS]
    builder.config.verbose = True
    builder.phase_wheel()
    assert 'PYTHONWARNINGS' not in run.call_args.kwargs['env']

    emit = (
        'import warnings\n'
        'for text, module in [\n'
        "    ('License classifiers are deprecated.', 'setuptools.dist'),\n"
        "    ('setup.py install is deprecated.', 'distutils.cmd'),\n"
        "    ('setup.py install is deprecated.', 'setuptools._distutils.cmd'),\n"
        "    ('License classifiers are deprecated.', 'mypackage'),\n"
        "    ('Another setuptools warning.', 'setuptools.dist'),\n"
        ']:\n'
        "    warnings.warn_explicit(text, UserWarning, module + '.py', 1, module)\n"
    )
    result = subprocess.run(
        [sys.executable, '-c', emit],
        env={**os.environ, 'PYTHONWARNINGS': ','.join(phases._SETUPTOOLS_WARNINGS)},
        capture_output=True,
        text=True,
        check=True,
    )
    shown = [line for line in result.stderr.splitlines() if 'UserWarning' in line]
    assert shown == [
        'mypackage.py:1: UserWarning: License classifiers are deprecated.',
        'setuptools.dist.py:1: UserWarning: Another setuptools warning.',
    ]


def test_build_wheel_repair_install_paths(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(
        tools,
        'pip_install_command',
        side_effect=lambda *s, args=(), **_: ['pip', 'install', *args, *s],
    )
    builder = _builder(tmp_path, mocker, repair=True)
    mocker.patch.object(builder, 'confirm', return_value=False)
    with pytest.raises(BuildError, match='Stopped before building'):
        builder.phase_build()
    with pytest.raises(BuildError, match='Stopped before packaging'):
        builder.phase_wheel()
    builder.phase_repair()
    assert 'Skipped.' in builder.console.export_text()
    builder.phase_install()
    assert 'Not installed' in builder.console.export_text()
    with pytest.raises(BuildError, match='No wheel found'):
        builder._newest_wheel(tmp_path)

    builder = _builder(tmp_path, mocker, install=True, repair=True)
    run = mocker.patch.object(builder, 'run')
    cfg = builder.config
    cfg.dist_dir.mkdir(parents=True)
    _write_wheel(cfg.dist_dir / 'vtk-9.7.0-cp314-cp314-linux_x86_64.whl', b'')
    builder.phase_wheel()
    env = {**builder.wheel_env(), 'PYTHONWARNINGS': ','.join(phases._SETUPTOOLS_WARNINGS)}
    assert run.call_args_list[0] == mocker.call(
        [builder.python, 'setup.py', 'bdist_wheel'], cwd=cfg.cmake_dir, env=env
    )
    assert builder.wheel is not None
    assert builder.wheel.name.startswith('vtk-9.7.0')
    built = builder.wheel
    cfg.wheelhouse.mkdir(parents=True)
    _write_wheel(cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-manylinux_2_39_x86_64.whl', b'')
    builder.phase_repair()
    assert 'manylinux' in builder.wheel.name
    cmd, env = builder.repair_command(built)
    assert run.call_args_list[-1] == mocker.call(cmd, env=env)
    builder.phase_install()
    install, check = run.call_args_list[-2:]
    assert install == mocker.call(
        ['pip', 'install', '--no-deps', '--force-reinstall', str(builder.wheel)]
    )
    assert check == mocker.call([builder.python, '-c', 'import vtk'])
    builder.summary()
    out = builder.console.export_text()
    assert 'Wheel:' in out
    assert 'run the same command again' in out
    builder.config.clean = True
    builder.summary()
    assert 'the same command without --clean again' in builder.console.export_text()
    mocker.patch.object(tools, 'pip_install_command', return_value=None)
    builder.phase_install()
    assert 'install the wheel yourself' in builder.console.export_text()


def test_vswhere(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.dict(tools.os.environ, {'PROGRAMFILES(X86)': '', 'PROGRAMFILES': ''})
    assert tools.vswhere_path() is None
    assert tools.find_vcvarsall() is None
    mocker.patch.dict(tools.os.environ, {'PROGRAMFILES(X86)': str(tmp_path)})
    assert tools.vswhere_path() is None
    vswhere = tmp_path / 'Microsoft Visual Studio' / 'Installer' / 'vswhere.exe'
    vswhere.parent.mkdir(parents=True)
    vswhere.write_text('')
    assert tools.vswhere_path() == vswhere
    run = mocker.patch.object(
        tools.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='')
    )
    assert tools.find_vcvarsall() is None
    install = tmp_path / 'VS'
    vcvarsall = install / 'VC' / 'Auxiliary' / 'Build' / 'vcvarsall.bat'
    vcvarsall.parent.mkdir(parents=True)
    vcvarsall.write_text('')
    run.return_value = subprocess.CompletedProcess([], 0, stdout=f'{install}\n')
    assert tools.find_vcvarsall() == vcvarsall
    assert 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64' in run.call_args.args[0]
    assert tools.find_vcvarsall('arm64') == vcvarsall
    assert 'Microsoft.VisualStudio.Component.VC.Tools.ARM64' in run.call_args.args[0]


@pytest.mark.parametrize(
    ('plat', 'arch'), [('win-arm64', 'arm64'), ('win-amd64', 'x64'), ('win32', 'x86')]
)
def test_msvc_arch_follows_the_interpreter(mocker: MockerFixture, plat, arch):
    mocker.patch.object(tools.sysconfig, 'get_platform', return_value=plat)
    assert tools.msvc_arch() == arch


@pytest.mark.usefixtures('no_tools')
def test_intro_explains_and_asks(tmp_path: Path, mocker: MockerFixture):
    console = Console(record=True, width=4000, force_terminal=False)
    Builder(_config(tmp_path, interactive=True), console).build()
    out = console.export_text()
    assert out.splitlines()[1] == 'Dry run: every command is printed and nothing runs.'
    assert out.splitlines()[2] == 'The build runs these eight steps:'
    assert 'asks before running' not in out
    assert out.index('Proceed?') < out.index('1/8 Tools') < out.index('2/8 Source')
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=True)
    mocker.patch.object(phases.Confirm, 'ask', return_value=False)
    builder = Builder(_config(tmp_path, interactive=True, dry_run=False), console)
    with pytest.raises(BuildError, match='Stopped before the first step'):
        builder.build()
    assert (
        'asks before running any command. Enter takes the default shown' in console.export_text()
    )


@pytest.mark.parametrize(
    ('kwargs', 'tty', 'answer', 'error'),
    [
        ({'yes': True}, False, None, None),
        ({'dry_run': True}, False, None, None),
        ({}, False, None, 'Pass --yes'),
        ({'interactive': True}, False, None, 'Pass --yes'),
        ({}, True, True, None),
        ({}, True, False, 'Stopped before the first step'),
        ({'yes': True, 'interactive': True}, True, None, None),
    ],
)
def test_confirm_start(tmp_path: Path, mocker: MockerFixture, kwargs, tty, answer, error):
    """Every run asks once before the first step unless ``--yes`` or ``--dry-run`` is given."""
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=tty)
    ask = mocker.patch.object(phases.Confirm, 'ask', return_value=answer)
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(_config(tmp_path, **{'dry_run': False, **kwargs}), console)
    first = mocker.patch.object(builder, 'phase_tools', side_effect=RuntimeError('started'))
    with pytest.raises(BuildError if error else RuntimeError, match=error or 'started'):
        builder.build()
    assert ask.call_count == (answer is not None)
    assert first.called == (error is None)
    assert f'go in {tmp_path / "vtk-build"}' in console.export_text()


def test_confirm_asks_on_a_terminal(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=True)
    ask = mocker.patch.object(phases.Confirm, 'ask', return_value=False)
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(_config(tmp_path, dry_run=False, interactive=True), console)
    assert builder.confirm('Go?') is False
    assert ask.call_args.args[0] == 'Go?'
    builder = Builder(_config(tmp_path, dry_run=False), console)
    assert builder.confirm('Go?') is True
    assert console.export_text() == ''
    builder = Builder(_config(tmp_path, interactive=True), console)
    assert builder.confirm('Go?') is True
    assert 'Go? -> yes (dry run)' in console.export_text()
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=False)
    builder = Builder(_config(tmp_path, interactive=True, dry_run=False), console)
    assert builder.confirm('Go [now]?', default=False) is False
    assert 'Go [now]? -> no (no terminal)' in console.export_text()


@pytest.mark.usefixtures('no_tools')
def test_clone_declined(tmp_path: Path, mocker: MockerFixture):
    builder = Builder(_config(tmp_path, dry_run=False), Console(quiet=True))
    mocker.patch.object(builder, 'confirm', return_value=False)
    with pytest.raises(BuildError, match='Nothing to build without a source checkout'):
        builder.phase_source()


def test_groups_phase_errors_and_required_display(tmp_path: Path, mocker: MockerFixture, demo):
    builder = _builder(tmp_path, mocker, with_=['nope'])
    with pytest.raises(BuildError, match='Unknown group'):
        builder.phase_groups()
    builder = _builder(tmp_path, mocker)
    builder._manifest = demo
    builder.groups = resolve_groups(demo, 'linux')
    builder.option_values = resolve_options(demo, None)
    builder._print_selection()
    assert '(required)' in builder.console.export_text()


def test_version_command_output(tmp_path: Path, mocker: MockerFixture):
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    (src / 'pyvista-build.toml').write_text(
        'manifest_version = 1\n'
        '[backend]\nname = "demo"\ndefault_ref = "v1"\n'
        'version_command = "{python} version.py"\n'
    )
    builder = Builder(
        _config(tmp_path, backend='demo', source=src, dry_run=False), Console(quiet=True)
    )
    builder._manifest = find_manifest('demo', src)
    (src / 'version.py').write_text('print("post5")')
    assert builder.version_suffix() == 'post5'
    (src / 'version.py').write_text('')
    assert builder.version_suffix() is None
    mocker.patch.object(subprocess, 'run', side_effect=FileNotFoundError('gone'))
    with pytest.raises(BuildError, match='Cannot run version_command'):
        builder.version_suffix()


def test_newest_wheel_by_mtime(tmp_path: Path):
    old, new = tmp_path / 'b-old.whl', tmp_path / 'a-new.whl'
    old.write_bytes(b'')
    new.write_bytes(b'')
    os.utime(old, (1, 1))
    builder = Builder(_config(tmp_path), Console(quiet=True))
    assert builder._newest_wheel(tmp_path) == new
    assert builder._newest_wheel(tmp_path / 'empty') is None


@pytest.mark.parametrize('os_name', OS_NAMES)
def test_wheel_env_and_repair_command(tmp_path: Path, mocker: MockerFixture, os_name):
    mocker.patch.object(phases.platform, 'machine', return_value='arm64')
    builder = _builder(tmp_path, mocker, os_name=os_name)
    cfg = builder.config
    wheel = tmp_path / 'vtk.whl'
    cmd, env = builder.repair_command(wheel)
    out = str(cfg.wheelhouse)
    expected = {
        'linux': (['auditwheel', 'repair', str(wheel), '-w', out], {}),
        'windows': (
            [
                'delvewheel',
                'repair',
                '--add-path',
                str(cfg.cmake_dir / 'bin'),
                '-w',
                out,
                str(wheel),
            ],
            {},
        ),
        'macos': (
            ['delocate-wheel', '--require-archs', 'arm64', '-w', out, str(wheel)],
            {'DYLD_LIBRARY_PATH': str(cfg.cmake_dir / 'lib')},
        ),
    }
    assert (cmd, env) == expected[os_name]
    if os_name == 'macos':
        lib = cfg.cmake_dir / 'lib' / 'vtk' / 'libvtksys-9.7.dylib'
        lib.parent.mkdir(parents=True)
        lib.write_bytes(b'')
        assert builder.repair_command(wheel)[1] == {'DYLD_LIBRARY_PATH': str(lib.parent)}
        cfg.verbose = True
        assert builder.repair_command(wheel)[0][-2:] == ['-v', str(wheel)]
    wheel_env = {'_PYTHON_HOST_PLATFORM': 'macosx-11.0-arm64', 'ARCHFLAGS': '-arch arm64'}
    assert builder.wheel_env() == (wheel_env if os_name == 'macos' else {})
    names = [t.name for t in tools.required_tools(os_name, {}, repair=True)]
    compiler = 'msvc' if os_name == 'windows' else 'c++ compiler'
    repairer = {'linux': 'auditwheel', 'macos': 'delocate-wheel', 'windows': 'delvewheel'}
    patchelf = ['patchelf'] if os_name == 'linux' else []
    assert names == ['git', 'cmake', 'ninja', compiler, repairer[os_name], *patchelf]
    assert repairer[os_name] not in [
        t.name for t in tools.required_tools(os_name, {}, repair=False)
    ]


@pytest.mark.parametrize('os_name', OS_NAMES)
def test_repair_command_reads_the_repair_table(
    tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, os_name
):
    """The table's strip flag and extra arguments land before the wheel path."""
    mocker.patch.object(phases.platform, 'machine', return_value='x86_64')
    mocker.patch.object(manylinux, 'host_arch', return_value='aarch64')
    builder = _builder(tmp_path, mocker, os_name=os_name)
    args = dict.fromkeys(OS_NAMES, ())
    args[os_name] = ('--extra', 'one')
    builder._manifest = replace(builder.manifest, repair_strip=True, repair_args=args)
    cfg = builder.config
    wheel = tmp_path / 'vtk.whl'
    out = str(cfg.wheelhouse)
    expected = {
        'linux': ['auditwheel', 'repair', '--strip', '--extra', 'one', str(wheel), '-w', out],
        'windows': [
            'delvewheel',
            'repair',
            '--add-path',
            str(cfg.cmake_dir / 'bin'),
            '-w',
            out,
            '--extra',
            'one',
            str(wheel),
        ],
        'macos': [
            'delocate-wheel',
            '--require-archs',
            'x86_64',
            '-w',
            out,
            '--extra',
            'one',
            str(wheel),
        ],
    }
    assert builder.repair_command(wheel)[0] == expected[os_name]
    cfg.in_container = True
    monkeypatch.delenv(manylinux.PLAT_VAR, raising=False)
    cmd = builder.repair_command(wheel)[0]
    if os_name == 'linux':
        assert cmd == [
            'auditwheel',
            'repair',
            '--strip',
            '--plat',
            'manylinux_2_28_aarch64',
            '--extra',
            'one',
            str(wheel),
            '-w',
            out,
        ]
        monkeypatch.setenv(manylinux.PLAT_VAR, 'manylinux_2_34_aarch64')
        assert builder.repair_command(wheel)[0][4] == 'manylinux_2_34_aarch64'
    else:
        assert cmd == expected[os_name]


@pytest.mark.parametrize('os_name', ['linux', 'macos'])
def test_phase_repair_strips_a_macos_wheel(tmp_path: Path, mocker: MockerFixture, os_name):
    """The strip runs on the repaired wheel on macOS only, and a dry run says so."""
    builder = _builder(tmp_path, mocker, os_name=os_name, yes=True)
    builder._manifest = replace(builder.manifest, repair_strip=True)
    cfg = builder.config
    repaired = cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-macosx_11_0_arm64.whl'
    cfg.wheelhouse.mkdir(parents=True)
    mocker.patch.object(builder, 'run', side_effect=lambda *_, **__: _write_wheel(repaired, b'x'))
    strip = mocker.patch.object(repair, 'strip_wheel', return_value=['vtkmodules/lib.so'])
    builder.phase_repair()
    assert builder.wheel == repaired
    out = builder.console.export_text()
    if os_name == 'macos':
        strip.assert_called_once_with(repaired)
        assert 'Stripped and re-signed 1 libraries' in out
    else:
        strip.assert_not_called()
        assert 'Stripped' not in out

    cfg.dry_run = True
    builder.console = Console(record=True, width=4000, force_terminal=False)
    builder.phase_repair()
    out = builder.console.export_text()
    assert ('$ strip -x and codesign --force --sign -' in out) == (os_name == 'macos')
    assert strip.call_count == (1 if os_name == 'macos' else 0)


def test_strip_wheel(tmp_path: Path, mocker: MockerFixture):
    """Mach-O libraries are stripped and re-signed, and RECORD is recomputed."""
    wheel = tmp_path / 'demo-1.0-py3-none-any.whl'
    macho = b'\xcf\xfa\xed\xfe' + b'\0' * 12
    members = {
        'demo/__init__.py': b'',
        'demo/fast.so': macho,
        'demo/libdemo.dylib': macho,
        'demo/text.so': b'not a library',
        'demo/odd,name.txt': b'x',
        'demo-1.0.dist-info/RECORD': b'stale\n',
    }
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr('demo/', b'')
        for name, data in members.items():
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o755 << 16
            archive.writestr(info, data)

    def fake_strip(cmd: list[str], *, check: bool) -> None:
        if cmd[0] == 'strip':
            Path(cmd[-1]).write_bytes(macho[:8])

    run = mocker.patch.object(repair.subprocess, 'run', side_effect=fake_strip)
    assert repair.strip_wheel(wheel) == ['demo/fast.so', 'demo/libdemo.dylib']
    calls = [c.args[0] for c in run.call_args_list]
    assert [c[:-1] for c in calls] == [
        ['strip', '-x'],
        ['codesign', '--force', '--sign', '-'],
        ['strip', '-x'],
        ['codesign', '--force', '--sign', '-'],
    ]
    assert [Path(c[-1]).parts[-2:] for c in calls] == [('demo', 'fast.so')] * 2 + [
        ('demo', 'libdemo.dylib')
    ] * 2
    assert not list(tmp_path.glob('*.strip'))
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert archive.read('demo/fast.so') == macho[:8]
        assert archive.read('demo/text.so') == b'not a library'
        assert archive.getinfo('demo/fast.so').external_attr == 0o755 << 16
        record = archive.read('demo-1.0.dist-info/RECORD').decode().splitlines()
    assert names == list(members)
    digest = _sha256(macho[:8])
    assert record == [
        'demo/__init__.py,sha256=47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU,0',
        f'demo/fast.so,sha256={digest},8',
        f'demo/libdemo.dylib,sha256={digest},8',
        'demo/text.so,sha256=' + _sha256(b'not a library') + ',13',
        '"demo/odd,name.txt",sha256=' + _sha256(b'x') + ',1',
        'demo-1.0.dist-info/RECORD,,',
    ]


def _sha256(data: bytes) -> str:
    """Return the RECORD form of a sha256 digest."""
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()


def test_strip_wheel_without_record(tmp_path: Path, mocker: MockerFixture):
    """A wheel without RECORD is an error, and the repair phase reports it as a build error."""
    wheel = tmp_path / 'demo.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr('demo/text.so', b'plain')
    mocker.patch.object(repair.subprocess, 'run')
    with pytest.raises(repair.RepairError, match='no RECORD'):
        repair.strip_wheel(wheel)
    builder = _builder(tmp_path, mocker, os_name='macos', repair=True)
    builder._manifest = replace(builder.manifest, repair_strip=True)
    cfg = builder.config
    cfg.wheelhouse.mkdir(parents=True)
    repaired = cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-macosx_11_0_arm64.whl'
    mocker.patch.object(builder, 'run', side_effect=lambda *_, **__: _write_wheel(repaired, b'x'))
    with pytest.raises(BuildError, match='no RECORD'):
        builder.phase_repair()


@pytest.mark.parametrize('os_name', OS_NAMES)
def test_compiler_cannot_link(tmp_path: Path, mocker: MockerFixture, os_name: str):
    """A compiler that fails to build the test program stops with its last lines and a hint."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(tools, 'command_succeeds', return_value=True)
    error = '\n'.join(f'line {i}' for i in range(10)) + '\nld: tapi error: malformed file\n'
    smoke = mocker.patch.object(tools, 'compiler_smoke_test', return_value=error)
    builder = _builder(tmp_path, mocker, os_name=os_name)
    hint = re.escape(tools.compiler_link_instructions(os_name))
    with pytest.raises(BuildError, match=f'line 5\n(.*\n)*.*tapi error.*\n  {hint}') as info:
        builder.phase_tools()
    assert 'line 4' not in str(info.value)
    compiler = 'cl' if os_name == 'windows' else 'c++'
    assert smoke.call_args.args[:2] == (f'/usr/bin/{compiler}', os_name)
    assert 'cannot link' in builder.console.export_text()
    smoke.reset_mock()
    builder.config.dry_run = True
    builder.phase_tools()
    assert not smoke.called


def test_compiler_cache_tool_missing(mocker: MockerFixture):
    mocker.patch.object(tools.shutil, 'which', return_value=None)
    assert tools.compiler_cache_tool('sccache', 'linux') is None
    assert tools.compiler_cache_tool('auto', 'linux') is None


def test_build_asks_for_jobs(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=True)
    mocker.patch.object(phases.os, 'cpu_count', return_value=8)
    mocker.patch.object(tools, 'physical_memory', return_value=64 * 2**30)
    builder = _builder(tmp_path, mocker)
    builder.config.interactive = True
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'hooks')
    mocker.patch.object(phases.Prompt, 'ask', side_effect=['x', '0', '4'])
    builder.phase_build()
    out = builder.console.export_text()
    assert '8 CPU cores and 64 GB of memory detected; compiling with 8 jobs.' in out
    assert run.call_args_list[0].args[0][-2:] == ['--parallel', '4']
    mocker.patch.object(phases.Prompt, 'ask', return_value='y')
    builder.phase_build()
    assert run.call_args_list[-1].args[0][-2:] == ['--parallel', '8']
    mocker.patch.object(phases.Prompt, 'ask', return_value='n')
    with pytest.raises(BuildError, match='Stopped before building'):
        builder.phase_build()


def test_manifest_manylinux_packages(tmp_path: Path):
    path = tmp_path / 'pyvista-build.toml'
    path.write_text(
        'manifest_version = 1\n'
        '[backend]\nname = "demo"\ndefault_ref = "v1"\n'
        '[manylinux]\npackages = ["libX11-devel"]\nenv = ["DEMO_*", "TAG"]\n'
    )
    manifest = load_manifest(path)
    assert manifest.manylinux_packages == ('libX11-devel',)
    assert manifest.manylinux_env == ('DEMO_*', 'TAG')
    path.write_text(
        'manifest_version = 1\n[backend]\nname = "demo"\ndefault_ref = "v1"\n'
        '[manylinux]\nenv = "TAG"\n'
    )
    with pytest.raises(ManifestError, match=r"\[manylinux\]: 'env' must be a list of strings"):
        load_manifest(path)
    path.write_text(
        'manifest_version = 1\nmanylinux = 1\n[backend]\nname = "demo"\ndefault_ref = "v1"\n'
    )
    with pytest.raises(ManifestError, match="'manylinux' must be a table"):
        load_manifest(path)
    assert find_manifest('vtk', None).manylinux_packages == (
        'libX11-devel',
        'libXcursor-devel',
        'mesa-libGL-devel',
    )


def test_manylinux_helpers(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(manylinux.platform, 'machine', return_value='arm64')
    assert manylinux.default_image().endswith('_aarch64')
    mocker.patch.object(manylinux.platform, 'machine', return_value='AMD64')
    assert manylinux.default_image().endswith('_x86_64')
    assert manylinux.container_python((3, 14)) == '/opt/python/cp314-cp314/bin/python'
    assert manylinux.container_python((3, 14), 't') == '/opt/python/cp314-cp314t/bin/python'
    assert manylinux.package_dir() == Path(manylinux.__file__).resolve().parent
    requirements = manylinux.requirements()
    assert any(r.startswith('rich') for r in requirements)
    assert not any('extra' in r for r in requirements)
    mocker.patch.object(
        manylinux,
        'requires',
        return_value=['numpy>=1', 'cmocean; extra == "colormaps"', 'x; sys_platform == "darwin"'],
    )
    assert manylinux.requirements() == ['numpy>=1', 'x; sys_platform == "darwin"']
    script = manylinux.container_script(
        python='/opt/py',
        packages=['a-devel', 'b'],
        requirements=['numpy>=1', 'x; sys_platform == "darwin"'],
        config='{"backend": "vtk"}',
        ccache=True,
        owner='1000:1000',
        paths=['/work', '/cache'],
    )
    lines = script.splitlines()
    assert lines[:2] == [
        'set -euo pipefail',
        "trap 'chown -R 1000:1000 /work /cache || true' EXIT",
    ]
    assert 'dnf install -y --setopt=install_weak_deps=False a-devel b' in script
    assert "git config --global --add safe.directory '*'" in script
    assert 'export PIP_CACHE_DIR=/work/pip-cache' in lines
    assert 'mkdir -p "$PIP_CACHE_DIR" && chown "$(id -u):$(id -g)" "$PIP_CACHE_DIR"' in lines
    assert 'yum install -y a-devel b' in script
    assert 'ccache-4.14-linux-$ARCH-musl-static' in script
    for arch, sha in manylinux.CCACHE_SHA256.items():
        assert f'{arch}) SHA={sha};;' in script
    assert 'echo "$SHA  /tmp/ccache.tar.xz" | sha256sum --check --quiet' in lines
    assert """--only-binary :all: 'numpy>=1' 'x; sys_platform == "darwin"'""" in script
    assert lines[-1] == (
        """PYTHONPATH=/opt/pyvista-build-host "$PY" -m pyvista_build '{"backend": "vtk"}'"""
    )
    script = manylinux.container_script(
        python='/opt/py',
        packages=[],
        requirements=[],
        config='{}',
        ccache=False,
        owner=None,
        paths=['/work'],
    )
    assert 'dnf' not in script
    assert 'ccache' not in script
    assert "trap 'chown" not in script
    cmd = manylinux.docker_command(
        'img',
        mounts={
            '/work': tmp_path / 'build',
            '/src': tmp_path / 'src',
            '/opt/pyvista-build-host/pyvista_build': tmp_path / 'pv',
        },
        script='true',
        interactive=True,
        env={
            'CCACHE_MAXSIZE': '1G',
            'CCACHE_DIR': '/h',
            'COLUMNS': '80',
            'FORCE_COLOR': '1',
            'NO_COLOR': '1',
            'PATH': '/bin',
            'TERM': 'xterm',
            'SCCACHE_DIR': '/x',
        },
    )
    assert cmd[:5] == ['docker', 'run', '--rm', '--init', '-i']
    assert '-t' in cmd
    env = {'DEMO_PGO': 'gen', 'DEMO': '1', 'TAG': 'x', 'PATH': '/bin', 'OTHER': '2'}
    listed = manylinux.docker_command(
        'img', mounts={}, script='true', interactive=False, env=env, passthrough=['DEMO_*', 'TAG']
    )
    forwarded = [listed[i + 1] for i, part in enumerate(listed) if part == '--env']
    assert forwarded == ['DEMO_PGO', 'TAG']
    env = {'CCACHE_DIR': '/h', 'CCACHE_BASEDIR': '/s', 'CCACHE_MAXSIZE': '1G'}
    env.update(CCACHE_LOGFILE='f', CCACHE_CONFIGPATH='c')
    listed = manylinux.docker_command(
        'img', mounts={}, script='true', interactive=False, env=env, passthrough=['CCACHE_*']
    )
    forwarded = [listed[i + 1] for i, part in enumerate(listed) if part == '--env']
    assert forwarded == ['CCACHE_MAXSIZE']
    listed = manylinux.docker_command(
        'img',
        mounts={'/data': tmp_path, '/ro': tmp_path},
        script='true',
        interactive=False,
        env={},
        read_only=['/ro'],
    )
    assert f'{tmp_path}:/data' in listed
    assert f'{tmp_path}:/ro:ro' in listed
    assert cmd[cmd.index('--volume') + 1] == f'{tmp_path / "build"}:/work'
    assert f'{tmp_path / "src"}:/src' in cmd
    assert f'{tmp_path / "pv"}:/opt/pyvista-build-host/pyvista_build:ro' in cmd
    assert cmd[cmd.index('--env') : cmd.index('--env') + 2] == ['--env', 'CCACHE_MAXSIZE']
    forwarded = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--env']
    assert forwarded == ['CCACHE_MAXSIZE', 'COLUMNS', 'FORCE_COLOR', 'NO_COLOR', 'TERM']
    assert cmd[-4:] == ['img', 'bash', '-c', 'true']
    mocker.patch.object(manylinux.os, 'getuid', return_value=501, create=True)
    mocker.patch.object(manylinux.os, 'getgid', return_value=20, create=True)
    assert manylinux.file_owner() == '501:20'


@pytest.mark.parametrize(
    ('spec', 'expected'),
    [
        ('/h/data:/data', (Path('/h/data'), '/data', False)),
        ('/h/data:/data/:ro', (Path('/h/data'), '/data', True)),
        ('C:\\data:/data', (Path('C:\\data'), '/data', False)),
        ('rel:/mnt/x', (Path('rel'), '/mnt/x', False)),
    ],
)
def test_parse_mount(spec, expected):
    assert manylinux.parse_mount(spec) == expected


@pytest.mark.parametrize(
    ('spec', 'match'),
    [
        ('/h/data', 'absolute container path'),
        ('/h/data:data', 'absolute container path'),
        (':/data', 'absolute container path'),
        ('/h:/work', 'mounts /work'),
        ('/h:/src/sub', 'mounts /work'),
        ('/h:/opt/pyvista-build-host/x', 'mounts /work'),
        ('/h:/opt', 'mounts /work'),
        ('/h:/', 'mounts /work'),
        ('/h:/data:rw', 'ro the only mode'),
    ],
)
def test_parse_mount_rejects(spec, match):
    with pytest.raises(ValueError, match=match):
        manylinux.parse_mount(spec)


def test_build_in_manylinux_env_and_mounts(tmp_path: Path, mocker: MockerFixture):
    """--env and --mount reach docker run, and the extra mounts are not created or chowned."""
    mocker.patch.object(phases.time, 'time', return_value=1000.0)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(
        subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='')
    )
    mocker.patch.object(manylinux, 'file_owner', return_value='7:7')
    data = tmp_path / 'data'
    data.mkdir()
    cfg = _config(
        tmp_path,
        dry_run=False,
        yes=True,
        manylinux='img',
        env=['MY_*', 'TAG'],
        mounts=[f'{data}:/data', f'{tmp_path}:/ro:ro'],
        repair=False,
        compiler_cache='none',
    )
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    cfg.source = src
    real = phases.find_manifest
    mocker.patch.object(
        phases,
        'find_manifest',
        side_effect=lambda *a: replace(real(*a), manylinux_env=('DEMO_*',)),
    )
    builder = Builder(cfg, Console(quiet=True))
    builder.env.update({'DEMO_PGO': 'gen', 'MY_FLAG': '1', 'TAG': 'x', 'OTHER': '2'})
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'phase_install')
    cfg.dist_dir.mkdir(parents=True)
    wheel = cfg.dist_dir / 'vtk-1-cp314-cp314-linux_x86_64.whl'
    wheel.write_text('')
    os.utime(wheel, (1500.0, 1500.0))
    builder.build()
    docker = run.call_args.args[0]
    forwarded = [docker[i + 1] for i, part in enumerate(docker) if part == '--env']
    assert forwarded == ['DEMO_PGO', 'MY_FLAG', 'TAG']
    assert f'{data}:/data' in docker
    assert f'{tmp_path}:/ro:ro' in docker
    script = docker[-1]
    assert '/data' not in script.split('EXIT')[0]
    assert f'chown -R 7:7 {manylinux.WORK} {manylinux.SOURCE} ' in script
    missing = tmp_path / 'nope'
    cfg.mounts = [f'{missing}:/data']
    with pytest.raises(BuildError, match='is not a directory'):
        builder.build()
    cfg.mounts = [f'{data}:/data', f'{data}:/data']
    with pytest.raises(BuildError, match='mounted twice'):
        builder.build()
    cfg.mounts = ['bad']
    with pytest.raises(BuildError, match='absolute container path'):
        builder.build()
    cfg.mounts = [f'{missing}:/data']
    cfg.dry_run = True
    builder = Builder(cfg, Console(quiet=True))
    run = mocker.patch.object(builder, 'run')
    builder.build()
    assert f'{missing}:/data' in run.call_args.args[0]


def test_container_ccache_maxsize_default(tmp_path: Path, mocker: MockerFixture):
    """The container sets CCACHE_MAXSIZE unless the host passed one in; the host never does."""
    for in_container, preset, expected in (
        (True, None, manylinux.CCACHE_MAXSIZE),
        (True, '1G', '1G'),
        (False, None, None),
    ):
        builder = _builder(tmp_path, mocker, compiler_cache='ccache', in_container=in_container)
        mocker.patch.object(
            tools, 'compiler_cache_tool', return_value=tools.Tool('ccache', ('ccache',))
        )
        if preset is not None:
            builder.env['CCACHE_MAXSIZE'] = preset
        builder._activate_compiler_cache()
        assert builder.env.get('CCACHE_MAXSIZE') == expected


def test_unusable_python(tmp_path: Path):
    """A target Python that cannot run is reported as a build error."""
    with pytest.raises(BuildError, match=r'Cannot use .* as the target Python'):
        Builder(_config(tmp_path, python=str(tmp_path / 'nope')), Console(quiet=True))


def test_build_in_manylinux_reuses_the_repaired_wheel(tmp_path: Path, mocker: MockerFixture):
    """The host reads the wheel from the container's repair stamp, so a rerun finds it."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(manylinux, 'package_dir', return_value=tmp_path / 'pv')
    mocker.patch.object(manylinux, 'requirements', return_value=[])
    mocker.patch.object(tools, 'pip_install_command', return_value=['pip', 'install'])
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    cfg = _config(tmp_path, dry_run=False, manylinux='img', source=src, repair=True, yes=True)
    builder = Builder(cfg, Console(quiet=True))
    mocker.patch.object(
        subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='')
    )
    mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'phase_install')
    cfg.wheelhouse.mkdir(parents=True)
    with pytest.raises(BuildError, match='No repaired wheel recorded'):
        builder.build()
    wheel = cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-manylinux_2_28_x86_64.whl'
    wheel.write_text('')
    os.utime(wheel, (500.0, 500.0))
    _stamp_repair(wheel)
    assert builder.build() == wheel


def test_build_in_manylinux(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(phases.time, 'time', return_value=1000.0)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(manylinux, 'package_dir', return_value=tmp_path / 'pv')
    mocker.patch.object(manylinux, 'requirements', return_value=['numpy'])
    mocker.patch.object(manylinux, 'file_owner', return_value='7:7')
    mocker.patch.object(tools, 'pip_install_command', return_value=['pip', 'install'])
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    cfg = _config(
        tmp_path,
        dry_run=False,
        manylinux='img',
        source=src,
        compiler_cache='auto',
        cache_dir=tmp_path / 'cc',
        with_=['web'],
        without=['io'],
        jobs=4,
        defines=['X=1'],
        options=['smp=TBB'],
        repair=False,
        version_suffix='dev0+gabc',
        install=True,
        yes=True,
    )
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(cfg, console)
    probe = mocker.patch.object(
        subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='')
    )
    run = mocker.patch.object(builder, 'run')
    install = mocker.patch.object(builder, 'phase_install')
    cfg.dist_dir.mkdir(parents=True)
    stale = cfg.dist_dir / 'vtk-9.6.0-cp314-cp314-linux_x86_64.whl'
    stale.write_text('')
    os.utime(stale, (500.0, 500.0))
    with pytest.raises(BuildError, match='No new wheel found'):
        builder.build()
    console.export_text(clear=True)
    wheel = cfg.dist_dir / 'vtk-9.7.0-cp314-cp314-linux_x86_64.whl'
    wheel.write_text('')
    os.utime(wheel, (1500.0, 1500.0))
    assert builder.build() == wheel
    assert probe.call_args.args[0] == ['/usr/bin/docker', 'info']
    cmd = run.call_args.args[0]
    assert run.call_args.kwargs == {'passthrough': True}
    assert cmd[:5] == ['docker', 'run', '--rm', '--init', '-i']
    assert f'{tmp_path / "vtk-build"}:/work' in cmd
    assert f'{src}:/src' in cmd
    assert f'{tmp_path / "cc"}:/cache' in cmd
    assert f'{tmp_path / "pv"}:/opt/pyvista-build-host/pyvista_build:ro' in cmd
    assert cmd[cmd.index('bash') - 1] == 'img'
    script = cmd[-1]
    assert 'libX11-devel' in script
    assert 'dnf install -y -q' in script
    assert "trap 'chown -R 7:7 /work /src /cache || true' EXIT" in script
    config = builder.container_config()
    assert shlex.quote(json.dumps(config)) in script
    assert config == {
        'backend': 'vtk',
        'build_dir': '/work',
        'source': '/src',
        'with_': ['web'],
        'without': ['io'],
        'minimal': False,
        'build_type': 'Release',
        'jobs': 4,
        'defines': ['X=1'],
        'options': ['smp=TBB'],
        'clean': False,
        'reconfigure': False,
        'version_suffix': 'dev0+gabc',
        'repair': False,
        'install': False,
        'yes': True,
        'interactive': False,
        'verbose': False,
        'in_container': True,
        'os_name': 'linux',
        'compiler_cache': 'auto',
        'cache_dir': '/cache',
    }
    assert install.called
    out = console.export_text()
    assert f'  • the vtk wheel into {phases.short_path(sys.prefix)}, once it is built' in out
    plan = out.index('The build runs these eight steps:')
    assert plan < out.index('Build tree and wheel go in') < out.index('Source (on this machine)')
    assert '2/8 Source' not in out
    assert f'6. Wheel: package the wheel with setup.py bdist_wheel into {cfg.dist_dir}' in out
    assert out.count('The build runs these eight steps:') == 1
    assert 'Done' in out

    cfg = _config(
        tmp_path,
        dry_run=False,
        yes=True,
        manylinux='img',
        source=src,
        os_name='macos',
        compiler_cache='ccache',
    )
    builder = Builder(cfg, Console(record=True, width=4000, force_terminal=False))
    run = mocker.patch.object(builder, 'run')
    install = mocker.patch.object(builder, 'phase_install')
    cfg.wheelhouse.mkdir(parents=True)
    wheel = cfg.wheelhouse / 'vtk-9.7.0-cp314-cp314-manylinux_2_28_x86_64.whl'
    wheel.write_text('')
    _stamp_repair(wheel)
    builder.build()
    assert f'{cfg.build_dir / "compiler-cache"}:/cache' in run.call_args.args[0]
    assert not install.called
    assert 'not installed on this macos host' in builder.console.export_text()
    builder.config.compiler_cache = 'sccache'
    with pytest.raises(BuildError, match='builds use ccache'):
        builder.build()
    builder = Builder(
        _config(tmp_path, dry_run=False, yes=True, manylinux='img', source=src, install=True),
        Console(quiet=True),
    )
    mocker.patch.object(tools, 'pip_install_command', return_value=None)
    with pytest.raises(BuildError, match='--install needs pip or uv'):
        builder.build()

    builder = Builder(_config(tmp_path, dry_run=False, manylinux='img'), Console(quiet=True))
    mocker.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1))
    with pytest.raises(BuildError, match=r'daemon is not running or not reachable\.$'):
        builder.build()
    denied = 'permission denied while trying to connect to the Docker daemon socket'
    mocker.patch.object(
        subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, stderr=f'{denied}\n')
    )
    with pytest.raises(BuildError, match=f'not reachable\\.\n{denied}$'):
        builder.build()
    mocker.patch.object(tools.shutil, 'which', return_value=None)
    with pytest.raises(BuildError, match='docker was not found'):
        builder.build()


def test_build_in_manylinux_dry_run(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    probe = mocker.patch.object(subprocess, 'run')
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(_config(tmp_path, manylinux=None, interactive=True), console)
    builder.config.manylinux = 'img'
    real = phases.find_manifest
    mocker.patch.object(
        phases,
        'find_manifest',
        side_effect=lambda *a: replace(real(*a), manylinux_env=('DEMO_*',)),
    )
    builder.env.update({'DEMO_PGO': 'gen', 'DEMO': '1'})
    run = mocker.patch.object(builder, 'run')
    assert builder.build() is None
    assert not probe.called
    docker = run.call_args.args[0]
    assert docker[0] == 'docker'
    assert docker[docker.index('--env') + 1] == 'DEMO_PGO'
    assert 'DEMO' not in docker
    out = console.export_text()
    assert 'Run the build in the container? (n stops) -> yes (dry run)' in out
    assert not (tmp_path / 'vtk-build').exists()
    which = mocker.patch.object(
        tools.shutil, 'which', side_effect=lambda name, **_: None if name == 'docker' else name
    )
    console = Console(record=True, width=4000, force_terminal=False)
    builder = Builder(_config(tmp_path, manylinux='img'), console)
    mocker.patch.object(builder, 'run')
    assert builder.build() is None
    assert 'docker was not found on PATH' in console.export_text()
    which.side_effect = lambda name, **_: f'/usr/bin/{name}'
    mocker.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))
    builder = Builder(_config(tmp_path, dry_run=False, manylinux='img'), Console(quiet=True))
    mocker.patch.object(builder, 'phase_source', side_effect=AssertionError)
    with pytest.raises(BuildError, match='Pass --yes'):
        builder.build()
    builder = Builder(
        _config(tmp_path, dry_run=False, yes=True, manylinux='img'), Console(quiet=True)
    )
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'confirm', side_effect=lambda q, **_: 'container' not in q)
    with pytest.raises(BuildError, match='Stopped before the container build'):
        builder.build()
    assert all(c.args[0][0] == 'git' for c in run.call_args_list)


def test_main_builds_a_json_config(tmp_path: Path, mocker: MockerFixture):
    builder = mocker.patch.object(build_main, 'Builder')
    config = {'backend': 'vtk', 'build_dir': str(tmp_path), 'source': '/src', 'cache_dir': None}
    assert build_main.main([json.dumps({**config, 'yes': True})]) == 0
    cfg = builder.call_args.args[0]
    assert (cfg.build_dir, cfg.source, cfg.cache_dir, cfg.yes) == (
        tmp_path,
        Path('/src'),
        None,
        True,
    )
    builder.return_value.build.side_effect = BuildError('no compiler')
    assert build_main.main([json.dumps(config)]) == 1


def test_container_config_round_trips(tmp_path: Path, mocker: MockerFixture):
    """The host's container configuration builds a valid :class:`BuildConfig` in the container."""
    host = _builder(tmp_path, mocker, manylinux='img', compiler_cache='ccache', minimal=True)
    builder = mocker.patch.object(build_main, 'Builder')
    assert build_main.main([json.dumps(host.container_config())]) == 0
    cfg = builder.call_args.args[0]
    assert cfg.in_container
    assert (cfg.build_dir, cfg.source, cfg.cache_dir) == (
        Path(manylinux.WORK),
        Path(manylinux.SOURCE),
        Path(manylinux.CACHE),
    )
    assert cfg.minimal
    assert cfg.os_name == 'linux'


def test_manylinux_plan_describes_the_container(tmp_path: Path):
    """On a macOS host, the start summary describes the Linux build in the container."""
    cfg = _config(tmp_path, os_name='macos', manylinux='img', install=True, repair=True)
    steps = dict(Builder(cfg, Console(quiet=True)).plan())
    assert 'inside the container' in steps['Tools']
    assert 'delocate' not in steps['Tools']
    assert 'auditwheel' in steps['Repair']
    assert 'the container sees' in steps['Build']
    assert steps['Install'].endswith('not installed on this macos host')


def test_manylinux_without_uid(mocker: MockerFixture):
    mocker.patch.object(manylinux, 'requires', return_value=None)
    assert manylinux.requirements() == []
    mocker.patch.object(manylinux.os, 'getuid', None, create=True)
    assert manylinux.file_owner() is None


def test_msvc_environment_skips_lines_without_value(mocker: MockerFixture, tmp_path: Path):
    mocker.patch.object(
        tools.subprocess,
        'run',
        return_value=subprocess.CompletedProcess(
            '', 0, stdout='banner\nINCLUDE=C:\\inc\n'.encode('utf-16-le')
        ),
    )
    env = tools.msvc_environment(tmp_path / 'vcvarsall.bat', env={})
    assert env == {'INCLUDE': 'C:\\inc'}


def test_windows_declined_msvc(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(tools.shutil, 'which', return_value=None)
    mocker.patch.object(tools, 'find_vcvarsall', return_value=tmp_path / 'vcvarsall.bat')
    activated = mocker.patch.object(tools, 'msvc_environment')
    builder = _builder(tmp_path, mocker, os_name='windows', compiler_cache='none')
    mocker.patch.object(builder, 'confirm', return_value=False)
    builder._activate_msvc(tools.required_tools('windows', builder.manifest.tools, repair=False))
    assert not activated.called


def test_build_in_manylinux_forwarded_args(tmp_path: Path, mocker: MockerFixture):
    mocker.patch.object(phases.time, 'time', return_value=0.0)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))
    cfg = _config(
        tmp_path,
        dry_run=False,
        yes=True,
        manylinux='img',
        url='https://x/vtk.git',
        ref='v1',
        minimal=True,
        repair=True,
        compiler_cache='none',
    )
    builder = Builder(cfg, Console(quiet=True))
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'phase_install')
    cfg.wheelhouse.mkdir(parents=True)
    wheel = cfg.wheelhouse / 'vtk-1-cp314-cp314-manylinux_2_28_x86_64.whl'
    wheel.write_text('')
    _stamp_repair(wheel)
    builder.build()
    commands = [c.args[0] for c in run.call_args_list]
    assert commands[0][-2:] == ['https://x/vtk.git', str(cfg.src_dir)]
    assert commands[1][-2:] == ['checkout', 'v1']
    assert commands[2][0] == 'docker'
    assert not any(part.endswith(':/cache') for part in commands[2])
    config = builder.container_config()
    assert 'url' not in config
    assert 'ref' not in config
    assert config['minimal'] is True
    assert config['cache_dir'] is None
    mocker.patch.object(phases, 'find_manifest', side_effect=ManifestError('bad manifest'))
    with pytest.raises(BuildError, match='bad manifest'):
        builder.build()


def test_compiler_cache_row(tmp_path: Path, mocker: MockerFixture):
    builder = _builder(tmp_path, mocker, compiler_cache='none')
    assert builder._compiler_cache_row() == (
        'compiler cache',
        '-',
        '[dim]off (--compiler-cache none)[/dim]',
    )
    mocker.patch.object(tools.shutil, 'which', return_value=None)
    builder.config.compiler_cache = 'auto'
    assert builder._compiler_cache_row()[0] == 'ccache/sccache (compiler cache)'
    assert 'optional' in builder._compiler_cache_row()[2]
    builder.config.compiler_cache = 'sccache'
    assert builder._compiler_cache_row() == ('sccache (compiler cache)', '-', '[red]missing[/red]')
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    builder.config.compiler_cache = 'auto'
    assert builder._compiler_cache_row() == (
        'ccache (compiler cache)',
        '/usr/bin/ccache',
        '[green]ok[/green]',
    )


def test_ccache_basedir(tmp_path: Path, mocker: MockerFixture, monkeypatch):
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    builder = _builder(tmp_path, mocker, compiler_cache='ccache')
    builder._activate_compiler_cache()
    assert builder.env['CCACHE_BASEDIR'] == str(builder.config.build_dir.resolve())
    assert builder.env['CCACHE_NOHASHDIR'] == '1'
    assert 'CCACHE_DIR' not in builder.env
    assert 'Compiler cache: ccache in its default location' in builder.console.export_text()
    assert builder.env['CCACHE_COMPILERCHECK'] == '%compiler% --version'
    assert builder.env['CCACHE_SLOPPINESS'] == 'time_macros,locale,pch_defines'
    monkeypatch.setenv('CCACHE_SLOPPINESS', 'locale')
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', source=tmp_path.parents[-1])
    builder._activate_compiler_cache()
    assert 'CCACHE_BASEDIR' not in builder.env
    assert builder.env['CCACHE_SLOPPINESS'] == 'locale'


@pytest.mark.parametrize(('choice', 'var'), [('ccache', 'CCACHE_DIR'), ('sccache', 'SCCACHE_DIR')])
def test_cache_dir_precedence(tmp_path: Path, mocker: MockerFixture, monkeypatch, choice, var):
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    monkeypatch.setenv(var, str(tmp_path / 'mine'))
    builder = _builder(tmp_path, mocker, compiler_cache=choice, os_name='windows')
    builder._activate_compiler_cache()
    assert builder.env[var] == str(tmp_path / 'mine')
    assert 'CCACHE_COMPILERCHECK' not in builder.env
    builder = _builder(tmp_path, mocker, compiler_cache=choice, cache_dir=tmp_path / 'flag')
    builder._activate_compiler_cache()
    assert builder.env[var] == str(tmp_path / 'flag')
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'hooks')
    builder.phase_build()
    assert run.call_args.args[0] == [choice, '--show-stats']


def test_plan(tmp_path: Path):
    """The start summary says what every step does with the given settings."""
    cfg = _config(
        tmp_path,
        repair=True,
        install=True,
        jobs=3,
        defines=['X=1'],
        without=['web'],
        ref='v9.7.0',
        compiler_cache='none',
    )
    plan = dict(Builder(cfg, Console(quiet=True)).plan())
    assert list(plan) == [
        'Tools',
        'Source',
        'Build options',
        'Configure',
        'Build',
        'Wheel',
        'Repair',
        'Install',
    ]
    assert (
        plan['Source']
        == f'clone https://gitlab.kitware.com/vtk/vtk.git at v9.7.0 into {cfg.src_dir}'
    )
    assert 'auditwheel' in plan['Tools']
    assert 'auditwheel' in plan['Repair']
    assert 'rendering' in plan['Build options']
    assert 'web' not in plan['Build options']
    assert plan['Configure'].endswith(', plus -DX=1. Compiler cache (--compiler-cache): none')
    assert plan['Build'].startswith('compile with 3 parallel jobs (--jobs)')
    assert plan['Build options'].endswith('--opt NAME=VALUE change them')
    assert plan['Install'] == f'install the wheel into {phases.short_path(sys.prefix)}'
    with pytest.raises(BuildError, match='nope'):
        Builder(_config(tmp_path, with_=['nope']), Console(quiet=True)).plan()

    (cfg.src_dir / '.git').mkdir(parents=True)
    (cfg.src_dir / 'pyvista-build.toml').write_text('manifest_version = 99\n')
    plan = dict(
        Builder(
            _config(tmp_path, backend='demo', ref='main', repair=False), Console(quiet=True)
        ).plan()
    )
    assert plan['Source'] == (
        f'reuse the checkout at {cfg.src_dir}, checked out at main'
        ' (local edits stop it unless it is already there)'
    )
    assert "checkout's manifest" in plan['Build options']
    assert plan['Repair'].startswith('skipped (--no-repair)')
    assert plan['Install'].startswith('skipped')
    for choice, text in [('auto', 'ccache or sccache'), ('sccache', 'sccache')]:
        plan = dict(Builder(_config(tmp_path, compiler_cache=choice), Console(quiet=True)).plan())
        assert plan['Configure'].endswith(
            f'Compiler cache (--compiler-cache): {text}'
            + ('' if choice == 'sccache' else ', whichever is on PATH')
        )
    plan = dict(Builder(_config(tmp_path, clean=True, update=True), Console(quiet=True)).plan())
    assert plan['Configure'].startswith(f'delete {cfg.cmake_dir} (--clean), then cmake')
    assert plan['Source'].endswith(
        '--update fetches, then checks out the release tag; local edits stop it'
    )
    mine = tmp_path / 'mine'
    (mine / '.git').mkdir(parents=True)
    plan = dict(Builder(_config(tmp_path, source=mine), Console(quiet=True)).plan())
    assert plan['Source'] == f'build the checkout at {mine}, local edits kept'


def _path_style(path: str) -> str:
    """Return the style a narrated POSIX path gets, unlinked where it has no file URI."""
    return 'magenta' if os.name == 'nt' else f'magenta link file://{path}'


def test_paths_link_only_on_a_real_terminal(tmp_path: Path):
    """Forced color into a pipe, as in a docs build, gets colors but no hyperlinks."""

    class Terminal(StringIO):
        def isatty(self) -> bool:
            return True

    for file, linked in [(StringIO(), False), (Terminal(), True)]:
        console = Console(file=file, force_terminal=True, width=200, _environ={})
        Builder(_config(tmp_path), console).say('Wheel: /a/b')
        assert '\x1b[' in file.getvalue()
        assert ('\x1b]8;' in file.getvalue()) == (linked and os.name != 'nt')
    closed = StringIO()
    closed.close()
    assert not Builder(_config(tmp_path), Console(file=closed, force_terminal=True))._links


def test_narration_highlighter_edge_cases(mocker: MockerFixture):
    """Paths stay one span, ``~`` alone is not a path, and an unlinkable path is still colored."""
    text = phases.Text('/a/2026-10/b about ~5 minutes')
    phases._HIGHLIGHT.highlight(text)
    spans = [(text.plain[s.start : s.end], str(s.style)) for s in text.spans]
    assert spans == [('/a/2026-10/b', _path_style('/a/2026-10/b')), ('5', 'cyan')]
    mocker.patch.object(
        phases,
        'Path',
        return_value=mocker.Mock(
            **{
                'expanduser.return_value.as_uri.side_effect': ValueError,
            }
        ),
    )
    text = phases.Text('flags /MP')
    phases._HIGHLIGHT.highlight(text)
    assert [str(s.style) for s in text.spans] == ['magenta']


def test_narration_highlighter():
    """URLs, paths, flags and versions get a style, other words do not."""
    text = phases.Text(
        'clone https://x.org/vtk.git at v9.7.1 into /a/b, --repair skipped, 15 jobs'
    )
    phases._HIGHLIGHT.highlight(text)
    styled = {text.plain[s.start : s.end]: str(s.style) for s in text.spans}
    assert styled.pop('/a/b') == _path_style('/a/b')
    assert styled == {
        'https://x.org/vtk.git': 'underline blue',
        '--repair': 'bold cyan',
        'skipped': 'yellow',
        'v9.7.1': 'cyan',
        '15': 'cyan',
    }


@pytest.mark.skipif(shutil.which('git') is None, reason='needs git')
def test_update_follows_the_remote_branch(
    tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
):
    """``--update`` on a branch ref checks out the fetched commit, not the stale local branch."""
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')

    def git(*args, cwd):
        return subprocess.run(
            [str(shutil.which('git')), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    origin = tmp_path / 'origin'
    origin.mkdir()
    git('init', '-q', '-b', 'main', cwd=origin)
    git('commit', '-q', '--allow-empty', '-m', 'one', cwd=origin)
    git('clone', '-q', str(origin), str(tmp_path / 'src'), cwd=tmp_path)
    git('commit', '-q', '--allow-empty', '-m', 'two', cwd=origin)
    builder = _builder(tmp_path, mocker, source=tmp_path / 'src', update=True, ref='main')
    builder._existing_checkout(tmp_path / 'src')
    assert git('rev-parse', 'HEAD', cwd=tmp_path / 'src') == git('rev-parse', 'HEAD', cwd=origin)
    (tmp_path / 'src' / 'notes.txt').write_text('mine')
    git('tag', 'v1', 'HEAD~1', cwd=origin)
    builder.config.ref = 'v1'
    builder._existing_checkout(tmp_path / 'src')
    tagged = git('rev-parse', 'v1^{commit}', cwd=origin)
    assert git('rev-parse', 'HEAD', cwd=tmp_path / 'src') == tagged


def test_plan_rejects_unknown_backend(tmp_path: Path, mocker: MockerFixture):
    """The start summary fails on a backend with no URL before asking to proceed."""
    builder = Builder(_config(tmp_path, backend='nosuch'), Console(quiet=True))
    with pytest.raises(BuildError, match='Unknown backend'):
        builder.plan()
    mocker.patch.object(tools, 'detect', return_value=True)
    with pytest.raises(BuildError, match='Unknown backend'):
        builder.phase_source()


def test_plan_wording_under_yes_and_source(tmp_path: Path, mocker: MockerFixture):
    """``--yes`` and ``--source`` change what the summary promises."""
    console = Console(record=True, width=4000, force_terminal=False)
    (tmp_path / 'elsewhere' / '.git').mkdir(parents=True)
    builder = Builder(_config(tmp_path, yes=True, source=tmp_path / 'elsewhere'), console)
    mocker.patch.object(builder, 'phase_tools', side_effect=RuntimeError('started'))
    with pytest.raises(RuntimeError):
        builder.build()
    assert 'Build tree and wheel go in' in console.export_text()


@pytest.mark.usefixtures('no_tools')
def test_start_covers_the_planned_installs(tmp_path: Path, mocker: MockerFixture):
    """Starting approves the installs the plan lists, and nothing else."""
    builder = Builder(_config(tmp_path, dry_run=False), Console(record=True, width=4000))
    assert builder.plan()[0][1].endswith('. Nothing to install')
    mocker.patch.object(tools, 'python_build_packages', return_value=['wheel'])
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=True)
    ask = mocker.patch.object(phases.Confirm, 'ask', return_value=True)
    assert builder.plan()[0][1].endswith(
        f'. Install the missing wheel into {phases.short_path(sys.prefix)}'
    )
    builder.confirm_start()
    builder.confirm_installs(builder.install_plan(['wheel']))
    assert ask.call_count == 1
    ask.return_value = False
    with pytest.raises(BuildError, match='Nothing was installed'):
        builder.confirm_installs(builder.install_plan(['wheel', 'ninja']))
    builder.config.interactive = True
    with pytest.raises(BuildError, match='Nothing was installed'):
        builder.confirm_installs(builder.install_plan(['wheel']))


def test_wheel_env_takes_the_define(tmp_path: Path, mocker: MockerFixture):
    """A ``-D CMAKE_OSX_DEPLOYMENT_TARGET`` sets the wheel's platform tag."""
    builder = _builder(
        tmp_path, mocker, os_name='macos', defines=['CMAKE_OSX_DEPLOYMENT_TARGET:STRING=12.0']
    )
    assert builder.wheel_env()['_PYTHON_HOST_PLATFORM'].startswith('macosx-12.0-')


def test_narration_escapes_paths(tmp_path: Path):
    """Brackets in a path are printed, not read as markup."""
    console = Console(record=True, width=4000, force_terminal=False)
    cfg = _config(tmp_path, build_dir=tmp_path / 'b[x]')
    Builder(cfg, console).summary()
    assert 'b[x]' in console.export_text()


def test_container_build_leaves_start_and_install_to_the_host(
    tmp_path: Path, mocker: MockerFixture
):
    """Inside the container the build skips the plan, the start question, install and summary."""
    builder = Builder(_config(tmp_path, in_container=True), Console(quiet=True))
    calls = {
        name: mocker.patch.object(builder, name)
        for name in (
            'print_plan',
            'confirm_start',
            'phase_source',
            'recheck_tools',
            'phase_tools',
            'phase_groups',
            'phase_configure',
            'phase_build',
            'phase_wheel',
            'phase_repair',
            'phase_install',
            'summary',
        )
    }
    builder.build()
    assert not calls['print_plan'].called
    assert not calls['confirm_start'].called
    assert not calls['phase_install'].called
    assert not calls['summary'].called
    assert calls['phase_repair'].called


def test_container_config_takes_the_host_version_suffix(tmp_path: Path, mocker: MockerFixture):
    """The host computes the version suffix, so the container never runs git on the checkout."""
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    builder = Builder(_config(tmp_path, manylinux='img', source=src), Console(quiet=True))
    builder._manifest = find_manifest('vtk', None)
    git = mocker.patch.object(builder, '_git_version_suffix', return_value='dev0+g1234abcd')
    config = builder.container_config()
    assert config['version_suffix'] == 'dev0+g1234abcd'
    assert config['in_container'] is True
    assert git.call_count == 1
    git.return_value = None
    assert builder.container_config()['version_suffix'] == ''


def test_stale_wheel_is_not_taken(tmp_path: Path):
    """A wheel older than the container run is not the build's wheel."""
    cfg = _config(tmp_path, dry_run=False)
    cfg.wheelhouse.mkdir(parents=True)
    (cfg.wheelhouse / 'vtk-1-cp3-cp3-linux_x86_64.whl').write_text('')
    builder = Builder(cfg, Console(quiet=True))
    with pytest.raises(BuildError, match='No new wheel found'):
        builder._newest_wheel(cfg.wheelhouse, since=10**12)


def test_ccache_basedir_across_drives(tmp_path: Path, mocker: MockerFixture):
    """Source and build on different drives set no ``CCACHE_BASEDIR``."""
    mocker.patch.object(
        tools, 'compiler_cache_tool', return_value=tools.Tool('ccache', ('ccache',))
    )
    mocker.patch.object(phases.os.path, 'commonpath', side_effect=ValueError)
    builder = Builder(_config(tmp_path, compiler_cache='ccache'), Console(quiet=True))
    builder.env.pop('CCACHE_BASEDIR', None)
    builder._activate_compiler_cache()
    assert 'CCACHE_BASEDIR' not in builder.env


def test_default_jobs_follow_memory(tmp_path: Path, mocker: MockerFixture):
    """The build step and the plan report a job count limited by memory."""
    gib = 2**30
    mocker.patch.object(phases.os, 'cpu_count', return_value=16)
    mocker.patch.object(tools, 'physical_memory', return_value=8 * gib)
    builder = _builder(tmp_path, mocker)
    mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'hooks')
    builder.config.yes = True
    builder.phase_build()
    out = builder.console.export_text()
    assert '16 CPU cores and 8 GB of memory detected; compiling with 4 jobs, one per 2 GB' in out
    assert dict(builder.plan())['Build'].startswith(
        'compile with 4 parallel jobs (--jobs), one per 2 GB of memory'
    )
    builder.config.jobs = 6
    assert dict(builder.plan())['Build'].startswith(
        'compile with 6 parallel jobs (--jobs), logging'
    )


def test_recheck_tools_after_clone(tmp_path: Path, mocker: MockerFixture):
    """Tool versions only the cloned manifest asks for are checked after the clone."""
    builder = _builder(tmp_path, mocker)
    shipped = builder.manifest
    run = mocker.patch.object(builder, 'run')
    confirm = mocker.patch.object(builder, 'confirm_installs')
    builder.recheck_tools()
    assert not run.called
    builder._checked_tools = dict(shipped.tools)
    builder.recheck_tools()
    assert not run.called

    builder._manifest = replace(shipped, tools={**shipped.tools, 'cmake': '>=99'})
    detect = mocker.patch.object(tools, 'detect', return_value=True)
    builder.recheck_tools()
    assert "The checkout's manifest asks for cmake>=99" in builder.console.export_text()
    assert not run.called
    assert builder._checked_tools['cmake'] == '>=99'

    detect.reset_mock()
    builder._checked_tools = {}
    builder._manifest = replace(shipped, tools={'cmake': '', 'ninja': ''})
    builder.recheck_tools()
    assert not detect.called

    builder._checked_tools = {}
    builder._manifest = replace(shipped, tools={'cmake': '>=99'})
    detect.return_value = False
    mocker.patch.object(tools, 'pip_install_command', return_value=None)
    with pytest.raises(BuildError, match='no pip or uv found'):
        builder.recheck_tools()
    builder._checked_tools = {}
    mocker.patch.object(tools, 'pip_install_command', return_value=['pip', 'install'])
    with pytest.raises(BuildError, match='Still not usable after install: cmake>=99'):
        builder.recheck_tools()
    assert confirm.call_args.args[0] == [f'cmake>=99 into {phases.short_path(sys.prefix)}']
    builder._checked_tools = {}
    detect.side_effect = [False, True]
    builder.recheck_tools()
    assert run.call_args.args[0] == ['pip', 'install']
    builder._checked_tools = {}
    builder.config.dry_run = True
    detect.side_effect = None
    builder.recheck_tools()
    assert run.call_count == 3


def test_patchelf_offered_on_linux(tmp_path: Path, mocker: MockerFixture):
    """``auditwheel`` needs patchelf, so a Linux build that repairs offers to install it."""
    absent = {'patchelf'}
    mocker.patch.object(
        tools.shutil,
        'which',
        side_effect=lambda name, **_: None if name in absent else f'/usr/bin/{name}',
    )
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    mocker.patch.object(
        tools, 'pip_install_command', side_effect=lambda *s, **_: ['pip', 'install', *s]
    )
    builder = _builder(tmp_path, mocker, repair=True, yes=True)
    run = mocker.patch.object(builder, 'run', side_effect=lambda *_a, **_k: absent.clear())
    builder.phase_tools()
    assert run.call_args.args[0] == ['pip', 'install', 'patchelf']
    assert f'  • patchelf into {phases.short_path(sys.prefix)}' in builder.console.export_text()


def test_prompting_checks_the_selection_first(tmp_path: Path, mocker: MockerFixture):
    """An unknown ``--with`` group stops an interactive build before the first question."""
    mocker.patch.object(phases.sys.stdin, 'isatty', return_value=True)
    ask = mocker.patch.object(phases.Confirm, 'ask', return_value=True)
    cfg = _config(tmp_path, interactive=True, dry_run=False, with_=['nope'])
    builder = Builder(cfg, Console(quiet=True))
    tools_phase = mocker.spy(builder, 'phase_tools')
    with pytest.raises(BuildError, match='Unknown group'):
        builder.build()
    assert not ask.called
    assert not tools_phase.called


def test_failed_post_configure_hook_reruns_configure(tmp_path: Path, mocker: MockerFixture):
    """The configure state is saved only after the hooks pass, so a failed hook runs again."""
    builder = _builder(tmp_path, mocker)
    cmake_dir = builder.config.cmake_dir
    run = mocker.patch.object(builder, 'run')
    hooks = mocker.patch.object(builder, 'hooks', side_effect=BuildError('hook failed'))
    with pytest.raises(BuildError, match='hook failed'):
        builder.phase_configure()
    assert not (cmake_dir / phases.STATE_FILENAME).exists()
    cmake_dir.mkdir(parents=True)
    (cmake_dir / 'CMakeCache.txt').write_text('')
    hooks.side_effect = None
    builder.phase_configure()
    assert run.call_count == 2
    assert hooks.call_count == 2
    assert (cmake_dir / phases.STATE_FILENAME).is_file()


def test_build_runs_in_the_configure_env(tmp_path: Path, mocker: MockerFixture):
    """``cmake --build`` gets the configure environment, so a self-reconfigure keeps it."""
    builder = _builder(tmp_path, mocker, os_name='macos', yes=True)
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'hooks')
    builder.phase_build()
    env = run.call_args.kwargs['env']
    assert env == builder.configure_env()
    assert '_PYTHON_HOST_PLATFORM' in env


def test_macos_deployment_target_fallback(tmp_path: Path, mocker: MockerFixture):
    """Without a deployment target from the manifest or ``-D``, cmake gets the tag's one."""
    define = f'-DCMAKE_OSX_DEPLOYMENT_TARGET={phases.DEFAULT_MACOS_TARGET}'
    builder = _builder(tmp_path, mocker, os_name='macos')
    assert builder.configure_command().count(define) == 1
    manifest = builder.manifest
    builder._manifest = replace(manifest, cmake_os={**manifest.cmake_os, 'macos': ()})
    assert define in builder.configure_command()
    platform_tag = builder.wheel_env()['_PYTHON_HOST_PLATFORM']
    assert platform_tag.startswith(f'macosx-{phases.DEFAULT_MACOS_TARGET}-')
    builder.config.defines = ['CMAKE_OSX_DEPLOYMENT_TARGET=12.0']
    cmd = builder.configure_command()
    assert define not in cmd
    assert '-DCMAKE_OSX_DEPLOYMENT_TARGET=12.0' in cmd
    linux = _builder(tmp_path, mocker)
    assert not any('CMAKE_OSX_DEPLOYMENT_TARGET' in arg for arg in linux.configure_command())


@pytest.mark.parametrize(
    ('line', 'noisy'),
    [
        ('x.cxx(1): warning C4244: conversion', True),
        ('x.h:3:5: note: declared here', True),
        ('    with', True),
        ('  [', True),
        ('  ]', True),
        ('    _Ty=double', True),
        ('x.cxx(2): error C2065: undeclared', False),
        ('x.cxx:4:1: error: expected ;', False),
    ],
)
def test_noisy_build_lines(line, noisy):
    """Compiler notes and template-context lines are filtered, errors are kept."""
    assert bool(phases._NOISY_BUILD_LINE.search(line)) is noisy


def test_macos_compiler_needs_command_line_tools(tmp_path: Path, mocker: MockerFixture):
    """On macOS the ``c++`` shim without the Command Line Tools counts as no compiler."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(tools, 'executable_version', return_value='99.0')
    mocker.patch.object(tools, 'python_build_packages', return_value=[])
    run = mocker.patch.object(
        tools.subprocess, 'run', return_value=subprocess.CompletedProcess([], 2)
    )
    compiler = tools.required_tools('macos', {}, repair=False)[-1]
    assert not tools.detect(compiler)
    assert compiler.path is None
    assert run.call_args.args[0] == ['xcode-select', '-p']
    with pytest.raises(BuildError, match='Install the Xcode Command Line Tools'):
        _builder(tmp_path, mocker, os_name='macos').phase_tools()
    run.return_value = subprocess.CompletedProcess([], 0)
    assert tools.detect(compiler)
    run.side_effect = FileNotFoundError
    assert not tools.detect(compiler)
    run.reset_mock()
    assert tools.detect(tools.required_tools('linux', {}, repair=False)[-1])
    assert not run.called


def test_short_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Paths show relative to the working directory, else to ``~``, else unchanged."""
    monkeypatch.chdir(tmp_path)
    assert phases.short_path(tmp_path / 'vtk-build' / 'src') == str(Path('vtk-build') / 'src')
    assert phases.short_path(tmp_path) == '.'
    home = Path.home()
    assert phases.short_path(home / 'x' / 'y') == f'~{os.sep}x{os.sep}y'
    assert phases.short_path(home) == '~'
    other = Path('/elsewhere/z') if os.name != 'nt' else Path('Z:/elsewhere/z')
    assert phases.short_path(other) == str(other)


def test_display_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A program found on PATH shows by name, and paths in the arguments are shortened."""
    monkeypatch.chdir(tmp_path)
    shown = phases._display_command(
        [sys.executable, '-m', 'pip', 'install', str(tmp_path / 'w.whl')],
        env={'PATH': str(Path(sys.executable).parent)},
    )
    assert shown.startswith(Path(sys.executable).name)
    assert str(tmp_path) not in shown
    assert 'w.whl' in shown
    elsewhere = str(tmp_path / 'bin' / 'tool')
    assert phases._display_command([elsewhere, '--flag']).startswith(str(Path('bin') / 'tool'))


def test_display_command_wraps():
    """A command longer than the width continues on a new line before each option."""
    cmd = ['cmake', '-S', 'src', '-B', 'build', '-DVTK_WRAP_PYTHON=ON', 'extra']
    assert phases._display_command(cmd, width=80) == ' '.join(cmd)
    assert phases._display_command(cmd, width=20) == (
        'cmake -S src \\\n    -B build \\\n    -DVTK_WRAP_PYTHON=ON extra'
    )


def test_item_hanging_indent(tmp_path: Path):
    """Wrapped list items continue aligned after the marker, without trailing spaces."""
    out = StringIO()
    build = Builder(_config(tmp_path), console=Console(file=out, width=30, _environ={}))
    build.item('1.', 'Tools: check git, cmake, ninja and a compiler')
    assert out.getvalue() == ('  1. Tools: check git, cmake,\n     ninja and a compiler\n')


CCACHE_STATS = (
    'direct_cache_hit\t{d}\npreprocessed_cache_hit\t{p}\ncache_miss\t{m}\n'
    'direct_cache_miss\t9\npreprocessed_cache_miss\t9\nlocal_storage_miss\t9\ncalled_for_link\t1\n'
)
SCCACHE_STATS = (
    'Compile requests   {r}\nCache hits         {h}\nCache misses       {m}\n'
    'Cache hits (C/C++) {h}\nCache hits rate    58.33 %\nAverage cache write  0.002 s\n'
    'Cache location     Local disk: "/tmp/sccache"\n'
)


@pytest.mark.parametrize(
    ('name', 'text', 'expected'),
    [
        ('ccache', CCACHE_STATS.format(d=3, p=2, m=4), (5, 4)),
        ('sccache', SCCACHE_STATS.format(r=9, h=7, m=2), (7, 2)),
        ('ccache', 'cache_miss\t4\n', None),
        ('sccache', 'Cache hits         7\n', None),
        ('ccache', 'garbage', None),
    ],
)
def test_parse_cache_counts(name, text, expected):
    """Hits and misses are read from each tool's format, and missing keys give None."""
    assert phases.parse_cache_counts(name, text) == expected


@pytest.mark.parametrize(
    ('before', 'after', 'said'),
    [
        ((5, 4), (5, 4), 'no cacheable compilation ran this run'),
        ((5, 4), (105, 4), 'Compiler cache this run: 100 hits, 0 misses (100.0% hit rate)'),
        ((0, 0), (30, 10), 'Compiler cache this run: 30 hits, 10 misses (75.0% hit rate)'),
        ((0, 0), (299, 1), 'Compiler cache this run: 299 hits, 1 misses (99.7% hit rate)'),
        ((50, 4), (5, 4), None),
        (None, (30, 10), None),
    ],
)
def test_build_says_cache_delta(tmp_path: Path, mocker: MockerFixture, before, after, said):
    """The build reports this run's hits and misses from the counters before and after it."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', cache_dir=tmp_path / 'cc')
    builder._activate_compiler_cache()
    reads_before_build: list[int] = []
    counts = mocker.patch.object(builder, '_cache_counts', side_effect=[before, after])
    mocker.patch.object(
        builder, 'run', side_effect=lambda *_, **__: reads_before_build.append(counts.call_count)
    )
    mocker.patch.object(builder, 'hooks')
    stats = mocker.patch.object(builder, '_cache_stats')
    builder.phase_build()
    assert (reads_before_build, counts.call_count) == ([1], 2)
    delta = stats.call_args.args[0]
    out = builder.console.export_text()
    if said is None:
        assert delta is None
        assert 'this run' not in out
    else:
        assert said in delta
        assert said in out


def test_cache_counts(tmp_path: Path, mocker: MockerFixture):
    """The counters come from --print-stats, and a failing or missing tool gives None."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', cache_dir=tmp_path / 'cc')
    builder._activate_compiler_cache()
    run = mocker.patch.object(
        phases.subprocess,
        'run',
        return_value=subprocess.CompletedProcess([], 0, CCACHE_STATS.format(d=1, p=1, m=2), ''),
    )
    assert builder._cache_counts() == (2, 2)
    assert run.call_args.args[0] == ['ccache', '--print-stats']
    run.return_value = subprocess.CompletedProcess([], 1, '', 'error')
    assert builder._cache_counts() is None
    run.side_effect = OSError('gone')
    assert builder._cache_counts() is None
    builder.config.dry_run = True
    assert builder._cache_counts() is None
    builder.config.dry_run = False
    builder.launcher = None
    assert builder._cache_counts() is None


def test_cache_stats_in_job_summary(tmp_path: Path, mocker: MockerFixture, monkeypatch):
    """The statistics are printed and appended to GITHUB_STEP_SUMMARY when it is set."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    summary = tmp_path / 'summary.md'
    summary.write_text('# before\n')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', cache_dir=tmp_path / 'cc')
    builder._activate_compiler_cache()
    run = mocker.patch.object(
        phases.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'Hits: 3\n', '')
    )
    builder._cache_stats()
    assert run.call_args.args[0] == ['ccache', '--show-stats']
    assert 'Hits: 3' in builder.console.export_text()
    assert summary.read_text() == '# before\n## ccache\n```\nHits: 3\n```\n'
    builder._cache_stats('this run: 1 hit')
    assert summary.read_text().endswith('## ccache\nthis run: 1 hit\n\n```\nHits: 3\n```\n')


def test_cache_stats_tool_missing(tmp_path: Path, mocker: MockerFixture, monkeypatch):
    """A cache tool that cannot start is reported and the summary is left alone."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    summary = tmp_path / 'summary.md'
    summary.write_text('# before\n')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', cache_dir=tmp_path / 'cc')
    builder._activate_compiler_cache()
    mocker.patch.object(phases.subprocess, 'run', side_effect=OSError('gone'))
    builder._cache_stats()
    assert 'gone' in builder.console.export_text()
    assert summary.read_text() == '# before\n'


def test_cache_stats_tool_fails(tmp_path: Path, mocker: MockerFixture, monkeypatch):
    """A cache tool that exits non-zero is reported and the summary is left alone."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    summary = tmp_path / 'summary.md'
    summary.write_text('# before\n')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', cache_dir=tmp_path / 'cc')
    builder._activate_compiler_cache()
    mocker.patch.object(
        phases.subprocess,
        'run',
        return_value=subprocess.CompletedProcess([], 1, '', 'ccache: error: no cache dir\n'),
    )
    builder._cache_stats()
    out = builder.console.export_text()
    assert 'no cache dir' in out
    assert 'ccache exited with status 1' in out
    assert summary.read_text() == '# before\n'


def test_cache_stats_without_summary(tmp_path: Path, mocker: MockerFixture, monkeypatch):
    """Without GITHUB_STEP_SUMMARY the statistics are only printed."""
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    builder = _builder(tmp_path, mocker, compiler_cache='ccache', cache_dir=tmp_path / 'cc')
    builder._activate_compiler_cache()
    run = mocker.patch.object(builder, 'run')
    builder._cache_stats()
    assert run.call_args.args[0] == ['ccache', '--show-stats']


def test_container_mounts_job_summary(tmp_path: Path):
    """The summary file is mounted into the container and named by GITHUB_STEP_SUMMARY."""
    summary = tmp_path / 'summary.md'
    mounts = {manylinux.WORK: tmp_path, manylinux.SUMMARY: summary}
    cmd = manylinux.docker_command('img', mounts=mounts, script='true', interactive=False, env={})
    assert f'{summary}:{manylinux.SUMMARY}' in cmd
    assert f'GITHUB_STEP_SUMMARY={manylinux.SUMMARY}' in cmd
    cmd = manylinux.docker_command(
        'img', mounts={manylinux.WORK: tmp_path}, script='true', interactive=False, env={}
    )
    assert not any('GITHUB_STEP_SUMMARY' in part for part in cmd)


def test_build_in_manylinux_mounts_job_summary(tmp_path: Path, mocker: MockerFixture, monkeypatch):
    """A container build mounts the summary file as a file, not as a created directory."""
    mocker.patch.object(phases.time, 'time', return_value=1000.0)
    mocker.patch.object(tools.shutil, 'which', side_effect=lambda name, **_: f'/usr/bin/{name}')
    mocker.patch.object(manylinux, 'package_dir', return_value=tmp_path / 'pv')
    mocker.patch.object(manylinux, 'requirements', return_value=['numpy'])
    mocker.patch.object(manylinux, 'file_owner', return_value='7:7')
    mocker.patch.object(
        subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='')
    )
    summary = tmp_path / 'summary.md'
    summary.write_text('')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    src = tmp_path / 'src'
    (src / '.git').mkdir(parents=True)
    cfg = _config(tmp_path, dry_run=False, manylinux='img', source=src, repair=False, yes=True)
    builder = Builder(cfg, Console(record=True, width=4000, force_terminal=False))
    run = mocker.patch.object(builder, 'run')
    mocker.patch.object(builder, 'phase_install')
    cfg.dist_dir.mkdir(parents=True)
    wheel = cfg.dist_dir / 'vtk-9.7.0-cp314-cp314-linux_x86_64.whl'
    wheel.write_text('')
    os.utime(wheel, (1500.0, 1500.0))
    builder.build()
    assert f'{summary}:{manylinux.SUMMARY}' in run.call_args.args[0]
    assert summary.is_file()

# nxnative's own tools, used as libraries: the NSP script's steps (scripts/build_ipa_from_nsp.py: NSP scan, extraction, rewrite, shader split, stage reuse, progress), the game profiles
# (dm/games/game.py), the guesses from game files (dm/games/profile_guess.py), the control data reader (dm/tools/nacp.py) and the port profile (dm/tools/port_profile.py).
# Importing them instead of copying keeps one implementation of each step; what differs on HarmonyOS (the rewrite target, the Vulkan shaders, the host, the HAP) is in porter.pipeline
# and porter.platform_ohos. build_ipa_from_nsp.py is the engine's shared NSP pipeline (its name is historical); the HarmonyOS port uses its scan/extract/rewrite/split steps.
import importlib.util, sys, types

if sys.platform == 'win32':
    import signal
    if 'fcntl' not in sys.modules:
        # Upstream build_ipa_from_nsp imports dm/tools/tree_tar.py which imports POSIX-only fcntl for flock().
        # Provide a minimal Windows shim so `python -m porter` works on Windows hosts without patching upstream.
        _fcntl = types.ModuleType('fcntl')
        _fcntl.LOCK_SH, _fcntl.LOCK_EX, _fcntl.LOCK_NB, _fcntl.LOCK_UN = 1, 2, 4, 8
        _fcntl.flock = lambda fd, op: None
        sys.modules['fcntl'] = _fcntl
    if not hasattr(signal, 'SIGHUP'):
        signal.SIGHUP = signal.SIGTERM

from porter.paths import DM, NXNATIVE

for d in (DM / 'games', DM / 'tools'):
    if str(d) not in sys.path: sys.path.insert(0, str(d))

import port_profile   # noqa: E402
import game           # noqa: E402
import nacp           # noqa: E402
import profile_guess  # noqa: E402


def _load_nsp():
    spec = importlib.util.spec_from_file_location('build_ipa_from_nsp', NXNATIVE / 'scripts/build_ipa_from_nsp.py')
    m = importlib.util.module_from_spec(spec)
    if sys.platform == 'win32':
        # Upstream dmsh_mtlcache probes APFS clonefile via ctypes.CDLL(None), which raises TypeError on Windows.
        import ctypes
        orig_cdll = ctypes.CDLL
        ctypes.CDLL = lambda name, *a, **kw: types.SimpleNamespace() if name is None else orig_cdll(name, *a, **kw)
        try: spec.loader.exec_module(m)
        finally: ctypes.CDLL = orig_cdll
        if hasattr(m, 'NX_EXTRACT') and not str(m.NX_EXTRACT).lower().endswith('.exe'):
            exe_cand = NXNATIVE / (str(m.NX_EXTRACT) + '.exe')
            if exe_cand.is_file():
                m.NX_EXTRACT = str(m.NX_EXTRACT) + '.exe'
                # Upstream syncs macOS nx_extract via native_tools.sh; allow the Windows PE binary when it runs cleanly.
                _orig_find = m.find_nx_extract
                def _win_find_nx_extract(repo, env, _f=_orig_find):
                    try:
                        return _f(repo, env)
                    except m.BuildError as e:
                        if 'was not built from the in-repo source' in str(e):
                            return repo / m.NX_EXTRACT
                        raise
                m.find_nx_extract = _win_find_nx_extract
        if hasattr(m, 'ensure_arm32_xlate'):
            def _win_ensure_arm32_xlate(repo, dst_dir, logs):
                import os, shutil, tempfile
                from pathlib import Path
                from porter import toolchain
                repo, dst_dir, logs = Path(repo), Path(dst_dir), Path(logs)
                src = repo / 'dm/tools/arm32_xlate.c'
                hdr = repo / 'dm/host/arm32.h'
                exe = dst_dir / 'arm32_xlate'
                kf = dst_dir / 'arm32_xlate.key'
                key = m.fingerprint(('files', [src, hdr]))
                if exe.is_file() and m.reused(kf, key) is not None:
                    return exe
                clang = toolchain.find_host_clang()
                if clang is None:
                    raise m.BuildError(
                        '32-bit ARM games require a host clang to build arm32_xlate: '
                        'install LLVM or MSYS2 (clang64/mingw64), or set DM_HOST_CLANG'
                    )
                # MinGW64 ld fails on non-ASCII (e.g. Chinese) input/output paths; compile in an ASCII temp directory.
                base_tmp = Path(tempfile.gettempdir())
                if not str(base_tmp).isascii():
                    drive = Path(os.environ.get('SystemDrive', 'C:') + '\\')
                    base_tmp = drive / 'Temp'
                    base_tmp.mkdir(parents=True, exist_ok=True)
                tmp_dir = Path(tempfile.mkdtemp(prefix='nx2ohos_arm32_', dir=str(base_tmp)))
                try:
                    (tmp_dir / 'tools').mkdir()
                    (tmp_dir / 'host').mkdir()
                    tmp_src = tmp_dir / 'tools' / 'arm32_xlate.c'
                    shutil.copy2(src, tmp_src)
                    shutil.copy2(hdr, tmp_dir / 'host' / 'arm32.h')
                    tmp_out = tmp_dir / 'arm32_xlate.exe'
                    logs.mkdir(parents=True, exist_ok=True)
                    m.run(
                        [str(clang), '-O2', '-Wall', '-Wextra', '-Wno-unused-function', f'-I{tmp_dir / "host"}', str(tmp_src), '-o', str(tmp_out)],
                        logs / 'build_arm32_xlate.log',
                    )
                    dst_dir.mkdir(parents=True, exist_ok=True)
                    tmp_dst = dst_dir / 'arm32_xlate.partial'
                    shutil.copy2(tmp_out, tmp_dst)
                    tmp_dst.replace(exe)
                    kf.write_text(f'{key}\n')
                    return exe
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            m.ensure_arm32_xlate = _win_ensure_arm32_xlate
    else:
        spec.loader.exec_module(m)
    m.nacp, m.pg = nacp, profile_guess   # module globals its main() sets
    if sys.platform != 'darwin': m.can_clone = lambda d: False   # APFS clones (clonefile) exist only on a Mac
    files = m.profile_files   # the shader stages' reuse keys: port.tsv changes no shader (an edit to it must not re-split and re-translate the shaders)
    m.profile_files = lambda g: [p for p in files(g) if p.name != 'port.tsv']
    return m


nsp = _load_nsp()
BuildError, PROG, say = nsp.BuildError, nsp.PROG, nsp.say
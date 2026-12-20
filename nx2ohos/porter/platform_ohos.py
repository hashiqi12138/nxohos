# The HarmonyOS port (porter port). The steps up to the shaders are the shared NSP pipeline's, with the rewriter's target set to
# ohos (patch_nso.py's musl thread slots). What differs is the three stages after them:
#   host     dm/ohos/build_ohos.py builds libdmhost.so with the OHOS SDK's clang
#   hap      dm/ohos/mkhap.py puts the host and the data pack in a signed HAP (the app stages the pack into its sandbox on the first launch)
#   install  hdc install -r and aa start
# The pack's layout is the shared one (mods/ RomFS/ aoc/ shaders.dmsv env.txt): front_ohos.c sets DM_ROOT / DM_ROMFS / DM_SAVE / DM_TEMP from the
# sandbox folder, and resolves the pack's relative paths (DM_AOC_DIR, DM_SHARED_FONT_EXT, ...) against it.
# The HAP's bundleName is the template's (dev.eden_emu.ohos): DevEco's automatic signing material is bound to it, and a HAP signed for another
# bundle name does not install (dm/ohos/hap/AppScope/app.json5). The game's package is recorded in the pack's manifest instead.
import os, shutil, subprocess, sys, time
from dataclasses import dataclass
from pathlib import Path

from porter.paths import DM, NXNATIVE
from porter.upstream import BuildError, PROG, nsp, say

OHOS = DM / 'ohos'
BUNDLE, ABILITY = 'dev.eden_emu.ohos', 'EntryAbility'


@dataclass(frozen=True)
class Stage:
    name: str
    what: str
    deps: tuple


# The stage graph, in execution order; `porter port --platform hap --dry-run` prints it.
STAGES = (
    Stage('rewrite', "patch_nso.py on the game's modules, for HarmonyOS's thread slots (DM_TARGET=ohos)", ('extract',)),
    Stage('shaders', 'the RomFS shaders into the Vulkan bundle (shaders.dmsv)', ('extract',)),
    Stage('host', 'libdmhost.so from dm/ohos/build_ohos.py (the OHOS SDK, not the NDK)', ('rewrite',)),
    Stage('datapack', 'mods/ RomFS/ aoc/ shaders.dmsv env.txt, the layout front_ohos.c reads', ('rewrite', 'shaders')),
    Stage('hap', 'the signed HAP around the host and the pack (dm/ohos/mkhap.py)', ('host', 'datapack')),
    Stage('install', 'hdc install -r, then aa start (--install)', ('hap',)),
)


def find_hdc():
    """DevEco Studio's hdc, the OHOS counterpart of adb: $HDC (the program or its folder), else <DevEco>/sdk/default/openharmony/toolchains/hdc"""
    exe = 'hdc.exe' if os.name == 'nt' else 'hdc'
    homes = (os.environ.get('DEVECO_HOME'), r'E:\Program Files\Huawei\DevEco Studio', r'D:\dev-echo\DevEco Studio', r'C:\Program Files\Huawei\DevEco Studio')
    env = os.environ.get('HDC')
    for c in (*( [os.path.join(env, exe)] if env else []), env, *[os.path.join(h, 'sdk', 'default', 'openharmony', 'toolchains', exe) for h in homes if h]):
        if c and Path(c).is_file(): return Path(c)
    return None


def host(port):
    """libdmhost.so for this profile's port: the one runtime library, not a per-game build.
    The pack carries profile.tsv (pack_game.py adds it), so one host starts every game; baking a
    profile in with --game would make this HAP run only this game's constants."""
    PROG.stage('host', step='the OHOS SDK')
    out = port.aw / ('host-ohos' if not port.o.debug else 'host-ohos-debug')   # the host stage's own folder
    if out.exists(): nsp.rmtree(out)
    cmd = [sys.executable, str(OHOS / 'build_ohos.py'), '--lib', '--out', str(out), '--jobs', str(port.o.jobs)]
    if not port.o.debug: cmd.append('--release')
    nsp.run(cmd, port.logs / 'ohos_host.log', env=port.env)
    port.so = out / 'libdmhost.so'
    if not port.so.is_file(): raise BuildError(f'build_ohos.py made no {port.so} (see {port.logs / "ohos_host.log"})')
    PROG.end(f'{port.so.stat().st_size / 2**20:.1f} MB')


def pack_nxpk(port):
    """Pack only the game's `.nxpk` container (skipping host & HAP build for P4.1 single-host distribution)."""
    PROG.stage('nxpk')
    stem = port.hap_stem
    port.o.out.mkdir(parents=True, exist_ok=True)
    nxpk = port.o.out / f'{stem}.nxpk'
    PROG.set(step='packing the data container')
    nsp.run([sys.executable, str(NXNATIVE / 'dm/tools/pack_game.py'), '--pack', str(port.data_path), '--title', port.g.id, '--out', str(nxpk)],
            port.logs / 'ohos_nxpk.log', env=port.env)
    port.nxpk_path = nxpk; port.result['nxpk'] = str(nxpk)
    PROG.end(f'{nxpk.name}, {nxpk.stat().st_size / 2**20:.1f} MB')


def hap(port):
    """The signed HAP around the host, and the game data as one .nxpk beside it.

    The data does NOT go into the HAP. GAMEDATA.md: game data is one .nxpk (an 80-byte header over a ustar stream)
    that the app imports into its own sandbox, and the full-HAP split - mkhap.py --data into feature modules
    data1..dataN - is the fallback "for a one-shot integrated bundle; it is no longer the default and every round
    paid 20-70 minutes for it". This stage used to take that fallback every time: a 1.2 GB game produced a 1.2 GB
    data1 HAP, an update of the host meant re-sending and re-installing all of it, and `bm install -p` on the entry
    alone silently REMOVES the data modules (GAMEDATA.md's own note), which is what left the library empty after a
    devpush round (measured 2026-11-16).
    """
    PROG.stage('HAP')
    if port.o.touch: say('[RED] --touch is not in the HarmonyOS host yet: the pack carries the button layout, but nothing draws the overlay there')
    stem = port.hap_stem
    work = port.aw / 'hap'
    port.o.out.mkdir(parents=True, exist_ok=True)
    # The data first, as the container the app imports: this is the whole of what a game needs, and it is the only
    # copy of it the port produces (no second one inside a HAP).
    nxpk = port.o.out / f'{stem}.nxpk'
    PROG.set(step='packing the data container')
    nsp.run([sys.executable, str(NXNATIVE / 'dm/tools/pack_game.py'), '--pack', str(port.data_path), '--title', port.g.id, '--out', str(nxpk)],
            port.logs / 'ohos_nxpk.log', env=port.env)
    port.nxpk_path = nxpk; port.result['nxpk'] = str(nxpk)
    # The HAP carries the host and the pack's small fixed files only (mkhap.py without --data): a host change costs a
    # 3-5 MB entry, never the game.
    nsp.run([sys.executable, str(OHOS / 'mkhap.py'), '--lib', str(port.so), '--out', str(work)],
            port.logs / 'ohos_hap.log', env=port.env)
    # One signed HAP, no feature modules: the game's data is the .nxpk beside it, imported by the app (the picker, or
    # the loopback a devpush round serves), never unpacked from a module.
    src = work / 'dmhost-signed.hap'
    if not src.is_file(): raise BuildError(f'mkhap.py made no signed HAP (see {port.logs / "ohos_hap.log"})')
    port.hap_path = port.o.out / f'{stem}.hap'
    # An earlier port's HAP at that path is replaced: os.link refuses an existing target (WinError 183) and the copy
    # fallback then fails with WinError 32 when the old file is still open (a device install, an antivirus scan, an
    # explorer preview). Unlink first, retrying briefly: the stale file is the port's own output, never an input.
    if port.hap_path.exists() and not port.hap_path.is_dir():
        for attempt in range(10):
            try: port.hap_path.unlink(); break
            except PermissionError:
                if attempt == 9: raise BuildError(f'{port.hap_path} is locked by another program: close it (a device install, a scan) and port again')
                time.sleep(0.5)
    try: os.link(src, port.hap_path)
    except OSError: shutil.copy2(src, port.hap_path)
    port.result['hap'] = str(port.hap_path)
    if port.package != BUNDLE:   # the signing material is bound to the template's bundle name
        say(f'the HAP installs as {BUNDLE} (DevEco\'s signing material is bound to it); the game\'s package {port.package} is in the pack\'s manifest')
    if port.hap_path.is_dir():
        parts = sorted(port.hap_path.glob('*.hap'))
        PROG.end(f'{port.hap_path.name}/, {len(parts)} modules, {sum(p.stat().st_size for p in parts) / 2**30:.2f} GB')
    else:
        PROG.end(f'{port.hap_path.name}, {port.hap_path.stat().st_size / 2**20:.1f} MB')


def install(port):
    """Install and start on a device hdc reaches (a USB device; the AGC cloud device is not attached to hdc, its page installs the HAP)"""
    exe = find_hdc()
    if not exe: raise BuildError('hdc not found: install DevEco Studio, or set HDC to its toolchains folder\'s hdc')
    log = port.logs / 'ohos_install.log'
    target = ['-t', port.o.device] if port.o.device else []   # hdc's connect key (hdc list targets), the counterpart of adb's serial
    def run(*args, timeout=1800):
        r = subprocess.run([str(exe), *target, *args], capture_output=True, text=True, errors='replace', timeout=timeout)
        out = (r.stdout or '') + (r.stderr or '')
        with open(log, 'a', encoding='utf-8') as f: f.write(f'+ hdc {" ".join(target + list(args))}\n{out}\n')
        return r.returncode, out
    rc, out = run('list', 'targets', timeout=60)
    if rc or 'Empty' in out: raise BuildError(f'no device on hdc (see {log}): the HAP is at {port.hap_path}')
    if port.hap_path.is_dir():   # a split pack: the signed HAPs go up together and bm installs the bundle as one (hdc install takes a single HAP)
        remote = '/data/local/tmp/nx2a-install'
        run('shell', f'rm -rf {remote}; mkdir -p {remote}', timeout=60)
        for p in sorted(port.hap_path.glob('*.hap')):
            rc, out = run('file', 'send', str(p), f'{remote}/{p.name}')
            if rc or 'finish' not in out.lower(): raise BuildError(f'hdc file send failed for {p.name} (see {log}): {out.strip()[:300]}')
        # -w 600: bm's default wait is 180 s, and a 15 GB bundle takes ~25 min to unpack (code:9568392 operation time out without it); 600 s is its maximum
        rc, out = run('shell', 'bm', 'install', '-p', remote, '-u', '100', '-r', '-w', '600', timeout=3600)
        if 'successfully' not in out.lower():   # no user 100 on some builds: let bm pick the default
            rc, out = run('shell', 'bm', 'install', '-p', remote, '-r', '-w', '600', timeout=3600)
        if rc or 'successfully' not in out.lower(): raise BuildError(f'bm install failed (see {log}): {out.strip()[:400]}')
    else:
        rc, out = run('install', '-r', str(port.hap_path))
        if rc or 'success' not in out.lower(): raise BuildError(f'hdc install failed (see {log}): {out.strip()[:400]}')
    run('shell', 'aa', 'force-stop', BUNDLE, timeout=60)
    rc, out = run('shell', 'aa', 'start', '-b', BUNDLE, '-a', ABILITY, timeout=60)
    if rc or 'error' in out.lower(): say(f'[RED] aa start failed: {out.strip()[:300]} (the HAP is installed; see {log})')
    else: say(f'installed and started on the device: {port.hap_path.name}')
    # The HAP carries the host alone now: the game is in the .nxpk beside it, and the app imports that into its own
    # sandbox on the first launch (its picker, or the loopback a devpush round serves). Say where it is, because a
    # freshly installed HAP with no data shows the library and nothing else.
    nxpk = getattr(port, 'nxpk_path', None)
    if nxpk is not None and Path(nxpk).is_file():
        say(f'the game data is {Path(nxpk).name} ({Path(nxpk).stat().st_size / 2**30:.2f} GB): import it in the app')
        say(f'  dev round: python dm/ohos/devpush.py --game {port.g.id} --pack {nxpk}')

# Where things are: the repository (and the nxnative subtree in it), the player's own folder (settings, downloaded toolchains).
import os, sys
from pathlib import Path

def _frozen_root():
    exe_dir = Path(sys.executable).parent
    if (exe_dir / 'nxnative').is_dir():
        return exe_dir
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass and (Path(meipass) / 'nxnative').is_dir():
        return Path(meipass)
    return exe_dir


REPO = _frozen_root() if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent.parent   # the bundle: nxnative/ beside or inside the executable
NXNATIVE = REPO / 'nxnative'
DM = NXNATIVE / 'dm'
LOCAL_TOOLS = REPO / 'tools'   # a developer's toolchains next to the repository (not committed); the player installs their own


def user_dir():
    """The player's nx2ohos folder: %APPDATA%\\nx2ohos on Windows, ~/Library/Application Support/nx2ohos on a Mac, ~/.config/nx2ohos elsewhere.
    NX2A_HOME overrides it (tests)"""
    if os.environ.get('NX2A_HOME'): d = Path(os.environ['NX2A_HOME'])
    elif os.name == 'nt': d = Path(os.environ.get('APPDATA') or Path.home() / 'AppData/Roaming') / 'nx2ohos'
    elif sys.platform == 'darwin': d = Path.home() / 'Library/Application Support/nx2ohos'
    else: d = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'nx2ohos'
    d.mkdir(parents=True, exist_ok=True)
    return d


def player_tools():   # the toolchains `porter tools --download` fetched for the player: dotnet/
    return user_dir() / 'toolchains'

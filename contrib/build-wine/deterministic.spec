# -*- mode: python -*-

from PyInstaller.utils.hooks import collect_submodules, collect_dynamic_libs
from PyInstaller.building import build_main

import sys, os
from pathlib import Path
sys.setrecursionlimit(sys.getrecursionlimit() * 5)

cmdline_name = os.environ.get("ELECTRUM_CMDLINE_NAME")
if not cmdline_name:
    raise Exception('no name')

home = 'C:\\electrum\\'

# see https://github.com/pyinstaller/pyinstaller/issues/2005
hiddenimports = []
hiddenimports += collect_submodules('pkg_resources')  # workaround for https://github.com/pypa/setuptools/issues/1963
hiddenimports += collect_submodules('websocket')

# Enumerate our own modules from source. Importing electrum.gui.qt while building
# the module list loads Qt in Wine and can crash the headless build process.
def source_modules(package):
    source_dir = Path(home) / package.replace('.', '/')
    modules = []
    for source_file in source_dir.rglob('*.py'):
        parts = source_file.relative_to(source_dir).with_suffix('').parts
        if parts[-1] == '__init__':
            parts = parts[:-1]
        modules.append('.'.join((package,) + parts))
    return sorted(set(modules))

hiddenimports += source_modules('electrum.gui.qt')
enabled_plugins = (
    'audio_modem', 'cosigner_pool', 'labels', 'payserver',
    'revealer', 'swapserver', 'trustedcoin', 'virtualkeyboard',
)
for plugin_name in enabled_plugins:
    hiddenimports += [module for module in source_modules('electrum.plugins.' + plugin_name)
                      if not module.endswith('.qml')]
hiddenimports += ['electrum.gui.common_qt']
hiddenimports += ['electrum.gui.common_qt.plugins']
hiddenimports += ['electrum.gui.text']
hiddenimports += ['PyQt5.QtPrintSupport']  # needed by Revealer

# During Windows DLL discovery, PyInstaller imports every collected package.
# Loading our GUI in Wine is unreliable and is unnecessary for locating DLLs:
# electrum's root package registers its DLL directory, and native DLLs below
# are added explicitly.
_find_binary_dependencies = build_main.find_binary_dependencies
def find_binary_dependencies_without_gui_import(binaries, import_packages, symlink_suppression_patterns):
    import_packages = [name for name in import_packages if not name.startswith('electrum.')]
    return _find_binary_dependencies(binaries, import_packages, symlink_suppression_patterns)
build_main.find_binary_dependencies = find_binary_dependencies_without_gui_import


binaries = []

# Workaround for "Retro Look":
binaries += [b for b in collect_dynamic_libs('PyQt5') if 'qwindowsvista' in b[0]]

binaries += [('C:/tmp/libsecp256k1-2.dll', '.')]
binaries += [('C:/tmp/libusb-1.0.dll', '.')]
binaries += [('C:/tmp/libzbar-0.dll', '.')]

datas = [
    (home+'electrum/*.json', 'electrum'),
    (home+'electrum/lnwire/*.csv', 'electrum/lnwire'),
    (home+'electrum/wordlist/english.txt', 'electrum/wordlist'),
    (home+'electrum/wordlist/slip39.txt', 'electrum/wordlist'),
    (home+'electrum/locale', 'electrum/locale'),
    (home+'electrum/gui/icons', 'electrum/gui/icons'),
]
for plugin_name in enabled_plugins:
    datas.append((home+'electrum/plugins/'+plugin_name, 'electrum/plugins/'+plugin_name))

a = Analysis([home+'run_electrum'],
             binaries=binaries,
             datas=datas,
             pathex=[home+'lib', home+'gui', home+'plugins'],
             hiddenimports=hiddenimports,
             excludes=['electrum.gui.qml', 'PyQt6'],
             hookspath=[])


# http://stackoverflow.com/questions/19055089/pyinstaller-onefile-warning-pyconfig-h-when-importing-scipy-or-scipy-signal
for d in a.datas:
    if 'pyconfig' in d[0]:
        a.datas.remove(d)
        break

# Strip out parts of Qt that we never use. Reduces binary size by tens of MBs. see #4815
qt_bins2remove=('qt5web', 'qt53d', 'qt5game', 'qt5designer', 'qt5quick',
                'qt5location', 'qt5test', 'qt5xml', r'pyqt5\qt\qml\qtquick')
print("Removing Qt binaries:", *qt_bins2remove)
for x in a.binaries.copy():
    for r in qt_bins2remove:
        if x[0].lower().startswith(r):
            a.binaries.remove(x)
            print('----> Removed x =', x)

qt_data2remove=(r'pyqt5\qt\translations\qtwebengine_locales',)
print("Removing Qt datas:", *qt_data2remove)
for x in a.datas.copy():
    for r in qt_data2remove:
        if x[0].lower().startswith(r):
            a.datas.remove(x)
            print('----> Removed x =', x)

# not reproducible (see #7739):
print("Removing *.dist-info/ from datas:")
for x in a.datas.copy():
    if ".dist-info\\" in x[0].lower():
        a.datas.remove(x)
        print('----> Removed x =', x)


# hotfix for #3171 (pre-Win10 binaries)
a.binaries = [x for x in a.binaries if not x[1].lower().startswith(r'c:\windows')]

pyz = PYZ(a.pure)


#####
# "standalone" exe with all dependencies packed into it

exe_standalone = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name=os.path.join('build\\pyi.win32\\electrum', cmdline_name + ".exe"),
    debug=False,
    strip=None,
    upx=False,
    icon=home+'electrum/gui/icons/electrum.ico',
    console=False)
    # console=True makes an annoying black box pop up, but it does make Electrum output command line commands, with this turned off no output will be given but commands can still be used

exe_portable = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas + [('is_portable', 'README.md', 'DATA')],
    name=os.path.join('build\\pyi.win32\\electrum', cmdline_name + "-portable.exe"),
    debug=False,
    strip=None,
    upx=False,
    icon=home+'electrum/gui/icons/electrum.ico',
    console=False)

#####
# exe and separate files that NSIS uses to build installer "setup" exe

exe_inside_setup_noconsole = EXE(
    pyz,
    a.scripts,
    exclude_binaries=True,
    name=os.path.join('build\\pyi.win32\\electrum', cmdline_name),
    debug=False,
    strip=None,
    upx=False,
    icon=home+'electrum/gui/icons/electrum.ico',
    console=False)

exe_inside_setup_console = EXE(
    pyz,
    a.scripts,
    exclude_binaries=True,
    name=os.path.join('build\\pyi.win32\\electrum', cmdline_name+"-debug"),
    debug=False,
    strip=None,
    upx=False,
    icon=home+'electrum/gui/icons/electrum.ico',
    console=True)

coll = COLLECT(
    exe_inside_setup_noconsole,
    exe_inside_setup_console,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=None,
    upx=True,
    debug=False,
    icon=home+'electrum/gui/icons/electrum.ico',
    console=False,
    name=os.path.join('dist', 'electrum'))

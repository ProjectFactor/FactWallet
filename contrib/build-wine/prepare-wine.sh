#!/bin/bash

PYINSTALLER_REPO="https://github.com/pyinstaller/pyinstaller.git"
PYINSTALLER_COMMIT="ecd7993d65c43b254f4e3f718e36d5b4a70a3ed5"
# ^ tag "v6.22.3"

PYTHON_VERSION=3.14.11


# Let's begin!
set -e
here="$(dirname "$(readlink -e "$0")")"

. "$CONTRIB"/build_tools_util.sh

info "Booting wine."
wine 'wineboot'


cd "$CACHEDIR"
mkdir -p $WINEPREFIX/drive_c/tmp
mkdir -p "$WINEPREFIX/drive_c/python3/Lib/site-packages/electrum/"

info "Installing Python."
# Python 3.14 uses signed release artifacts rather than PGP signatures.
# The expected SHA-256 values are from the Python 3.14.11 release page.
if [ "$WIN_ARCH" = "win32" ] ; then
    PYTHON_INSTALLER="python-$PYTHON_VERSION.exe"
    PYTHON_SHA256="b25337568e107d111c8129b66fb1fb2f264e45149dc4979da00c3212eb670577"
elif [ "$WIN_ARCH" = "win64" ] ; then
    PYTHON_INSTALLER="python-$PYTHON_VERSION-amd64.exe"
    PYTHON_SHA256="6151191bc5710e215e92edd214056313415330105e563c8028b78054539dabae"
else
    fail "unexpected WIN_ARCH: $WIN_ARCH"
fi
PYTHON_DOWNLOADS="$CACHEDIR/python$PYTHON_VERSION"
mkdir -p "$PYTHON_DOWNLOADS"
download_if_not_exist "$PYTHON_DOWNLOADS/$PYTHON_INSTALLER" "https://www.python.org/ftp/python/$PYTHON_VERSION/$PYTHON_INSTALLER"
verify_hash "$PYTHON_DOWNLOADS/$PYTHON_INSTALLER" "$PYTHON_SHA256"
if ! wine "$PYTHON_DOWNLOADS/$PYTHON_INSTALLER" /quiet /log 'C:\tmp\python-install.log' \
    InstallAllUsers=0 'TargetDir=C:\python3' Include_launcher=0 Include_test=0 \
    Include_doc=0 Include_tcltk=0 Shortcuts=0 AssociateFiles=0; then
    cp "$WINEPREFIX/drive_c/tmp/python-install.log" "$PYTHON_DOWNLOADS/python-install.log" 2>/dev/null || true
    grep -Ei 'error|failed|0x[0-9a-f]+' "$WINEPREFIX/drive_c/tmp/python-install.log" | tail -40 || true
    fail "Python installer failed"
fi
$WINE_PYTHON -c "import sys; assert sys.version_info[:3] == (3, 14, 11)" || fail "wrong Wine Python version"

break_legacy_easy_install

info "Installing build dependencies."
$WINE_PYTHON -m pip install --no-build-isolation --no-dependencies --no-warn-script-location \
    --cache-dir "$WINE_PIP_CACHE_DIR" -r "$CONTRIB"/deterministic-build/requirements-build-base.txt
$WINE_PYTHON -m pip install --no-build-isolation --no-dependencies --no-warn-script-location \
    --cache-dir "$WINE_PIP_CACHE_DIR" -r "$CONTRIB"/deterministic-build/requirements-build-wine.txt


# copy already built DLLs

cp "$DLL_TARGET_DIR"/libsecp256k1-*.dll "$WINEPREFIX/drive_c/python3/Lib/site-packages/electrum/" || fail "Could not copy libsecp to its destination"
cp "$DLL_TARGET_DIR"/libsecp256k1-*.dll $WINEPREFIX/drive_c/tmp/ || fail "Could not copy libsecp to its destination"
cp "$DLL_TARGET_DIR/libzbar-0.dll" $WINEPREFIX/drive_c/tmp/ || fail "Could not copy libzbar to its destination"
cp "$DLL_TARGET_DIR/libusb-1.0.dll" $WINEPREFIX/drive_c/tmp/ || fail "Could not copy libusb to its destination"

info "Building PyInstaller."
# we build our own PyInstaller boot loader as the default one has high
# anti-virus false positives
if [ "$WIN_ARCH" = "win32" ] ; then
    PYINST_ARCH="32bit"
elif [ "$WIN_ARCH" = "win64" ] ; then
    PYINST_ARCH="64bit"
else
    fail "unexpected WIN_ARCH: $WIN_ARCH"
fi
(
    cd "$WINEPREFIX/drive_c/electrum"
    ELECTRUM_COMMIT_HASH=$(git rev-parse HEAD)
    cd "$CACHEDIR"
    rm -rf pyinstaller
    mkdir pyinstaller
    cd pyinstaller
    # Shallow clone
    git init
    git remote add origin $PYINSTALLER_REPO
    git fetch --depth 1 origin $PYINSTALLER_COMMIT
    git checkout -b pinned "${PYINSTALLER_COMMIT}^{commit}"
    rm -fv PyInstaller/bootloader/Windows-*/run*.exe || true
    # add reproducible randomness. this ensures we build a different bootloader for each commit.
    # if we built the same one for all releases, that might also get anti-virus false positives
    echo "const char *electrum_tag = \"tagged by Electrum@$ELECTRUM_COMMIT_HASH\";" >> ./bootloader/src/pyi_main.c
    pushd bootloader
    # cross-compile to Windows using host python
    python3 ./waf all CC="${GCC_TRIPLET_HOST}-gcc" \
                      CFLAGS="-static"
    popd
    # sanity check bootloader is there:
    [[ -e "PyInstaller/bootloader/Windows-$PYINST_ARCH-intel/runw.exe" ]] || fail "Could not find runw.exe in target dir!"
) || fail "PyInstaller build failed"
info "Installing the pinned PyInstaller bootloader."
PYINSTALLER_BOOTLOADER="$WINEPREFIX/drive_c/python3/Lib/site-packages/PyInstaller/bootloader/Windows-$PYINST_ARCH-intel"
mkdir -p "$PYINSTALLER_BOOTLOADER"
cp "$CACHEDIR/pyinstaller/PyInstaller/bootloader/Windows-$PYINST_ARCH-intel"/*.exe "$PYINSTALLER_BOOTLOADER/" || fail "Could not install PyInstaller bootloader"
$WINE_PYTHON -m PyInstaller --version || fail "PyInstaller is unavailable"

info "Wine is configured."

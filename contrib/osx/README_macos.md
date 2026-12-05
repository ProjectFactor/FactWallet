# Running FactWallet from source on macOS (development version)

These platform notes retain upstream build assumptions. See the root
[README](../../README.md) for runtime requirements and project identification.

## Prerequisites

- [brew](https://brew.sh/)
- python3
- git

## Main steps

### 1. Check out the code from GitHub:
```
$ git clone https://github.com/ProjectFactor/FactWallet.git
$ cd FactWallet
$ git submodule update --init
```

Run install (this should install most dependencies):
```
$ python3 -m pip install --user -e ".[crypto]"
```

### 2. Install libsecp256k1
```
$ brew install autoconf automake libtool coreutils
$ contrib/make_libsecp256k1.sh
```

### 3. Install PyQt5

On Intel-based (x86_64) Macs:
```
$ python3 -m pip install --user pyqt5
```

If a compatible wheel is unavailable for your Python version and Mac architecture,
the upstream notes suggest installing PyQt5 from `brew`. Check the formula and
paths for your environment before using this inherited workaround:
```
$ brew install pyqt5
$ echo 'export PATH="/opt/homebrew/opt/qt@5/bin:$PATH"' >> ~/.zshrc
$ echo 'export PATH="/opt/homebrew/opt/pyqt@5/5.15.4_1/bin:$PATH"' >> ~/.zshrc
$ source ~/.zshrc
```

### 4. Run FactWallet:
```
$ ./run_electrum
```

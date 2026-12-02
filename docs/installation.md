# Installation

fpv-flasher runs on Linux with Python 3.12 or newer. It was developed on Ubuntu 26.04.

The code lives at [github.com/alexhandzhiev/fpv-flasher](https://github.com/alexhandzhiev/fpv-flasher); you do not need to clone it to use the tool. Pick one of the two ways below; both give you the same `fpv-flasher` command.

## 1. Install fpv-flasher

### The .deb (Ubuntu 26.04 and other recent Debian-based systems)

```bash
wget https://github.com/alexhandzhiev/fpv-flasher/releases/download/v0.1.0/fpv-flasher_0.1.0_all.deb
sudo apt install ./fpv-flasher_0.1.0_all.deb
fpv-flasher --version
```

The file is also on the [releases page](https://github.com/alexhandzhiev/fpv-flasher/releases), together with newer versions. It installs `dfu-util`, the program that talks to the flight controller's bootloader, and the Python libraries the tool uses.

It uses the distribution's own Python libraries and needs `python3-typer` 0.12 or newer, which Ubuntu 26.04 has. If `apt` reports that it cannot satisfy a dependency, your release's libraries are too old for it: use `pipx` instead. Update by installing the newer .deb.

### pipx (any Linux)

```bash
sudo apt install dfu-util pipx git
pipx ensurepath        # once; then open a new terminal
pipx install git+https://github.com/alexhandzhiev/fpv-flasher
fpv-flasher --version
```

`pipx` fetches the code from GitHub itself. Update with `pipx install --force git+https://github.com/alexhandzhiev/fpv-flasher`.

fpv-flasher is not on PyPI yet, so `pipx install fpv-flasher` does not work.

### From a copy of the source

In its folder: `pipx install .`

## 2. Give your user access to the device

Without this, flashing fails its access check before anything is written.

**The quick way: `fpv-flasher setup`**, with the flight controller plugged in. It shows what this computer is missing and exactly what it would run, asks once, and does it with sudo:

| What | How it is worked out |
|---|---|
| `dfu-util` installed | with the package tool found here (`apt-get`, `dnf`, `pacman` or `zypper`) |
| You in the serial ports' group | the group is read from the serial ports this system lists (`dialout` on Ubuntu) |
| Access in DFU mode | one rule for every device that presents the USB standard's firmware-upgrade interface, whatever its make |
| The connected flight controller | a rule for it, which also keeps ModemManager from probing it |

The first `flash`, `wizard` or `manual` offers this once if something is missing. After it, log out and in if you were added to a group, and unplug and reconnect the flight controller. Nothing is changed if you answer no.

The pieces can also be done separately, in two ways.

**A udev rule (recommended).** A flight controller has one USB identity in normal mode and another in DFU mode, so do this once in each:

```bash
fpv-flasher permissions --install      # with the flight controller connected normally
# put it in DFU mode (hold BOOT while plugging in), then:
fpv-flasher permissions --install
```

It shows the rules first and asks before writing them to `/etc/udev/rules.d/70-fpv-flasher.rules`. Rules are only offered for devices that answered as a flight controller or are in DFU mode. Unplug and reconnect afterwards.

**Or `--sudo` per flash.** `fpv-flasher flash --sudo …` runs `dfu-util`, and nothing else, with sudo. It refuses a `dfu-util` that is not a system-installed copy.

For the serial port in normal mode your user usually needs to be in the `dialout` group: `sudo usermod -aG dialout $USER`, then log out and in. `fpv-flasher permissions` tells you which group applies.

## 3. Check the setup

```bash
fpv-flasher diagnose
fpv-flasher detect
```

Close Betaflight Configurator first: only one program can use the flight controller at a time.

## Development install

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
```

The tests use a simulated flight controller and a stand-in `dfu-util`; they never touch a real device.

## Making a release

1. Set the new version in `pyproject.toml` and `src/fpv_flasher/__init__.py`, commit and push.
2. Update the .deb download link in `README.md` and in this file to the new version, commit and push.
3. On GitHub, publish a release with the tag `v<version>`.

The `release` workflow then runs the tests, uploads the package to PyPI and attaches the .deb to the release. PyPI needs one setup step first, once: on pypi.org, add a trusted publisher for the repository with workflow `release.yml` and environment `pypi`.

To build the files yourself: `python -m build` (needs `pip install build`) and `tools/build-deb.sh`; both write to `dist/`.

## Uninstall

```bash
pipx uninstall fpv-flasher                        # or: sudo apt remove fpv-flasher
sudo rm /etc/udev/rules.d/70-fpv-flasher.rules    # if you installed the rules
```

Backups stay in `~/.local/share/fpv-flasher/backups/` until you delete them.

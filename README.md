# dabstream2hackrf

Small GTK utility to feed a HackRF One from ETI or EDI network streams.

This project is a sister application to `dabstream2easydab`, but instead of
publishing ETI for an EasyDAB receiver it drives a local RF transmission chain:

- network source input with automatic type detection
- direct `odr-dabmod` input for native EDI sources
- local ETI relay to `odr-dabmod` for ETI sources
- OFDM output piped to `hackrf_transfer`

## Current V1 Scope

- `ETI TCP`
- `ETI HTTP/HTTPS`
- `ETI ZeroMQ`
- `EDI UDP`
- `EDI TCP`
- automatic source recognition after real input is received
- saved streams with names
- `Normal` and `Stabilized` TX feed modes
- HackRF settings in the GUI:
  - DAB block
  - RF frequency preview
  - TX gain
  - digital gain
  - sample rate
  - gain mode
- external tool discovery and override paths
- automatic reconnect when the source becomes unavailable or silent

## Required Tools

The application relies on these external tools:

- `odr-dabmod`
- `hackrf_transfer`

Tool lookup order:

1. explicit path set in the interface
2. environment variables
   - `DABSTREAM_ODR_DABMOD`
   - `DABSTREAM_HACKRF_TRANSFER`
3. bundled binaries in `tools/bin` or `src/dabstream2hackrf/_tools/bin`
4. system `PATH`

## Installation

Recommended installation:

```bash
./scripts/install-app.sh
```

The installer:

- installs GTK and Python runtime dependencies
- installs `odr-dabmod` and `hackrf_transfer` from Debian packages
- installs the application into `~/.local/share/dabstream2hackrf`
- creates a launcher at `~/.local/bin/dabstream2hackrf`
- creates a desktop entry in the local applications menu

Useful options:

```bash
./scripts/install-app.sh --dry-run
./scripts/install-app.sh --skip-apt
./scripts/install-app.sh --force-rebuild
```

Minimum manual runtime dependencies:

```bash
sudo apt install python3 python3-gi gir1.2-gtk-3.0 python3-zmq odr-dabmod hackrf
```

## Running

From the repository:

```bash
PYTHONPATH=src python3 -m dabstream2hackrf
```

After installation:

```bash
dabstream2hackrf
```

## Typical Workflow

1. Enter or select a saved stream.
2. Leave source detection on automatic mode.
3. Choose the DAB block to transmit.
4. Adjust HackRF gain settings if needed.
5. Choose `Normal` or `Stabilized`.
6. Click `Connect`.

The app then starts `odr-dabmod` and `hackrf_transfer` for RF transmission.
ETI sources are relayed locally; EDI sources go directly into `odr-dabmod`.

## Notes

- `Stabilized` adds a software prebuffer for ETI sources and increases the native EDI input delay in `odr-dabmod`.
- `ETI ZeroMQ` input support requires `python3-zmq`.
- The interface displays the detected real source type once data is received.
- Saved streams are stored in `~/.config/dabstream2hackrf/config.json`.
- Respect local RF regulations before transmitting with HackRF One.

## License

This project is licensed under the GNU General Public License,
version 3 or any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE).

External tools launched by the application keep their own licenses. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

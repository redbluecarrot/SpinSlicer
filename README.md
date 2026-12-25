<p align="center">
  <img src="assets/banner.png" alt="SpinSlicer: open-source slicer for volumetric 3D printing" width="100%">
</p>

<p align="center">
  <a href="README.ru.md"><img src="assets/lang-ru.svg" alt="Русский" height="36"></a>
  <a href="README.es.md"><img src="assets/lang-es.svg" alt="Español" height="36"></a>
  <a href="README.zh-CN.md"><img src="assets/lang-zh.svg" alt="中文" height="36"></a>
</p>

<p align="center">
  <a href="https://github.com/redbluecarrot/SpinSlicer/releases/latest"><img src="https://img.shields.io/github/v/release/redbluecarrot/SpinSlicer?color=ff8db5&label=release" alt="Latest release"></a>
  <a href="https://github.com/redbluecarrot/SpinSlicer/releases"><img src="https://img.shields.io/github/downloads/redbluecarrot/SpinSlicer/total?color=ff8db5" alt="Downloads"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/redbluecarrot/SpinSlicer?color=ff8db5" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux-ff8db5" alt="Windows and Linux">
  <a href="https://github.com/redbluecarrot/SpinSlicer/stargazers"><img src="https://img.shields.io/github/stars/redbluecarrot/SpinSlicer?style=social" alt="GitHub stars"></a>
</p>

<p align="center">
  <img src="assets/demo.gif" alt="SpinSlicer: load an STL, compute the projector frames, check the virtual print, play the frames on the projector" width="900">
</p>

<p align="center">
  <a href="https://github.com/redbluecarrot/SpinSlicer/releases/latest"><b>Download</b></a> ·
  <a href="https://redbluecarrot.github.io/SpinSlicer/"><b>Project page</b></a> ·
  <a href="#workflow"><b>How it works</b></a>
</p>


SpinSlicer prepares STL models for **Computed Axial Lithography (CAL)**, a form of
tomographic volumetric additive manufacturing (VAM). A projector exposes the resin
from hundreds of angles as the vial turns. The accumulated light cures the part
throughout its volume. SpinSlicer computes the frames, previews the cured shape and
plays the frames for the planned exposure.

The app is open source (MIT) and runs on Windows and Linux. Installers and portable
builds are on the [Releases page](https://github.com/redbluecarrot/SpinSlicer/releases).

## Features

See the [release notes](docs/releases/) for what changed in each version.

- **FastCAL engine:** the round vial makes every projection angle optically the
  same, so rays are traced for one angle and the problem splits into small
  per-frequency systems. Refraction (Snell), attenuation (Beer–Lambert), Fresnel
  losses, the projector's pixel profile and cone of rays (throw ratio) and the
  rotation during a frame are all in the model. Typical runs finish in seconds to about
  a minute. See the [benchmarks](docs/validation/resources.md) and the
  [comparison with OSMO, PM, BCLP and classic CAL](docs/validation/engine-comparison.md).
- **Virtual print:** the frames as the projector will really show them (8-bit,
  gamma, contrast, row blur) are turned back into dose; the cured part is shown in
  3D next to the model, with the match (IoU) and the exposure margin.
- **Print plan:** print time and number of turns from the resin's gel dose,
  absorption and the projector's irradiance; exposure calibration print for a new resin.
- **Dose card:** shows which areas in the middle layer would cure. Use the slider
  to adjust the print exposure and see how the predicted shape changes.
- **Projector output:** frames are held in memory and shown at native resolution,
  with one pixel row per layer. The app selects frames by elapsed time, lets you
  adjust brightness and stops the projector after the planned exposure.
- **Background computation:** the engine uses all CPU cores in a low-priority process,
  so you can keep using the app while it computes.
- **English and Russian**, day and night themes.

## Workflow

1. **Printer** — vial diameter and wall, immersion bath, projector resolution,
   throw ratio, gamma and irradiance; resin absorption and gel dose.
2. **Model** — drop an STL on the scene; move, rotate and scale it. Parts that do
   not fit the printable zone are flagged before anything is computed.
3. **Light** — pick a grid size (128 / 256 / 384) and compute the frames. Check the
   predicted cured shape, exposure range and warnings. The mini-game sits below
   the progress indicator during the calculation.
4. **Print** — check the vial alignment pattern on the projector, set the exposure
   on the dose card and press *Show on projector*. The projector stops by itself.

## Installation & Packages

### Pre-built Binary Packages (GitHub Releases)

Download pre-built binaries directly from [Releases](https://github.com/redbluecarrot/SpinSlicer/releases):

- **Windows 10 / 11:**
  - **Installer:** Download and run `SpinSlicer-Setup-0.8.4.exe`
  - **Portable:** Download `SpinSlicer-windows-x64.zip`, extract and run `SpinSlicer.exe`
- **Linux AppImage (universal):**
  ```bash
  chmod +x SpinSlicer-0.8.4-x86_64.AppImage
  ./SpinSlicer-0.8.4-x86_64.AppImage
  ```
- **Arch Linux / Manjaro:**
  ```bash
  sudo pacman -U SpinSlicer-0.8.4-1-x86_64.pkg.tar.zst
  ```
- **Ubuntu / Debian / Mint:**
  ```bash
  sudo apt install ./SpinSlicer-0.8.4-amd64.deb
  ```
- **Fedora / RHEL / openSUSE:**
  ```bash
  sudo dnf install ./SpinSlicer-0.8.4-1.x86_64.rpm
  ```
- **Generic Linux Portable:**
  ```bash
  tar -xzf SpinSlicer-linux-x64.tar.gz
  ./SpinSlicer
  ```

### Development Setup from Source

SpinSlicer supports Python 3.11 and 3.12.

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS/Linux
# source .venv/bin/activate

python -m pip install -r requirements.txt -r requirements-dev.txt
```

Run the application with:

```bash
python SpinSlicer.py
```

## Projection engine

The engine follows the usual stages of Tomo and VAMToolbox:

1. voxelize the part (exact coverage, non-zero winding; open meshes are repaired
   layer by layer), with layers at the projector's row pitch;
2. plan nonnegative projections that put the dose above the gel threshold inside
   the part and below it outside (a band objective with a soft cap), solved by a
   projected L-BFGS with angular smoothing (no frame flicker), coarse-to-fine
   across layers and two-grid across resolution;
3. apply one common gain, encode gray levels for the projector's gamma once, and
   export the frames; then run the virtual print and the print plan.

FastCAL needs a round vial (in air or in an immersion bath) and equally spaced
angles over a full turn. It is pure Python: numpy and SciPy FFTs plus batched
BLAS products, split across all CPU cores; no compiler and no GPU are needed.

The dose model is relative: the absolute print time depends on the resin data
and the projector's irradiance you enter, and on how well they are measured. The
exposure calibration print is the way to pin it down for a new resin.

## Performance

These benchmarks ran on two 2.1 GHz cores without a GPU. The
[resources report](docs/validation/resources.md) describes the setup.

| Quality | Frames | Time | Peak RAM (compute) |
| --- | --- | --- | --- |
| Fast (grid 128) | 360 | ~10 s | 0.5 GB |
| Normal (grid 256) | 360 | ~34 s | 1.1 GB |
| Fine (grid 384) | 360 | ~69 s | 1.7 GB |

The engine adapts to the machine: it uses every core (`SPINSLICER_THREADS` to
limit it) and up to a fifth of the free memory for wider batches
(`SPINSLICER_ENGINE_MB` to set it).

## Output format

Each completed computation creates a unique run directory:

```text
output_frames/
└── run-20261031T120000Z-a1b2c3d4/
    ├── frame_0000.png …          one frame per angle, 8-bit, one row per layer
    ├── print_plan.json           print time, exposure margin, virtual-print metrics
    ├── virtual_print.stl         the part the frames would cure
    ├── virtual_print_slices.png  a few layers: cured / extra / missing
    ├── reconstruction_dose.npy   dose of the middle layer from the saved PNGs
    ├── reconstruction_target.npy
    ├── reconstruction_preview.png
    ├── dose_stats.txt
    ├── slice_meta.json
    └── manifest.json
```

`manifest.json` stores the source identity, parameters, transform matrix,
engine, frame geometry (detector span, pixel pitch, Z pitch) and `complete: true`.
A run is published only after every PNG and the metadata pass validation.

## Printing on a SpinPrinter

In **Settings → Printer**, use **Find on the network** to discover printers via mDNS
(`_spinprinter._tcp`, optional dependency `pip install zeroconf`). Discovery also checks
`spinprinter.local` and the older `spinslicer.local` address. You can enter a hostname or IP
such as `192.168.1.40` manually.

**Connect** reads the projector resolution and irradiance, vial dimensions and centre calibration
from the printer (`GET /api/printer`). SpinSlicer reconnects to the same printer on the next launch.
To save changes to the printer, use **Write to printer** and review the changes before confirming
(`POST /api/printer`, `POST /api/calibration`).

**On the Print page:**

- **Print** packs the `.spin`, uploads it (`PUT /api/files/<name>.spin`) and asks the printer to
  print it (`POST /api/print` with `"confirm": true`). The printer does not start by itself: its
  screen asks "Print?", and a push of the joystick there starts it (the vial has to be in place).
  The Print step shows the current stage, turn count and time remaining. You can stop the job there.
- **To USB stick** writes the `.spin` straight to the root of a USB stick (it finds removable
  drives on Windows, macOS and Linux; asks which one when there are several) and offers to eject
  it. No stick: the usual "Save as".
- **Export and projector** also lets you save the `.spin` to a folder.

The `.spin` is a plain uncompressed ZIP (any archiver opens it) with `spin.json` (frames, fps,
size, the rotation direction `rotation`, `frame0_angle_deg`, the video's `sha256`, revolutions
and print time from the plan including exposure and brightness, resin, projector), `video.mp4`
(one revolution of the vial), `preview.png` (the part, 320×320) and `slicer.json` (the settings to
redo the slice). The format is specified in SpinPrinter, `docs/ecosystem.ru.md`, section 3.

The plain "Save video" export carries the plan too: it is in the MP4 `comment` tag
(`"format": "spinslicer-print"`), so SpinPi knows the revolutions of a bare `.mp4` as well.

## Project layout

| File | Purpose |
| --- | --- |
| `spinslicer/app.py` (started by `SpinSlicer.py`) | Main window: steps, header, log; also starts the compute process. |
| `spinslicer/ui_panels.py` | The settings panel: printer, model, light and print pages. |
| `spinslicer/ui_kit.py`, `spinslicer/theme.py` | Hand-drawn widgets, palettes and the day/night switch. |
| `spinslicer/slicer_tab.py`, `spinslicer/viewport.py`, `spinslicer/sketch_scene.py` | 3D scene: the part plus a live sketch of the printer. |
| `spinslicer/video_tab.py`, `spinslicer/projector_canvas.py` | Print screen, dose card, full-screen projector output, MP4 export. |
| `spinslicer/engine_process.py`, `spinslicer/workers.py` | The compute process and background workers. |
| `spinslicer/spin_format.py`, `spinslicer/printer_link.py`, `spinslicer/printer_controller.py`, `spinslicer/removable.py` | Print files, MP4 metadata, printer discovery and profiles, print confirmation and USB export. |
| `spinslicer/slicing_engine.py`, `spinslicer/voxelizer.py` | Voxelization, planning, frame export. |
| `spinslicer/optics/fastcal.py` | FastCAL engine for round vials. |
| `spinslicer/optics/system_matrix.py`, `spinslicer/optics/ray_tracing.py` | Exact sparse reference matrix that the tests check FastCAL against, and ray tracing. |
| `spinslicer/optics/presharpen.py` | Compensation of the projector's row blur. |
| `spinslicer/virtual_print.py`, `spinslicer/print_plan.py`, `spinslicer/calibration.py` | Virtual print, print time, exposure calibration. |
| `spinslicer/pixel_game.py` | Mini-games shown while frames are computed. |
| `spinslicer/frame_io.py`, `spinslicer/profiles.py`, `spinslicer/validation.py` | Frame storage and manifests, machine/resin profiles, preflight. |
| `spinslicer/i18n.py` | English / Russian strings. |
| `tests/` | Geometry, optics, engine, storage, interface and security tests. |

## Validation and safety

Before computing, SpinSlicer checks mesh finiteness, triangle count, bounds, fit
in the vial, layer count, memory and output budgets. The computation runs in a
separate process and can be cancelled at any time. Output directories are
committed only after all PNG files and metadata pass validation. Local paths are
opened through Qt's desktop API rather than a shell command.

## Development checks

```bash
python -m pytest
python -m ruff check .
python -m mypy
```

GitHub Actions runs the same checks on pushes and pull requests.

## Releases

To publish desktop builds, set the same version in `pyproject.toml` and
`spinslicer/__init__.py`, then create and push the matching tag:

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

The `Build release artifacts` workflow publishes assets to the [GitHub Releases
page](https://github.com/redbluecarrot/SpinSlicer/releases):

- `SpinSlicer-windows-x64.zip` — contains `SpinSlicer.exe` for 64-bit Windows;
- `SpinSlicer-Setup-<version>.exe` — per-user Windows installer with Start Menu
  and optional desktop shortcuts;
- `SpinSlicer.exe` — standalone Windows executable;
- `SpinSlicer-linux-x64.tar.gz` — contains the portable 64-bit Linux executable;
- `SpinSlicer-<version>-amd64.deb` — Debian/Ubuntu package;
- `SpinSlicer-<version>-1.x86_64.rpm` — Fedora/RHEL-compatible package.

On Linux, unpack the archive and run `chmod +x SpinSlicer && ./SpinSlicer`.
Alternatively, install the native package with `sudo apt install ./SpinSlicer-<version>-amd64.deb`
or `sudo dnf install ./SpinSlicer-<version>-1.x86_64.rpm`. Both packages add
`SpinSlicer` to the desktop application menu. Linux builds target x86_64.

## Related CAL / VAM software

SpinSlicer is one of a few open tools for computed axial lithography:

- [VAMToolbox](https://github.com/computed-axial-lithography/VAMToolbox) — a Python
  library for VAM projection optimization (including the OSMO and BCLP methods that
  SpinSlicer's [engine comparison](docs/validation/engine-comparison.md) compares against).
- [OpenCAL](https://opencal-org.readthedocs.io/) — an open-source CAL printer with the
  Tomo print-preparation software.
- [CAL-software-Matlab](https://github.com/computed-axial-lithography/CAL-software-Matlab) —
  the original MATLAB code of the CAL group.

## Scientific references

- [Tomo — Print Preparation Software](https://opencal-org.readthedocs.io/en/stable/software/tomo/)
- [VAMToolbox documentation](https://vamtoolbox.readthedocs.io/en/latest/)
- [VAMToolbox source repository](https://github.com/computed-axial-lithography/VAMToolbox)
- [Automatic Exposure Volumetric Additive Manufacturing](https://doi.org/10.1002/admt.202402168)

The DOI paper describes tomographic VAM and automatic exposure control through
real-time scattered-light feedback. SpinSlicer times the exposure from the planned
dose and stops the projector by itself; camera-based feedback is not implemented yet.

## License and citation

SpinSlicer is released under the [MIT License](LICENSE). If you use it in research,
GitHub's **Cite this repository** button (from [`CITATION.cff`](CITATION.cff)) gives a
ready citation.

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

[What’s new in v0.9.0](docs/releases/v0.9.0.md) · [Earlier releases](docs/releases/)

- **FastCAL engine:** the round vial makes every projection angle optically the
  same, so rays are traced for one angle and the problem splits into small
  per-frequency systems. Refraction (Snell), attenuation (Beer–Lambert), Fresnel
  losses, the projector's pixel profile and cone of rays (throw ratio) and the
  rotation during a frame are all in the model. Typical runs finish in seconds to about
  a minute. See the [benchmarks](docs/validation/resources.md) and the
  [comparison with OSMO, PM, BCLP and classic CAL](docs/validation/engine-comparison.md).
- **Virtual print** predicts the cured volume from 8-bit projections on the solver grid
  before the final resize for the projector. Compare the 3D result with the model
  and check the volume overlap (IoU) and exposure margin.
- **Print plan:** print time and number of turns from the resin's gel dose,
  absorption and the projector's irradiance; exposure calibration print for a new resin.
- **Dose card** uses the middle layer from the resized PNGs. Lower brightness
  extends the exposure and increases the contribution from the projector's black
  level. The estimate can differ slightly due to 8-bit rounding. Press **100 %**
  to restore the planned exposure.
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
  - **Installer:** Download and run `SpinSlicer-Setup-0.9.0.exe`
  - **Portable:** Download `SpinSlicer-windows-x64.zip`, extract and run `SpinSlicer.exe`
- **Linux AppImage (universal):**
  ```bash
  chmod +x SpinSlicer-0.9.0-x86_64.AppImage
  ./SpinSlicer-0.9.0-x86_64.AppImage
  ```
- **Arch Linux / Manjaro:**
  ```bash
  sudo pacman -U SpinSlicer-0.9.0-1-x86_64.pkg.tar.zst
  ```
- **Ubuntu / Debian / Mint:**
  ```bash
  sudo apt install ./SpinSlicer-0.9.0-amd64.deb
  ```
- **Fedora / RHEL / openSUSE:**
  ```bash
  sudo dnf install ./SpinSlicer-0.9.0-1.x86_64.rpm
  ```
- **Generic Linux Portable:**
  ```bash
  tar -xzf SpinSlicer-linux-x64.tar.gz
  ./SpinSlicer
  ```

### Development Setup from Source

Use Python 3.12 for the pinned dependencies.

For an X11 desktop on a minimal Ubuntu 24.04 system, install the Qt and OpenGL runtime libraries.

```bash
sudo apt install libgl1 libegl1 libgl1-mesa-dri libxkbcommon-x11-0 \
  libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 \
  libx11-xcb1 libxcb-randr0 libxcb-shape0 libxcb-shm0 libxcb-sync1 libxcb-xfixes0 libxcb-render0
```

```bash
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
# Linux
# source .venv/bin/activate

python -m pip install -r requirements.txt -r requirements-dev.txt
python -m spinslicer
```

To run from another directory, install the application with `python -m pip install .`
and use `python -m spinslicer`. On Linux, `bash spinslicer.sh --reset` rebuilds
a private runtime under the user cache and leaves the project's `.venv` alone.

### Keyboard shortcuts

| Key | Action |
| --- | --- |
| Ctrl+O | Open an STL |
| Ctrl+Z | Undo a model edit |
| Ctrl+Shift+Z or Ctrl+Y | Redo a model edit |
| Home | Reset the camera on the Model page |
| Ctrl+S | Save a local `.spin`, even when connected to a printer |
| Esc | Stop direct projection |

A part can fit inside the vial and still be hard to illuminate from every angle.
On the **Model** page, look for **Light field**. If the bounding box fits after
centring or rotating, SpinSlicer offers to move the part at its current scale.
Taller orientations take more layers to compute. Press Ctrl+Z to undo the move.

Recompute the light after moving, rotating or scaling the part. You can adjust
playback speed, brightness and projector offset without recalculating the frames.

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
    ├── reconstruction_black.npy  background dose when projector contrast is set
    ├── reconstruction_target.npy
    ├── reconstruction_preview.png
    ├── dose_stats.txt
    ├── slice_meta.json
    └── manifest.json
```

`manifest.json` records the source identity, transform, optical parameters, frame geometry,
a SHA-256 digest for each PNG and the `complete` flag. The player ignores incomplete runs.
Export reads full-resolution PNGs and checks them against the recorded digests. Legacy
folders still open, with no original digest available for comparison.

## Printing on a SpinPrinter

In **Settings → Printer**, choose **Find on the network** or enter a hostname or IP address.
The installed `zeroconf` package provides mDNS discovery for `_spinprinter._tcp`.
SpinSlicer also checks `spinprinter.local` and the older `spinslicer.local`.

**Connect** reads the projector resolution and irradiance, vial dimensions and centre calibration.
SpinSlicer remembers this printer. To save changes on the printer, choose **Write to printer**
and review the changes before confirming.

1. Check the estimated time, turns and exposure margin on **Print**. If the panel suggests
   a speed for your display, you can apply it without recomputing the projections.
2. **Print** uploads the `.spin` and asks SpinPi for a plan via `/api/plan`. A short version
   suffix in the network filename keeps different plans and projections separate.
   A mismatched profile, vial width or excessive motor speed blocks the print request.
   If the printer calibration changed, click **Refresh profile**, check the updated
   settings and recalculate. Refreshing leaves the decision to send the job to you.
3. Review the printer's turn count, speed, time and dose deviation. SpinSlicer asks for a
   decision if the dose is unknown or outside tolerance. Declining leaves the uploaded file
   available in the printer's library.
4. Put the vial in place and confirm on the printer's screen. Use SpinSlicer to cancel a
   pending request or stop a running job.

Without a connection, **Save .spin** opens a file picker. **To USB stick** writes the package
to the drive and offers to eject it. You can pick a folder if no drive is present.

A `.spin` is a ZIP archive. `spin.json` stores the plan, printer and resin settings, video
metadata and video SHA-256. `video.mp4` contains one turn in full-range, lossless H.264.
FFmpeg with libx264 is required. `preview.png` and `slicer.json` help identify the job and
review its settings. Keep the original STL separately.

A standalone MP4 uses full-range H.264 with lossy compression for compatibility.
It carries the plan in the `comment` tag (`spinslicer-print`). If FFmpeg is unavailable,
only standalone MP4 export can fall back to mp4v.

For direct projection, use an extended desktop at the projector's native resolution.
The timer follows the planned duration. SpinSlicer stops if a frame is missed or unreadable.
It cannot measure the physical dose or track motor position in this mode.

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
in the vial, layer count, memory and output budgets. Calculation runs in a separate
process and supports cancellation. Interrupted runs may leave an incomplete folder.
The virtual print is a prediction based on the optical model. Calibrate the actual setup.

## Development checks

```bash
python -m pytest
python -m ruff check .
python -m mypy
python -m spinslicer --self-check build/self-check
```

The self-check uses temporary settings. It slices a small model, checks the dose,
compares each decoded frame to its source and reads back the `.spin`. See
`build/self-check/self-check.json` for results. On X11 the check also renders the 3D scene
and reports `viewport_verified`. On a headless machine, run
`QT_QPA_PLATFORM=xcb xvfb-run -a python -m spinslicer --self-check build/display-check`
to include the 3D window or set `QT_QPA_PLATFORM=offscreen` to skip it.

With a trusted SpinPrinter checkout next to this repository, run
`python -m tools.check_spinprinter ../SpinPrinter` to check the HTTP protocol locally.
The test uses simulated hardware and cancels the print request before confirmation.
The [audit report in Russian](docs/validation/slicer-audit.ru.md) covers measured
results, remaining limitations and checks on physical hardware.

## Releases

Set the same version in `pyproject.toml`, `spinslicer/__init__.py`,
`packaging/SpinSlicer.iss` and `CITATION.cff`. Update the download examples,
project page and `docs/releases/vX.Y.Z.md`. Run **Build release artifacts**
on the release branch with the tag field empty to test the packages. Once CI
and the trial build pass, publish the tested commit with a matching tag.

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

The `Build release artifacts` workflow publishes assets to the [GitHub Releases
page](https://github.com/redbluecarrot/SpinSlicer/releases):

- `SpinSlicer-windows-x64.zip` — contains `SpinSlicer.exe` for 64-bit Windows.
- `SpinSlicer-Setup-<version>.exe` — per-user Windows installer with Start Menu.
  and optional desktop shortcuts;
- `SpinSlicer.exe` — standalone Windows executable.
- `SpinSlicer-linux-x64.tar.gz` — contains the portable 64-bit Linux executable.
- `SpinSlicer-<version>-x86_64.AppImage` — AppImage for 64-bit Linux.
- `SpinSlicer-<version>-1-x86_64.pkg.tar.zst` — Arch Linux package.
- `SpinSlicer-<version>-amd64.deb` — Debian/Ubuntu package.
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

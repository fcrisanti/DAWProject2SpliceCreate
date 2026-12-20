# DAWproject to Splice Create handoff

A Python standard-library tool that reads a `.dawproject` ZIP/XML archive and creates a Splice Create handoff package. It exports MIDI note tracks, copies bundled audio, and directly transfers embedded VST3 instrument and audio-effect preset states into the generated `.splicex` project.

## Requirements

- Python 3.10 or newer (standard library only; no third-party packages required)
- Tkinter for the desktop interface (included with most Python installers)
- A `.dawproject` file with a root-level `project.xml`

## Usage

### Desktop interface

Launch the GUI with:

```powershell
python .\dawproject_gui.py
```

Add one or more `.dawproject` files, choose an export destination and a `.splicex` template saved by Create, then use **Preview selected** to inspect the batch. **Export selected** creates a separate package folder for each song, containing a `.splicex` file, MIDI, bundled audio, and a mapping guide. Installed VST3 instruments and audio effects are carried directly into the project when their installed plugin paths can be identified unambiguously (using Splice Create's `scanned_plugins.json` plugin cache by VST3 class ID, matching devices in the template, or local VST3 bundles). Devices do not need to be pre-loaded in the selected template. Skipped plugins and unsupported devices are reported in the GUI log and manifest. The template is only a read-only starting point; it is never modified. Existing package folders and duplicate song names are rejected rather than overwritten. The GUI defaults to `Documents\Splice Create Exports` and looks for a template at `Documents\Splice Projects\Untitled\Untitled.splicex`; use **Browse…** to select another template.

### Command line

First inspect the project without creating output. Supply `--splicex-template` to preview native-project generation:

```powershell
python .\dawproject_exporter.py "C:\path\to\song.dawproject" --output "C:\path\to\export-package" --splicex-template "C:\path\to\CreateTemplate.splicex" --dry-run
```

When the counts and output location look right, export the package. The destination must not already exist:

```powershell
python .\dawproject_exporter.py "C:\path\to\song.dawproject" --output "C:\path\to\export-package" --splicex-template "C:\path\to\CreateTemplate.splicex"
```

The package contains:

- `<song-name>.splicex`: created using the selected Create project as a template
- `midi\`: one Standard MIDI file per note track, with note timing, pitch, velocity, project tempo, and meter
- `media\`: audio files referenced by clips and bundled inside the DAWproject archive, copied unchanged
- `manifest.json`: source track IDs, track and clip names, beat positions, durations, MIDI counts, and media mapping
- `README.md`: readable track/clip mapping, manual import guidance, warnings, and limitations

Open the generated `.splicex` file in Splice Create. If it is not accepted by your installed Create version, use the MIDI and `media\` assets for manual import, and report the app version/error so the native file layout can be corrected.

## Limitations

Splice Create's `.splicex` format is undocumented and version-specific. The exporter reads raw VST3 `.vstpreset` component (`Comp`) and controller (`Cont`) chunks unchanged (preserving plugin-internal compression such as zlib in Serum and East West Play), encodes them with JUCE's `MemoryBlock::toBase64Encoding()` format, and wraps them in Create's `VC2!` `<VST3PluginState>` envelope without hosting any plugins. Installed VST3 instruments and audio effects are matched by exact 32-character VST3 class ID via Splice Create's `scanned_plugins.json` cache (falling back to template devices and local VST3 bundle metadata/filenames); effect chain order follows the DAWproject device order. VST2 plugins with an installed VST3 counterpart matching their 4-character VST2 `fxID` (via Steinberg `565354<fxID>...` or JUCE `ABCDEF019182FAEB...<fxID>` class IDs) are migrated best-effort to VST3 using either the unwrapped `FBCh`/`FPCh` chunk (for JUCE and native raw-chunk plugins such as Serum and soothe) or Steinberg's 16-byte `VstW` wrapper header (for Steinberg-wrapped VST3 plugins such as Sylenth1 and Valhalla). VST2 plugins without an installed VST3 counterpart, mixer routing, automation, audio warp markers, and other DAW-specific state are not converted. Secondary classes in multi-class VST3 bundles (such as Repro-5 inside `Repro-1(x64).vst3`) are skipped unless `engine_plugin_descriptions.xml` selects that class, because Create 0.5.41 keys external plugins by `<pluginPath>::vst3` without a class ID. MIDI contains notes, not rendered audio. Embedded audio is copied unchanged, and external/missing media is not fetched or rendered. The template and source DAWproject are read-only; outputs are written to the new package folder.

## Tests

Run the standard-library tests with:

```powershell
python -m unittest discover -s tests -v
```

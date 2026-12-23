# DAWproject to Splice Create

**Version 1.0.0**

A local desktop tool for transferring songs from DAWproject files into Splice Create. It can export one or more songs to separate `.splicex` projects, MIDI files, and bundled audio, with a manifest and a human-readable track map.

![DAWproject to Splice Create GUI](screenshot.png)

The `.splicex` format is undocumented and version-specific. Project generation and plugin transfer are best-effort; always check the result in your installed version of Splice Create.

## Features

- Select and batch-export `.dawproject` songs with a graphical interface.
- Preview track, clip, MIDI-note, and bundled-audio counts before exporting.
- Generate a `.splicex` project using the built-in project layout, or optionally use a `.splicex` file saved by Splice Create as a template.
- Export note clips as Standard MIDI files with tempo, meter, MIDI CC, and pitch bend.
- Copy audio assets embedded in the DAWproject archive.
- Transfer track/master volume, pan, and automation lanes (Volume, Pan, Mute, device bypass, and VST3 / migrated VST2→VST3 plugin parameters) directly into `.splicex`.
- Preserve muted tracks, muted clips, muted MIDI notes, and disabled automation lanes — including automatic extraction from a companion Studio One `.song` file when present beside the `.dawproject`.
- Transfer embedded VST3 preset state when the plugin can be identified and the state format is supported.
- Best-effort migration of VST2 state when a matching installed VST3 version is available.
- Write a `manifest.json` and README with track/clip mapping, warnings, and limitations.

## Requirements

- Python 3.10 or newer.
- Tkinter for the desktop interface (normally included with Python installers).
- Splice Create and the relevant plugins installed to open and use generated projects and plugin states.

The exporter itself uses Python's standard library. No package installation is required.

## Getting started

Clone or download this repository, then run the graphical interface:

```powershell
python .\dawproject_gui.py
```

Add one or more `.dawproject` files, choose an export destination, and use **Preview selected** to inspect the batch. Choose **Export selected** to create one output folder per song. Existing output folders are not overwritten. Use **Open folder** to open the chosen destination in your file manager.

## Command line

Preview a song without writing output:

```powershell
python .\dawproject_exporter.py "C:\path\to\song.dawproject" --output "C:\path\to\export-package" --dry-run
```

Export it:

```powershell
python .\dawproject_exporter.py "C:\path\to\song.dawproject" --output "C:\path\to\export-package"
```

Optional arguments:

- `--splicex-template "C:\path\to\CreateTemplate.splicex"` uses an existing Create project as a template. The template is only read; it is not modified.
- `--no-splicex` exports MIDI, bundled audio, the manifest, and the mapping README without generating a `.splicex` project.
- `--studio-one-song "C:\path\to\song.song"` explicitly specifies the companion Studio One `.song` file to extract track, clip, and MIDI-note mute states from (auto-detected beside the `.dawproject` by default).
- `--no-studio-one-song` disables automatic companion `.song` detection.

The output directory must be new. A failed export is reported rather than silently overwriting an existing package.

## Exported package

A typical song package contains:

```text
SongName/
├── SongName.splicex
├── midi/
├── media/
├── manifest.json
└── README.md
```

The exact files depend on the source song. MIDI is created for note tracks. Audio embedded in the DAWproject is copied unchanged; external or missing audio is reported and is not fetched or rendered. The manifest records source tracks, clips, timing, exported media, plugin-transfer results, and warnings.

## Plugin and format limitations

- Splice Create's `.splicex` project format is undocumented and may change between Create versions. A generated project should be opened and checked in Create.
- Plugin-state support depends on the state embedded in the DAWproject, an identifiable installed plugin, and compatibility with Create. A plugin that is absent from an optional template may still be represented using a generic VST3 device entry, but successful loading and preset restoration are not guaranteed.
- Audio effects may require a compatible Create effect-device definition. Some effects may therefore be skipped if a suitable device cannot be constructed.
- VST2 migration is best-effort and requires an identifiable matching installed VST3 counterpart. It is not a general VST2-to-VST3 converter.
- Multi-class VST3 bundles can be ambiguous. Secondary plugin classes may be skipped if Create cannot identify them unambiguously.
- Some plugin states are known not to load in all tested Create/plugin combinations (including East West Play 6.1.9 in Create 0.5.41).
- MIDI contains note, CC, and pitch-bend events, not rendered instrument audio. Mixer routing (buses/sends), audio warp markers, and other DAW-specific state are not converted.
- Studio One exports track and VST parameter automation into `.dawproject` directly, but omits instrument-track mutes, clip mutes, MIDI-note mutes, and disabled automation-lane flags. Keep the original `.song` file in the same folder as the `.dawproject` (or pass `--studio-one-song`) so the exporter can restore them into the `.splicex` project.
- External media is not copied from arbitrary paths; only media bundled in the DAWproject archive is included.

## Tests

Run the test suite with:

```powershell
python -m unittest discover -s tests -v
```

## Privacy and licensing

The exporter processes projects locally and writes output to the destination you choose. Source projects are read-only and are not uploaded by the exporter.

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details. Check the relevant software, plugin, audio, and project licenses before redistributing any generated/exported content.

## Contributing

Contributions are welcome! Please feel free to submit issues or pull requests on GitHub.

## Disclaimer

This tool is not affiliated with or endorsed by Splice or the DAWproject specification maintainers. The `.splicex` format is undocumented and reverse-engineered. Always verify exported projects in Splice Create before use.

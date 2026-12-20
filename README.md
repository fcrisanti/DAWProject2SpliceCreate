# DAWproject to Splice Create handoff

A dependency-free Python tool that reads a `.dawproject` ZIP/XML archive and creates a Splice Create handoff package. It exports MIDI note tracks and copies bundled audio. When given a `.splicex` file saved by Create, it also builds a new project file from that template.

## Requirements

- Python 3.10 or newer
- Tkinter for the desktop interface (included with most Python installers)
- A `.dawproject` file with a root-level `project.xml`

## Usage

### Desktop interface

Launch the GUI with:

```powershell
python .\dawproject_gui.py
```

Add one or more `.dawproject` files, choose an export destination and a `.splicex` template saved by Create, then use **Preview selected** to inspect the batch. **Export selected** creates a separate package folder for each song, containing a `.splicex` file, MIDI, bundled audio, and a mapping guide. The template is only a read-only starting point; it is never modified. Existing package folders and duplicate song names are rejected rather than overwritten. The GUI defaults to `Documents\Splice Create Exports` and looks for a template at `Documents\Splice Projects\Untitled\Untitled.splicex`; use **Browse…** to select another template.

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

Splice Create's `.splicex` format is undocumented and version-specific. The generated project is adapted from the selected template but has not been validated by opening it in Create. MIDI contains notes, not rendered plugin instruments; devices, effects, mixer routing, automation, and other DAW-specific state are not converted. Embedded audio is copied unchanged, and external/missing media is not fetched or rendered. The template and source DAWproject are read-only; outputs are written to the new package folder.

## Tests

Run the focused standard-library tests with:

```powershell
python -m unittest discover -s tests -v
```

# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2024-12-21

### Initial Release

#### Added
- Graphical user interface for batch exporting DAWproject files
- Command-line interface for scripting and automation
- Export DAWproject songs to Splice Create `.splicex` format
- MIDI file export with tempo and meter information
- Bundled audio asset copying from DAWproject archives
- VST3 preset state transfer support
- Best-effort VST2 to VST3 state migration
- Manifest generation with track/clip mapping
- Human-readable README generation for each export
- Project preview before exporting
- Support for custom `.splicex` templates
- Comprehensive test suite
- Cross-platform support (Windows, macOS, Linux)

#### Features
- Batch export multiple projects at once
- Track and clip count preview
- Audio and MIDI statistics
- Warning and limitation reporting
- Read-only source file handling
- Existing output protection (no overwrites)

#### Documentation
- Comprehensive README with usage examples
- Plugin and format limitations documented
- Contributing guidelines
- MIT License

[1.0.0]: https://github.com/YOUR-USERNAME/DAWProject2SpliceCreate/releases/tag/v1.0.0

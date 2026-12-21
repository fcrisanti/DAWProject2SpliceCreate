# Contributing to DAWproject to Splice Create

Thank you for your interest in contributing! This document provides guidelines for contributing to this project.

## How to Contribute

### Reporting Issues

- Check existing issues to avoid duplicates
- Include your Python version and operating system
- Provide sample `.dawproject` files if possible (or describe the structure)
- Include error messages and stack traces
- Describe expected vs. actual behavior

### Submitting Changes

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/your-feature`)
3. Make your changes
4. Run the test suite: `python -m unittest discover -s tests -v`
5. Commit with clear, descriptive messages
6. Push to your fork
7. Submit a pull request

### Code Style

- Follow PEP 8 style guidelines
- Use type hints where appropriate
- Add docstrings to functions and classes
- Keep functions focused and reasonably sized
- Comment complex logic

### Testing

- Add tests for new features
- Update existing tests when changing behavior
- Ensure all tests pass before submitting
- Test on different operating systems if possible

### Documentation

- Update README.md if adding features or changing behavior
- Document new command-line options
- Add inline comments for complex operations
- Update the limitations section if applicable

## Development Setup

```powershell
# Clone your fork
git clone https://github.com/YOUR-USERNAME/DAWProject2SpliceCreate.git
cd DAWProject2SpliceCreate

# Run tests
python -m unittest discover -s tests -v

# Run the GUI
python dawproject_gui.py

# Run the CLI
python dawproject_exporter.py --help
```

## Areas for Contribution

- Additional plugin format support
- Better VST2 to VST3 migration
- Audio effect mapping improvements
- Cross-platform testing and fixes
- Documentation improvements
- Bug fixes and error handling

## Questions?

Feel free to open an issue for questions or discussions about potential contributions.

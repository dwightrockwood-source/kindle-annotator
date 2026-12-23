# Contributing to Kindle Annotator

Thanks for wanting to help make Kindle Annotator better! 🎉

## Reporting bugs or suggesting features

- Open an [issue](https://github.com/dwightrockwood-source/kindle-annotator/issues) and describe what happened.
- Include your macOS version, your Mac model, and steps to reproduce if it's a bug.
- Screenshots help a lot, but please blur or crop out any book text or personal info you'd rather not share.

## Pull requests

1. Fork the repo and create a branch for your change.
2. Run the offline tests:
   ```bash
   cd tests
   python3 test_run.py
   python3 test_notes.py
   python3 test_window_stays.py
   ```
3. Build and try it locally with `./build_kindle_annotator.sh .venv/bin/python`.
4. Keep the existing look and feel, and keep changes focused.
5. Please don't commit API keys, personal settings, logs, or exported highlights and notes from your own books.
6. Open a pull request with a short description of what changed and why.

## Code style

- Python 3 with AppKit/PyObjC and rumps, for macOS with Kindle for Mac.
- Prefer simple, readable code and native macOS controls.

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).

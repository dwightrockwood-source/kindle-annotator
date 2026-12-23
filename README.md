<div align="center">

<img src="assets/icon.png" alt="Kindle Annotator app icon" width="128" height="128">

# Kindle Annotator

**A macOS menu bar + window app that reads your Kindle for Mac pages with Claude and saves smart highlights and notes to a Markdown file.**

[![macOS](https://img.shields.io/badge/macOS-Kindle%20for%20Mac-000000?logo=apple&logoColor=white)](https://www.apple.com/macos/)
[![Python 3](https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![PyObjC](https://img.shields.io/badge/UI-AppKit%20%2B%20rumps-0A84FF)](https://pyobjc.readthedocs.io)
[![Claude](https://img.shields.io/badge/AI-Claude%20Vision-D97757)](https://www.anthropic.com)
[![Apple Vision OCR](https://img.shields.io/badge/OCR-Apple%20Vision-555555?logo=apple&logoColor=white)](#-feature-highlights)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/dwightrockwood-source/kindle-annotator?style=social)](https://github.com/dwightrockwood-source/kindle-annotator/stargazers)

<img src="assets/preview.png" alt="A sample Kindle page with highlights, the Kindle Annotator window mid-run, and the Markdown notes file it writes" width="100%">

</div>

---

## Why Kindle Annotator?

Kindle keeps your highlights, but turning a whole book into clean, organized study notes still means a lot of clicking and copying. Kindle Annotator flips through the book in **Kindle for Mac** for you, lets **Claude** pick the passages a careful reader would highlight, and writes everything into one tidy Markdown file — with optional highlights and notes placed right inside Kindle.

- 📖 **Hands-off reading** — it turns the pages, waits for each page to settle, and reads it
- 🧠 **Smart picks** — you tell it what to look for and how to write notes, in plain words
- 📝 **Clean Markdown** — quotes and notes grouped by session and page, ready for essays and study guides
- 🖍️ **Optional Kindle highlights** — drag-selects quotes in Kindle and adds short notes, with every step checked
- 🔑 **Keychain-safe** — your Anthropic API key is stored in the macOS Keychain, never in a plain file
- 🆓 **Free & open source** — MIT licensed

## ✨ Feature Highlights

| | Feature | What it does |
|---|---|---|
| ✅ | **Ready Check** | One card shows if Kindle is open, Accessibility and Screen Recording are allowed, and your API key is saved — each with a fix button. |
| 📄 | **Reliable Page Turns** | Presses the right arrow, then waits until the page actually changes and stops animating, so it never reads a half-turned page. Missed presses are retried; a page that won't change is reported as "end of book?". |
| 🎯 | **Custom Focus & Style** | Set *what to look for* (e.g. key arguments, definitions, memorable quotes) and *how notes should be written* (e.g. a short 1–2 sentence note). |
| 🔁 | **No Repeats** | Drops duplicate and junk quotes, skips blank, contents, and copyright pages, and tells Claude what was already annotated. |
| 🖍️ | **Highlights + Notes in Kindle** *(experimental)* | Finds each quote with Apple Vision OCR, drag-selects it, highlights it, and writes its short note into Kindle. Every step is verified; if anything looks off it presses Escape and keeps going with the Markdown file. |
| 🛑 | **Easy Stop & Safety Limits** | Click **Stop**, or just move the mouse. It also stops if Kindle loses focus or the page limit is hit, and keeps your Mac awake while it runs. |
| 🧯 | **Clear Error Handling** | One failed Claude call just skips that page; three in a row (or a rejected API key) stops with a clear message. |
| 📂 | **Markdown Output** | Notes are appended to `~/Documents/kindle-annotations.md`, one "Session" heading per run with the book title. |

## 📦 Installation

### Requirements

- A Mac with **Kindle for Mac**
- Python 3 with `py2app`, `rumps`, `anthropic`, `certifi`, and PyObjC
- An **Anthropic API key** (Claude usage is billed by Anthropic to your own key)

### Build from source

```bash
git clone https://github.com/dwightrockwood-source/kindle-annotator.git
cd kindle-annotator
python3 -m venv .venv && source .venv/bin/activate
pip install py2app rumps anthropic certifi pyobjc-framework-Cocoa pyobjc-framework-Quartz pyobjc-framework-Vision
./build_kindle_annotator.sh .venv/bin/python
```

The app is built into `/tmp/kindle-annotator-build/<time>/dist/Kindle Annotator.app`. Copy it to `~/Applications`. The build signs it with a fixed designated requirement so macOS keeps your Accessibility and Screen Recording permissions across rebuilds.

## 🚀 Usage

1. Open your book in Kindle to the page where you want to start.
2. Open **Kindle Annotator**, paste your Anthropic API key once, and check that the **Ready check** is all green.
3. Click **Start annotating**.
4. Click **Stop** anytime, or just move the mouse.

Settings live in the window (saved automatically) or the menu bar menu, and are stored in `~/.kindle_annotator.json`. The log is at `~/Library/Logs/KindleAnnotator.log`.

### Sample output

See [`examples/sample-annotations.md`](examples/sample-annotations.md) for a made-up example of the Markdown file:

```markdown
### Session 2026-12-23 16:10 — The Lantern Keeper's Map

## Page 12 of this session (The Light on the Cliff)

> A map is only useful to someone willing to be lost for a while.

- Advice that sounds like a riddle, but it fits Mara's whole journey.
```

## 🛡️ Permissions & Privacy

- **Accessibility** — lets the app press the page-turn key and select text in Kindle.
- **Screen Recording** — lets the app read the Kindle page on screen.
- **Automation** — lets the app bring Kindle to the front.
- **Your API key** stays in the macOS Keychain. Page screenshots are sent to Anthropic's Claude API using your key so Claude can read them; nothing else is uploaded, and there is no analytics or tracking.

## 🧪 Tests

Offline tests use a simulated Kindle, so they never touch a real mouse, keyboard, or screen:

```bash
cd tests
python3 test_run.py
python3 test_notes.py
python3 test_window_stays.py
```

Debug helpers: `"Kindle Annotator.app/Contents/MacOS/Kindle Annotator" --selftest` or `--snapshot out.png [idle|running|error|nokey]`.

## 🗂️ Project Layout

```
kindle-annotator/
├── kindle_annotator.py        The whole app: UI, page turning, Claude, Kindle highlights
├── setup.py                   py2app build config
├── build_kindle_annotator.sh  Build + sign without losing macOS permissions
├── assets/                    App icon, menu bar icon, README images
├── examples/                  Sample Markdown output (made-up book)
└── tests/                     Offline tests with a simulated Kindle
```

## 🤝 Contributing

Bug reports, ideas, and pull requests are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md). If Kindle Annotator is useful to you, a ⭐ helps other people find it.

Kindle Annotator is an independent project and is not affiliated with Amazon or Anthropic.

## 📄 License

[MIT](LICENSE) © 2026 Dwight Rockwood

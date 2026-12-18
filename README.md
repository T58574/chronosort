# ChronoSort

Plan-first photo and video organizer with an interactive terminal UI (Textual), hardware-accelerated FFmpeg compression, and atomic rollback. Point it at a folder, review the generated move/compression plan, and apply changes safely without deleting originals.

![ChronoSort TUI review screen](docs/review.svg)

## Features

- **Plan-First Execution**: Scans media, builds a deterministic action plan, displays it in a TUI table, and executes only after explicit confirmation.
- **Metadata-Driven Timestamps**: Reads EXIF `DateTimeOriginal`, video creation tags, filename timestamps, and Google Takeout JSON sidecars before falling back to file mtime.
- **Smart Classification**: Separates photos, videos, screenshots, duplicates, and system clutter (such as `Thumbs.db`).
- **Media Compression**: Optional H.265/H.264 video transcoding (with AMF/NVENC hardware encoding support and parallel queue) and unified photo conversion (AVIF/HEIC/WebP/JPEG), keeping originals when compression yields no size reduction.
- **Verification & Rollback**: Single state directory with post-run verification, crash recovery, and full undo support.

## Requirements

- Python `3.10+`
- Optional: `ffmpeg` in `PATH` for video compression and format conversion

## Quick Start

```bash
git clone https://github.com/T58574/chronosort.git
cd chronosort

python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m mediasort
```

On Windows you can also run `setup.cmd` followed by `run.cmd`.

## Testing

```bash
pytest
```

## License

MIT. See [LICENSE](LICENSE).

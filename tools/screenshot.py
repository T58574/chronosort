"""Снять SVG-скриншоты TUI для README.

    python tools/screenshot.py demo-media docs
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from textual.widgets import Button, Input, Switch

from mediasort.tui.app import MediaSorterApp


async def capture(source: Path, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    app = MediaSorterApp(start_path=str(source))
    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()
        screen = app.screen
        screen.query_one("#source", Input).value = str(source)
        screen.query_one("#dest", Input).value = str(source / "_Sorted")
        screen.query_one("#compress-video", Switch).value = True
        screen.query_one("#convert-photo", Switch).value = True
        await pilot.pause()

        setup = output_dir / "setup.svg"
        setup.write_text(app.export_screenshot(), encoding="utf-8")
        print(f"скриншот: {setup}")

        screen.query_one("#scan", Button).press()
        for _ in range(300):
            await pilot.pause(0.1)
            if type(app.screen).__name__ == "ReviewScreen":
                break
        await pilot.pause(0.4)

        review = output_dir / "review.svg"
        review.write_text(app.export_screenshot(), encoding="utf-8")
        print(f"скриншот: {review}")


def main() -> None:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "demo-media")
    output_dir = Path(sys.argv[2] if len(sys.argv) > 2 else "docs")
    asyncio.run(capture(source, output_dir))


if __name__ == "__main__":
    main()

"""Снять SVG-скриншот TUI для README.

    python tools/screenshot.py demo-media docs/review.svg
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from textual.widgets import Button, Input

from mediasort.tui.app import MediaSorterApp


async def capture(source: Path, output: Path) -> None:
    app = MediaSorterApp(start_path=str(source))
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.pause()
        screen = app.screen
        screen.query_one("#source", Input).value = str(source)
        screen.query_one("#dest", Input).value = str(source / "_Sorted")
        screen.query_one("#scan", Button).press()

        for _ in range(200):
            await pilot.pause(0.1)
            if type(app.screen).__name__ == "ReviewScreen":
                break
        await pilot.pause(0.4)

        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(app.export_screenshot(), encoding="utf-8")
        print(f"скриншот: {output}")


def main() -> None:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "demo-media")
    output = Path(sys.argv[2] if len(sys.argv) > 2 else "docs/review.svg")
    asyncio.run(capture(source, output))


if __name__ == "__main__":
    main()

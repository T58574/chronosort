"""Дымовой тест TUI: приложение поднимается, сканирует и показывает план."""

import asyncio

from PIL import Image
from textual.widgets import Button, DataTable, Input, Select, Switch

from mediasort.tui.app import MediaSorterApp


def make_photo(path):
    image = Image.new("RGB", (64, 48), (10, 20, 30))
    exif = image.getexif()
    exif[36867] = "2023:08:15 12:34:56"
    image.save(path, exif=exif)


def test_tui_boots_and_builds_plan(tmp_path):
    make_photo(tmp_path / "IMG_1.jpg")

    async def scenario():
        app = MediaSorterApp(start_path=str(tmp_path))
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()

            screen = app.screen
            assert screen.query_one("#compress-video", Switch) is not None
            assert screen.query_one("#convert-photo", Switch) is not None

            # Пресет «только сжать»: перенос выключается, папка меняется на _Compressed
            screen.query_one("#source", Input).value = str(tmp_path)
            screen.query_one("#preset", Select).value = "compress"
            await pilot.pause()
            assert screen.query_one("#mode", Switch).disabled is True
            assert "_Compressed" in screen.query_one("#dest", Input).value

            screen.query_one("#preset", Select).value = "sort"
            await pilot.pause()
            assert screen.query_one("#mode", Switch).disabled is False

            screen.query_one("#codec", Button).press()
            await pilot.pause()
            assert type(app.screen).__name__ == "CompressionScreen"
            await pilot.press("escape")
            await pilot.pause()
            assert type(app.screen).__name__ == "SetupScreen"

            screen.query_one("#source", Input).value = str(tmp_path)
            screen.query_one("#dest", Input).value = str(tmp_path / "_Sorted")
            screen.query_one("#scan", Button).press()

            for _ in range(100):
                await pilot.pause(0.1)
                if type(app.screen).__name__ == "ReviewScreen":
                    break

            assert type(app.screen).__name__ == "ReviewScreen", (
                f"остались на экране {type(app.screen).__name__}"
            )
            table = app.screen.query_one("#table", DataTable)
            assert table.row_count == 1

            await pilot.press("s")
            await pilot.pause()
            assert app.screen.sort_key == "size"

            await pilot.press("a")
            await pilot.pause()
            assert type(app.screen).__name__ == "ConfirmApply"

            await pilot.press("escape")
            await pilot.pause()
            assert type(app.screen).__name__ == "ReviewScreen"

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


def test_compression_dialog_sets_retry_steps(tmp_path):
    """В диалоге кодека можно задать число попыток подбора."""

    async def scenario():
        app = MediaSorterApp(start_path=str(tmp_path))
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()

            app.screen.query_one("#codec", Button).press()
            await pilot.pause()
            dialog = app.screen
            assert type(dialog).__name__ == "CompressionScreen"

            dialog.query_one("#retry", Input).value = "2"
            dialog.query_one("#ok", Button).press()
            await pilot.pause()

            assert app.settings.retry_steps == 2

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


def test_double_ctrl_c_quits(tmp_path):
    """Первый Ctrl+C предупреждает, второй — выходит."""
    app = MediaSorterApp(start_path=str(tmp_path))

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app._exit is False

            await pilot.press("ctrl+c")
            await pilot.pause(0.2)
            assert app._exit is True

    asyncio.run(asyncio.wait_for(scenario(), timeout=20))

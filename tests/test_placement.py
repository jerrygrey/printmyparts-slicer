import io
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import app


FIXTURES_DIR = Path(__file__).parent / "fixtures"
OBJECTS_MARKER = "; objects_info = "
# Written out instead of read from app.py, so that changing a preset there fails the test.
EXPECTED_SETTINGS = (
    "; printer_settings_id = Original Prusa MK4 0.4 nozzle",
    "; print_settings_id = 0.15mm SPEED @MK4 0.4",
    '; filament_settings_id = "Prusament PLA @PG"',
    "; layer_height = 0.15",
    "; fill_density = 15%",
)


def zip_fixture(directory: str) -> bytes:
    root = FIXTURES_DIR / directory
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in root.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(root))
    return buffer.getvalue()


def object_centers(gcode: str) -> list[list[float]]:
    centers = []
    for line in gcode.splitlines():
        if not line.startswith(OBJECTS_MARKER):
            continue
        objects = json.loads(line.removeprefix(OBJECTS_MARKER))["objects"]
        for sliced_object in objects:
            x_values = [point[0] for point in sliced_object["polygon"]]
            y_values = [point[1] for point in sliced_object["polygon"]]
            center_x = (min(x_values) + max(x_values)) / 2
            center_y = (min(y_values) + max(y_values)) / 2
            centers.append([center_x, center_y])
    return sorted(centers)


@unittest.skipUnless(shutil.which(app.SLICER_COMMAND), "PrusaSlicer is not installed")
class PlacementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        app.WORK_DIR = Path(self.temp_dir.name)
        self.client = TestClient(TestServer(app.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.temp_dir.cleanup()

    async def slice_file(self, filename: str, contents: bytes) -> str:
        data = FormData()
        data.add_field("file", contents, filename=filename)
        response = await self.client.post("/v1/slice", data=data)
        body = await response.text()
        self.assertEqual(response.status, 200, body[:500])
        return body

    async def test_stl_is_centered_on_the_bed(self) -> None:
        contents = (FIXTURES_DIR / "cube.stl").read_bytes()
        gcode = await self.slice_file("model.stl", contents)
        self.assertEqual(object_centers(gcode), [[125, 105]])

    async def test_3mf_is_centered_on_the_bed_and_keeps_its_layout(self) -> None:
        gcode = await self.slice_file("model.3mf", zip_fixture("origin_centered_3mf"))
        self.assertEqual(object_centers(gcode), [[105, 105], [145, 105]])

    async def test_gcode_uses_the_expected_presets(self) -> None:
        contents = (FIXTURES_DIR / "cube.stl").read_bytes()
        gcode = await self.slice_file("model.stl", contents)
        gcode_lines = gcode.splitlines()
        missing_settings = []
        for setting in EXPECTED_SETTINGS:
            if setting not in gcode_lines:
                missing_settings.append(setting)
        self.assertEqual(missing_settings, [])


if __name__ == "__main__":
    unittest.main()

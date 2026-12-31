# pylint: disable=duplicate-code
import shutil
import tempfile
import unittest
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import app


UNPRINTABLE_DIR = Path(__file__).parent / "fixtures" / "unprintable"
EXPECTED_ERRORS = {
    "thin_plate.stl": "No layers were detected.",
    "thin_pillar.stl": "The print is empty.",
    "tip_down.stl": "There is an object with no extrusions in the first layer.",
}


@unittest.skipUnless(shutil.which(app.SLICER_COMMAND), "PrusaSlicer is not installed")
class UnprintableModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        app.WORK_DIR = Path(self.temp_dir.name)
        self.client = TestClient(TestServer(app.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.temp_dir.cleanup()

    async def test_reports_unprintable_models_as_unprocessable(self) -> None:
        for filename, expected_error in EXPECTED_ERRORS.items():
            with self.subTest(filename):
                data = FormData()
                data.add_field("file", (UNPRINTABLE_DIR / filename).read_bytes(), filename=filename)
                response = await self.client.post("/v1/slice", data=data)
                self.assertEqual(response.status, 422)
                self.assertIn(expected_error, (await response.json())["error"])


if __name__ == "__main__":
    unittest.main()

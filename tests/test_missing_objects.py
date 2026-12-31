import io
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import app


FIXTURES_DIR = Path(__file__).parent / "fixtures"
MODEL_FILE = "3D/3dmodel.model"
OVERSIZED_LAYOUT = FIXTURES_DIR / "oversized_layout_3mf"


def layout_3mf(model: str) -> FormData:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.write(OVERSIZED_LAYOUT / "_rels" / ".rels", "_rels/.rels")
        archive.writestr(MODEL_FILE, model)
    data = FormData()
    data.add_field("file", buffer.getvalue(), filename="model.3mf")
    return data


@unittest.skipUnless(shutil.which(app.SLICER_COMMAND), "PrusaSlicer is not installed")
class MissingObjectsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        app.WORK_DIR = Path(self.temp_dir.name)
        self.model = (OVERSIZED_LAYOUT / MODEL_FILE).read_text()
        self.client = TestClient(TestServer(app.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.temp_dir.cleanup()

    async def test_rejects_layout_with_an_object_off_the_bed(self) -> None:
        response = await self.client.post("/v1/slice", data=layout_3mf(self.model))
        self.assertEqual(response.status, 422)
        error = (await response.json())["error"]
        self.assertRegex(error, "^Only [12] of 3 objects fit on the print bed.$")

    async def test_accepts_assembly_that_fits(self) -> None:
        model = self.model.replace(" 380 100 0", " 180 100 0")
        response = await self.client.post("/v1/slice", data=layout_3mf(model))
        self.assertEqual(response.status, 200)

    async def test_rejects_overlapping_objects(self) -> None:
        model = self.model.replace(" 380 100 0", " 105 100 0")
        response = await self.client.post("/v1/slice", data=layout_3mf(model))
        self.assertEqual(response.status, 422)
        self.assertIn("Objects overlap", (await response.json())["error"])

    async def test_rejects_circular_components(self) -> None:
        model = self.model.replace('<component objectid="1"/>', '<component objectid="2"/>')
        response = await self.client.post("/v1/slice", data=layout_3mf(model))
        self.assertEqual(response.status, 400)
        self.assertIn("nested too deeply", (await response.json())["error"])


if __name__ == "__main__":
    unittest.main()

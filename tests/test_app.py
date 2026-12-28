import asyncio
import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import app


def upload_data(filename: str, contents: bytes, content_type: str = "application/octet-stream") -> FormData:
    data = FormData()
    data.add_field("file", contents, filename=filename, content_type=content_type)
    return data


def threemf_data(files: dict[str, str | bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
    return buffer.getvalue()


class FakeProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode

    def send_signal(self, _: int) -> None:
        pass

    def kill(self) -> None:
        pass


class TimeoutProcess(FakeProcess):
    def __init__(self) -> None:
        super().__init__()
        self.wait_count = 0
        self.killed = False

    async def wait(self) -> int:
        self.wait_count += 1
        if self.wait_count <= 2:
            await asyncio.Event().wait()
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class SlicerApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        app.WORK_DIR = Path(self.temp_dir.name)
        self.original_profile_dir = app.PROFILE_BUNDLE_DIR
        app.PROFILE_BUNDLE_DIR = Path(self.temp_dir.name) / "profiles"
        app.PROFILE_BUNDLE_DIR.mkdir()
        (app.PROFILE_BUNDLE_DIR / "PrusaResearch.ini").write_text("profiles\n")
        (app.PROFILE_BUNDLE_DIR / "PrusaResearch.idx").write_text("index\n")
        self.client = TestClient(TestServer(app.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        app.PROFILE_BUNDLE_DIR = self.original_profile_dir
        self.temp_dir.cleanup()

    async def test_healthz(self) -> None:
        response = await self.client.get("/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"status": "ok"})

    async def test_requires_multipart_request(self) -> None:
        response = await self.client.post("/v1/slice", data=b"not multipart")
        self.assertEqual(response.status, 415)
        self.assertEqual((await response.json())["error"], "Content-Type must be multipart/form-data.")

    async def test_rejects_unsupported_extension(self) -> None:
        response = await self.client.post(
            "/v1/slice",
            data=upload_data("model.obj", b"model"),
        )
        self.assertEqual(response.status, 415)

    async def test_rejects_malformed_multipart_parts(self) -> None:
        file_part = b'--B\r\nContent-Disposition: form-data; name="file"; filename="model.stl"\r\n\r\nsolid\r\n'
        bodies = {
            "invalid header": b"--B\r\ninvalid header\r\n\r\nsolid\r\n--B--\r\n",
            "invalid header in second part": file_part + b"--B\r\ninvalid header\r\n\r\nx\r\n--B--\r\n",
            "overlong header": b"--B\r\nX-Long: " + b"a" * 20000 + b"\r\n\r\nsolid\r\n--B--\r\n",
            "nested multipart": (
                b"--B\r\nContent-Type: multipart/mixed; boundary=C\r\n\r\n"
                b"--C\r\n\r\nsolid\r\n--C--\r\n--B--\r\n"
            ),
        }
        for name, body in bodies.items():
            with self.subTest(name):
                response = await self.client.post(
                    "/v1/slice",
                    data=body,
                    headers={"Content-Type": "multipart/form-data; boundary=B"},
                )
                self.assertEqual(response.status, 400)
                self.assertIn("error", await response.json())

    async def test_rejects_additional_multipart_fields(self) -> None:
        data = upload_data("model.stl", b"solid model\nendsolid model\n")
        data.add_field("settings", "infill=100%")
        response = await self.client.post("/v1/slice", data=data)
        self.assertEqual(response.status, 400)
        self.assertIn("exactly one", (await response.json())["error"])

    async def test_success_uses_fixed_profiles_and_returns_gcode(self) -> None:
        captured_command: list[str] = []
        captured_environment: dict[str, str] = {}
        copied_profiles: set[str] = set()
        copied_app_config: str = ""

        async def fake_exec(*command: str, **kwargs: object) -> FakeProcess:
            nonlocal copied_app_config
            captured_command.extend(command)
            captured_environment.update(kwargs["env"])
            config_dir = Path(command[command.index("--datadir") + 1])
            copied_profiles.update(path.name for path in (config_dir / "vendor").iterdir())
            copied_app_config = (config_dir / "PrusaSlicer.ini").read_text()
            output_index = command.index("--output") + 1
            Path(command[output_index]).write_bytes(b"; test gcode\nG28\n")
            return FakeProcess()

        with (
            patch.object(app.asyncio, "create_subprocess_exec", side_effect=fake_exec),
            patch.dict(os.environ, {"DATABASE_URL": "must-not-reach-slicer"}),
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", b"solid model\nendsolid model\n", "model/stl"),
            )

        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "application/octet-stream")
        self.assertEqual(await response.read(), b"; test gcode\nG28\n")
        self.assertEqual(captured_command[0], app.SLICER_COMMAND)
        self.assertEqual(
            captured_command[
                captured_command.index("--printer-profile") + 1
            ],
            app.PRINTER_PROFILE,
        )
        self.assertEqual(captured_command[captured_command.index("--print-profile") + 1], app.PRINT_PROFILE)
        self.assertEqual(
            captured_command[captured_command.index("--material-profile") + 1],
            app.MATERIAL_PROFILE,
        )
        self.assertIn("--export-gcode", captured_command)
        self.assertIn("--threads", captured_command)
        self.assertIn("--binary-gcode=0", captured_command)
        self.assertNotIn("DATABASE_URL", captured_environment)
        self.assertEqual(captured_environment["LANG"], "C.UTF-8")
        self.assertEqual(copied_profiles, {"PrusaResearch.ini", "PrusaResearch.idx"})
        self.assertEqual(copied_app_config, app.APP_CONFIG_TEMPLATE.read_text())

    async def test_rejects_oversized_file(self) -> None:
        with patch.object(app, "MAX_UPLOAD_BYTES", 4), patch.object(app, "MAX_REQUEST_BYTES", 1024):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", b"12345", "model/stl"),
            )
        self.assertEqual(response.status, 413)

    async def test_stalled_upload_times_out_and_frees_the_slicer(self) -> None:
        part_header = b'--B\r\nContent-Disposition: form-data; name="file"; filename="model.stl"\r\n\r\n'
        for sent in (b"", part_header + b"solid"):
            with self.subTest(sent=sent), patch.object(app, "UPLOAD_TIMEOUT_SECONDS", 0.1):
                reader, writer = await asyncio.open_connection(self.client.host, self.client.port)
                writer.write(
                    b"POST /v1/slice HTTP/1.1\r\nHost: slicer\r\nContent-Length: 1000\r\n"
                    b"Content-Type: multipart/form-data; boundary=B\r\n\r\n" + sent
                )
                status_line = await asyncio.wait_for(reader.readline(), timeout=5)
                self.assertIn(b" 408 ", status_line)

                response = await self.client.post("/v1/slice", data=upload_data("model.obj", b"model"))
                self.assertEqual(response.status, 415)
                writer.close()
                await writer.wait_closed()

    async def test_3mf_reaches_slicer_with_geometry_only(self) -> None:
        injection = "x&#10;M104 S299&#10;"
        model = (
            '<?xml version="1.0" encoding="{encoding}"?><model unit="millimeter">'
            '<metadata name="slic3rpe:Version3mf">1</metadata><metadata name="Title">M104 S299</metadata>'
            f'<resources><object id="1" type="model" name="{injection}"><mesh>'
            '<vertices><vertex x="0" y="1" z="2"/></vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2" slic3rpe:fuzzy_skin="4" paint_color="4"/></triangles>'
            '</mesh></object></resources><build><item objectid="1" transform="1 0 0"/></build></model>'
        )
        volumes = (
            f'<config><object id="1"><metadata type="object" key="name" value="{injection}"/>'
            '<metadata type="object" key="fill_density" value="100%"/>'
            '<volume firstid="0" lastid="1"><metadata type="volume" key="volume_type" value="NegativeVolume"/>'
            '<metadata type="volume" key="perimeters" value="7"/><slic3rpe:text text="M104 S299"/>'
            '</volume></object></config>'
        )
        settings_files = {
            "Metadata/Slic3r_PE.config": "; fill_density = 100%",
            "Metadata/Prusa_Slicer_layer_config_ranges.xml": "<objects/>",
            "metadata\\PRUSA_slicer_custom_gcode_per_print_z.xml": "<code extra='M104 S299'/>",
        }
        expected = {
            "_rels/.rels": b"<Relationships></Relationships>",
            "3D/3dmodel.model": (
                b'<model unit="millimeter"><metadata name="slic3rpe:Version3mf">1</metadata>'
                b'<resources><object id="1" type="model"><mesh>'
                b'<vertices><vertex x="0" y="1" z="2"></vertex></vertices>'
                b'<triangles><triangle v1="0" v2="1" v3="2"></triangle></triangles>'
                b'</mesh></object></resources><build><item objectid="1" transform="1 0 0"></item></build></model>'
            ),
            "Metadata/Slic3r_PE_model.config": (
                b'<config><object id="1"><volume firstid="0" lastid="1">'
                b'<metadata type="volume" key="volume_type" value="NegativeVolume"></metadata>'
                b'</volume></object></config>'
            ),
        }
        sliced_files: dict[str, bytes] = {}

        async def fake_exec(*command: str, **_: object) -> FakeProcess:
            with zipfile.ZipFile(command[-1]) as archive:
                sliced_files.update({name: archive.read(name) for name in archive.namelist()})
            Path(command[command.index("--output") + 1]).write_bytes(b"G28\n")
            return FakeProcess()

        for encoding in ("utf-8", "utf-16"):
            with self.subTest(encoding):
                sliced_files.clear()
                contents = threemf_data({
                    "_rels/.rels": "<Relationships/>",
                    "3D/3dmodel.model": model.replace("{encoding}", encoding).encode(encoding),
                    "Metadata/Slic3r_PE_model.config": volumes,
                    **settings_files,
                })
                with patch.object(app.asyncio, "create_subprocess_exec", side_effect=fake_exec):
                    response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 200)
                self.assertEqual(sliced_files, expected)

    async def test_rejects_invalid_3mf(self) -> None:
        uploads = {
            "not a zip": b"not actually a 3mf",
            "invalid xml": threemf_data({"3D/3dmodel.model": "<model>"}),
            "unknown encoding": threemf_data({"3D/3dmodel.model": '<?xml version="1.0" encoding="nope"?><model/>'}),
            "duplicate file": threemf_data({"3D/3dmodel.model": "<model/>", "3D\\3dmodel.model": "<model/>"}),
            "unsupported compression": threemf_data({"3D/3dmodel.model": "<model/>"}, zipfile.ZIP_LZMA),
            "too large": threemf_data({"3D/3dmodel.model": "<model>" + " " * 1000 + "</model>"}),
        }
        for name, contents in uploads.items():
            with self.subTest(name), patch.object(app, "MAX_UNPACKED_3MF_BYTES", 1000):
                response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 400)
                self.assertIn("Invalid 3MF file", (await response.json())["error"])

    async def test_maps_slicer_failure_to_bad_gateway(self) -> None:
        async def failing_exec(*_: str, **__: object) -> FakeProcess:
            return FakeProcess(returncode=1)

        with patch.object(app.asyncio, "create_subprocess_exec", side_effect=failing_exec):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", b"not actually an stl"),
            )
        self.assertEqual(response.status, 502)
        self.assertIn("PrusaSlicer failed", (await response.json())["error"])

    async def test_returns_gateway_error_when_output_is_missing(self) -> None:
        async def no_output_exec(*_: str, **__: object) -> FakeProcess:
            return FakeProcess()

        with patch.object(app.asyncio, "create_subprocess_exec", side_effect=no_output_exec):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", b"solid model\nendsolid model\n", "model/stl"),
            )
        self.assertEqual(response.status, 502)
        self.assertEqual(
            (await response.json())["error"],
            "PrusaSlicer completed without producing G-code.",
        )

    async def test_reports_slicer_message_when_output_is_missing(self) -> None:
        async def outside_volume_exec(*_: str, **kwargs: object) -> FakeProcess:
            kwargs["stderr"].write(b"All objects are outside of the print volume.\n")
            kwargs["stderr"].flush()
            return FakeProcess()

        with patch.object(app.asyncio, "create_subprocess_exec", side_effect=outside_volume_exec):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", b"solid model\nendsolid model\n", "model/stl"),
            )
        self.assertEqual(response.status, 502)
        self.assertEqual(
            (await response.json())["error"],
            "PrusaSlicer failed: All objects are outside of the print volume.",
        )

    async def test_terminates_timed_out_slice(self) -> None:
        process = TimeoutProcess()

        async def hanging_exec(*_: str, **__: object) -> TimeoutProcess:
            return process

        with (
            patch.object(app.asyncio, "create_subprocess_exec", side_effect=hanging_exec),
            patch.object(app, "SLICE_TIMEOUT_SECONDS", 0.01),
            patch.object(app, "TERMINATION_GRACE_SECONDS", 0.01),
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", b"solid model\nendsolid model\n", "model/stl"),
            )

        self.assertEqual(response.status, 504)
        self.assertTrue(process.killed)


if __name__ == "__main__":
    unittest.main()

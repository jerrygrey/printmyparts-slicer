import asyncio
import io
import logging
import os
import shutil
import signal
import struct
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from typing import IO
from unittest.mock import patch

from aiohttp import ClientResponse, FormData, web
from aiohttp.test_utils import TestClient, TestServer

import app


FIXTURES_DIR = Path(__file__).parent / "fixtures"
THREEMF_MODEL_FILE = "3D/3dmodel.model"
CENTRAL_ENTRY_SIGNATURE = b"PK\x01\x02"
CENTRAL_ENTRY_HEADER_OFFSET_POSITION = 42
END_RECORD_SIZE = 22
END_RECORD_DIRECTORY_OFFSET_POSITION = 16
ZIP64_EXTRA_FIELD_ID = 1
ZIP64_OFFSET_MARKER = 0xFFFFFFFF
GCODE = b'G28\n; objects_info = {"objects":[{"name":"model"}]}\n'


def upload_data(filename: str, contents: bytes, content_type: str = "application/octet-stream") -> FormData:
    data = FormData()
    data.add_field("file", contents, filename=filename, content_type=content_type)
    return data


def read_fixtures(directory: str) -> dict[str, bytes]:
    root = FIXTURES_DIR / directory
    files: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if path.is_file():
            name = path.relative_to(root).as_posix()
            files[name] = path.read_bytes()
    return files


def threemf_data(files: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
    return buffer.getvalue()


def threemf_with_negative_file_offset() -> bytes:
    contents = bytearray(threemf_data(read_fixtures("settings_3mf")))
    # zipfile shifts every file offset back by the amount the directory offset is too large.
    position = len(contents) - END_RECORD_SIZE + END_RECORD_DIRECTORY_OFFSET_POSITION
    directory_offset = struct.unpack_from("<I", contents, position)[0]
    struct.pack_into("<I", contents, position, directory_offset + 100_000)
    return bytes(contents)


def threemf_with_huge_file_offset() -> bytes:
    entry = zipfile.ZipInfo(THREEMF_MODEL_FILE)
    huge_offset = 2**63 - 1
    entry.extra = struct.pack("<HHQ", ZIP64_EXTRA_FIELD_ID, 8, huge_offset)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(entry, read_fixtures("settings_3mf")[THREEMF_MODEL_FILE])
    contents = bytearray(buffer.getvalue())
    # The marker makes zipfile read the offset from the extra field instead.
    position = contents.index(CENTRAL_ENTRY_SIGNATURE) + CENTRAL_ENTRY_HEADER_OFFSET_POSITION
    struct.pack_into("<I", contents, position, ZIP64_OFFSET_MARKER)
    return bytes(contents)


class FakeProcess:
    def __init__(self, returncode: int | None = 0) -> None:
        self.returncode = returncode

    async def wait(self) -> int | None:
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

    async def wait(self) -> int | None:
        self.wait_count += 1
        if self.wait_count <= 2:
            await asyncio.Event().wait()
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class RunningProcess(FakeProcess):
    def __init__(self) -> None:
        super().__init__(returncode=None)
        self.started = asyncio.Event()
        self.exited = asyncio.Event()

    async def wait(self) -> int | None:
        await self.exited.wait()
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9
        self.exited.set()


class SlicerApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        app.WORK_DIR = Path(self.temp_dir.name)
        self.original_profile_dir = app.PROFILE_BUNDLE_DIR
        app.PROFILE_BUNDLE_DIR = Path(self.temp_dir.name) / "profiles"
        app.PROFILE_BUNDLE_DIR.mkdir()
        (app.PROFILE_BUNDLE_DIR / "PrusaResearch.ini").write_text("profiles\n")
        (app.PROFILE_BUNDLE_DIR / "PrusaResearch.idx").write_text("index\n")
        self.cube_stl = (Path(__file__).parent / "fixtures" / "cube.stl").read_bytes()
        self.client = TestClient(TestServer(app.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        app.PROFILE_BUNDLE_DIR = self.original_profile_dir
        self.temp_dir.cleanup()

    async def slice_with_output(self, gcode: bytes) -> ClientResponse:
        async def fake_exec(*command: str, **_: object) -> FakeProcess:
            output_index = command.index("--output") + 1
            Path(command[output_index]).write_bytes(gcode)
            return FakeProcess()

        with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
            return await self.client.post("/v1/slice", data=upload_data("model.stl", self.cube_stl))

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
                b"--B\r\nContent-Type: multipart/mixed; boundary=C\r\n\r\n--C\r\n\r\nsolid\r\n--C--\r\n--B--\r\n"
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
        data = upload_data("model.stl", self.cube_stl)
        data.add_field("settings", "infill=100%")
        response = await self.client.post("/v1/slice", data=data)
        self.assertEqual(response.status, 400)
        self.assertIn("exactly one", (await response.json())["error"])

    async def test_success_uses_fixed_profiles_and_returns_gcode(self) -> None:
        captured_command: list[str] = []
        captured_environment: dict[str, str] = {}
        copied_profiles: set[str] = set()
        copied_app_config: str = ""

        async def fake_exec(*command: str, env: dict[str, str], **_: object) -> FakeProcess:
            nonlocal copied_app_config
            captured_command.extend(command)
            captured_environment.update(env)
            config_dir = Path(command[command.index("--datadir") + 1])
            copied_profiles.update(path.name for path in (config_dir / "vendor").iterdir())
            copied_app_config = (config_dir / "PrusaSlicer.ini").read_text()
            output_index = command.index("--output") + 1
            Path(command[output_index]).write_bytes(GCODE)
            return FakeProcess()

        with (
            patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec),
            patch.dict(os.environ, {"DATABASE_URL": "must-not-reach-slicer"}),
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", self.cube_stl, "model/stl"),
            )

        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "application/octet-stream")
        self.assertEqual(await response.read(), GCODE)
        self.assertEqual(captured_command[0], app.SLICER_COMMAND)
        self.assertEqual(
            captured_command[captured_command.index("--printer-profile") + 1],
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
        files = read_fixtures("settings_3mf")
        original_model = files[THREEMF_MODEL_FILE].decode()
        expected = read_fixtures("geometry_3mf")
        sliced_files: dict[str, bytes] = {}

        async def fake_exec(*command: str, **_: object) -> FakeProcess:
            with zipfile.ZipFile(command[-1]) as archive:
                for name in archive.namelist():
                    sliced_files[name] = archive.read(name) + b"\n"
            output_index = command.index("--output") + 1
            Path(command[output_index]).write_bytes(GCODE)
            return FakeProcess()

        for encoding in ("utf-8", "utf-16"):
            with self.subTest(encoding):
                sliced_files.clear()
                model = original_model.replace("utf-8", encoding)
                files[THREEMF_MODEL_FILE] = model.encode(encoding)
                contents = threemf_data(files)
                with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
                    response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 200)
                self.assertEqual(sliced_files, expected)

    async def test_rejects_invalid_3mf(self) -> None:
        files = read_fixtures("settings_3mf")
        model = files[THREEMF_MODEL_FILE]
        invalid_models = read_fixtures("invalid")
        not_a_zip = (FIXTURES_DIR / "cube.stl").read_bytes()
        unclosed_xml = threemf_data({THREEMF_MODEL_FILE: invalid_models["unclosed.model"]})
        unknown_encoding = threemf_data({THREEMF_MODEL_FILE: invalid_models["unknown_encoding.model"]})
        duplicate_file = threemf_data({THREEMF_MODEL_FILE: model, "3D\\3dmodel.model": model})
        unsupported_compression = threemf_data(files, zipfile.ZIP_LZMA)
        too_large = threemf_data(files)
        uploads = {
            "not a zip": not_a_zip,
            "no element": unclosed_xml,
            "unknown encoding": unknown_encoding,
            "Duplicate file": duplicate_file,
            "Unsupported compression": unsupported_compression,
            "256 MiB limit": too_large,
        }
        for reason, contents in uploads.items():
            with self.subTest(reason), patch.object(app, "MAX_UNPACKED_3MF_BYTES", 100):
                response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 400)
                error = (await response.json())["error"]
                self.assertIn("Invalid 3MF file", error)
                self.assertIn(reason, error)

    async def test_rejects_3mf_with_file_offsets_outside_the_archive(self) -> None:
        uploads = {
            "negative offset": threemf_with_negative_file_offset(),
            "huge offset": threemf_with_huge_file_offset(),
        }
        for name, contents in uploads.items():
            with self.subTest(name):
                response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 400)
                self.assertEqual(
                    (await response.json())["error"],
                    "Invalid 3MF file: File offset is outside the archive.",
                )

    async def test_reports_full_disk_as_server_error(self) -> None:
        contents = threemf_data(read_fixtures("settings_3mf"))
        write_geometry_3mf = app.write_geometry_3mf

        def write_to_full_disk(source_path: Path, _: Path) -> int:
            return write_geometry_3mf(source_path, Path("/dev/full"))

        with (
            patch.object(app, "write_geometry_3mf", side_effect=write_to_full_disk),
            self.assertLogs("slicer", "ERROR") as logs,
        ):
            response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
        self.assertEqual(response.status, 500)
        self.assertEqual((await response.json())["error"], "Unable to process the uploaded model.")
        self.assertIn("No space left on device", logs.output[0])

    async def test_rejects_3mf_that_exceeds_parsing_limits(self) -> None:
        invalid_models = read_fixtures("invalid")
        models = {
            "DOCTYPE": invalid_models["doctype.model"],
            "nested too deeply": invalid_models["nested.model"],
            "too many different names": invalid_models["many_names.model"],
            "oversized element": invalid_models["oversized_element.model"],
        }
        for reason, model in models.items():
            with (
                self.subTest(reason),
                patch.object(app, "MAX_3MF_XML_DEPTH", 5),
                patch.object(app, "MAX_3MF_XML_NAMES", 5),
                patch.object(app, "MAX_3MF_XML_TOKEN_BYTES", 100),
            ):
                contents = threemf_data({THREEMF_MODEL_FILE: model})
                response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 400)
                self.assertIn(reason, (await response.json())["error"])

    async def test_rejects_3mf_with_too_many_objects(self) -> None:
        invalid_models = read_fixtures("invalid")
        cases = (
            ("MAX_3MF_OBJECT_ENTRIES", 5, "many_objects.model", "contains too many objects"),
            ("MAX_3MF_PLACED_OBJECTS", 3, "repeated_components.model", "places too many objects"),
        )
        for limit_name, limit, fixture, reason in cases:
            with self.subTest(limit_name), patch.object(app, limit_name, limit):
                contents = threemf_data({THREEMF_MODEL_FILE: invalid_models[fixture]})
                response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 400)
                self.assertIn(reason, (await response.json())["error"])

    async def test_rejects_assemblies_with_raised_parts(self) -> None:
        for name, model in read_fixtures("assemblies/raised").items():
            with self.subTest(name):
                contents = threemf_data({THREEMF_MODEL_FILE: model})
                response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
                self.assertEqual(response.status, 422)
                self.assertIn("parts at different heights", (await response.json())["error"])

    def test_accepts_assemblies_with_level_parts(self) -> None:
        source_path = Path(self.temp_dir.name) / "source.3mf"
        target_path = Path(self.temp_dir.name) / "target.3mf"
        for name, model in read_fixtures("assemblies/level").items():
            with self.subTest(name):
                source_path.write_bytes(threemf_data({THREEMF_MODEL_FILE: model}))
                self.assertEqual(app.write_geometry_3mf(source_path, target_path), 2)

    async def test_3mf_processing_has_a_time_limit(self) -> None:
        contents = threemf_data(read_fixtures("settings_3mf"))
        with patch.object(app, "THREEMF_TIMEOUT_SECONDS", -1):
            response = await self.client.post("/v1/slice", data=upload_data("model.3mf", contents))
        self.assertEqual(response.status, 400)
        self.assertIn("time limit", (await response.json())["error"])

    async def test_maps_slicer_failure_to_bad_gateway(self) -> None:
        cube_stl = (FIXTURES_DIR / "cube.stl").read_bytes()

        async def failing_exec(*_: str, **__: object) -> FakeProcess:
            return FakeProcess(returncode=-9)

        with (
            patch.object(asyncio, "create_subprocess_exec", side_effect=failing_exec),
            self.assertLogs(app.LOGGER, "ERROR") as logs,
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", cube_stl),
            )
        self.assertEqual(response.status, 502)
        self.assertIn("PrusaSlicer failed", (await response.json())["error"])
        self.assertIn("returncode=-9 stderr=''", logs.output[0])

    async def test_returns_gateway_error_when_output_is_missing(self) -> None:
        async def no_output_exec(*_: str, **__: object) -> FakeProcess:
            return FakeProcess()

        with (
            patch.object(asyncio, "create_subprocess_exec", side_effect=no_output_exec),
            self.assertLogs(app.LOGGER, "ERROR") as logs,
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", self.cube_stl, "model/stl"),
            )
        self.assertEqual(response.status, 502)
        self.assertEqual(
            (await response.json())["error"],
            "PrusaSlicer completed without producing G-code.",
        )
        self.assertIn("without producing G-code. returncode=0", logs.output[0])

    async def test_logs_empty_and_oversized_output(self) -> None:
        outputs = [b"", GCODE]

        async def bad_output_exec(*command: str, **_: object) -> FakeProcess:
            output_index = command.index("--output") + 1
            Path(command[output_index]).write_bytes(outputs.pop(0))
            return FakeProcess()

        for message in (
            "PrusaSlicer produced an empty G-code file.",
            "Generated G-code exceeds the 100 MiB output limit.",
        ):
            with (
                self.subTest(message),
                patch.object(asyncio, "create_subprocess_exec", side_effect=bad_output_exec),
                patch.object(app, "MAX_OUTPUT_BYTES", 4),
                self.assertLogs(app.LOGGER, "ERROR") as logs,
            ):
                response = await self.client.post(
                    "/v1/slice",
                    data=upload_data("model.stl", self.cube_stl, "model/stl"),
                )
                self.assertEqual(response.status, 502)
                self.assertEqual((await response.json())["error"], message)
                self.assertIn(f"{message} returncode=0", logs.output[0])

    async def test_returns_gateway_error_when_gcode_is_unexpected(self) -> None:
        outputs = {
            "missing line": b"G28\n",
            "missing newline": GCODE.rstrip(b"\n"),
            "malformed JSON": b'G28\n; objects_info = {"objects":[\n',
            "missing objects": b"G28\n; objects_info = {}\n",
            "wrong root type": b"G28\n; objects_info = []\n",
            "wrong objects type": b'G28\n; objects_info = {"objects":"model"}\n',
        }
        for name, gcode in outputs.items():
            with self.subTest(name), self.assertLogs(app.LOGGER, "ERROR"):
                response = await self.slice_with_output(gcode)
                self.assertEqual(response.status, 502)
                self.assertEqual(
                    await response.json(),
                    {"error": "PrusaSlicer produced unexpected G-code."},
                )

    async def test_reports_objects_missing_from_gcode_as_unprocessable(self) -> None:
        response = await self.slice_with_output(b'G28\n; objects_info = {"objects":[]}\n')
        self.assertEqual(response.status, 422)
        self.assertEqual((await response.json())["error"], "Only 0 of 1 objects fit on the print bed.")

    async def test_reports_rejected_models_as_unprocessable(self) -> None:
        for returncode, message in (
            (0, "All objects are outside of the print volume."),
            (1, "model.stl: Loading of a model file failed."),
            (
                1,
                (
                    "No layers were detected. You might want to repair your STL file(s) "
                    "or check their size or thickness and retry."
                ),
            ),
            (1, "The print is empty. The model is not printable with current print settings."),
            (1, "There is an object with no extrusions in the first layer.\nObject name: model.stl"),
            (1, 'geometry.3mf: The 3MF file does not contain a valid mesh.\n\n"geometry.3mf"'),
        ):

            async def rejecting_exec(
                *_: str,
                stderr: IO[bytes],
                message: str = message,
                returncode: int = returncode,
                **__: object,
            ) -> FakeProcess:
                stderr.write(f"{message}\n".encode())
                stderr.flush()
                return FakeProcess(returncode)

            with (
                self.subTest(message),
                patch.object(asyncio, "create_subprocess_exec", side_effect=rejecting_exec),
                self.assertLogs(app.LOGGER, "INFO") as logs,
            ):
                response = await self.client.post(
                    "/v1/slice",
                    data=upload_data("model.stl", self.cube_stl, "model/stl"),
                )
                self.assertEqual(response.status, 422)
                self.assertEqual(
                    (await response.json())["error"],
                    f"PrusaSlicer rejected the model: {message}",
                )
                self.assertEqual(logs.records[0].levelname, "INFO")
                self.assertIn(f"returncode={returncode} stderr={message!r}", logs.output[0])

    async def test_logs_other_slicer_messages_without_returning_them(self) -> None:
        async def broken_exec(*_: str, cwd: Path, stderr: IO[bytes], **__: object) -> FakeProcess:
            message = f"Error while loading {cwd}/config\nERROR:slicer:forged\n"
            stderr.write(message.encode())
            stderr.flush()
            return FakeProcess(returncode=1)

        with (
            patch.object(asyncio, "create_subprocess_exec", side_effect=broken_exec),
            self.assertLogs(app.LOGGER, "ERROR") as logs,
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", self.cube_stl, "model/stl"),
            )
        self.assertEqual(response.status, 502)
        self.assertEqual(
            (await response.json())["error"],
            "PrusaSlicer failed to slice the uploaded model.",
        )
        self.assertIn(
            r"returncode=1 stderr='Error while loading <workdir>/config\nERROR:slicer:forged'",
            logs.output[0],
        )

    async def test_reports_crash_on_overlapping_objects_as_unprocessable(self) -> None:
        conflict = b"[error]   gcode path conflicts found between geometry and geometry\n"
        cases = (
            (-signal.SIGSEGV, conflict, 422, "Objects overlap"),
            (-signal.SIGSEGV, b"", 502, "PrusaSlicer failed"),
            (-signal.SIGKILL, conflict, 502, "PrusaSlicer failed"),
        )
        for returncode, output, status, error in cases:

            async def crashing_exec(
                *_: str,
                stdout: IO[bytes],
                output: bytes = output,
                returncode: int = returncode,
                **__: object,
            ) -> FakeProcess:
                stdout.write(output)
                stdout.flush()
                return FakeProcess(returncode)

            with (
                self.subTest(returncode=returncode, output=output),
                patch.object(asyncio, "create_subprocess_exec", side_effect=crashing_exec),
            ):
                response = await self.client.post("/v1/slice", data=upload_data("model.stl", self.cube_stl))
                self.assertEqual(response.status, status)
                self.assertIn(error, (await response.json())["error"])

    async def test_terminates_timed_out_slice(self) -> None:
        process = TimeoutProcess()

        async def hanging_exec(*_: str, **__: object) -> TimeoutProcess:
            return process

        with (
            patch.object(asyncio, "create_subprocess_exec", side_effect=hanging_exec),
            patch.object(app, "SLICE_TIMEOUT_SECONDS", 0.01),
            patch.object(app, "TERMINATION_GRACE_SECONDS", 0.01),
            self.assertLogs(app.LOGGER, "ERROR") as logs,
        ):
            response = await self.client.post(
                "/v1/slice",
                data=upload_data("model.stl", self.cube_stl, "model/stl"),
            )

        self.assertEqual(response.status, 504)
        self.assertTrue(process.killed)
        self.assertIn("time limit. returncode=-9", logs.output[0])

    async def test_client_disconnect_kills_slicer_and_frees_the_slot(self) -> None:
        process = RunningProcess()

        async def running_exec(*_: str, **__: object) -> RunningProcess:
            process.started.set()
            return process

        with patch.object(asyncio, "create_subprocess_exec", side_effect=running_exec):
            data = upload_data("model.stl", self.cube_stl, "model/stl")
            request = asyncio.create_task(self.client.post("/v1/slice", data=data))
            await asyncio.wait_for(process.started.wait(), timeout=5)
            request.cancel()
            await asyncio.wait_for(process.exited.wait(), timeout=5)

        self.assertEqual(process.returncode, -9)
        response = await self.client.post("/v1/slice", data=upload_data("model.obj", b"model"))
        self.assertEqual(response.status, 415)

    async def test_cancelled_thread_work_finishes_before_returning(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def work() -> None:
            started.set()
            release.wait(5)

        task = asyncio.create_task(app.run_in_thread(work))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

    def test_service_cancels_abandoned_requests(self) -> None:
        with (
            patch.object(shutil, "which", return_value=app.SLICER_COMMAND),
            patch.object(logging, "basicConfig"),
            patch.object(web, "run_app") as run_app,
        ):
            app.main()
        self.assertTrue(run_app.call_args.kwargs["handler_cancellation"])


if __name__ == "__main__":
    unittest.main()

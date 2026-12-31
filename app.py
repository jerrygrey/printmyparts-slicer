import asyncio
import io
import logging
import os
import shutil
import signal
import tempfile
import time
import zipfile
import zlib
from pathlib import Path
from typing import IO
from xml.parsers import expat
from xml.sax.saxutils import escape, quoteattr

from aiohttp import BodyPartReader, web
from aiohttp.http_exceptions import BadHttpMessage


LOGGER = logging.getLogger("slicer")
SLICER_COMMAND = "prusa-slicer"
PRINTER_PROFILE = "Original Prusa MK4 0.4 nozzle"
PRINT_PROFILE = "0.15mm SPEED @MK4 0.4"
MATERIAL_PROFILE = "Prusament PLA @PG"
BED_CENTER = "125,105"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 64 * 1024
MAX_UNPACKED_3MF_BYTES = 256 * 1024 * 1024
MAX_3MF_XML_DEPTH = 100
MAX_3MF_XML_NAMES = 10_000
MAX_3MF_XML_TOKEN_BYTES = 1024 * 1024
THREEMF_TIMEOUT_SECONDS = 60
MAX_OUTPUT_BYTES = 100 * 1024 * 1024
UPLOAD_TIMEOUT_SECONDS = 30
UPLOAD_TIMEOUT_MESSAGE = "Upload exceeded the 30 second time limit."
SLICE_TIMEOUT_SECONDS = 180
TERMINATION_GRACE_SECONDS = 5
MAX_CONCURRENT_SLICES = 1
CHUNK_SIZE = 64 * 1024
WORK_DIR = Path(os.environ.get("SLICER_TMP_DIR", "/tmp"))
PROFILE_BUNDLE_DIR = Path("/usr/share/PrusaSlicer/profiles")
APP_CONFIG_TEMPLATE = Path(__file__).parent / "config" / "PrusaSlicer.ini"
THREEMF_GEOMETRY_FILE_SUFFIXES = (".model", "_rels/.rels", "metadata/slic3r_pe_model.config")
THREEMF_VERSION_METADATA = "slic3rpe:Version3mf"
THREEMF_VOLUME_TYPE_KEYS = {"modifier", "volume_type"}
THREEMF_ALLOWED_ATTRIBUTES = {
    "Relationships": (),
    "Relationship": ("Target", "Type"),
    "model": ("unit",),
    "resources": (),
    "object": ("id", "type"),
    "mesh": (),
    "vertices": (),
    "vertex": ("x", "y", "z"),
    "triangles": (),
    "triangle": ("v1", "v2", "v3"),
    "components": (),
    "component": ("objectid", "transform", "p:path"),
    "build": (),
    "item": ("objectid", "transform", "p:path", "printable"),
    "config": (),
    "volume": ("firstid", "lastid"),
    "metadata": ("name", "type", "key", "value"),
}
INVALID_3MF_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    expat.ExpatError,
    EOFError,
    LookupError,
    RuntimeError,
    ValueError,
)
SLICE_SEMAPHORE_KEY = web.AppKey("slice_semaphore", asyncio.Semaphore)


def json_error(status: int, message: str, *, close: bool = False) -> web.Response:
    response = web.json_response({"error": message}, status=status)
    if close:
        response.force_close()
    return response


def slicer_error(stderr_path: Path, fallback: str) -> web.Response:
    detail = stderr_path.read_bytes()[-2048:].decode("utf-8", errors="replace").strip()
    detail = detail.replace(str(stderr_path.parent), "<workdir>")
    if detail:
        return json_error(502, f"PrusaSlicer failed: {detail[-1200:]}")
    return json_error(502, fallback)


def write_geometry_xml(source: IO[bytes], target: IO[bytes], deadline: float) -> None:
    kept_elements: list[bool] = []
    in_version = False

    def start_element(tag: str, attributes: dict[str, str]) -> None:
        nonlocal in_version
        in_version = tag == "metadata" and attributes.get("name") == THREEMF_VERSION_METADATA
        keep = tag in THREEMF_ALLOWED_ATTRIBUTES
        if tag == "metadata":
            keep = in_version or attributes.get("key") in THREEMF_VOLUME_TYPE_KEYS
        if tag == "item" and attributes.get("printable") == "0":
            # PrusaSlicer would include it when centering the printable objects.
            keep = False
        kept_elements.append(keep)
        if not keep:
            return

        target.write(f"<{tag}".encode())
        for name in THREEMF_ALLOWED_ATTRIBUTES[tag]:
            if name in attributes:
                value = quoteattr(attributes[name])
                target.write(f" {name}={value}".encode())
        target.write(b">")

    def end_element(tag: str) -> None:
        nonlocal in_version
        in_version = False
        if kept_elements.pop():
            target.write(f"</{tag}>".encode())

    def character_data(data: str) -> None:
        if in_version:
            target.write(escape(data).encode())

    def reject_doctype(*_: object) -> None:
        raise ValueError("DOCTYPE declarations are not allowed")

    # PrusaSlicer matches prefixed names literally, so namespaces must stay unresolved.
    seen_names: dict[str, str] = {}
    parser = expat.ParserCreate(intern=seen_names)
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = character_data

    bytes_read = 0
    while chunk := source.read(CHUNK_SIZE):
        parser.Parse(chunk)
        bytes_read += len(chunk)
        if len(kept_elements) > MAX_3MF_XML_DEPTH:
            raise ValueError("XML elements are nested too deeply")
        if len(seen_names) > MAX_3MF_XML_NAMES:
            raise ValueError("XML has too many different names")
        if bytes_read - parser.CurrentByteIndex > MAX_3MF_XML_TOKEN_BYTES:
            raise ValueError("XML contains an oversized element")
        if time.monotonic() > deadline:
            raise ValueError("Reading it exceeded the time limit")
    parser.Parse(b"", True)


def write_geometry_3mf(source_path: Path, target_path: Path) -> None:
    deadline = time.monotonic() + THREEMF_TIMEOUT_SECONDS
    with (
        zipfile.ZipFile(source_path) as source,
        zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target,
    ):
        entries: dict[str, zipfile.ZipInfo] = {}
        unpacked_size = 0
        for entry in source.infolist():
            name = entry.filename.replace("\\", "/")
            if not name.lower().endswith(THREEMF_GEOMETRY_FILE_SUFFIXES):
                continue
            if name in entries:
                raise zipfile.BadZipFile("Duplicate file in archive")
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise zipfile.BadZipFile("Unsupported compression method")
            entries[name] = entry
            unpacked_size += entry.file_size
        if unpacked_size > MAX_UNPACKED_3MF_BYTES:
            raise zipfile.BadZipFile("Unpacked contents exceed the 256 MiB limit")

        for name, entry in entries.items():
            with (
                source.open(entry) as source_file,
                target.open(name, "w", force_zip64=True) as target_file,
                io.BufferedWriter(target_file, CHUNK_SIZE) as buffered_target,
            ):
                write_geometry_xml(source_file, buffered_target, deadline)


async def healthz(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def slice_model(request: web.Request) -> web.Response:
    content_length = request.content_length
    if content_length is None:
        return json_error(411, "Content-Length is required.")
    if content_length > MAX_REQUEST_BYTES:
        return json_error(413, "Upload exceeds the 25 MiB file limit.", close=True)
    if request.content_type != "multipart/form-data":
        return json_error(415, "Content-Type must be multipart/form-data.")

    semaphore = request.app[SLICE_SEMAPHORE_KEY]
    if semaphore.locked():
        return json_error(503, "Slicer is busy; retry the request shortly.")
    await semaphore.acquire()

    try:
        return await _slice_model(request)
    finally:
        semaphore.release()


async def _slice_model(request: web.Request) -> web.Response:
    upload_deadline = asyncio.get_running_loop().time() + UPLOAD_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout_at(upload_deadline):
            multipart = await request.multipart()
            part = await multipart.next()
    except TimeoutError:
        return json_error(408, UPLOAD_TIMEOUT_MESSAGE, close=True)
    except (AssertionError, ValueError, BadHttpMessage, web.HTTPBadRequest):
        return json_error(400, "Malformed multipart request.", close=True)

    if not isinstance(part, BodyPartReader) or part.name != "file" or not part.filename:
        return json_error(400, "Provide one uploaded file in the 'file' field.")

    extension = Path(part.filename).suffix.lower()
    if extension not in {".stl", ".3mf"}:
        return json_error(415, "Only .stl and .3mf files are supported.")

    try:
        with tempfile.TemporaryDirectory(prefix="slice-", dir=WORK_DIR) as temp_dir:
            work_dir = Path(temp_dir)
            home_dir = work_dir / "home"
            temp_files_dir = work_dir / "tmp"
            config_dir = work_dir / "config"
            (home_dir / ".cache").mkdir(parents=True, mode=0o700)
            (home_dir / ".config").mkdir(mode=0o700)
            temp_files_dir.mkdir(mode=0o700)
            vendor_dir = config_dir / "vendor"
            vendor_dir.mkdir(parents=True, mode=0o700)
            shutil.copyfile(APP_CONFIG_TEMPLATE, config_dir / "PrusaSlicer.ini")
            for suffix in ("ini", "idx"):
                shutil.copyfile(
                    PROFILE_BUNDLE_DIR / f"PrusaResearch.{suffix}",
                    vendor_dir / f"PrusaResearch.{suffix}",
                )
            input_path = work_dir / f"model{extension}"
            output_path = work_dir / "result.gcode"
            stderr_path = work_dir / "slicer.stderr"

            upload_size = 0
            try:
                async with asyncio.timeout_at(upload_deadline):
                    with input_path.open("wb") as upload:
                        while True:
                            chunk = await part.read_chunk(CHUNK_SIZE)
                            if not chunk:
                                break
                            upload_size += len(chunk)
                            if upload_size > MAX_UPLOAD_BYTES:
                                return json_error(413, "Upload exceeds the 25 MiB file limit.", close=True)
                            upload.write(chunk)

                    if upload_size == 0:
                        return json_error(400, "The uploaded file is empty.")

                    extra_part = await multipart.next()
            except TimeoutError:
                return json_error(408, UPLOAD_TIMEOUT_MESSAGE, close=True)
            except (AssertionError, ValueError, BadHttpMessage, web.HTTPBadRequest):
                return json_error(400, "Malformed multipart request.", close=True)

            if extra_part is not None:
                return json_error(400, "Provide exactly one uploaded file in the 'file' field.", close=True)

            if extension == ".3mf":
                geometry_path = work_dir / "geometry.3mf"
                try:
                    await asyncio.to_thread(write_geometry_3mf, input_path, geometry_path)
                except INVALID_3MF_ERRORS as error:
                    return json_error(400, f"Invalid 3MF file: {error}.")
                input_path = geometry_path

            command = [
                SLICER_COMMAND,
                "--datadir",
                str(config_dir),
                "--printer-profile",
                PRINTER_PROFILE,
                "--print-profile",
                PRINT_PROFILE,
                "--material-profile",
                MATERIAL_PROFILE,
                "--center",
                BED_CENTER,
                "--threads",
                "2",
                "--binary-gcode=0",
                "--export-gcode",
                "--output",
                str(output_path),
                str(input_path),
            ]
            environment = {
                "HOME": str(home_dir),
                "TMPDIR": str(temp_files_dir),
                "XDG_CACHE_HOME": str(home_dir / ".cache"),
                "XDG_CONFIG_HOME": str(home_dir / ".config"),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
            }

            try:
                with stderr_path.open("wb") as stderr_file:
                    process = await asyncio.create_subprocess_exec(
                        *command,
                        cwd=work_dir,
                        env=environment,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=stderr_file,
                        start_new_session=True,
                    )
                    try:
                        await asyncio.wait_for(process.wait(), timeout=SLICE_TIMEOUT_SECONDS)
                    except TimeoutError:
                        try:
                            process.send_signal(signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        try:
                            await asyncio.wait_for(
                                process.wait(),
                                timeout=TERMINATION_GRACE_SECONDS,
                            )
                        except TimeoutError:
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
                            await process.wait()
                        return json_error(504, "Slicing exceeded the 180 second time limit.")
            except FileNotFoundError:
                LOGGER.exception("PrusaSlicer executable was not found")
                return json_error(503, "PrusaSlicer is unavailable.")

            if process.returncode != 0:
                return slicer_error(stderr_path, "PrusaSlicer failed to slice the uploaded model.")

            if not output_path.is_file():
                return slicer_error(stderr_path, "PrusaSlicer completed without producing G-code.")

            output_size = output_path.stat().st_size
            if output_size == 0:
                return json_error(502, "PrusaSlicer produced an empty G-code file.")
            if output_size > MAX_OUTPUT_BYTES:
                return json_error(502, "Generated G-code exceeds the 100 MiB output limit.")

            return web.Response(
                body=output_path.read_bytes(),
                content_type="application/octet-stream",
                headers={"Content-Disposition": 'attachment; filename="print.gcode"'},
            )
    except OSError:
        LOGGER.exception("Unable to process slice request")
        return json_error(500, "Unable to process the uploaded model.")


def create_app() -> web.Application:
    application = web.Application(client_max_size=MAX_REQUEST_BYTES)
    application[SLICE_SEMAPHORE_KEY] = asyncio.Semaphore(MAX_CONCURRENT_SLICES)
    application.router.add_get("/healthz", healthz)
    application.router.add_post("/v1/slice", slice_model)
    return application


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if shutil.which(SLICER_COMMAND) is None:
        raise SystemExit(f"Required executable {SLICER_COMMAND!r} is not installed.")
    for suffix in ("ini", "idx"):
        if not (PROFILE_BUNDLE_DIR / f"PrusaResearch.{suffix}").is_file():
            raise SystemExit(f"Required Prusa Research profile file is missing: {suffix}.")
    if not APP_CONFIG_TEMPLATE.is_file():
        raise SystemExit("Required PrusaSlicer app config template is missing.")
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    web.run_app(create_app(), host="0.0.0.0", port=8080, access_log=None)


if __name__ == "__main__":
    main()
